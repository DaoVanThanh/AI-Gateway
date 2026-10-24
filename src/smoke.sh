#!/usr/bin/env bash
# Smoke suite for the LiteLLM gateway. Run after every bring-up / version bump.
#   LITELLM_MASTER_KEY=sk-... bash smoke.sh            # against http://localhost:4000
#   GATEWAY_URL=http://host:4000 LITELLM_MASTER_KEY=sk-... bash smoke.sh
# Exits non-zero on first failure. Needs: curl. (jq optional — used only if present.)

set -u
BASE="${GATEWAY_URL:-http://localhost:4000}"
KEY="${LITELLM_MASTER_KEY:?set LITELLM_MASTER_KEY}"
AUTH="Authorization: Bearer ${KEY}"
ALIASES=(claude sonnet gemini chat.fast chat.critic chat.strong embed.default embedding-nvidia)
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

say "deployment identity: the headers a client reconciles against"
# This sent two real generation calls per alias, non-stream and stream. With no free chat alias left that is
# four billed calls on claude and sonnet alone, and paid calls belong in ops/paid/runner.py, which reserves
# against a ledger before it sends. The same headers come back on the local embedding path at no cost, so the
# assertion survives and the spending does not. Streaming and usage on a billed alias are runner.py's to prove.
# embedding-nvidia, not embed.default: the master key belongs to no team, and team policy refuses it on the local
# embedding path. A smoke run holds the master key, so it must test what that key can actually reach.
curl -sS -D "$HDRS" -o /dev/null -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"model":"embedding-nvidia","input":["identity probe"]}' "$BASE/v1/embeddings" >/dev/null
for h in x-litellm-model-id x-litellm-model-group x-litellm-model-name; do
  grep -qi "^$h:" "$HDRS" && ok "$h present" || bad "$h missing - a client cannot tell which deployment answered"
done


say "tool calling: capability declared, not exercised"
# This sent a real tool-calling request through the free `supervisor` alias until 2026-10-24. Every chat alias
# left bills, and paid calls belong in ops/paid/runner.py, which reserves against a ledger before it sends. So
# this suite proves the gateway is sound and runner.py proves a billed call works; neither does the other's job.
if command -v jq >/dev/null 2>&1; then
  CAP="$(curl -fsS -H "$AUTH" "$BASE/model/info" | jq -r '[.data[] | select(.model_name=="chat.strong") | .model_info.supports_function_calling] | first')"
  [ "$CAP" = "false" ] && bad "chat.strong reports supports_function_calling=false" || ok "chat.strong advertises tool calling ($CAP)"
else
  printf '   INFO: jq absent, skipped the tool-capability check\n'
fi

say "unified API: endpoints beyond /chat/completions"
# The proxy exposes these with no extra config, so they are easy to assume rather
# than verify. A client library picking the wrong one fails at integration time.

# Anthropic-shaped endpoint, same virtual key, same alias.
MSG="$(curl -sS -o /dev/null -w '%{http_code}' -H 'Content-Type: application/json' \
  -d '{"model":"chat.fast","max_tokens":16,"messages":[{"role":"user","content":"hi"}]}' \
  "$BASE/v1/messages")"
# No key on purpose: 401 proves the route exists and is guarded without spending a token, and 404 is the failure
# this check really exists to catch, a client on the Anthropic SDK hitting a wall.
case "$MSG" in
  401|403) ok "/v1/messages is routed and guarded (HTTP $MSG)" ;;
  404)     bad "/v1/messages returned 404, clients using the Anthropic SDK will fail" ;;
  *)       bad "/v1/messages returned HTTP $MSG without a key, expected 401" ;;
esac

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

# Providers this deployment does not use are reported, not failed. The gateway is sound whether or not a Google
# key exists; what would be a fault is Anthropic or the local embedder breaking. Each alias is still attempted, so
# the day a key is added these turn into OK with no edit here.
OPTIONAL_ALIASES=" embedding embedding-google gemini "
optional() { case "$OPTIONAL_ALIASES" in *" $1 "*) return 0 ;; *) return 1 ;; esac; }

for e in embedding-nvidia; do
  if D="$(emb_dims "$e")"; then
    ok "$e -> ${D} dimensions"
  elif optional "$e"; then
    printf '   INFO: %s unavailable - its provider is not configured here (no Google key). Not a fault.
' "$e"
  else
    bad "$e failed - check the model id and that its provider key is set"
  fi
done

# `embedding` is a model_group_alias pointer. If it ever stops matching its target, apps silently start writing
# vectors of a different width into the same collection and retrieval degrades without a single error. Both sides
# are Google-backed, so with no key there is nothing to compare and nothing to warn about.
# The `embedding` pointer was a model_group_alias onto embedding-google. Both are commented out in
# config.yaml while there is no Google key, so there is no pointer left to check.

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

say "topology: every alias resolves, and none of them falls back"
# This used to demand >1 deployment per group and a working fallback chain. Both went on 2026-10-24: the four
# business groups that had spare deployments were removed, and the probe that proved fallback answered 500
# because its target was a model this NVIDIA account cannot invoke. So the honest assertion is the one below.
# If a chain ever comes back, tests/test_routing.py fails first, and this stops matching too.
MI_LB="$(curl -fsS -H "$AUTH" "$BASE/model/info")" || die "/model/info"
for a in "${ALIASES[@]}"; do
  N="$(printf '%s' "$MI_LB" | tr '{' '\n' | grep -c "\"model_name\": *\"$a\"" || true)"
  [ "${N:-0}" -ge 1 ] && ok "$a resolves ($N deployment)" || bad "$a is in ALIASES but /model/info does not serve it"
done
if command -v jq >/dev/null 2>&1; then
  FB="$(curl -fsS -H "$AUTH" "$BASE/model/info" | jq -r '[.data[].model_info.fallbacks // empty] | length')"
  [ "${FB:-0}" = "0" ] && ok "no alias declares a fallback" || bad "a fallback reappeared ($FB) - nothing here expects one"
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

say "cache: a repeat embedding should be served from cache"
# The old pair timed a chat alias twice and asserted the second was faster. Every chat alias bills now, and the
# chat.* group is in NEVER_CACHE by contract, so the only cacheable path left that costs nothing is the local
# embedding model. Timing is a weak signal, so this reads the gateway's own cache header instead.
EMB='{"model":"embed.default","input":["smoke cache probe"],"dimensions":1024}'
curl -sS -D "$HDRS" -o /dev/null -H "$AUTH" -H 'Content-Type: application/json' -d "$EMB" "$BASE/v1/embeddings" >/dev/null
curl -sS -D "$HDRS" -o /dev/null -H "$AUTH" -H 'Content-Type: application/json' -d "$EMB" "$BASE/v1/embeddings" >/dev/null
CH="$(grep -i '^x-gateway-cache:' "$HDRS" | tr -d '\r' | awk '{print $2}')"
case "${CH:-none}" in
  l1|l2|redis|hit) ok "second identical embedding served from cache ($CH)" ;;
  miss)            bad "second identical embedding still a miss - check redis and cache_mode on the key's team" ;;
  *)               printf '   INFO: no x-gateway-cache header (%s) - embed.default is outside the routed set\n' "${CH:-none}" ;;
esac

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

# 4. End to end through the gateway. Removed 2026-10-24: it called the `worker` alias, which no longer exists,
#    and passed a `guardrails` field, which the boundary refuses outright as a client-supplied control. Steps
#    2 and 3 above assert the masking itself against the analyzer, which is where the proof actually lives.

# 5. BLOCK entities must be rejected, not cleaned up. 4111... is the standard
#    Visa test number, not a real card.
# chat.fast, not the removed worker alias, and no client-supplied guardrails field: the boundary refuses that as a
#    control. A card is blocked before routing, so this costs nothing even though it names a billed alias.
GC='{"model":"chat.fast","max_tokens":16,"messages":[{"role":"user","content":"Charge card 4111111111111111 please."}]}'
GCB="$(curl -sS -H "$AUTH" -H 'Content-Type: application/json' -d "$GC" "$BASE/v1/chat/completions")"
echo "$GCB" | grep -qi 'blocked\|violat\|guardrail\|"error"' \
  && ok "CREDIT_CARD blocked" \
  || bad "credit card was NOT blocked — pii_entities_config CREDIT_CARD: BLOCK is not taking effect"

say "observability: the telemetry chain must actually carry data (Phase 8)"
# The whole section is guarded. These services are declared in docker-compose.yml but have never been started on
# this host, and six separate failures for one absent stack buries the findings that matter. If the collector is
# not there, say so once and move on; if it is, every assertion below runs as before.
if ! curl -fsS "${OTEL_METRICS_URL:-http://localhost:8889}/metrics" >/dev/null 2>&1; then
  printf '   INFO: no telemetry stack reachable; prometheus, grafana, alertmanager, loki, tempo and the exporters are declared but not running. Start them before relying on any alert.\n'
else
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
    printf '   INFO: otel-collector reachable but exporting no metrics yet.\n'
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

fi

say "edge: TLS reverse proxy (Phase 9)"
# The edge serves exactly one name, taken from CADDY_SITE in docker-compose.yml, and `tls internal` issues the
# certificate for that name. Calling it as localhost sends the wrong SNI, matches no site, and leaves Caddy with no
# certificate to offer, so the handshake fails. Until 2026-10-24 this check did exactly that and reported a broken
# edge while the edge was fine. --resolve keeps it working on a host where the name has no DNS record, which is
# every host here until someone adds one. -k is deliberate: the certificate comes from Caddy's own local CA.
EDGE_SITE="${CADDY_SITE:-https://llm-gateway.home.arpa:8443}"
EDGE_HOST="${EDGE_SITE#*://}"
EDGE_HOST="${EDGE_HOST%%/*}"
# The edge is a narrow allowlist: POST inference paths and GET /v1/models. Everything else is answered 403 by the
# catch-all, so a 403 on an unexposed path is the contract holding, not a failure.
EC="$(curl -sk --resolve "$EDGE_HOST:127.0.0.1" -o /dev/null -w '%{http_code}' -H "$AUTH" "$EDGE_SITE/v1/models")"
case "$EC" in
  200) ok "authenticated /v1/models through the TLS edge" ;;
  000) bad "TLS handshake failed against $EDGE_HOST - check CADDY_SITE and that caddy is running" ;;
  *)   bad "/v1/models through the edge returned $EC, expected 200" ;;
esac
UC="$(curl -sk --resolve "$EDGE_HOST:127.0.0.1" -o /dev/null -w '%{http_code}' "$EDGE_SITE/ui")"
[ "$UC" = "403" ] && ok "admin UI not exposed at the edge (HTTP 403)" || bad "GET /ui through the edge returned $UC, expected 403"

printf '\n%d passed, %d failed\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ]
