> Current upgrade deployment and safety gates: [Operations runbook](docs/operations.md).
> Local `llm-gateway` runs the pinned LiteLLM **1.106.0** image after the 2026-10-24 cutover (previously 1.77.7). This is the local Docker deployment, not a VPS deployment. Do not run legacy paid smoke scripts outside the USD 5 capped runner.
>
> Admin UI: model configuration remains in `src/config.yaml` (`store_model_in_db: false`); model writes through the UI are disabled. Enterprise features require a license. Active model/MCP health probes and agent semantic search are disabled; use `/health/readiness` for gateway readiness. Historical phase tables below are not a current acceptance checklist; see [verified results](docs/upgrade-acceptance.md).

# LLM Gateway

Gateway LLM nội bộ trên nền **LiteLLM Proxy** (self-host, Docker, port 4000). Phục vụ các app LangChain/LangGraph qua API OpenAI-compatible, nhiều team dùng chung với virtual key + budget riêng.

## Tìm tài liệu ở đâu

| Cần gì | Ở đâu |
|---|---|
| **Chạy service, port, credential, health check** | [PRODUCTION-ARCHITECTURE.md](PRODUCTION-ARCHITECTURE.md) **§15** |
| Dựng lần đầu từ số 0 | README này, mục **Dựng lần đầu** bên dưới |
| Client gọi gateway thế nào | README này, mục **Client** — chi tiết hơn ở [ARCHITECTURE.md](ARCHITECTURE.md) §C |
| Còn thiếu gì để lên production | [PRODUCTION-ARCHITECTURE.md](PRODUCTION-ARCHITECTURE.md) §14 |
| Key nào chưa có, lấy ở đâu | [PRODUCTION-ARCHITECTURE.md](PRODUCTION-ARCHITECTURE.md) §16 |
| Trạng thái đo thật (throughput, cái gì đã chạy) | [PRODUCTION-ARCHITECTURE.md](PRODUCTION-ARCHITECTURE.md) §13 |
| Kiến trúc, diagram, vì sao thiết kế vậy | [ARCHITECTURE.md](ARCHITECTURE.md) §1–6 |
| Lỗi thường gặp | [ARCHITECTURE.md](ARCHITECTURE.md) §G |

## Trạng thái 11 phase (2026-08-01)

13 container chạy, `src/smoke.sh` **59/59**.

| Phase | Nội dung | Trạng thái |
|---|---|---|
| 0 | git + đóng lỗ bảo mật + log rotation | ✅ |
| 1 | Sửa 6 defect "im lặng sai" + config production | ✅ |
| 2 | LB thật (2 deployment/group) + fallback đủ lớp | ✅ |
| 3 | Prometheus / Grafana / Alertmanager / exporter | ✅ |
| 4 | Virtual key & budget as-code (`teams.yaml`) | ✅ code xong — **chưa apply**, xem B2 |
| 5 | Guardrails Presidio + PII tiếng Việt | ✅ |
| 6 | Mở rộng unified API (wildcard, embedding, `/v1/messages`) | ✅ |
| 7 | Semantic cache Qdrant | ⛔ **đo rồi, quyết định bỏ** — exact cache đã hit 67.7% trên `router`, ngưỡng bỏ của plan là 40% |
| 8 | OTel → Tempo + Loki + metric gateway | ✅ |
| 9 | TLS edge + HA | ◐ Caddy xong; replica/PgBouncer/Postgres replica **bỏ có chủ ý** vì 1 node |
| 10 | Bump LiteLLM, xoá `legacy/`, SOPS, backup, CI gate | ❌ chưa |

**Còn chặn để lên production** — chi tiết ở [PRODUCTION-ARCHITECTURE.md](PRODUCTION-ARCHITECTURE.md) §14:

| | Việc | Vì sao chặn |
|---|---|---|
| B1 | Nâng quota provider | Trần đo được **0.9 req/s**. OpenRouter đã chạm `free-models-per-day` |
| B2 | Chạy `bootstrap_teams.py` thật | `secrets/keys/` còn rỗng; app vẫn đang dùng master key |
| B3 | Đổi port Caddy + DNS | Caddy chạy rồi nhưng bind loopback → máy khác chưa vào được |
| B4 | Secrets ra khỏi plaintext | `.env` đang là plaintext |
| B5 | `LITELLM_SALT_KEY` ra 2 nơi độc lập | Mất = mất toàn bộ creds mã hoá, **không phục hồi được** |
| B6 | Git remote | 17 commit, repo chỉ tồn tại trên ổ D |
| B7 | Backup Postgres + **test restore** | Chưa backup lần nào. DB nằm trong docker volume — backup thư mục project **không** chứa nó |
| B8 | Đổi `DB_PASSWORD` | Yếu, chưa từng đổi, và đã lọt vào git history. **Làm trước B6** — thêm remote trước là đẩy password lên server |

Ba lệnh dùng nhiều nhất:

```bash
docker compose ps
```

```bash
docker compose logs litellm --tail 80 -f
```

**Sau mỗi lần restart Docker Desktop** phải bật DB trước, nếu không gateway đứng `unhealthy` với lỗi Prisma trông y như lỗi config:

```bash
docker start pgvector redis && docker compose up -d
```

Sau **mọi** lần sửa `src/config.yaml` — phải `--force-recreate`, `restart` không đủ vì file mount `:ro`:

```bash
docker compose up -d --force-recreate litellm && LITELLM_MASTER_KEY=sk-... bash src/smoke.sh
```

Giao diện web: Admin UI `localhost:4000/ui` · Grafana `localhost:3000` · Prometheus `localhost:9090` · Alertmanager `localhost:9093`. Login nằm trong `.env` (`UI_*`, `GF_ADMIN_*`).

Vào Grafana → folder **LLM Gateway** → dashboard *overview*: rate/error/latency lấy từ span, spend + cache hit lấy từ Postgres, log gateway lấy từ Loki. Trace xem ở Explore → datasource **Tempo**.

Cổng debug (loopback, không auth — đừng bind ra ngoài): collector metrics `localhost:8889` · Tempo `localhost:3200` · Loki `localhost:3100` · TLS edge `https://llm-gateway.home.arpa:8443` (cert CA nội bộ của Caddy, cần `curl -k`).

## 8 tính năng

| # | Tính năng | Cách đáp ứng |
|---|---|---|
| 1 | Unified API | `/v1/chat/completions`, `/v1/messages` (Anthropic), `/v1/embeddings`, `/v1/responses`, `/v1/rerank`. Alias: `supervisor`, `worker`, `router`, `summarizer`, `embedding` + wildcard `openrouter/*`, `nvidia_nim/*` |
| 2 | Automatic Fallbacks | Retry sang deployment khác cùng group, + chuỗi `fallbacks` khai báo tường minh từng group, `context_window_fallbacks`, `content_policy_fallbacks` ([src/config.yaml](src/config.yaml)). **Không** dùng `default_fallbacks` — catch-all trỏ group về chính nó |
| 3 | Smart Routing | `usage-based-routing-v2` (theo rpm headroom) + `enable_pre_call_checks`; `latency-based`/`cost-based`/`least-busy` để comment sẵn, đổi 1 dòng |
| 4 | Load Balancing | **2 deployment mỗi alias group** (openrouter + nvidia), `weight` 3:1. `smoke.sh` assert ≥2 `x-litellm-model-id` |
| 5 | Caching | Redis exact-match + [src/gateway_hooks.py](src/gateway_hooks.py) (cache `router` temp=0 và `embedding`) |
| 6 | Observability | LangSmith + spend log Postgres + admin UI `/ui` + **OTel → Collector → Tempo (trace) & Prometheus (metric) → Grafana + Alertmanager**, log qua Alloy → Loki. LiteLLM `/metrics` **là enterprise** trên v1.77.7 (boot log nói thẳng); metric gateway lấy từ span qua `spanmetrics` — không cần license |
| 7 | Guardrails | Presidio PII pre_call + post_call, MASK/BLOCK, kèm recognizer VN (CCCD/SĐT/MST) — chạy thường trú, opt-in per request |
| 8 | Evals | LangSmith datasets + [src/evals/run_experiments.py](src/evals/run_experiments.py) (LLM-as-judge) |

## Cấu trúc

```
├── docker-compose.yml       # verified LiteLLM 1.106.0 digest; see docs/operations.md
├── .env.example             # copy → .env, điền secrets
├── .team-key.txt            # virtual key của default-team (gitignored, sinh lúc dựng)
├── src/
│   ├── config.yaml          # model groups, fallbacks, cache, guardrails — TRÁI TIM của gateway
│   ├── gateway_hooks.py     # policy hook (cache rule, chỗ đặt force_params)
│   ├── teams.yaml           # team + budget + rpm/tpm khai báo as-code
│   ├── bootstrap_teams.py   # apply teams.yaml → /team/new + /key/generate, idempotent
│   ├── setup.sql            # tạo schema "litellm" trong DB llm_gateway sẵn có
│   ├── smoke.sh             # test suite 59 assert — chạy sau mỗi lần dựng/bump version
│   ├── presidio/            # recognizer PII tiếng Việt (CCCD / SĐT / MST)
│   └── evals/
│       ├── run_experiments.py
│       └── requirements.txt
├── ops/                     # config hạ tầng, mount :ro vào container
│   ├── prometheus/          # scrape config + 6 alert rule
│   ├── alertmanager/        # routing (mặc định không gửi đi đâu)
│   ├── grafana/provisioning/  # 4 datasource + dashboard overview
│   ├── otel/collector.yaml  # ★ xoá prompt khỏi span + sinh metric gateway (miễn phí)
│   ├── tempo/  loki/        # trace store + log store, mỗi cái giữ 7 ngày
│   ├── alloy/               # docker log → Loki
│   └── caddy/Caddyfile      # TLS edge :8443, chặn /ui khỏi edge
├── secrets/                 # vertex-sa.json + key sinh bởi bootstrap_teams.py (gitignored)
└── legacy/                  # gateway FastAPI tự build cũ (đã ngừng — xóa khi chắc chắn)
```

## Dựng lần đầu

```bash
# 1. Secrets (cả 2 bắt đầu bằng sk-; SALT KEY bất biến sau khi DB có model — cất vault ngay)
python -c "import secrets; print('sk-' + secrets.token_urlsafe(32))"   # chạy 2 lần
cp .env.example .env                          # điền secrets + provider keys

# 2. Hạ tầng: Postgres + Redis là CONTAINER Docker của project khác ("everything",
#    D:\Everything\docker-compose.yml) — không phải service của host. Bật trước:
docker start pgvector redis

#    Tạo schema litellm (không cần superuser — xem src/setup.sql). Chạy trong
#    container, vì host có thể không có client psql:
docker exec -i pgvector psql -U llm_gateway_user -d llm_gateway < src/setup.sql

# 3. Chạy + test
# BẮT BUỘC trước lần up đầu: tạo file bearer token cho Prometheus.
# Thiếu file này Docker tạo ra một THƯ MỤC ở đúng path đó và mount fail rất khó hiểu.
grep '^LITELLM_MASTER_KEY=' .env | cut -d= -f2- | tr -d '\r\n' > ops/prometheus/litellm_key

docker compose up -d
LITELLM_MASTER_KEY=sk-... bash src/smoke.sh
```

**Bẫy `.env` đã đụng thật (đọc kỹ):**
- `DB_HOST`/`REDIS_HOST` phải là `host.docker.internal` — gateway chạy TRONG Docker, `localhost` = chính container. Lưu ý `host.docker.internal` **không** có nghĩa DB nằm trên host: ở máy này DB là 2 container `pgvector` + `redis` publish port ra host, thuộc compose project `everything`. Hệ quả: **stop/restart Docker là mất luôn DB**, không chỉ mất gateway
- Password có `@` phải URL-encode thành `%40` trong `DATABASE_URL`
- `DATABASE_URL` phải có đuôi `?schema=litellm` (user DB không có quyền CREATE trên schema public)
- LiteLLM v1.77.7: pricing phải dùng `input_cost_per_token`/`output_cost_per_token` — tên `*_per_million_tokens` bị đẩy nguyên sang provider → NVIDIA 400

## Teams + virtual keys (multi-team)

Khai báo trong [src/teams.yaml](src/teams.yaml), apply bằng script — **không curl tay nữa**:

```bash
uv run --with pyyaml python src/bootstrap_teams.py --dry-run
```

```bash
uv run --with pyyaml python src/bootstrap_teams.py
```

Idempotent: chạy lại chỉ in `OK ... matches teams.yaml`. Script tự suy field `models` từ `/v1/models` của chính gateway nên **không drift** khỏi `config.yaml`. Key là **create-only** (LiteLLM chỉ trả plaintext 1 lần lúc tạo, sau đó chỉ giữ hash) → key_alias đã tồn tại thì báo và để yên; muốn rotate thì `POST /key/delete` rồi chạy lại. Key mới ghi vào `secrets/keys/<team>__<key_alias>.key` (gitignored), **không in ra stdout**.

**Bắt buộc test**: gọi alias bằng key bị giới hạn `models`, rồi ép fallback (`bash src/smoke.sh` có assert riêng). Từ Phase 2 mỗi alias group đã chứa **cả 2 provider** làm 2 deployment, nên `models` chỉ cần 4 alias — **không còn** group `-fb*` nào phải liệt kê. Nếu thêm chain cross-group mới (`context_window_fallbacks` / `content_policy_fallbacks` / `default_fallbacks`), target của nó cũng phải nằm trong `models`, nếu không fallback bị auth chặn.
Admin UI: `http://localhost:4000/ui`. Chỉ internal network — không expose :4000 public khi chưa có TLS.

### Spend log retention

`LiteLLM_SpendLogs` ghi **1 row mỗi request**, tăng vô hạn. Đặt cron (hoặc `pg_cron`):

```sql
DELETE FROM litellm."LiteLLM_SpendLogs" WHERE "startTime" < now() - interval '90 days';
```

Bản LiteLLM mới có key `general_settings.maximum_spend_logs_retention_period` làm việc này giúp — kiểm trước khi tự viết cron:

```bash
docker compose exec litellm sh -c 'litellm --help 2>&1 | grep -i retention' || echo "không có flag; dùng cron SQL ở trên"
```

## Client (LangChain/LangGraph)

```python
import os
from langchain_openai import ChatOpenAI

llm = ChatOpenAI(
    base_url=os.environ["LLM_GATEWAY_URL"],   # http://gateway-host:4000/v1
    api_key=os.environ["LLM_GATEWAY_KEY"],    # virtual key của team
    model="supervisor",                        # alias
    max_retries=0,                             # gateway lo retry/fallback
    stream_usage=True,
    extra_body={
        "user": "svc-<app>",
        "metadata": {"tags": ["<app>"], "session_id": "<thread-id>"},
    },
)
```

Khác biệt vs gateway cũ (`legacy/`):
- `response.model` = model THẬT; alias nằm ở header `x-litellm-model-group`
- Headers cũ `X-LLM-*` → `x-litellm-model-id` / `x-litellm-call-id` / `x-litellm-attempted-fallbacks` / `x-litellm-response-cost`

## Observability (LangSmith)

**Đã bật sẵn** trong [src/config.yaml](src/config.yaml) (`success_callback: ["langsmith"]`) — trace đổ về project `llm-gateway` (theo `LANGSMITH_PROJECT` trong `.env`), xem tại https://smith.langchain.com.
Gateway log mọi call (model thật, cost, retries); app team bật `LANGSMITH_TRACING=true` vào project riêng của họ; correlate qua `metadata.session_id`.

## Endpoint khác (cùng key, cùng budget, cùng spend log)

Proxy expose sẵn, **không cần config gì thêm**:

```bash
curl -s localhost:4000/v1/messages -H "Authorization: Bearer sk-<virtual-key>" -H 'Content-Type: application/json' -d '{"model":"worker","max_tokens":64,"messages":[{"role":"user","content":"hi"}]}'
```

```bash
curl -s localhost:4000/v1/embeddings -H "Authorization: Bearer sk-<virtual-key>" -H 'Content-Type: application/json' -d '{"model":"embedding","input":"chunk tai lieu"}'
```

**Chia việc cho RAG**: gateway = *embedding provider* (lo LB, budget, spend log cho embedding call). App = *chủ vector store* (tự chunk, tự ghi/đọc collection của nó). Gateway không biết gì về knowledge base của app. Embedding được cache vì nó deterministic → re-index cùng chunk không tốn tiền lần hai.

**Wildcard** `openrouter/*` / `nvidia_nim/*` — gọi model chưa khai thành group:

```bash
curl -s localhost:4000/v1/chat/completions -H "Authorization: Bearer $LITELLM_MASTER_KEY" -H 'Content-Type: application/json' -d '{"model":"openrouter/anthropic/claude-sonnet-4.5","messages":[{"role":"user","content":"hi"}]}'
```

⚠️ Wildcard **không có** LB, không fallback, không pricing. Dùng để thử nghiệm. `bootstrap_teams.py` cố tình loại group có `*` khỏi expansion `aliases: ["*"]` — muốn team dùng thì phải liệt kê tay trong `teams.yaml`.

## Guardrails

Presidio **luôn chạy** (không còn profile `guardrails` — guardrail phải nhớ bật là guardrail đang tắt). 2 guardrail đã khai trong [src/config.yaml](src/config.yaml):

| Guardrail | mode | Làm gì |
|---|---|---|
| `presidio-pii` | `pre_call` | mask EMAIL/PHONE/PERSON + VN_CCCD/VN_PHONE/VN_MST trước khi gửi provider; **BLOCK** CREDIT_CARD/IBAN_CODE |
| `presidio-pii-output` | `post_call` | mask PII model trả ra (model có thể echo lại, hoặc sinh ra từ context) |

`default_on: false` → client opt-in từng request:

```bash
curl -s localhost:4000/v1/chat/completions -H "Authorization: Bearer sk-<virtual-key>" -H 'Content-Type: application/json' -d '{"model":"worker","guardrails":["presidio-pii"],"messages":[{"role":"user","content":"email toi la a@b.com"}]}'
```

Flip `true` **sau khi** đo p99 trên Grafana — mỗi guardrail thêm 2 HTTP hop.

**PII tiếng Việt**: [src/presidio/vn_recognizers.yaml](src/presidio/vn_recognizers.yaml) — CCCD 12 số, CMND 9 số, SĐT `+84`/`0`, MST. Mount qua `RECOGNIZER_REGISTRY_CONF_FILE`. Nếu biến này sai đường dẫn, Presidio **im lặng** rơi về built-in → PII Việt không được che. `smoke.sh` có assert riêng bắt đúng ca này. Kiểm tay:

```bash
curl -s -X POST localhost:5002/analyze -H 'Content-Type: application/json' -d '{"text":"CCCD cua toi la 001234567890","language":"en"}'
```

Kết quả rỗng = registry chưa load.

⚠️ **Tên người Việt vẫn yếu**: container chỉ có model spaCy tiếng Anh. `PERSON: MASK` bắt được tên dạng Tây, đừng giả định tên Việt được che.

⚠️ `detect_prompt_injection` **chưa bật**: trang docs của LiteLLM cho feature này trả 404 nên không có bằng chứng nó còn tồn tại/còn tên đó trong bản OSS. Bật callback không tồn tại có thể làm proxy không boot; tệ hơn là nó no-op im lặng → tưởng có bảo vệ mà không có. Command verify để trong comment `config.yaml`.

## Evals

```bash
pip install -r src/evals/requirements.txt
# dataset <alias>-golden tạo từ traces trên LangSmith; thêm group <alias>-candidate vào config
python src/evals/run_experiments.py --alias supervisor --candidate supervisor-candidate
```
Rule: đổi primary deployment của alias = phải có experiment xanh trên golden dataset của alias đó.

## Vận hành

- **Upgrade**: hàng tháng, bump tag trong `docker-compose.yml` ở staging → `bash src/smoke.sh` → roll prod. KHÔNG dùng `latest`. Registry chính thức: `docker.litellm.ai/berriai/litellm-database` (ghcr.io dừng ở v1.67), chỉ dùng tag `-stable`. Đọc release notes phần `router_settings`/`guardrails`.
- **Model NIM**: đang dùng `qwen/qwen3.5-122b-a10b` thay `z-ai/glm-5.2` (NVIDIA đánh DEGRADED 2026-07-07) — glm hồi thì đổi lại trong [src/config.yaml](src/config.yaml) (có comment đánh dấu).
- **`LITELLM_SALT_KEY`**: bất biến — mất là mất creds mã hóa trong DB.
- **`legacy/`**: code gateway cũ (FastAPI tự build). Không còn chạy. Xóa hẳn khi hệ mới ổn định: `Remove-Item legacy -Recurse -Force` (dự án chưa có git — xóa là mất vĩnh viễn).
