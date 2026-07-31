# LLM Gateway

Gateway LLM nội bộ trên nền **LiteLLM Proxy** (self-host, Docker, port 4000). Phục vụ các app LangChain/LangGraph qua API OpenAI-compatible, nhiều team dùng chung với virtual key + budget riêng.

## 8 tính năng

| # | Tính năng | Cách đáp ứng |
|---|---|---|
| 1 | Unified API | `/v1/chat/completions` OpenAI-compat; alias: `supervisor`, `worker`, `router`, `summarizer` |
| 2 | Automatic Fallbacks | `router_settings.fallbacks` + retry + cooldown ([src/config.yaml](src/config.yaml)) |
| 3 | Smart Routing | `simple-shuffle`; nâng cấp `latency-based-routing`/`usage-based-routing-v2` khi cần |
| 4 | Load Balancing | Nhiều deployment cùng `model_name` (thêm API key thứ 2 = thêm 1 entry config) |
| 5 | Caching | Redis exact-match + [src/gateway_hooks.py](src/gateway_hooks.py) (chỉ cache `router`, temp=0) |
| 6 | Observability | LangSmith callback + spend logs Postgres + admin UI `/ui`. Prometheus = enterprise, không dùng |
| 7 | Guardrails | Presidio PII (MASK/BLOCK) + `detect_prompt_injection` — profile `guardrails` |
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
docker compose up -d
LITELLM_MASTER_KEY=sk-... bash src/smoke.sh
```

**Bẫy `.env` đã đụng thật (đọc kỹ):**
- `DB_HOST`/`REDIS_HOST` phải là `host.docker.internal` — gateway chạy TRONG Docker, `localhost` = chính container
- Password có `@` phải URL-encode thành `%40` trong `DATABASE_URL`
- `DATABASE_URL` phải có đuôi `?schema=litellm` (user DB không có quyền CREATE trên schema public)
- LiteLLM v1.77.7: pricing phải dùng `input_cost_per_token`/`output_cost_per_token` — tên `*_per_million_tokens` bị đẩy nguyên sang provider → NVIDIA 400

## Teams + virtual keys (multi-team)

```bash
curl -s http://localhost:4000/team/new -H "Authorization: Bearer $LITELLM_MASTER_KEY" \
  -H 'Content-Type: application/json' \
  -d '{"team_alias":"<team>","max_budget":50,"budget_duration":"30d","rpm_limit":60,
       "models":["supervisor","worker","router","summarizer"]}'

curl -s http://localhost:4000/key/generate -H "Authorization: Bearer $LITELLM_MASTER_KEY" \
  -H 'Content-Type: application/json' \
  -d '{"team_id":"<id>","key_alias":"<team>-prod","rpm_limit":30,"tpm_limit":200000,
       "max_budget":25,"budget_duration":"30d","duration":"90d"}'
```

**Bắt buộc test**: gọi alias bằng key bị giới hạn `models`, rồi ép fallback (`bash src/smoke.sh` có assert riêng). Từ Phase 2 mỗi alias group đã chứa **cả 2 provider** làm 2 deployment, nên `models` chỉ cần 4 alias — **không còn** group `-fb*` nào phải liệt kê. Nếu thêm chain cross-group mới (`context_window_fallbacks` / `content_policy_fallbacks` / `default_fallbacks`), target của nó cũng phải nằm trong `models`, nếu không fallback bị auth chặn.
Admin UI: `http://localhost:4000/ui`. Chỉ internal network — không expose :4000 public khi chưa có TLS.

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

## Guardrails

```bash
docker compose --profile guardrails up -d
```
Bỏ comment block `guardrails` + `detect_prompt_injection` trong config (đổi `callbacks:` thành list gộp). `default_on: false` → client opt-in `"guardrails": ["presidio-pii"]`; flip `true` sau khi đo latency.
PII tiếng Việt (CCCD, SĐT VN): cần custom Presidio recognizers — chưa scope.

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
