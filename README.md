# llm-gateway

An LLM gateway with fallback routing, per-team budgets and rate limits.

Every AI request from your apps goes through one OpenAI-compatible endpoint. The gateway
picks a provider (OpenAI, Anthropic, or free local models through Ollama), switches to the
next one when a provider fails, and tracks what each team spends.

> **Status:** milestones 1 and 2 of 6 are done: the OpenAI-compatible API with streaming,
> five providers, and fallback routing with retries and circuit breakers. Budgets, rate
> limits, observability and load-test results are coming in the next milestones.

## Quickstart

No API keys needed. The `mock` provider answers instantly.

```bash
docker compose up --build
curl localhost:8080/v1/chat/completions \
  -H 'content-type: application/json' \
  -d '{"model":"mock","messages":[{"role":"user","content":"hi"}]}'
```

Any OpenAI SDK works by pointing `base_url` at the gateway:

```python
from openai import OpenAI

client = OpenAI(base_url="http://localhost:8080/v1", api_key="unused-for-now")
print(
    client.chat.completions.create(model="mock", messages=[{"role": "user", "content": "hi"}])
    .choices[0]
    .message.content
)
```

### Free local models with Ollama

```bash
GATEWAY_PROVIDERS=ollama docker compose --profile ollama up --build -d
docker compose exec ollama ollama pull llama3.2:1b
```

### Watch it fail over

The `chaos` provider fails on purpose. Put it first and every request falls back to `mock`:

```bash
GATEWAY_PROVIDERS=chaos,mock docker compose up --build
curl -si localhost:8080/v1/chat/completions -H 'content-type: application/json' \
  -d '{"model":"auto","messages":[{"role":"user","content":"hi"}]}' | grep -i x-gateway
# x-gateway-attempts: 3
# x-gateway-fallback: true
# x-gateway-provider: mock
curl -s localhost:8080/v1/providers   # chaos shows "circuit": "open" after 5 failures
```

## How routing works

The chain in `GATEWAY_PROVIDERS` is tried in order. For each request:

1. **Pick the order.** `model: "anthropic/claude-haiku-5-5"` puts that provider first and
   the rest of the chain after it. `model: "auto"` uses each provider's default model. Any
   other model name goes to the first provider as is, and fallbacks use their default model.
2. **Skip what is down.** Each provider has a circuit breaker. After
   `GATEWAY_BREAKER_FAILURE_THRESHOLD` failures in a row it opens and the provider is skipped
   with no network call, so failover is instant. After the cooldown one probe request is let
   through to test it.
3. **Retry what is worth retrying.** Timeouts, connection errors, 408, 409, 429 and 5xx are
   retried with jittered exponential backoff, then the next provider is tried.
4. **Don't retry bad requests.** A 400 means the request itself is wrong. Every provider
   would refuse it, so it goes straight back to the client.
5. **Streams fail over until the first token.** If a provider sends nothing within
   `GATEWAY_FIRST_TOKEN_TIMEOUT_S`, the next one is tried. Once tokens have reached the
   client, a later failure is reported inside the stream.
6. **One deadline for everything.** `GATEWAY_TOTAL_TIMEOUT_S` caps all attempts together.

Every response says what happened in `X-Gateway-Provider`, `X-Gateway-Fallback` and
`X-Gateway-Attempts`. When every provider fails, the 502 (or 503 if all circuits are open)
error body lists each attempt.

**How fast is failover?** Measured on a laptop-class container with the chaos provider:

| Failure | Time until the backup answers |
|---|---|
| Provider returns 5xx (with 1 retry) | about 20 to 40 ms |
| Circuit already open | about 1 ms (no call is made) |
| Provider hangs on a stream (`FIRST_TOKEN_TIMEOUT_S=0.5`) | about 0.5 s |
| Provider host unreachable | at most `CONNECT_TIMEOUT_S` (0.5 s) per attempt |

A non-streaming request that hangs is only detected by `GATEWAY_REQUEST_TIMEOUT_S`, because
a long answer can legitimately take many seconds. Streaming is the better choice when fast
failover matters. Circuit breakers then make sure later requests skip the slow provider.

Breaker state lives in each gateway instance on purpose: it reflects what that instance
sees, costs nothing on the hot path, and each instance learns about an outage after only a
few failed requests. Everything that must be shared between instances (rate limits and
budgets) goes to Redis in milestone 3.

## Configuration

All settings are environment variables. See [`.env.example`](.env.example).

| Variable | Default | Meaning |
|---|---|---|
| `GATEWAY_PROVIDERS` | `mock` | Chain of `mock`, `chaos`, `ollama`, `openai`, `anthropic`, tried in order |
| `GATEWAY_REQUEST_TIMEOUT_S` | `30` | One non-streaming attempt |
| `GATEWAY_FIRST_TOKEN_TIMEOUT_S` | `5` | Streaming: time allowed until the first token |
| `GATEWAY_TOTAL_TIMEOUT_S` | `60` | All attempts of one request together |
| `GATEWAY_CONNECT_TIMEOUT_S` | `0.5` | TCP/TLS connect timeout |
| `GATEWAY_RETRIES_PER_PROVIDER` | `1` | Extra tries on the same provider before falling back |
| `GATEWAY_RETRY_BACKOFF_MS` | `50` | Base of the jittered exponential backoff |
| `GATEWAY_BREAKER_FAILURE_THRESHOLD` | `5` | Failures in a row that open a circuit |
| `GATEWAY_BREAKER_COOLDOWN_S` | `30` | How long a circuit stays open before a probe |
| `GATEWAY_MOCK_LATENCY_MS` | `0` | Fake latency for `mock` and `chaos` |
| `GATEWAY_CHAOS_MODE` | `error` | `error` (503) or `hang` |
| `GATEWAY_CHAOS_FAIL_RATE` | `1.0` | Share of `chaos` requests that fail |
| `GATEWAY_OLLAMA_BASE_URL` | `http://localhost:11434` | Ollama server |
| `GATEWAY_OLLAMA_DEFAULT_MODEL` | `llama3.2:1b` | Ollama default model |
| `GATEWAY_OPENAI_API_KEY` | | Needed only if `openai` is in the chain |
| `GATEWAY_OPENAI_BASE_URL` | `https://api.openai.com/v1` | Any OpenAI-compatible API works |
| `GATEWAY_OPENAI_DEFAULT_MODEL` | `gpt-5-mini` | OpenAI default model |
| `GATEWAY_ANTHROPIC_API_KEY` | | Needed only if `anthropic` is in the chain |
| `GATEWAY_ANTHROPIC_DEFAULT_MODEL` | `claude-haiku-5-5` | Anthropic default model |

## API

| Endpoint | |
|---|---|
| `POST /v1/chat/completions` | OpenAI-compatible, with `stream: true` support (SSE) |
| `GET /v1/providers` | The provider chain with each circuit breaker's state |
| `GET /healthz` | Liveness check |

Errors use the OpenAI error shape (`{"error": {"message", "type", "code"}}`), so existing SDKs
handle them.

## Development

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
pytest
ruff check . && ruff format --check .
uvicorn --factory gateway.main:app_factory --reload --port 8080
```

## Roadmap

- [x] OpenAI-compatible API with streaming, mock and Ollama providers, CI
- [x] Fallback routing with retries, timeouts and circuit breakers; OpenAI and Anthropic providers
- [ ] Team API keys, Redis token-bucket rate limits, token and dollar budgets
- [ ] Prometheus metrics, OpenTelemetry tracing, Grafana dashboard
- [ ] k6 load tests with measured throughput, p99 overhead and failover time
- [ ] Architecture diagram and design notes

## License

MIT
