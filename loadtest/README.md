# Load tests

[k6](https://k6.io) scripts that measure one gateway instance. They send a **constant
arrival rate**: k6 starts N requests per second no matter how fast answers come back, so an
overloaded gateway shows up as rising latency and dropped iterations instead of a quietly
lower request rate.

| Script | What it checks |
|---|---|
| [`chat.js`](chat.js) | Throughput and latency. `RATE`, `DURATION`, `STREAM=true` |
| [`failover.js`](failover.js) | Every request still succeeds while the first provider fails |
| [`run.py`](run.py) | Runs everything on this machine and saves [`results/`](results) |
| [`report.py`](report.py) | Writes the newest results into the main README |
| [`smoke.py`](smoke.py) | Is a running gateway working? About a second, no k6 needed |
| [`overhead.py`](overhead.py) | Reads p50/p95/p99 of `gateway_overhead_seconds` from `/metrics` |

## Reproduce

Needs Linux, 3 or more CPU cores, `redis-server` and `k6`.

```bash
pip install -e ".[dev]"
python loadtest/run.py              # about 6 minutes; add --quick to try it out
python loadtest/report.py --write   # update the README
```

`run.py` starts its own Redis and a fresh gateway for every test, and records the machine, the
date and the commit next to the numbers. Commit your changes first: the README test rejects
results measured on uncommitted code.

`teams.example.yaml` has a `load-test` team (key `gw-load-test-key`) with limits high enough
that the test measures the gateway, not the rate limiter. The limiter still runs: every
request makes its Redis round trips.
