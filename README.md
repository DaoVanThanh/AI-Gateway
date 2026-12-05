# LLM Gateway

[![tests](../../actions/workflows/test.yml/badge.svg)](../../actions/workflows/test.yml)

A self-hosted, OpenAI-compatible LLM gateway built on [LiteLLM](https://github.com/BerriAI/litellm)
1.106.0. Several internal teams share one endpoint (port 4000) with their own virtual keys, budgets,
rate limits and model allowlists, while the gateway enforces a policy none of them can opt out of:
PII masking, secret blocking, a strict request-body contract and a bounded, auditable fallback.

## The problem

Every team that calls a hosted model directly carries its own provider key, its own retry logic and
its own idea of what may be sent upstream. That gives no single place to cap spend, no record of
which team spent what, and no guarantee that a national ID number or an API key pasted into a
prompt stays inside the company.

A plain LiteLLM proxy solves the first two. It does not solve the third on its own: guardrails are
opt-in per request, a client can override provider routing fields in the request body, and the
router's fallback can quietly send a second paid call the caller never learns about. This project
wraps the **unchanged** LiteLLM app in a thin boundary and a few native hooks that close those gaps,
and proves each one with a test that turns red when the fix is removed.

## Architecture

```mermaid
flowchart LR
    C[Team clients<br/>OpenAI / Anthropic SDKs] -->|virtual key| E[Caddy TLS edge<br/>optional]
    C -->|:4000| B
    E --> B

    subgraph G[gateway container]
        B[gateway_app.py<br/>ASGI boundary] --> R[gateway_routing.py<br/>replay adapter]
        B -->|other aliases| N
        R --> N[native LiteLLM proxy<br/>auth, budgets, router]
        N --> H[gateway_hooks.py<br/>mandatory policy hook]
        N --> K[gateway_cache.py<br/>L1 + Redis cache]
    end

    H --> P[Presidio analyzer<br/>+ Vietnamese recognizers]
    N --> PG[(PostgreSQL<br/>keys, teams, spend)]
    K --> RD[(Redis)]
    N --> UP[Anthropic, Gemini,<br/>NVIDIA NIM, OpenRouter,<br/>self-hosted bge-m3]
    G -. OTel, metrics, logs .-> O[Tempo, Prometheus,<br/>Loki, Grafana, Alertmanager]
```

The gateway is four layers. Knowing which one a change belongs to is most of understanding it.

| Layer | File | Responsibility |
| --- | --- | --- |
| ASGI boundary | `src/gateway_app.py` | Wraps the unchanged native LiteLLM app. Admits or refuses before native auth, enforces the body contract (`CLIENT_FIELDS` allowed, `RESERVED` fields such as `api_base` or `api_key` refused), replaces inference error bodies with one generic `gateway_policy_error`, and attaches the `x-gateway-*` headers. |
| Replay adapter | `src/gateway_routing.py` | Runs the fallback list itself instead of leaving it to LiteLLM's router. Every attempt is a full native request, re-checked against the key's allowlist and quota; at most three attempts, and none after the first chunk has reached the client. |
| Policy hook | `src/gateway_hooks.py` | A native `CustomLogger` that every request passes through: PII masking with Presidio, the secret-pattern filter, protocol-versus-content decisions on every value, and a per-request scan memo that batches the analyzer calls for one request into one. |
| Shared context | `src/gateway_context.py` | One `ContextVar` for the process. LiteLLM's config loader re-executes callback modules, so the boundary and every hook instance must share this single identity. |

Because the error body deliberately says nothing, the headers are the contract. `x-gateway-attempts`
is `0` when nothing was sent upstream, a count when calls were made, and **absent when the gateway
does not know**; a caller holding a budget reservation must treat "absent" as "possibly billed".

Startup is fail-closed: `src/provider_policy.py` and `src/gateway_operations.py` refuse to start
without a pinned image digest, resolved per-token prices for every paid deployment and parameter
rules per provider.

## Quick start

Requirements: Docker with Compose, a PostgreSQL 17 and a Redis instance reachable from the
containers, and at least one provider key.

```bash
cp .env.example .env     # LITELLM_MASTER_KEY, LITELLM_SALT_KEY, DATABASE_URL, REDIS_URL,
                         # LITELLM_IMAGE (the verified 1.106.0 digest) and provider keys
docker compose up -d     # gateway on 127.0.0.1:4000, Presidio, observability stack
curl -s localhost:4000/health/readiness
```

`LITELLM_SALT_KEY` encrypts credentials stored in the database and can never change once the
database holds data: keep a copy outside the host.

Teams and keys are declared in `src/teams.yaml` and applied idempotently. Each new key is written
to a gitignored file and only its path is printed:

```bash
LITELLM_MASTER_KEY=... uv run --with pyyaml python src/bootstrap_teams.py --dry-run
LITELLM_MASTER_KEY=... uv run --with pyyaml python src/bootstrap_teams.py
```

Clients use any OpenAI-compatible SDK with their virtual key and an alias from `src/config.yaml`
(`claude`, `sonnet`, `gemini`, `chat.fast`, `chat.strong`, `embed.default`, ...):

```python
from openai import OpenAI
client = OpenAI(base_url="http://localhost:4000/v1", api_key="<virtual key>")
client.chat.completions.create(model="claude", messages=[{"role": "user", "content": "hello"}])
```

## Testing

```bash
python -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest -q          # default suite: no Docker, no network, no paid calls
```

The default suite (about 800 tests) runs in CI on every push. The rule of this repository is that
**a fix is proven by reverting it**: removing a change must turn its own test red.

Suites that need a running staging stack (`compose.staging.yaml`, gateway on `127.0.0.1:4400`
against a mock provider) are opt-in through their own variable and skip otherwise, for example
`STAGING_ACCEPTANCE_TEST=1` for the endpoint matrix or `STAGING_LOAD_TEST=1` for the soak. Calls to
paid providers go only through `ops/paid/runner.py`, which keeps a durable ledger with a hard USD 5
cap and reserves before it sends.

## Measured results

Measured on the running gateway; conclusions that were later withdrawn are not repeated here.

| Measurement | Result | Conditions |
| --- | --- | --- |
| Soak, 20 concurrent clients for 600.9 s | 8,408 requests, 12.1 req/s, p95 3,703 ms, p99 4,906 ms; 0 unexpected responses, 0 spend-reconciliation errors | mock provider, 2026-10-20 |
| Gateway memory during that soak | 684–695 MiB, no restart, growth check passed | same run |
| Gateway CPU per request | 73–143 ms; the rest of a 0.7–1.0 s call is waiting on the provider | production, free embedding path, 2026-10-24 |
| Presidio analysis cost | 22 ms at ~50 tokens, 40 ms at ~270, 102 ms at ~1,070, 254 ms at ~2,140 | analyzer measured directly |
| Auth rejection (boundary + key lookup) | 15 ms warm | production |
| Cutover rehearsal | drain through validate plus a full rollback in 11 min 22 s | rehearsal database |

## Known limitations

- **Single node.** One gateway process, CPU-bound at roughly one core; throughput follows that core.
  The CPU cost per request rose from 79 to 129 ms across the upgrade branch and the cause is not
  isolated.
- **The Presidio analyzer does not scale with concurrency** (about 85 req/s whatever the client
  count), is slower right after a restart, and can wedge; a wedged analyzer makes every scanned
  request wait for the 120-second deadline and fail closed.
- **Vietnamese personal names are not masked.** The analyzer ships only an English spaCy model and
  `PERSON` masking mangled Vietnamese text, so it was removed. Structured Vietnamese identifiers
  (CCCD/CMND, phone numbers, tax codes) are masked by custom recognizers.
- **Secret-shape rules can match innocent text.** The prebuilt `aws_secret_key` shape matches random
  base64 by chance; thinking signatures and LiteLLM-encoded ids are exempted, other base64 is not.
- **PostgreSQL and Redis are external** to the compose file and reached through
  `host.docker.internal`; a self-contained deployment needs them added.
- Model configuration is file-managed (`store_model_in_db: false`); the Admin UI can read but not
  edit models, and active model/MCP health probes are disabled.

## Repository map

| Path | Contents |
| --- | --- |
| `src/` | The gateway modules, `config.yaml` (models and policy), `teams.yaml`, Presidio recognizers |
| `tests/` | Default suite and opt-in staged suites |
| `ops/` | Staging stack, cutover tool (`ops/rollout/cutover.py`), paid-call runner, backup, observability configs |

## License

[MIT](LICENSE)
