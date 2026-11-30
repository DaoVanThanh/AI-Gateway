#!/bin/sh
# Run INSIDE the Docker sandbox that serves bge-m3, from a copy of this directory:
#   EMBED_SANDBOX_TOKEN=<token> sh sandbox-proxy.sh
# Moves Ollama to 127.0.0.1:11435 and puts Caddy (sandbox.Caddyfile) on the public
# port 11434, so only a bearer-authenticated POST /api/embed and GET /api/tags pass.
# The same token goes into the gateway's .env as EMBED_SANDBOX_TOKEN. Never echo it.
# Assumes Ollama was started as `ollama serve` with the default model store.
set -eu
here=$(cd "$(dirname "$0")" && pwd)
: "${EMBED_SANDBOX_TOKEN:?export EMBED_SANDBOX_TOKEN first}"
# An empty or short token would make the bearer check trivial.
[ "${#EMBED_SANDBOX_TOKEN}" -ge 32 ] || { echo "EMBED_SANDBOX_TOKEN shorter than 32 chars" >&2; exit 1; }

if ! command -v caddy >/dev/null 2>&1 && [ ! -x "$here/caddy" ]; then
    case $(uname -m) in x86_64) arch=amd64 ;; aarch64|arm64) arch=arm64 ;; *) echo "unknown arch" >&2; exit 1 ;; esac
    curl -fsSL "https://github.com/caddyserver/caddy/releases/download/v2.11.4/caddy_2.11.4_linux_${arch}.tar.gz" \
        | tar -xz -C "$here" caddy
fi
caddy_bin=$(command -v caddy || echo "$here/caddy")

pkill -f "ollama serve" || true
sleep 2
OLLAMA_HOST=127.0.0.1:11435 nohup ollama serve >"$here/ollama.log" 2>&1 &
until curl -fsS http://127.0.0.1:11435/api/version >/dev/null 2>&1; do sleep 1; done

pkill -f "caddy run" || true
nohup "$caddy_bin" run --config "$here/sandbox.Caddyfile" --adapter caddyfile >"$here/caddy.log" 2>&1 &
sleep 2
# Expect 401 without the token, 200 with it.
curl -s -o /dev/null -w "no token: %{http_code}\n" http://127.0.0.1:11434/api/tags
curl -s -o /dev/null -w "with token: %{http_code}\n" -H "Authorization: Bearer $EMBED_SANDBOX_TOKEN" http://127.0.0.1:11434/api/tags
