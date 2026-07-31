# LLM Gateway

Gateway LLM nội bộ trên nền **LiteLLM Proxy** (self-host, Docker, port 4000). Phục vụ các app LangChain/LangGraph qua API OpenAI-compatible, nhiều team dùng chung với virtual key + budget riêng.

## 8 tính năng

| # | Tính năng | Cách đáp ứng |
|---|---|---|
| 1 | Unified API | `/v1/chat/completions`, `/v1/messages` (Anthropic), `/v1/embeddings`, `/v1/responses`, `/v1/rerank`. Alias: `supervisor`, `worker`, `router`, `summarizer`, `embedding` + wildcard `openrouter/*`, `nvidia_nim/*` |
| 2 | Automatic Fallbacks | Retry sang deployment khác cùng group, + `context_window_fallbacks` / `content_policy_fallbacks` / `default_fallbacks` ([src/config.yaml](src/config.yaml)) |
| 3 | Smart Routing | `usage-based-routing-v2` (theo rpm headroom) + `enable_pre_call_checks`; `latency-based`/`cost-based`/`least-busy` để comment sẵn, đổi 1 dòng |
| 4 | Load Balancing | **2 deployment mỗi alias group** (openrouter + nvidia), `weight` 3:1. `smoke.sh` assert ≥2 `x-litellm-model-id` |
| 5 | Caching | Redis exact-match + [src/gateway_hooks.py](src/gateway_hooks.py) (cache `router` temp=0 và `embedding`) |
| 6 | Observability | LangSmith callback + spend logs Postgres + admin UI `/ui` + **Prometheus `/metrics` → Grafana + Alertmanager** (callback `prometheus` có trong bản OSS — claim "enterprise" ở đây trước đó là sai) |
| 7 | Guardrails | Presidio PII pre_call + post_call, MASK/BLOCK, kèm recognizer VN (CCCD/SĐT/MST) — chạy thường trú, opt-in per request |
| 8 | Evals | LangSmith datasets + [src/evals/run_experiments.py](src/evals/run_experiments.py) (LLM-as-judge) |

## Cấu trúc

```
├── docker-compose.yml       # litellm (pin docker.litellm.ai .. main-v1.77.7-stable) + presidio (profile guardrails)
├── .env.example             # copy → .env, điền secrets
├── .team-key.txt            # virtual key của default-team (gitignored, sinh lúc dựng)
├── src/
│   ├── config.yaml          # model groups, fallbacks, cache, guardrails — TRÁI TIM của gateway
│   ├── gateway_hooks.py     # policy hook (cache rule, chỗ đặt force_params)
│   ├── setup.sql            # tạo schema "litellm" trong DB llm_gateway sẵn có
│   ├── smoke.sh             # test suite — chạy sau mỗi lần dựng/bump version
│   └── evals/
│       ├── run_experiments.py
│       └── requirements.txt
├── secrets/                 # vertex-sa.json (gitignored)
└── legacy/                  # gateway FastAPI tự build cũ (đã ngừng — xóa khi chắc chắn)
```

## Dựng lần đầu

```bash
# 1. Secrets (cả 2 bắt đầu bằng sk-; SALT KEY bất biến sau khi DB có model — cất vault ngay)
python -c "import secrets; print('sk-' + secrets.token_urlsafe(32))"   # chạy 2 lần
cp .env.example .env                          # điền secrets + provider keys

# 2. Hạ tầng: tạo schema litellm trong DB sẵn có (không cần superuser — xem src/setup.sql)
psql "postgresql://llm_gateway_user:<password>@localhost:5432/llm_gateway" -f src/setup.sql

# 3. Chạy + test
# BẮT BUỘC trước lần up đầu: tạo file bearer token cho Prometheus.
# Thiếu file này Docker tạo ra một THƯ MỤC ở đúng path đó và mount fail rất khó hiểu.
grep '^LITELLM_MASTER_KEY=' .env | cut -d= -f2- | tr -d '\r\n' > ops/prometheus/litellm_key

docker compose up -d
LITELLM_MASTER_KEY=sk-... bash src/smoke.sh
```

**Bẫy `.env` đã đụng thật (đọc kỹ):**
- `DB_HOST`/`REDIS_HOST` phải là `host.docker.internal` — gateway chạy TRONG Docker, `localhost` = chính container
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
