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
  first-token timeout for streams, and one deadline per request.
- **Per-team keys, rate limits and budgets.** Hashed API keys; requests per minute, tokens
  per minute and a monthly dollar budget, all checked in one atomic Redis Lua call that any
  number of gateway copies can share.
- **Every request accounted for.** A request id on every response and one JSON log line per
  request with team, provider, tokens, cost and latency. Never the prompt, answer or key.
- **Observability.** Prometheus metrics (including the time the gateway itself adds), a
  ready-made Grafana dashboard, alert rules and OpenTelemetry traces with one span per
  provider attempt.
<!-- loadtest:headline -->
- **Measured.** At 1,000 requests a second on one CPU core, the gateway adds 0.6 ms at the median and 5.1 ms at p99 (worst of 3 runs), with 0 of 90,003 requests failed. With the first provider down, 0 of 30,001 failed. [Method and raw results](#performance).
<!-- /loadtest:headline -->

## Proven and optional

| | Status | Evidence |
|---|---|---|
| Routing, fallback, circuit breakers, auth, limits, budgets | **Proven** | [Tests](tests), offline, on every push |
| Limits shared by several gateway copies | **Proven** | Concurrency test on a real Redis in CI |
| Request ids, logs, metrics, readiness, error handling | **Proven** | [Tests](tests/test_operations.py) |
| Docker image and Compose setup | **Proven** | CI builds it and runs [`smoke.py`](loadtest/smoke.py) against it |
| Performance numbers | **Proven, on one machine** | [Raw results](loadtest/results) and the [script](loadtest/run.py) that made them |
| OpenAI and Anthropic | Adapter included, **not run live** | Tested against simulated HTTP responses, no API key used |
| Ollama | Adapter included, no live run recorded | Tested against simulated HTTP responses |
| AWS and Google Cloud | **Not deployed**, guide only | [Deploy guide](docs/deploy-guide.md) |

There are no production users behind this project, and it doesn't claim any.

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
    G->>R: ADMIT script: requests, tokens, budget (hold the highest likely cost)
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
    G-)R: RECORD script: tokens used, real cost, release hold (after the response, batched per team)
```

**Design choices**

| Choice | Why |
|---|---|
| OpenAI-compatible API | Teams switch by changing a base URL; no new SDK |
| No per-request state in the process | Any copy can serve any request, so scaling out is just adding copies |
| One Lua script per check | Atomic across copies, one round trip, Redis's clock instead of each host's |
| Budget held before the answer, settled after | Checking first and charging later lets every request in flight pass the same check |
| Tokens charged after the answer | The real count is only known then; the bucket may go into debt and block the next call |
| Circuit breakers per instance | No Redis call on the hot path; each copy learns about an outage within a few requests |
| Fallback on 401 and 403 from a provider | That is the gateway's own key failing, not the client's |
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
   through to test it. Results of requests that started before the circuit changed state are
   ignored, so one slow success can't close it early.
3. **Retry what is worth retrying.** Timeouts, connection errors, 408, 409, 429 and 5xx are
   retried with jittered exponential backoff, then the next provider is tried.
4. **Don't retry bad requests.** A 400 means the request itself is wrong. Every provider
   would refuse it, so it goes straight back to the client. A 401 or 403 is different: it
   means the gateway's own key is bad, so the next provider is tried at once.
5. **Streams fail over until the first token.** If a provider sends nothing within
   `GATEWAY_FIRST_TOKEN_TIMEOUT_S`, the next one is tried. Once tokens have reached the
   client, a later failure is reported inside the stream.
6. **One deadline for everything.** `GATEWAY_TOTAL_TIMEOUT_S` caps all attempts together.

Every response says what happened in `X-Gateway-Provider`, `X-Gateway-Fallback` and
`X-Gateway-Attempts`. When every provider fails, the 502 (or 503 if all circuits are open)
error body lists each attempt.

**How fast is failover?** Time until the backup's answer arrives:

<!-- loadtest:failover -->
| Failure | Median | Slowest |
|---|---|---|
| Provider returns 503 (with 1 retry) | 35 ms | 68 ms |
| Circuit already open, so no call is made | 1.9 ms | 3.6 ms |
| Stream hangs, `GATEWAY_FIRST_TOKEN_TIMEOUT_S=0.5` | 504 ms | 506 ms |

One request at a time, 30 requests per row.
<!-- /loadtest:failover -->

A provider host that can't be reached costs at most `GATEWAY_CONNECT_TIMEOUT_S` (0.5 s) per
attempt.

A non-streaming request that hangs is only detected by `GATEWAY_REQUEST_TIMEOUT_S`, because
a long answer can legitimately take many seconds. Streaming is the better choice when fast
failover matters. Circuit breakers then make sure later requests skip the slow provider.

Breaker state lives in each gateway instance on purpose: it reflects what that instance
sees, costs nothing on the hot path, and each instance learns about an outage after only a
few failed requests. Everything that must be shared between instances (rate limits and
budgets) goes to Redis.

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
  the `pricing` table and the token usage each provider reports. When a request is admitted,
  the most it is likely to cost is **held** (a high guess for the prompt, plus `max_tokens` of
  output, at the price of the dearest model in the chain). When it ends, the hold is swapped
  for the real cost in one atomic step, so requests running at the same time can't all spend
  the same last dollar. A failed request gives its hold back, and a hold left behind by a
  crashed gateway expires after 10 minutes.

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
the scripts also work on Redis Cluster. Usage is written after the response is sent, so it
adds no latency, and charges that arrive within 10 ms of each other share one write. If the
gateway process is killed, usage from that last moment is lost.

**If Redis goes down** the gateway keeps serving (fails open) and logs a warning, because
an outage of the limiter shouldn't become an outage of every AI feature. Set
`GATEWAY_RATE_LIMIT_FAIL_OPEN=false` to refuse requests instead. Redis calls time out after
`GATEWAY_REDIS_TIMEOUT_MS` (50 ms).

Without `GATEWAY_TEAMS_FILE`, keys and limits are off. That's handy for local development
only.

## Performance

Measured with [k6](loadtest/) on **one gateway process pinned to one CPU core**, with API
key checks, rate limits, budgets and request logs all on. Redis and k6 ran on other cores of
the same machine. The `mock` provider stands in for the LLM, so the numbers show what the
gateway itself costs, not how fast a model answers.

<!-- loadtest:performance -->
Measured on 2026-12-23 at commit `64d6868`, on a 4-core cloud VM (Intel(R) Xeon(R) Processor @ 2.10GHz, Linux, Python 3.13.18, Redis 7.0.15, k6 v1.4.2). Raw results: [`loadtest/results/2026-12-23.json`](loadtest/results/2026-12-23.json).

| Test | Requests/s | Failed | Client latency p50 / p99 | Gateway overhead p50 / p99 |
|---|---|---|---|---|
| Instant provider, run 1 | 1,000 | 0 of 30,001 | 1.1 / 14 ms | 0.4 / 2.4 ms |
| Instant provider, run 2 | 1,000 | 0 of 30,001 | 1.3 / 25 ms | 0.5 / 4.0 ms |
| Instant provider, run 3 | 1,000 | 0 of 30,001 | 1.4 / 25 ms | 0.6 / 5.1 ms |
| Provider takes 200 ms | 1,000 | 0 of 30,001 | 203 / 219 ms | 0.9 / 4.8 ms |
| Streaming, provider takes 200 ms | 500 | 0 of 15,001 | 220 / 271 ms | 1.7 / 5.5 ms |
| First provider down | 1,000 | 0 of 30,001 | 1.4 / 9.4 ms | 0.6 / 3.1 ms |
| First provider fails 30% of requests | 1,000 | 0 of 30,001 | 1.3 / 13 ms | 0.5 / 2.6 ms |

**Limit of one core:** it kept up with 1,000 requests a second and fell behind at 1,200. Keeping up means no failed or unsent requests and a client p99 under 100 ms.
<!-- /loadtest:performance -->

*Overhead* is the total time minus the time spent waiting on providers. The numbers above are
written by a script from the results file, and a test fails if the two disagree.

This is a shared cloud VM, so runs differ. That is why the first test is shown three times.

**Scaling out.** The gateway keeps no per-user state in memory: keys and prices are static
config, and rate limits and spend live in Redis. To serve more traffic, run more copies behind
a load balancer. Running several copies under load has not been measured here.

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

**Logs.** One JSON object per line on stdout, and one `request` line per request, written when
the response (or stream) has ended:

```json
{"ts":"2026-12-23T19:00:44.791Z","level":"info","logger":"gateway.request","msg":"request","request_id":"order-42","method":"POST","path":"/v1/chat/completions","team":"demo","requested_model":"auto","stream":false,"provider":"mock","attempts":3,"fallback":true,"upstream_ms":27.41,"overhead_ms":3.15,"model":"mock-1","prompt_tokens":1,"completion_tokens":4,"cost_usd":9e-06,"status":200,"duration_ms":33.88}
```

- **Request ids.** Send `X-Request-ID` and it is kept (up to 128 letters, digits, `.`, `_`
  and `-`), otherwise one is made. It is on every response, errors included, and on every log
  line the request caused.
- **Cost** is tokens times the price table in the teams file, so it is as right as your prices.
- **Broken streams** still get a line. `stream_outcome` says who ended it, and
  `usage_estimated` marks token counts the provider never got to report.
- **Prompts, answers and API keys are never logged.** A test checks this.
- Health and metrics polling is logged at `DEBUG` only. `GATEWAY_LOG_FORMAT=text` is easier
  to read in a terminal.

**Health.** `/healthz` says the process is up. `/readyz` says it can do its job: it checks
Redis and answers 503 only if Redis is down *and* limits fail closed. Open circuits are
reported as `degraded` but don't fail the check, because a provider outage hits every copy at
once and removing them all would help nobody.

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
| `GATEWAY_BUDGET_DEFAULT_OUTPUT_TOKENS` | `4096` | Output length to hold budget for when a request has no `max_tokens` |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | | Turns tracing on, e.g. `http://jaeger:4318` |
| `GATEWAY_MAX_BODY_BYTES` | `10485760` | Larger requests get a 413 |
| `GATEWAY_LOG_LEVEL` | `INFO` | `WARNING` turns the per-request lines off |
| `GATEWAY_LOG_FORMAT` | `json` | `json` or `text` |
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
| `GET /healthz` | Liveness: the process is up |
| `GET /readyz` | Readiness: Redis and circuit states |
| `GET /metrics` | Prometheus metrics |

Errors use the OpenAI error shape (`{"error": {"message", "type", "code"}}`), so existing SDKs
handle them. That includes unknown routes, oversized bodies (413) and crashes (500, with the
details in the log and not in the response).

```bash
export KEY=gw-demo-key-change-me URL=localhost:8080

# Stream an answer
curl -N $URL/v1/chat/completions -H "authorization: Bearer $KEY" \
  -H 'content-type: application/json' \
  -d '{"model":"auto","stream":true,"messages":[{"role":"user","content":"hi"}]}'

# Your own request id comes back, together with who answered and what is left
curl -si $URL/v1/chat/completions -H "authorization: Bearer $KEY" \
  -H 'content-type: application/json' -H 'x-request-id: order-42' \
  -d '{"model":"auto","messages":[{"role":"user","content":"hi"}]}' | grep -i '^x-'

# What the team has spent, and whether this copy is ready
curl -s $URL/v1/usage -H "authorization: Bearer $KEY"
curl -s $URL/readyz
```

## Security notes

- **Replace the example keys.** `teams.example.yaml` has public demo keys. Make real ones with
  `python -m gateway.keys new` and keep them in your own `teams.yaml`, which git ignores.
- **Without a teams file there is no authentication.** The gateway logs a warning at startup.
- **`/metrics`, `/readyz` and `/v1/providers` need no key.** They show team ids, provider names
  and traffic, not content. Keep them off the public internet.
- **TLS is not included.** Run the gateway behind a load balancer or proxy that has it.
- **Send `max_tokens` if a budget must be strict.** Without it, the gateway holds money for
  `GATEWAY_BUDGET_DEFAULT_OUTPUT_TOKENS` of output, and a longer answer can take a team over by
  the difference. A stream that runs for more than 10 minutes also loses its hold early. While
  Redis is down and limits fail open, budgets are not checked at all.
- **A retried attempt may still be billed by the provider** (for example after a timeout). The
  gateway only knows the usage of the answer it received, so it charges only for that one.
- **Provider keys** come only from the environment, are held as secrets that don't print, and
  the container runs as a non-root user.

## Limits

- Text chat only: no tool calls, images, embeddings or other OpenAI endpoints yet.
- Teams and prices are read at startup, so a new key needs a restart.
- Without Redis there are no shared limits, and by default requests pass while it is down.
- The load tests use a mock provider. They measure the gateway, not a model.

## Development

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
pytest                                    # uses fakeredis
REDIS_URL=redis://localhost:6379/0 pytest # limiter tests against a real Redis
ruff check . && ruff format --check .
python loadtest/smoke.py                  # checks a running gateway end to end
uvicorn --factory gateway.main:app_factory --reload --port 8080
```

## Project layout

```
gateway/
  main.py          FastAPI app: auth, limits, routing, streaming, metrics
  router.py        fallback router (plans, retries, deadlines, stream failover)
  breaker.py       circuit breaker
  middleware.py    request ids, body limit, last-resort errors, the request log line
  logs.py          JSON and text log formats
  errors.py        errors in the OpenAI shape
  limits.py        Redis Lua scripts for rate limits and budgets
  teams.py         teams, hashed keys, price table
  metrics.py       Prometheus metrics
  tracing.py       OpenTelemetry setup
  providers/       openai, anthropic, ollama, mock, chaos
tests/             pytest suite (fakeredis locally, real Redis in CI)
loadtest/          k6 scripts, one-command runner, committed results, smoke test
docs/              cloud deploy guide (not deployed)
deploy/            Prometheus config, alert rules, Grafana dashboard
```

## Roadmap

- [x] OpenAI-compatible API with streaming, mock and Ollama providers, CI
- [x] Fallback routing with retries, timeouts and circuit breakers; OpenAI and Anthropic providers
- [x] Team API keys, Redis token-bucket rate limits, token and dollar budgets
- [x] Prometheus metrics, OpenTelemetry tracing, Grafana dashboard, alert rules
- [x] k6 load tests with measured throughput, p99 overhead and failover time
- [x] Architecture diagram and design notes
- [x] Request ids, JSON request logs with cost, readiness, load test results kept in the repo

Ideas for later: semantic response caching, per-team model allow-lists, cost-based routing
(cheapest healthy provider first), and a Helm chart.

## License

MIT
