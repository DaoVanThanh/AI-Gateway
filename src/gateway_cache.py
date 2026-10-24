"""Policy adapter for native response caches; native SDK owns hits and accounting."""
import asyncio
import copy
import hashlib
import hmac
import json
import os
import re
import time
from urllib.parse import urlsplit

import litellm
from litellm.caching.base_cache import BaseCache
from litellm.caching.in_memory_cache import InMemoryCache
from litellm.caching.redis_cache import RedisCache
from litellm.caching.redis_semantic_cache import RedisSemanticCache
from gateway_context import client_request_context

BGE_REVISION = "7907646426070047a77226ac3e684fbbe8410524f7b4a74d02837e43f2146bab"
CACHE_VERSION = "tiered-v1"
EXACT_TTL = 3600
SEMANTIC_FIELDS = {"model", "messages", "temperature", "max_tokens", "max_completion_tokens", "user"}
# Conservative initial domain: short general computing questions. Unknown words,
# entities, quantities, instructions/context and negation stay exact-only.
WORDS = set("what is are the a an of for how does do work works working used use uses explain describe please "
    "benefits advantages caching cache caches with and in to memory storage database databases "
    "network networks computer computers programming language languages function functions algorithm algorithms "
    "encryption compression hashing sorting search searching indexing index performance efficiency speed "
    "redis postgresql python javascript java linux sql http dùng để làm gì được giải thích cách bộ nhớ đệm "
    "hoạt động của là các lợi ích ưu điểm dữ liệu cơ sở mạng máy tính ngôn ngữ lập trình "
    "dung de lam gi duoc giai thich cach bo nho dem hoat dong cua".split())
ENTITIES = {"redis", "postgresql", "python", "javascript", "java", "linux", "sql", "http"}
_local_revisions = {}


async def verify_local_revision(base):
    """Check at initialization and every minute; network failure disables reuse."""
    parsed = urlsplit(base or "")
    if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost", "host.docker.internal"}:
        return False
    previous = _local_revisions.get(base)
    if previous and time.monotonic() < previous[0]:
        return previous[1]
    import httpx
    valid = False
    try:
        async with asyncio.timeout(.3):
            async with httpx.AsyncClient(base_url=base, timeout=.3, trust_env=False) as client:
                response = await client.get("/api/tags")
                response.raise_for_status()
                valid = any(m.get("name") == "bge-m3:latest" and m.get("digest") == BGE_REVISION
                            for m in response.json()["models"])
    except Exception:
        pass
    _local_revisions[base] = (time.monotonic() + (60 if valid else 5), valid)
    return valid


def digest(value):
    serialized = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hmac.new(os.environ.get("LITELLM_SALT_KEY", "local-test-only").encode(),
                    serialized.encode(), hashlib.sha256).hexdigest()


def semantic_candidate(data):
    if set(data) - SEMANTIC_FIELDS or data.get("temperature") != 0:
        return False
    messages = data.get("messages")
    if (not isinstance(messages, list) or len(messages) != 1 or not isinstance(messages[0], dict)
            or set(messages[0]) != {"role", "content"}):
        return False
    text = messages[0].get("content")
    if messages[0].get("role") != "user" or not isinstance(text, str) or not 5 <= len(text) <= 256:
        return False
    if not re.fullmatch(r"[^\W\d_]+(?: +[^\W\d_]+)*[?.]?", text, re.UNICODE):
        return False
    words = re.findall(r"[^\W\d_]+", text.casefold())
    return 2 <= len(words) <= 40 and set(words) <= WORDS


# Aliases that are never cached, whatever a team's cache_mode says. The chat aliases carry tenant document text in
# the prompt and their client's policy forbids caching chat at all. A cached answer also costs the attempt count its
# meaning: nothing went upstream, so "one attempt" would be a charge the caller cannot find.
# Removing an alias from this set is a change to a caller's consent model, not a performance tweak: their client
# fails closed on any attempt count other than "1", so a cache hit would turn a correct answer into a circuit trip.
NEVER_CACHE = {"chat.fast", "chat.critic", "chat.strong"}


def prepare_cache(context, auth, data, call_type):
    """Called only after the authenticated native prehook has scanned input."""
    metadata = getattr(auth, "team_metadata", None) or {}
    mode = metadata.get("cache_mode", "exact")
    eligible = mode in {"exact", "semantic"} and call_type in {"acompletion", "completion", "aembedding", "embedding"}
    eligible = eligible and not data.get("stream") and data.get("temperature") in (None, 0)
    eligible = eligible and data.get("model") not in NEVER_CACHE
    if not eligible:
        data["cache"] = {"no-cache": True, "no-store": True}
    if context is None:
        return
    # The original JSON exists only at ingress. Keep its digest, never raw PII.
    from gateway_app import CLIENT_FIELDS
    payload = {k: v for k, v in data.items() if k in CLIENT_FIELDS}
    context["cache_prepared"] = {
        "enabled": eligible,
        "scope": [CACHE_VERSION, metadata.get("cache_version"), metadata.get("guardrail_policy", "standard"),
                  mode, getattr(auth, "api_key", None), getattr(auth, "team_id", None),
                  getattr(auth, "user_id", None), getattr(auth, "end_user_id", None), context.get("user"),
                  "classifier" if context.get("classifier") else "generation", call_type, BGE_REVISION],
        "payload": copy.deepcopy(payload),
        "embedding": call_type in {"aembedding", "embedding"},
        "semantic": mode == "semantic" and context.get("semantic_candidate", False)
                    and not context.get("classifier") and semantic_candidate(payload),
    }


def deployment_cache_scope(context, kwargs):
    prepared = context.get("cache_prepared") if context else None
    if not prepared or not prepared["enabled"]:
        if context:
            context.pop("response_cache", None)
        return
    from gateway_hooks import POLICY_VERSION
    from gateway_app import CLIENT_FIELDS
    params = {k: v for k, v in kwargs.items() if k in CLIENT_FIELDS}
    metadata = kwargs.get("metadata") or kwargs.get("litellm_metadata") or {}
    info = kwargs.get("model_info") or metadata.get("model_info") or {}
    deployment = [kwargs.get("model"), kwargs.get("api_base"), kwargs.get("api_version"),
                  info.get("id") or metadata.get("model_info", {}).get("id"), info.get("cache_revision")]
    common = [*prepared["scope"], POLICY_VERSION, deployment]
    exact = digest([common, context["original_request_hash"], prepared["payload"], params])
    semantic = None
    prompt = None
    if (prepared["semantic"] and params.get("temperature") == 0 and not params.get("stream")
            and params.get("messages") == prepared["payload"].get("messages")):
        prompt = prepared["payload"]["messages"][0]["content"]
        # Named technologies must agree even if the embedding calls them similar.
        entities = sorted(set(re.findall(r"\w+", prompt.casefold())) & ENTITIES)
        options = {k: v for k, v in params.items() if k != "messages"}
        semantic = digest([common, options, entities])
    context["response_cache"] = {"exact": exact, "semantic": semantic, "prompt": prompt}
    if prepared["embedding"]:
        inputs = params.get("input")
        context["response_cache"]["embedding_count"] = len(inputs) if isinstance(inputs, list) else 1


class LocalSemanticCache(RedisSemanticCache):
    def __init__(self, redis_url, ollama_url):
        parsed = urlsplit(ollama_url)
        if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost", "host.docker.internal"}:
            raise ValueError("Semantic vectorization requires local Ollama")
        super().__init__(redis_url=redis_url, similarity_threshold=.95, embedding_model="bge-m3:latest",
                         index_name="gateway_semantic_v1", embedding_timeout=1)
        self.ollama_url = ollama_url.rstrip("/")
        self._work = asyncio.Semaphore(1)
        self._index_task = None
        self._index_retry_at = 0

    def _index_finished(self, task):
        if task.cancelled() or task.exception() is not None:
            self._index_retry_at = time.monotonic() + 5
            self._index_task = None

    def _build_llmcache(self):
        from redisvl.extensions.llmcache import SemanticCache
        from redisvl.utils.vectorize import CustomTextVectorizer
        # Native RedisSemanticCache supplies actual vectors to every read/write.
        # Its constructor probe needs only dimensions; never trigger unbounded inference.
        vectorizer = CustomTextVectorizer(lambda text: [0.0] * 1024)
        return SemanticCache(name=self._index_name, redis_url=self._redis_url, vectorizer=vectorizer,
            distance_threshold=.05, ttl=3600, filterable_fields=[self._cache_key_filterable_field()],
            overwrite=False, connection_kwargs={"socket_timeout": .3, "socket_connect_timeout": .3})

    async def _get_async_embedding(self, prompt, metadata=None):
        context = client_request_context.get()
        state = context["response_cache"]
        if state.get("vector") is not None:
            return state["vector"]
        import httpx
        try:
            async with asyncio.timeout(1), self._work:
                if self._llmcache is None:
                    if self._index_task is None:
                        if time.monotonic() < self._index_retry_at:
                            raise ConnectionError("Semantic index initialization backoff")
                        self._index_task = asyncio.create_task(asyncio.to_thread(self._build_llmcache))
                        self._index_task.add_done_callback(self._index_finished)
                    self._llmcache = await asyncio.shield(self._index_task)
                async with httpx.AsyncClient(base_url=self.ollama_url, timeout=1, trust_env=False) as client:
                    if not await verify_local_revision(self.ollama_url):
                        raise ValueError("Local embedding revision changed")
                    response = await client.post("/api/embed", json={"model": "bge-m3:latest", "input": prompt,
                                                                      "keep_alive": "10m", "truncate": False})
                    response.raise_for_status()
                    vector = response.json()["embeddings"][0]
                    if len(vector) != 1024:
                        raise ValueError("Unexpected embedding dimensions")
                    state["vector"] = vector
                    return vector
        except BaseException:
            state["semantic_failed"] = True
            raise

    async def disconnect(self):
        if self._index_task is not None:
            try:
                self._llmcache = await self._index_task
            except Exception:
                pass
        if self._llmcache is not None:
            await self._llmcache.adisconnect()


class TieredResponseCache(BaseCache):
    def __init__(self, exact, semantic=None):
        self.exact, self.semantic = exact, semantic
        self.memory = InMemoryCache(max_size_in_memory=1000, default_ttl=60)

    async def async_get_cache(self, key, **kwargs):
        context = client_request_context.get()
        state = context.get("response_cache") if context else None
        if not state:
            return None
        if "embedding_count" in state:
            # Native SDK reads individual inputs concurrently. One immutable batch
            # snapshot prevents mixed hits if an item expires or is evicted mid-read.
            if "embedding_batch_task" not in state:
                state["embedding_batch_task"] = asyncio.create_task(self._embedding_batch(state))
            records = await state["embedding_batch_task"]
            return copy.deepcopy(records.get(key))
        return await self._get_cache(key, state)

    async def _embedding_batch(self, state):
        try:
            value = await self._get_cache("embedding-batch", state)
            records = value["response"]["embedding_batch"] if value else []
            if len(records) == state["embedding_count"] and records:
                if all(time.time() - item["timestamp"] < EXACT_TTL for _, item in records):
                    return dict(records)
        except Exception:
            pass
        state.pop("hit", None)
        return {}

    async def _get_cache(self, key, state):
        scoped = state["exact"] + ":" + key
        try:
            value = self.memory.get_cache(scoped)
            tier = "l1"
            if value is None:
                async with asyncio.timeout(1):
                    value = await self.exact.async_get_cache(scoped)
                tier = "l2"
            if value is None and state["semantic"] and self.semantic:
                async with asyncio.timeout(1):
                    value = await self.semantic.async_get_cache(state["semantic"],
                        messages=[{"role": "user", "content": state["prompt"]}])
                tier = "semantic"
            if value is None or time.time() - value["timestamp"] >= EXACT_TTL:
                return None
            self.memory.set_cache(scoped, value, ttl=min(60, EXACT_TTL - (time.time() - value["timestamp"])))
            state["hit"] = tier
            return copy.deepcopy(value)
        except Exception:
            state["semantic_failed"] = True
            return None

    async def async_set_cache(self, key, value, **kwargs):
        context = client_request_context.get()
        state = context.get("response_cache") if context else None
        if not state:
            return
        try:
            value = copy.deepcopy(value)
            payload = value["response"]
            payload = json.loads(payload) if isinstance(payload, str) else payload
            # Native cache writes precede proxy output hooks. Sanitize first;
            # native post-call hooks still scan every cache hit independently.
            if "choices" in payload:
                payload = await context["hook"].async_post_call_success_hook({}, context["auth"], payload)
            value["response"] = payload
            scoped = state["exact"] + ":" + key
            self.memory.set_cache(scoped, value, ttl=60)
            async with asyncio.timeout(1):
                await self.exact.async_set_cache(scoped, value, ttl=EXACT_TTL)
            if state["semantic"] and self.semantic and not state.get("semantic_failed"):
                async with asyncio.timeout(1):
                    await self.semantic.async_set_cache(state["semantic"], value, ttl=EXACT_TTL,
                        messages=[{"role": "user", "content": state["prompt"]}])
        except Exception:
            return

    async def async_set_cache_pipeline(self, cache_list, **kwargs):
        context = client_request_context.get()
        state = context.get("response_cache") if context else None
        if state and "embedding_count" in state:
            # Keep duplicate native keys in the list: completeness uses input
            # count, while the SDK retains its own deduplication/index behavior.
            if cache_list and len(cache_list) == state["embedding_count"]:
                await self.async_set_cache("embedding-batch", {
                    "timestamp": min(value["timestamp"] for _, value in cache_list),
                    "response": {"embedding_batch": cache_list}})
            return
        for key, value in cache_list:
            await self.async_set_cache(key, value, **kwargs)

    def get_cache(self, key, **kwargs):
        return None  # Public proxy uses async calls; synchronous bypasses cannot read.

    def set_cache(self, key, value, **kwargs):
        return None

    async def disconnect(self):
        try:
            await self.exact.disconnect()
        finally:
            if self.semantic:
                await self.semantic.disconnect()

    async def ping(self):
        return await self.exact.ping()

    async def test_connection(self):
        return await self.exact.test_connection()


def install_cache_adapter():
    cache = litellm.cache
    if cache is not None and isinstance(cache.cache, RedisCache):
        url = os.environ.get("SEMANTIC_REDIS_URL")
        ollama = os.environ.get("SEMANTIC_OLLAMA_URL")
        try:
            semantic = LocalSemanticCache(url, ollama) if url and ollama else None
        except Exception:
            semantic = None
        cache.cache = TieredResponseCache(cache.cache, semantic)
