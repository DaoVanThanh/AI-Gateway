#!/usr/bin/env bash
# Smoke suite for the LiteLLM gateway. Run after every bring-up / version bump.
#   LITELLM_MASTER_KEY=sk-... bash smoke.sh            # against http://localhost:4000
#   GATEWAY_URL=http://host:4000 LITELLM_MASTER_KEY=sk-... bash smoke.sh
# Exits non-zero on first failure. Needs: curl. (jq optional — used only if present.)

set -u
BASE="${GATEWAY_URL:-http://localhost:4000}"
KEY="${LITELLM_MASTER_KEY:?set LITELLM_MASTER_KEY}"
AUTH="Authorization: Bearer ${KEY}"
ALIASES=(supervisor worker router summarizer)
PASS=0; FAIL=0

# One header file for the whole run, removed on any exit. req() previously called
# mktemp per request and never cleaned up, leaking a temp file per assertion.
HDRS="$(mktemp)"
trap 'rm -f "$HDRS"' EXIT

say()  { printf '\n== %s\n' "$*"; }
ok()   { PASS=$((PASS+1)); printf '   OK: %s\n' "$*"; }
bad()  { FAIL=$((FAIL+1)); printf '   FAIL: %s\n' "$*"; }
die()  { bad "$*"; printf '\n%d passed, %d failed\n' "$PASS" "$FAIL"; exit 1; }

req() { # req <name> <json> [extra curl args...] -> sets global BODY, overwrites HDRS
  local name="$1" json="$2"; shift 2
  BODY="$(curl -sS -D "$HDRS" -H "$AUTH" -H 'Content-Type: application/json' \
          "$@" -d "$json" "$BASE/v1/chat/completions")" || die "$name: curl error"
  local code; code="$(head -1 "$HDRS" | awk '{print $2}')"
  [ "$code" = "200" ] || { echo "$BODY" >&2; die "$name: HTTP $code"; }
}

say "health"
curl -fsS "$BASE/health/liveliness" >/dev/null || die "liveliness"
curl -fsS "$BASE/health/readiness"  >/dev/null || die "readiness"
ok "health endpoints"

say "/v1/models lists all aliases"
MODELS="$(curl -fsS -H "$AUTH" "$BASE/v1/models")" || die "/v1/models"
for a in "${ALIASES[@]}"; do
  echo "$MODELS" | grep -q "\"$a\"" && ok "alias $a listed" || die "alias $a missing from /v1/models"
done

for a in "${ALIASES[@]}"; do
  say "alias: $a"

  req "$a nonstream" "{\"model\":\"$a\",\"messages\":[{\"role\":\"user\",\"content\":\"Reply with the single word: pong\"}]}"
  echo "$BODY" | grep -q '"choices"' && ok "non-stream responds" || die "$a non-stream: no choices"
  grep -qi '^x-litellm-model-id:' "$HDRS" && ok "x-litellm-model-id header" || bad "$a: missing x-litellm-model-id"
  grep -qi '^x-litellm-model-group:' "$HDRS" || bad "$a: missing x-litellm-model-group"

  req "$a stream" "{\"model\":\"$a\",\"stream\":true,\"stream_options\":{\"include_usage\":true},\"messages\":[{\"role\":\"user\",\"content\":\"count to 3\"}]}" -N
  echo "$BODY" | grep -q '^data: ' && ok "stream chunks" || die "$a stream: no SSE data"
  echo "$BODY" | grep -q '"usage"' && ok "stream usage included" || bad "$a stream: usage missing (check drop_params/provider)"
done

say "tool calling (supervisor) — critical for LangGraph"
TOOLS='{"model":"supervisor","messages":[{"role":"user","content":"What is the weather in Hanoi? Use the tool."}],"tools":[{"type":"function","function":{"name":"get_weather","description":"Get weather for a city","parameters":{"type":"object","properties":{"city":{"type":"string"}},"required":["city"]}}}]}'
req "tools" "$TOOLS"
echo "$BODY" | grep -q '"tool_calls"' && ok "tool_calls returned" || bad "no tool_calls (model may answer directly — inspect manually)"

say "unified API: endpoints beyond /chat/completions"
# The proxy exposes these with no extra config, so they are easy to assume rather
# than verify. A client library picking the wrong one fails at integration time.

# Anthropic-shaped endpoint, same virtual key, same alias.
MSG="$(curl -sS -o /dev/null -w '%{http_code}' -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"model":"worker","max_tokens":16,"messages":[{"role":"user","content":"hi"}]}' \
  "$BASE/v1/messages")"
[ "$MSG" = "200" ] && ok "/v1/messages (Anthropic format) works" \
  || bad "/v1/messages returned HTTP $MSG — clients using the Anthropic SDK will fail"

# Embeddings. Every alias is checked and its dimension count reported, because
# embedding models are NOT interchangeable: a corpus indexed with one cannot be
# queried with another, and nothing errors when you mix them. These numbers are
# what an app must record alongside each vector collection.
# Expected 2026-08-01: embedding == embedding-google == 1536, nvidia == 2048.
emb_dims() { # emb_dims <alias> -> echoes dimension count, non-zero on failure
  local body n
  body="$(curl -sS -H "$AUTH" -H 'Content-Type: application/json' \
          -d "{\"model\":\"$1\",\"input\":\"smoke probe\"}" "$BASE/v1/embeddings")"
  echo "$body" | grep -q '"embedding"' || return 1
  # Floats between [ and ]: separators + 1. An earlier version dropped the last
  # element and reported 2047 for 2048.
  n="$(echo "$body" | sed 's/.*"embedding": *\[//; s/\].*//' | tr -cd ',' | wc -c)"
  echo $((n + 1))
}

for e in embedding embedding-google embedding-nvidia; do
  if D="$(emb_dims "$e")"; then
    ok "$e -> ${D} dimensions"
  else
    bad "$e failed — check the model id and that its provider key is set (GEMINI_API_KEY for google)"
  fi
done

# `embedding` is a model_group_alias pointer. If it ever stops matching its
# target, apps silently start writing vectors of a different width into the same
# collection and retrieval degrades without a single error.
D_PTR="$(emb_dims embedding || echo x)"
D_TGT="$(emb_dims embedding-google || echo y)"
[ "$D_PTR" = "$D_TGT" ] \
  && ok "alias 'embedding' resolves to its target ($D_PTR dims)" \
  || bad "alias 'embedding' ($D_PTR) and embedding-google ($D_TGT) disagree — model_group_alias is stale"

# Wildcard passthrough: reach a model that is not declared as its own group.
WC="$(curl -sS -o /dev/null -w '%{http_code}' -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"model":"openrouter/nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free","max_tokens":8,"messages":[{"role":"user","content":"hi"}]}' \
  "$BASE/v1/chat/completions")"
# 429 counts as a pass: a provider rate-limit reply proves the wildcard group
# resolved and the request reached upstream, which is what is being tested. The
# free model shares its quota with the alias groups this suite has just hammered.
# 400/404 would mean the wildcard route itself is broken.
case "$WC" in
  200) ok "wildcard group openrouter/* reaches an undeclared model" ;;
  429) ok "wildcard route resolved (HTTP 429 from the provider — free-tier quota, not a config fault)" ;;
  *)   bad "wildcard passthrough returned HTTP $WC — the openrouter/* group is not resolving" ;;
esac

say "load balancing: each alias group must hold >1 deployment"
# Structural, not statistical. An earlier version fired six requests and demanded
# two distinct x-litellm-model-id values; it failed while the config was correct.
# usage-based-routing-v2 picks the deployment with the most remaining rpm/tpm
# headroom, and worker's are 15 rpm vs 2 rpm — six calls come nowhere near
# exhausting 15, so concentrating on one is the DESIRED behaviour. Traffic only
# spreads under enough load to consume the headroom, which a smoke test must not
# generate against free-tier quotas.
MI_LB="$(curl -fsS -H "$AUTH" "$BASE/model/info")" || die "/model/info"
for a in "${ALIASES[@]}"; do
  N="$(printf '%s' "$MI_LB" | tr '{' '\n' | grep -c "\"model_name\": *\"$a\"" || true)"
  [ "${N:-0}" -ge 2 ] \
    && ok "$a has $N deployments (load balancing possible)" \
    || bad "$a has $N deployment — routing_strategy has nothing to balance, and one cooldown takes the whole group offline"
done

say "fallback: forced by an unreachable primary (works on every version)"
# The fallback-probe group's primary points at the discard port, so it always
# fails. Unlike mock_testing_fallbacks this cannot be silently ignored by a
# newer LiteLLM. A 200 here means the request survived via fallback-probe-fb1.
req "fallback-probe" '{"model":"fallback-probe","messages":[{"role":"user","content":"ping"}]}'
FB="$(grep -i '^x-litellm-attempted-fallbacks:' "$HDRS" | tr -d '\r' | awk '{print $2}')"
[ "${FB:-0}" -ge 1 ] 2>/dev/null \
  && ok "fallback attempted ($FB) and the request still succeeded" \
  || bad "fallback-probe answered without a fallback hop (x-litellm-attempted-fallbacks: ${FB:-none})"

say "fallback (secondary: mock_testing_fallbacks — a no-op on v1.85.0+)"
# Informational only. LiteLLM strips this flag from proxy requests as of v1.85.0,
# so "not attempted" is expected after a bump and must not fail the suite.
req "mock-fallback" '{"model":"supervisor","mock_testing_fallbacks":true,"messages":[{"role":"user","content":"ping"}]}'
MFB="$(grep -i '^x-litellm-attempted-fallbacks:' "$HDRS" | tr -d '\r' | awk '{print $2}')"
if [ "${MFB:-0}" -ge 1 ] 2>/dev/null; then
  printf '   INFO: mock flag still honoured (%s) — pre-v1.85.0 behaviour\n' "$MFB"
else
  printf '   INFO: mock flag ignored — expected on v1.85.0+, real check above covers it\n'
fi

say "pricing guard: a paid deployment with zero cost makes max_budget a no-op"
if command -v jq >/dev/null 2>&1; then
  MINFO="$(curl -fsS -H "$AUTH" "$BASE/model/info")" || die "/model/info"
  # Free tiers, local Ollama models and the local probe are allowed to price at 0.
  UNPRICED="$(echo "$MINFO" | jq -r '
    .data[]
    | select(((.model_name // "") | test("/|\\*")) | not)
    | select(((.litellm_params.model // "") | test(":free|^nvidia_nim/|^openai/probe-|^ollama/")) | not)
    | select((((.model_info.input_cost_per_token // .litellm_params.input_cost_per_token // 0) | tonumber) == 0)
         and (((.model_info.output_cost_per_token // .litellm_params.output_cost_per_token // 0) | tonumber) == 0))
    | .model_name' 2>/dev/null | sort -u | tr '\n' ' ')"
  [ -z "${UNPRICED// /}" ] \
    && ok "every paid deployment declares per-token pricing" \
    || bad "no pricing on: ${UNPRICED}— spend stays \$0 so max_budget never triggers"
elif command -v uv >/dev/null 2>&1; then
  # Fallback so this guard is never silently skipped. A skipped guard reads like a
  # pass, and this one protects against every budget limit being a no-op.
  MINFO="$(curl -fsS -H "$AUTH" "$BASE/model/info")" || die "/model/info"
  UNPRICED="$(printf '%s' "$MINFO" | uv run --quiet --no-project python -c '
import json, re, sys
FREE = re.compile(r":free|^nvidia_nim/|^openai/probe-|^ollama/")
bad = set()
for m in json.load(sys.stdin).get("data", []):
    name = m.get("model_name") or ""
    lp = m.get("litellm_params") or {}
    mi = m.get("model_info") or {}
    model = lp.get("model") or ""
    # Only deployments declared in config.yaml. A wildcard group is expanded by
    # LiteLLM into the whole provider catalogue, and those entries never carry
    # explicit pricing -- they are priced from LiteLLM internal cost map instead.
    if "/" in name or "*" in name:
        continue
    if FREE.search(model):
        continue
    # model_info holds the RESOLVED price: explicit config first, then LiteLLM
    # built-in map. Reading only litellm_params reports well-known paid models as
    # unpriced when their spend is in fact tracked correctly.
    cost_in = mi.get("input_cost_per_token", lp.get("input_cost_per_token"))
    cost_out = mi.get("output_cost_per_token", lp.get("output_cost_per_token"))
    if not float(cost_in or 0) and not float(cost_out or 0):
        bad.add(name or model)
print(" ".join(sorted(bad)))
')"
  [ -z "${UNPRICED// /}" ] \
    && ok "every paid deployment declares per-token pricing (checked via python)" \
    || bad "no pricing on: ${UNPRICED}— spend stays \$0 so max_budget never triggers"
else
  bad "neither jq nor uv available — pricing guard could not run, and a skipped guard looks like a pass"
fi

say "cache: router twice (identical, temp 0) — 2nd should be cached"
Q='{"model":"router","messages":[{"role":"user","content":"classify: hello. answer one word."}]}'
T0=$(date +%s%N); req "cache-1" "$Q"; T1=$(date +%s%N)
req "cache-2" "$Q"; T2=$(date +%s%N)
D1=$(( (T1 - T0) / 1000000 )); D2=$(( (T2 - T1) / 1000000 ))
echo "   first ${D1}ms, second ${D2}ms"
[ "$D2" -lt "$D1" ] && [ "$D2" -lt 1500 ] && ok "second call much faster (cache hit likely)" || bad "no obvious cache speedup — verify: redis-cli -n 2 KEYS 'litellm.cache*'"

say "cache: supervisor must NOT cache (policy hook)"
Q='{"model":"supervisor","messages":[{"role":"user","content":"say hi"}]}'
req "nocache-1" "$Q"; T0=$(date +%s%N)
req "nocache-2" "$Q"; T1=$(date +%s%N)
D=$(( (T1 - T0) / 1000000 ))
[ "$D" -gt 300 ] && ok "supervisor repeat still slow (${D}ms — not cached)" || bad "supervisor repeat suspiciously fast (${D}ms) — check gateway_hooks.py loaded"

say "guardrails: PII must actually be masked, not merely accepted"
# The old version only checked that the call did not error, which passed happily
# while the guardrail was commented out. These assert on observable behaviour.
PRESIDIO="${PRESIDIO_ANALYZER_URL:-http://localhost:5002}"

# 1. Analyzer reachable at all.
if curl -fsS "$PRESIDIO/health" >/dev/null 2>&1; then
  ok "presidio-analyzer healthy"

  # 2. Built-in recognizers.
  A_EMAIL="$(curl -sS -X POST "$PRESIDIO/analyze" -H 'Content-Type: application/json' \
    -d '{"text":"contact me at test.user@example.com","language":"en"}')"
  echo "$A_EMAIL" | grep -q 'EMAIL_ADDRESS' \
    && ok "EMAIL_ADDRESS detected" \
    || bad "analyzer did not detect EMAIL_ADDRESS — built-ins broken"

  # 3. The Vietnamese registry. Failing here means RECOGNIZER_REGISTRY_CONF_FILE
  #    did not load and Presidio silently fell back to built-ins only.
  A_VN="$(curl -sS -X POST "$PRESIDIO/analyze" -H 'Content-Type: application/json' \
    -d '{"text":"CCCD cua toi la 001234567890, sdt 0912345678","language":"en"}')"
  echo "$A_VN" | grep -q 'VN_CCCD' \
    && ok "VN_CCCD detected (vn_recognizers.yaml loaded)" \
    || bad "VN_CCCD NOT detected — RECOGNIZER_REGISTRY_CONF_FILE did not load, Vietnamese PII is unprotected"
  echo "$A_VN" | grep -q 'VN_PHONE' \
    && ok "VN_PHONE detected" \
    || bad "VN_PHONE not detected — check the regex in vn_recognizers.yaml"
else
  bad "presidio-analyzer unreachable at $PRESIDIO — guardrails cannot work"
fi

# 4. End to end through the gateway: the email must not survive into the prompt.
#    output_parse_pii restores originals in the RESPONSE, so this asserts on the
#    guardrail not erroring plus the request being accepted; the masking itself is
#    proven by step 2/3 above and by LangSmith traces.
G='{"model":"worker","guardrails":["presidio-pii"],"max_tokens":16,"messages":[{"role":"user","content":"My email is test.user@example.com and my CCCD is 001234567890. Reply OK."}]}'
GB="$(curl -sS -H "$AUTH" -H 'Content-Type: application/json' -d "$G" "$BASE/v1/chat/completions")"
if echo "$GB" | grep -q '"error"'; then
  bad "guardrail request errored: $(echo "$GB" | head -c 200)"
else
  ok "gateway accepted a request with guardrails: [presidio-pii]"
fi

# 5. BLOCK entities must be rejected, not cleaned up. 4111... is the standard
#    Visa test number, not a real card.
GC='{"model":"worker","guardrails":["presidio-pii"],"max_tokens":16,"messages":[{"role":"user","content":"Charge card 4111111111111111 please."}]}'
GCB="$(curl -sS -H "$AUTH" -H 'Content-Type: application/json' -d "$GC" "$BASE/v1/chat/completions")"
echo "$GCB" | grep -qi 'blocked\|violat\|guardrail\|"error"' \
  && ok "CREDIT_CARD blocked" \
  || bad "credit card was NOT blocked — pii_entities_config CREDIT_CARD: BLOCK is not taking effect"

say "observability: the telemetry chain must actually carry data (Phase 8)"
# Every request above already produced spans. These assert they arrived, because
# every alert rule in ops/prometheus/rules/litellm.yml reads metrics derived from
# them — and a broken chain shows up as "no data", which fires nothing.
PROM="${PROMETHEUS_URL:-http://localhost:9090}"
OTELCOL="${OTEL_METRICS_URL:-http://localhost:8889}"
TEMPO="${TEMPO_URL:-http://localhost:3200}"
LOKI="${LOKI_URL:-http://localhost:3100}"

# Span export is batched (5s in the collector, plus LiteLLM's own BatchSpanProcessor).
sleep 8

# 1. Spans reached the collector and became metrics. This is the free substitute
#    for LiteLLM's enterprise /metrics endpoint; if it is empty, nothing else in
#    this section can pass.
SPANMETRICS="$(curl -fsS "$OTELCOL/metrics" 2>/dev/null || true)"
if [ -z "$SPANMETRICS" ]; then
  bad "otel-collector metrics endpoint unreachable at $OTELCOL — no gateway metrics at all"
else
  echo "$SPANMETRICS" | grep -q 'traces_span_metrics_calls_total{.*span_name="litellm_request"' \
    && ok "spanmetrics present (traces_span_metrics_calls_total)" \
    || bad "traces_span_metrics_calls_total NOT found — the alert rules and dashboard reference this exact name. Real names: $(echo "$SPANMETRICS" | grep -E '^[a-z]' | cut -d'{' -f1 | sort -u | tr '\n' ' ' | head -c 300)"
  echo "$SPANMETRICS" | grep -q 'traces_span_metrics_duration_milliseconds_bucket' \
    && ok "latency histogram present" \
    || bad "traces_span_metrics_duration_milliseconds_bucket NOT found — the SlowResponses alert is blind"
fi

# 2. THE SCRUBBER. This asserts against TEMPO, not against the metrics endpoint.
#    An earlier version of this check read /metrics, found nothing and reported
#    "clean" while every prompt was sitting in Tempo: LiteLLM's raw_gen_ai_request
#    span carries the payload as llm.<provider>.messages / .choices, and metric
#    labels never carried it in the first place. Check the store, not the summary.
#    "classify: hello" is the cache probe sent earlier in this run.
TRACE_SEARCH="$(curl -fsS "$TEMPO/api/search?limit=20" 2>/dev/null || true)"
if [ -z "$TRACE_SEARCH" ]; then
  bad "tempo search returned nothing — cannot verify the prompt scrubber, and an unverified scrubber is not a scrubber"
else
  LEAK=0; CHECKED=0
  for tid in $(echo "$TRACE_SEARCH" | grep -o '"traceID":"[a-f0-9]*"' | cut -d'"' -f4 | head -5); do
    TR="$(curl -fsS "$TEMPO/api/traces/$tid" 2>/dev/null || true)"
    [ -z "$TR" ] && continue
    CHECKED=$((CHECKED+1))
    # Attribute keys that mean the payload survived, plus the literal probe text.
    echo "$TR" | grep -qiE '"llm\.[a-z_0-9]+\.(messages|choices)"|gen_ai\.prompt\.[0-9]+\.content|classify: hello|raw_gen_ai_request' && LEAK=1
  done
  if [ "$CHECKED" -eq 0 ]; then
    bad "could not read any trace from tempo — scrubber unverified"
  elif [ "$LEAK" -eq 1 ]; then
    bad "PROMPT TEXT IS IN TEMPO ($CHECKED traces checked) — filter/raw_payload + attributes/scrub in ops/otel/collector.yaml are not taking effect"
  else
    ok "no prompt/completion payload in $CHECKED stored traces"
  fi
fi

# 3. Prometheus is actually scraping the collector — the metrics existing and
#    Prometheus having them are two different failures.
PT="$(curl -fsS "$PROM/api/v1/query?query=up%7Bjob%3D%22otel-collector%22%7D" 2>/dev/null || true)"
echo "$PT" | grep -q '"value"' && echo "$PT" | grep -q '"1"' \
  && ok "prometheus is scraping otel-collector" \
  || bad "prometheus has no up{job=\"otel-collector\"}==1 — check the scrape job in ops/prometheus/prometheus.yml"

# 4. Alert rules loaded and are evaluating. A rule with health != "ok" is a rule
#    that is not watching anything.
RULES="$(curl -fsS "$PROM/api/v1/rules" 2>/dev/null || true)"
if [ -z "$RULES" ]; then
  bad "prometheus /api/v1/rules unreachable at $PROM"
else
  for r in SupportingServiceDown OtelCollectorDown GatewaySpanMetricsMissing HighFailureRate SlowResponses TraceExportFailing; do
    echo "$RULES" | grep -q "\"$r\"" \
      && ok "alert rule loaded: $r" \
      || bad "alert rule MISSING: $r — check ops/prometheus/rules/litellm.yml parsed"
  done
  echo "$RULES" | grep -q '"health":"err"' \
    && bad "at least one rule has health=err — curl $PROM/api/v1/rules to see which" \
    || ok "no rule in error state"
fi

# 5. Spans reached Tempo. Asked of the collector rather than Tempo's search API:
#    a non-zero sent count with zero failures is the unambiguous statement that
#    the export leg works.
SELF="$(curl -fsS "$PROM/api/v1/query?query=otelcol_exporter_sent_spans" 2>/dev/null || true)"
echo "$SELF" | grep -q '"result":\[\]' && SENT_EMPTY=1 || SENT_EMPTY=0
[ "$SENT_EMPTY" = "0" ] && [ -n "$SELF" ] \
  && ok "collector reports spans exported to Tempo" \
  || bad "otelcol_exporter_sent_spans has no data — spans are not reaching Tempo"

# 6. Tempo answers. Its own readiness, not a trace lookup: trace ids are not
#    returned to the client, so searching for a specific one is not possible here.
curl -fsS "$TEMPO/ready" >/dev/null 2>&1 \
  && ok "tempo ready" \
  || bad "tempo not ready at $TEMPO — traces have nowhere to land"

# 7. Loki has the gateway's own log lines. Proves Alloy is discovering containers
#    and that the container label is what the dashboard and datasource expect.
LQ="$(curl -fsS --get "$LOKI/loki/api/v1/query_range" \
        --data-urlencode 'query={container="llm-gateway"}' \
        --data-urlencode 'limit=1' 2>/dev/null || true)"
if [ -z "$LQ" ]; then
  bad "loki unreachable at $LOKI"
elif echo "$LQ" | grep -q '"values":\['; then
  ok "loki has logs labelled container=\"llm-gateway\""
else
  bad "loki returned no lines for container=\"llm-gateway\" — check alloy: docker compose logs alloy"
fi

say "edge: TLS reverse proxy (Phase 9)"
# -k on purpose: the default cert comes from Caddy's own local CA. See the header
# of ops/caddy/Caddyfile for how to trust it and drop the flag.
EDGE="${EDGE_URL:-https://localhost:8443}"
if curl -fsSk -o /dev/null "$EDGE/health/liveliness" 2>/dev/null; then
  ok "caddy terminates TLS and reaches the gateway"
  EC="$(curl -sk -o /dev/null -w '%{http_code}' -H "$AUTH" "$EDGE/v1/models")"
  [ "$EC" = "200" ] && ok "authenticated API call through the edge (HTTP $EC)" \
                    || bad "API through the edge returned HTTP $EC"
  # The admin surface must NOT be proxied — a virtual key travelling over the
  # edge must never be able to mint more keys.
  UC="$(curl -sk -o /dev/null -w '%{http_code}' "$EDGE/ui")"
  [ "$UC" = "403" ] && ok "admin UI blocked at the edge (HTTP 403)" \
                    || bad "GET /ui through the edge returned $UC, expected 403 — the @admin matcher in the Caddyfile is not taking effect"
else
  bad "caddy unreachable at $EDGE — run: docker compose up -d caddy"
fi

printf '\n%d passed, %d failed\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ]
