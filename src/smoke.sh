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

say "load balancing: one alias must be served by >1 deployment"
# The proof that a group actually holds several deployments. Before Phase 2 every
# group held one, so routing_strategy had nothing to balance and this would fail.
LB_IDS=""
for i in 1 2 3 4 5 6; do
  req "lb-$i" '{"model":"worker","max_tokens":4,"messages":[{"role":"user","content":"hi"}]}'
  LB_IDS="${LB_IDS}$(grep -i '^x-litellm-model-id:' "$HDRS" | tr -d '\r' | awk '{print $2}')
"
done
LB_N="$(printf '%s' "$LB_IDS" | grep -c . || true)"
LB_UNIQ="$(printf '%s' "$LB_IDS" | sort -u | grep -c . || true)"
printf '   %s calls hit %s distinct deployment(s)\n' "$LB_N" "$LB_UNIQ"
[ "${LB_UNIQ:-0}" -ge 2 ] \
  && ok "worker load balanced across $LB_UNIQ deployments" \
  || bad "worker served by only $LB_UNIQ deployment — weights favour one heavily, or the group really has one (check model_list)"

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
  # Free tiers and the local probe are allowed to price at 0.
  UNPRICED="$(echo "$MINFO" | jq -r '
    .data[]
    | select(((.litellm_params.model // "") | test(":free|^nvidia_nim/|^openai/probe-")) | not)
    | select((((.litellm_params.input_cost_per_token  // 0) | tonumber) == 0)
         and (((.litellm_params.output_cost_per_token // 0) | tonumber) == 0))
    | .model_name' 2>/dev/null | sort -u | tr '\n' ' ')"
  [ -z "${UNPRICED// /}" ] \
    && ok "every paid deployment declares per-token pricing" \
    || bad "no pricing on: ${UNPRICED}— spend stays \$0 so max_budget never triggers"
else
  printf '   WARN: jq not installed — pricing guard SKIPPED (install jq to enable it)\n'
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

say "guardrails (only if presidio profile is up — skipped errors are OK otherwise)"
G='{"model":"worker","guardrails":["presidio-pii"],"messages":[{"role":"user","content":"My email is test.user@example.com, summarize this."}]}'
GB="$(curl -sS -H "$AUTH" -H 'Content-Type: application/json' -d "$G" "$BASE/v1/chat/completions")"
echo "$GB" | grep -q '"error"' && printf '   SKIP/CHECK: guardrail call errored (profile not up or Phase 6 not enabled)\n' || ok "guardrail request accepted"

printf '\n%d passed, %d failed\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ]
