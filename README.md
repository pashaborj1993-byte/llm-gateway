# llm-gateway

[![CI](https://github.com/pashaborj1993-byte/llm-gateway/actions/workflows/ci.yml/badge.svg)](https://github.com/pashaborj1993-byte/llm-gateway/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/python-3.12%20%7C%203.13-blue)
![License](https://img.shields.io/badge/license-MIT-green)

An LLM gateway with fallback routing, per-team budgets and rate limits.

Every AI request from your apps goes through one OpenAI-compatible endpoint. The gateway
picks a provider (OpenAI, Anthropic, or free local models through Ollama), switches to the
next one when a provider fails, and tracks what each team spends.

**Highlights**

- **One API for every model.** OpenAI-compatible `/v1/chat/completions` with streaming, so
  any OpenAI SDK works unchanged. Behind it: OpenAI, Anthropic, Ollama (free local models),
  plus `mock` and `chaos` providers for tests and demos.
- **Fallback routing.** Retries with jittered backoff, per-provider circuit breakers, a
  first-token timeout for streams, and one deadline per request. Measured: zero failed
  requests at 1,000 req/s with the primary provider down.
- **Per-team keys, rate limits and budgets.** Hashed API keys; requests per minute, tokens
  per minute and a monthly dollar budget, all checked in one atomic Redis Lua call that any
  number of gateway copies can share.
- **Observability.** Prometheus metrics (including the time the gateway itself adds), a
  ready-made Grafana dashboard, alert rules and OpenTelemetry traces with one span per
  provider attempt.
- **Fast.** One CPU core serves 1,000 req/s with 0 errors and under 5 ms p99 overhead.
  [Results and method](#performance).

## Architecture

```mermaid
flowchart LR
    subgraph Clients
        A1[App / service<br/>OpenAI SDK]
        A2[Another team]
    end

    LB[Load balancer]

    subgraph GW["llm-gateway (stateless, scale out)"]
        direction TB
        AUTH[API key check<br/>teams.yaml]
        LIM[Rate limits + budget<br/>1 Lua call]
        RT[Fallback router<br/>retries · circuit breakers · deadlines]
        AUTH --> LIM --> RT
    end

    R[(Redis<br/>token buckets · spend)]

    subgraph Providers
        P1[OpenAI]
        P2[Anthropic]
        P3[Ollama<br/>local models]
    end

    subgraph Observability
        PR[Prometheus] --> GF[Grafana]
        JG[Jaeger]
    end

    A1 & A2 --> LB --> GW
    LIM <--> R
    RT -->|1st choice| P1
    RT -.->|on failure| P2
    RT -.->|last resort| P3
    PR -->|scrapes /metrics| GW
    GW -->|OTLP traces| JG
```

**One request, start to finish**

```mermaid
sequenceDiagram
    participant C as Client
    participant G as Gateway
    participant R as Redis
    participant P1 as Provider 1
    participant P2 as Provider 2

    C->>G: POST /v1/chat/completions (Bearer gw-...)
    G->>G: hash key, find team
    G->>R: ADMIT script: requests, tokens, budget
    R-->>G: allowed, remaining
    alt circuit for Provider 1 closed
        G->>P1: request (timeout)
        P1--xG: 503
        G->>P1: retry after jittered backoff
        P1--xG: 503 (circuit counts failures)
    end
    G->>P2: request with P2's default model
    P2-->>G: answer + token usage
    G-->>C: 200 + X-Gateway-Provider: P2, X-Gateway-Fallback: true
    G-)R: RECORD script: tokens used, cost (after the response)
```

**Design choices**

| Choice | Why |
|---|---|
| OpenAI-compatible API | Teams switch by changing a base URL; no new SDK |
| No per-request state in the process | Any copy can serve any request, so scaling out is just adding copies |
| One Lua script per check | Atomic across copies, one round trip, Redis's clock instead of each host's |
| Tokens charged after the answer | The real count is only known then; the bucket may go into debt and block the next call |
| Circuit breakers per instance | No Redis call on the hot path; each copy learns about an outage within a few requests |
| No fallback on 400 | A bad request fails everywhere; trying more providers only wastes time and money |
| Streams fail over until the first token | After that the client already has part of an answer |
| Fail open if Redis is down (configurable) | A limiter outage shouldn't take down every AI feature |
| Keys stored as SHA-256 hashes | A leaked config file leaks no usable keys |

## Quickstart

No provider API keys needed. The `mock` provider answers instantly, and the example teams
file has a demo key.

```bash
docker compose up --build
curl localhost:8080/v1/chat/completions \
  -H 'authorization: Bearer gw-demo-key-change-me' \
  -H 'content-type: application/json' \
  -d '{"model":"mock","messages":[{"role":"user","content":"hi"}]}'
```

Any OpenAI SDK works by pointing `base_url` at the gateway:

```python
from openai import OpenAI

client = OpenAI(base_url="http://localhost:8080/v1", api_key="gw-demo-key-change-me")
print(
    client.chat.completions.create(model="mock", messages=[{"role": "user", "content": "hi"}])
    .choices[0]
    .message.content
)
```

Then open:

| | |
|---|---|
| Grafana dashboard | http://localhost:3000 |
| Traces (Jaeger) | http://localhost:16686 |
| Prometheus | http://localhost:9090 |

### Free local models with Ollama

```bash
GATEWAY_PROVIDERS=ollama docker compose --profile ollama up --build -d
docker compose exec ollama ollama pull llama3.2:1b
```

### Watch it fail over

The `chaos` provider fails on purpose. Put it first and every request falls back to `mock`:

```bash
GATEWAY_PROVIDERS=chaos,mock docker compose up --build
curl -si localhost:8080/v1/chat/completions -H 'authorization: Bearer gw-demo-key-change-me' \
  -H 'content-type: application/json' \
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

## Teams, rate limits and budgets

Each team gets API keys and three limits, set in a YAML file
([`teams.example.yaml`](teams.example.yaml)):

```yaml
teams:
  - id: search
    key_hashes: [<sha256 of the key>]   # python -m gateway.keys new
    limits:
      requests_per_minute: 600
      burst: 100                 # short bursts above the average rate
      tokens_per_minute: 200000  # LLM tokens, input + output
      monthly_budget_usd: 50
pricing:                         # USD per million tokens, matched by longest prefix
  gpt-5-mini: {input: 0.25, output: 2.0}
```

- **Keys are stored only as SHA-256 hashes.** `python -m gateway.keys new` prints a new key
  and its hash. A leaked config file leaks no keys.
- **Requests per minute** is a token bucket: it refills continuously and allows bursts up to
  `burst`.
- **Tokens per minute** is charged after the answer, when the real count is known. A big
  answer can push the bucket below zero, which blocks the team until it refills.
- **Budgets** are counted in integer micro-dollars per team per calendar month (UTC), using
  the `pricing` table and the token usage each provider reports.

Over a limit, the gateway answers `429` with the OpenAI error shape, a `Retry-After` header
and one of the codes `rate_limit_exceeded`, `tokens_rate_limit_exceeded` or
`budget_exceeded`. Every response carries `X-RateLimit-Limit-Requests`,
`X-RateLimit-Remaining-Requests` and `X-RateLimit-Remaining-Tokens`. `GET /v1/usage` shows
a team its own limits and spend.

**Why this scales out.** All three checks run as **one Lua script in Redis**: one network
round trip per request, executed atomically, using Redis's clock. Any number of gateway
instances can share the same limits without two of them ever taking the last request in a
bucket (there is a test that fires 500 concurrent checks from 4 limiter instances at a
bucket of 50 and gets exactly 50 through). Each team's keys share a `{team}` hash tag, so
the scripts also work on Redis Cluster. Usage is written after the response is sent, so
it adds no latency.

**If Redis goes down** the gateway keeps serving (fails open) and logs a warning, because
an outage of the limiter shouldn't become an outage of every AI feature. Set
`GATEWAY_RATE_LIMIT_FAIL_OPEN=false` to refuse requests instead. Redis calls time out after
`GATEWAY_REDIS_TIMEOUT_MS` (50 ms).

Without `GATEWAY_TEAMS_FILE`, keys and limits are off. That's handy for local development
only.

## Performance

Measured with [k6](loadtest/) on **one gateway process pinned to one CPU core**, with API
key checks, rate limits and budget tracking all on (two Redis round trips per request).
Redis and k6 ran on other cores of the same 4-core cloud VM. The `mock` provider stands in
for the LLM, so the numbers show what the gateway itself costs.

| Test | Rate | Errors | Client latency p50 / p99 | Gateway overhead p99 |
|---|---|---|---|---|
| Instant provider | 1,000 req/s | 0 of 60,000 | 1.0 ms / 7 to 10 ms | under 5 ms |
| Provider takes 200 ms | 1,000 req/s (about 200 in flight) | 0 of 30,000 | 202 ms / 213 ms | 4.6 ms |
| Streaming, provider takes 200 ms | 500 req/s | 0 of 15,000 | 205 ms / 293 ms | |
| First provider down (circuit open) | 1,000 req/s | 0 of 30,000 | 1.0 ms / 8 ms | |
| First provider fails 30% of requests | 1,000 req/s | 0 of 30,000 | 2.2 ms / 53 ms | |
| Saturation | about 1,400 req/s | 0 | p99 rises to 50+ ms | |

**What this means**

- **Throughput:** one core handles **1,000 requests a second with no errors**, and tops out
  around 1,400. Real LLM calls take hundreds of milliseconds to seconds, so the gateway is
  never the bottleneck: at 1,000 req/s with a 200 ms provider it held about 200 requests in
  flight and added under 5 ms at p99.
- **Overhead:** the time the gateway adds (auth, rate limits, routing, serialisation) is
  about **0.5 ms at the median and under 5 ms at p99**, well under the 20 ms target.
- **Failover:** with the first provider down, **every request succeeded**. After 5 failures
  the circuit opened, and the next 30,000 requests skipped the broken provider without
  calling it (p99 8 ms). With a provider failing at random 30% of the time, the retry and
  fallback kept errors at zero, and requests that needed the backup took about 29 ms on
  average.
- **Noise:** this was a shared cloud VM. One of three runs at 1,000 req/s had a p99 of
  120 ms from CPU steal by neighbours, so the table shows the typical runs and this note
  shows the outlier.

**Scaling out.** The gateway keeps no per-user state in memory: keys and prices are
static config, and rate limits and spend live in Redis. To serve more traffic, run more
copies behind a load balancer (or more pods behind a Kubernetes Service). Each copy adds
about 1,000 req/s per core. Redis does two small script calls per request, and one Redis
node handles on the order of 100,000 of those a second, so it supports dozens of gateway
copies before it needs Redis Cluster (the keys already use cluster hash tags).

How the tests work and how to run them: [loadtest/README.md](loadtest/README.md).

## Observability

**Metrics.** `GET /metrics` serves Prometheus metrics. Labels are limited to team ids,
provider names and outcomes (never model names or user input), so the number of series
stays small.

| Metric | What it answers |
|---|---|
| `gateway_requests_total{team,provider,status,stream}` | Traffic and errors |
| `gateway_overhead_seconds{stream}` | How much time the gateway adds on top of the providers |
| `gateway_request_duration_seconds{provider,stream}` | End-to-end latency |
| `gateway_time_to_first_token_seconds{provider}` | Streaming responsiveness, failover included |
| `gateway_provider_attempts_total{provider,outcome}` | Errors, timeouts and skips per provider |
| `gateway_fallbacks_total{served_by}` | How often the backup had to step in |
| `gateway_circuit_state{provider}` | 0 closed, 1 half open, 2 open |
| `gateway_tokens_total{team,provider,kind}` | Token usage |
| `gateway_cost_usd_total{team}` | Spend |
| `gateway_rate_limited_total{team,reason}` | Refusals by limit |
| `gateway_limiter_degraded_total` | Requests let through while Redis was down |

**Overhead** is measured on every request as total time minus the time spent waiting on
providers (and retry backoff). It's the number to watch for the "under 20 ms p99" target.

**Dashboard.** Grafana starts with the *LLM Gateway* dashboard already loaded
([`deploy/grafana/dashboards/llm-gateway.json`](deploy/grafana/dashboards/llm-gateway.json)):
throughput, overhead percentiles, fallback rate, circuit states, latency and time to first
token by provider, tokens and spend per team, and limit refusals.

**Alerts.** [`deploy/alerts.yml`](deploy/alerts.yml) has Prometheus rules for an open
circuit, p99 overhead above 20 ms, more than 5% of requests finding no provider, and Redis
being unreachable.

**Traces.** Set `OTEL_EXPORTER_OTLP_ENDPOINT` and every request becomes a trace: the
server span, one `llm.attempt` span per provider call (with provider, model and outcome),
and the outgoing HTTP calls. A failover shows up as a failed attempt followed by a
successful one. Without the variable, tracing is off and costs nothing.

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
| `GATEWAY_TEAMS_FILE` | | Teams YAML file. Unset means no auth and no limits |
| `GATEWAY_REDIS_URL` | `redis://localhost:6379/0` | Shared state for limits and budgets |
| `GATEWAY_REDIS_TIMEOUT_MS` | `50` | Timeout for each Redis call |
| `GATEWAY_RATE_LIMIT_FAIL_OPEN` | `true` | Serve requests if Redis is down |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | | Turns tracing on, e.g. `http://jaeger:4318` |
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
| `GET /v1/usage` | The calling team's limits and spend this month |
| `GET /healthz` | Liveness check |
| `GET /metrics` | Prometheus metrics |

Errors use the OpenAI error shape (`{"error": {"message", "type", "code"}}`), so existing SDKs
handle them.

## Development

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
pytest                                    # uses fakeredis
REDIS_URL=redis://localhost:6379/0 pytest # limiter tests against a real Redis
ruff check . && ruff format --check .
uvicorn --factory gateway.main:app_factory --reload --port 8080
```

## Project layout

```
gateway/
  main.py          FastAPI app: auth, limits, routing, streaming, metrics
  router.py        fallback router (plans, retries, deadlines, stream failover)
  breaker.py       circuit breaker
  limits.py        Redis Lua scripts for rate limits and budgets
  teams.py         teams, hashed keys, price table
  metrics.py       Prometheus metrics
  tracing.py       OpenTelemetry setup
  providers/       openai, anthropic, ollama, mock, chaos
tests/             pytest suite (fakeredis locally, real Redis in CI)
loadtest/          k6 scripts and the overhead reader
deploy/            Prometheus config, alert rules, Grafana dashboard
```

## Roadmap

- [x] OpenAI-compatible API with streaming, mock and Ollama providers, CI
- [x] Fallback routing with retries, timeouts and circuit breakers; OpenAI and Anthropic providers
- [x] Team API keys, Redis token-bucket rate limits, token and dollar budgets
- [x] Prometheus metrics, OpenTelemetry tracing, Grafana dashboard, alert rules
- [x] k6 load tests with measured throughput, p99 overhead and failover time
- [x] Architecture diagram and design notes

Ideas for later: semantic response caching, per-team model allow-lists, cost-based routing
(cheapest healthy provider first), and a Helm chart.

## License

MIT
