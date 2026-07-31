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

say()  { printf '\n== %s\n' "$*"; }
ok()   { PASS=$((PASS+1)); printf '   OK: %s\n' "$*"; }
bad()  { FAIL=$((FAIL+1)); printf '   FAIL: %s\n' "$*"; }
die()  { bad "$*"; printf '\n%d passed, %d failed\n' "$PASS" "$FAIL"; exit 1; }

req() { # req <name> <json> [extra curl args...] -> sets globals BODY and HDRS
  local name="$1" json="$2"; shift 2
  HDRS="$(mktemp)"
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

say "fallback (mock)"
req "mock-fallback" '{"model":"supervisor","mock_testing_fallbacks":true,"messages":[{"role":"user","content":"ping"}]}'
FB="$(grep -i '^x-litellm-attempted-fallbacks:' "$HDRS" | tr -d '\r' | awk '{print $2}')"
[ "${FB:-0}" -ge 1 ] 2>/dev/null && ok "fallback attempted ($FB)" || bad "x-litellm-attempted-fallbacks not >=1 (got: ${FB:-none})"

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
