# llm-gateway

An LLM gateway with fallback routing, per-team budgets and rate limits.

Every AI request from your apps goes through one OpenAI-compatible endpoint. The gateway
picks a provider (OpenAI, Anthropic, or free local models through Ollama), switches to the
next one when a provider fails, and tracks what each team spends.

> **Status:** milestone 1 of 6 is done: the OpenAI-compatible API, streaming, the mock and
> Ollama providers, tests and CI. Fallback routing, budgets, rate limits, observability and
> load-test results are coming in the next milestones.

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
print(client.chat.completions.create(
    model="mock", messages=[{"role": "user", "content": "hi"}]
).choices[0].message.content)
```

### Free local models with Ollama

```bash
GATEWAY_PROVIDERS=ollama docker compose --profile ollama up --build -d
docker compose exec ollama ollama pull llama3.2:1b
```

## Configuration

All settings are environment variables. See [`.env.example`](.env.example).

| Variable | Default | Meaning |
|---|---|---|
| `GATEWAY_PROVIDERS` | `mock` | Provider chain, comma-separated, tried in order |
| `GATEWAY_REQUEST_TIMEOUT_S` | `30` | Upstream request timeout |
| `GATEWAY_MOCK_LATENCY_MS` | `0` | Fake latency for the mock provider |
| `GATEWAY_OLLAMA_BASE_URL` | `http://localhost:11434` | Ollama server |
| `GATEWAY_OLLAMA_DEFAULT_MODEL` | `llama3.2:1b` | Model used when a request asks for `auto` |

## API

| Endpoint | |
|---|---|
| `POST /v1/chat/completions` | OpenAI-compatible, with `stream: true` support (SSE) |
| `GET /v1/providers` | The configured provider chain |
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
- [ ] Fallback routing with retries, timeouts and a circuit breaker; OpenAI and Anthropic providers
- [ ] Team API keys, Redis token-bucket rate limits, token and dollar budgets
- [ ] Prometheus metrics, OpenTelemetry tracing, Grafana dashboard
- [ ] k6 load tests with measured throughput, p99 overhead and failover time
- [ ] Architecture diagram and design notes

## License

MIT
