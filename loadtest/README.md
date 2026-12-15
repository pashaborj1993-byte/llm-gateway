# Load tests

[k6](https://k6.io) scripts that measure one gateway instance. They send a **constant
arrival rate**: k6 starts N requests per second no matter how fast answers come back, so an
overloaded gateway shows up as rising latency and dropped iterations instead of a quietly
lower request rate.

| Script | What it checks |
|---|---|
| [`chat.js`](chat.js) | Throughput and latency. `RATE`, `DURATION`, `STREAM=true` |
| [`failover.js`](failover.js) | Every request still succeeds while the first provider fails |
| [`overhead.py`](overhead.py) | Reads p50/p95/p99 of `gateway_overhead_seconds` from `/metrics` |

## Reproduce

```bash
# one instance on one CPU core, Redis on another, k6 on the rest
taskset -c 1 redis-server --port 6379 --save "" --daemonize yes
GATEWAY_TEAMS_FILE=teams.example.yaml taskset -c 0 \
  uvicorn --factory gateway.main:app_factory --port 8080 --no-access-log --log-level warning &

taskset -c 2,3 k6 run -e RATE=1000 -e DURATION=30s loadtest/chat.js
python loadtest/overhead.py http://localhost:8080/metrics

# realistic provider latency
GATEWAY_MOCK_LATENCY_MS=200 ...   # restart the gateway with this, then run chat.js again

# failover
GATEWAY_PROVIDERS=chaos,mock ...  # restart the gateway with this
taskset -c 2,3 k6 run -e RATE=1000 loadtest/failover.js
```

`teams.example.yaml` has a `load-test` team (key `gw-load-test-key`) with limits high enough
that the test measures the gateway, not the rate limiter. The limiter still runs: every
request makes its Redis round trips.
