"""Run every load test on this machine and save the measurements to loadtest/results/.

    pip install -e ".[dev]"        # needs redis-server and k6 on the PATH too (Linux only)
    python loadtest/run.py         # about 6 minutes; the tests can't overlap, they need the cores
    python loadtest/report.py --write   # puts the newest results into README.md

One gateway process is pinned to core 0, Redis to core 1 and k6 to the other cores, so the
load generator doesn't steal time from what it measures. The LLM is the mock provider: the
numbers show what the gateway costs, not how fast a model answers.
"""

import argparse
import json
import os
import platform
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

import httpx
from overhead import read_overhead

HERE = Path(__file__).parent
ROOT = HERE.parent
PORT, REDIS_PORT = 18080, 16379
BASE = f"http://127.0.0.1:{PORT}"
HEADERS = {"Authorization": "Bearer gw-load-test-key"}

CHAOS = {"GATEWAY_PROVIDERS": "chaos,mock"}
SLOW = {"GATEWAY_MOCK_LATENCY_MS": "200"}
# name, k6 script, requests per second, seconds, extra k6 env, gateway env
SCENARIOS = [
    ("instant", "chat.js", 1000, 30, {}, {}),
    ("instant_run_2", "chat.js", 1000, 30, {}, {}),
    ("instant_run_3", "chat.js", 1000, 30, {}, {}),
    ("slow_provider", "chat.js", 1000, 30, {}, SLOW),
    ("streaming", "chat.js", 500, 30, {"STREAM": "true"}, SLOW),
    ("provider_down", "failover.js", 1000, 30, {}, CHAOS),
    ("provider_flaky", "failover.js", 1000, 30, {}, {**CHAOS, "GATEWAY_CHAOS_FAIL_RATE": "0.3"}),
]
SATURATION_RATES = range(1000, 3001, 200)


def out(*cmd: str) -> str:
    return subprocess.run(cmd, capture_output=True, text=True, check=True).stdout.strip()


def machine() -> dict:
    cpuinfo = Path("/proc/cpuinfo").read_text()
    model = re.search(r"model name\s*:\s*(.+)", cpuinfo)
    return {
        "cpu": model[1] if model else platform.machine(),
        "cores": os.cpu_count(),
        "os": platform.system(),
        "python": platform.python_version(),
        "k6": out("k6", "version").split()[1],
        "redis": re.search(r"v=(\S+)", out("redis-server", "--version"))[1],
    }


@contextmanager
def redis():
    with tempfile.TemporaryDirectory() as d:  # its snapshot must not land in the repo
        p = subprocess.Popen(
            ["taskset", "-c", "1", "redis-server", "--port", str(REDIS_PORT), "--save", ""],
            cwd=d,
            stdout=subprocess.DEVNULL,
        )
        try:
            yield
        finally:
            p.terminate()
            p.wait()


@contextmanager
def gateway(**env: str):
    """A fresh gateway process. Yields the path of its log file."""
    env = {
        **{k: v for k, v in os.environ.items() if not k.startswith(("GATEWAY_", "OTEL_"))},
        "GATEWAY_PROVIDERS": "mock",
        "GATEWAY_TEAMS_FILE": str(ROOT / "teams.example.yaml"),
        "GATEWAY_REDIS_URL": f"redis://127.0.0.1:{REDIS_PORT}/0",
        **env,
    }
    cmd = ["taskset", "-c", "0", sys.executable, "-m", "uvicorn", "--factory"]
    cmd += ["gateway.main:app_factory", "--port", str(PORT), "--no-access-log"]
    with tempfile.NamedTemporaryFile("w", suffix=".log") as log:
        p = subprocess.Popen(cmd, cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT)
        try:
            for _ in range(100):
                try:
                    if httpx.get(f"{BASE}/readyz").json()["redis"] == "ok":
                        break
                except httpx.HTTPError:
                    pass
                time.sleep(0.1)
            else:
                raise RuntimeError(Path(log.name).read_text())
            yield Path(log.name)
        finally:
            p.terminate()
            p.wait()


def k6(script: str, rate: int, seconds: int, env: dict[str, str]) -> dict:
    cores = f"2-{os.cpu_count() - 1}"
    with tempfile.NamedTemporaryFile(suffix=".json") as f:
        cmd = [
            "taskset",
            "-c",
            cores,
            "k6",
            "run",
            "--quiet",
            "--no-usage-report",
            "--summary-export",
            f.name,
        ]
        for k, v in {"BASE_URL": BASE, "RATE": rate, "DURATION": f"{seconds}s", **env}.items():
            cmd += ["-e", f"{k}={v}"]
        run = subprocess.run([*cmd, str(HERE / script)], capture_output=True, text=True)
        if run.returncode not in (0, 99):  # 99: a threshold was missed, which is a result
            raise RuntimeError(run.stderr)
        m = json.loads(Path(f.name).read_text())["metrics"]
    ms = m["http_req_duration"]
    return {
        "target_rps": rate,
        "seconds": seconds,
        "requests": m["http_reqs"]["count"],
        "achieved_rps": round(m["http_reqs"]["rate"], 1),
        "failed": m["http_req_failed"]["passes"],  # k6 counts "yes, it failed" as a pass
        "dropped": m.get("dropped_iterations", {}).get("count", 0),
        "latency_ms": {k: round(ms[k], 2) for k in ("med", "p(95)", "p(99)", "max")},
        "served_by_backup": m.get("served_by_backup", {}).get("count", 0),
    }


def scenario(script: str, rate: int, seconds: int, k6_env: dict, gw_env: dict) -> dict:
    with gateway(**gw_env) as log:
        r = k6(script, rate, seconds, k6_env)
        r["overhead_ms"] = read_overhead(f"{BASE}/metrics")
        with log.open() as f:
            r["request_log_lines"] = sum('"msg":"request"' in line for line in f)
    return r


def saturation() -> list[dict]:
    """Raise the rate in steps until the gateway can't keep up."""
    steps = []
    for rate in SATURATION_RATES:
        steps.append(scenario("chat.js", rate, 10, {}, {}))
        s = steps[-1]
        s["kept_up"] = not s["failed"] and not s["dropped"] and s["latency_ms"]["p(99)"] < 100
        print(f"  {rate} req/s: kept_up={s['kept_up']} {s['latency_ms']}", flush=True)
        if not s["kept_up"]:
            break
    return steps


def failover_times(n: int = 30) -> dict:
    """How long one request takes when the first provider fails, one request at a time."""
    never_open = {"GATEWAY_BREAKER_FAILURE_THRESHOLD": "1000000"}
    cases = {
        "error_with_one_retry": (False, {**CHAOS, **never_open}),
        "circuit_open": (False, CHAOS),
        "stream_hangs_500ms_timeout": (
            True,
            {
                **CHAOS,
                **never_open,
                "GATEWAY_CHAOS_MODE": "hang",
                "GATEWAY_FIRST_TOKEN_TIMEOUT_S": "0.5",
                "GATEWAY_RETRIES_PER_PROVIDER": "0",
            },
        ),
    }
    results = {}
    for name, (stream, env) in cases.items():
        body = {"model": "auto", "stream": stream, "messages": [{"role": "user", "content": "x"}]}
        with gateway(**env), httpx.Client(base_url=BASE, headers=HEADERS, timeout=30) as c:
            for _ in range(10):  # warm up; also opens the circuit in the circuit_open case
                c.post("/v1/chat/completions", json=body)
            times = []
            for _ in range(n):
                t = time.perf_counter()
                r = c.post("/v1/chat/completions", json=body)
                times.append((time.perf_counter() - t) * 1000)
                assert r.status_code == 200 and r.headers["X-Gateway-Fallback"] == "true"
        results[name] = {
            "n": n,
            "median_ms": round(statistics.median(times), 1),
            "max_ms": round(max(times), 1),
        }
        print(f"  {name}: {results[name]}", flush=True)
    return results


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--quick", action="store_true", help="3 s per test, to try the script out")
    ap.add_argument("--out", type=Path, help="default: loadtest/results/<date>.json")
    args = ap.parse_args()
    for tool in ("redis-server", "k6", "taskset"):
        if not shutil.which(tool):
            sys.exit(f"{tool} is not installed")
    if os.cpu_count() < 3:
        sys.exit("needs at least 3 CPU cores: gateway, Redis and k6 each get their own")

    now = datetime.now(UTC)
    result = {
        "date": now.strftime("%Y-%m-%d"),
        "commit": out("git", "-C", str(ROOT), "rev-parse", "--short", "HEAD"),
        "uncommitted_changes": bool(out("git", "-C", str(ROOT), "status", "--porcelain", "-uno")),
        "machine": machine(),
        "scenarios": {},
    }
    with redis():
        for name, script, rate, seconds, k6_env, gw_env in SCENARIOS:
            seconds = 3 if args.quick else seconds
            r = scenario(script, rate, seconds, k6_env, gw_env)
            result["scenarios"][name] = r
            print(f"{name}: {r['failed']} of {r['requests']} failed, {r['latency_ms']}", flush=True)
        print("failover times", flush=True)
        result["failover"] = failover_times(5 if args.quick else 30)
        if not args.quick:
            print("saturation", flush=True)
            result["saturation"] = saturation()

    path = args.out or HERE / "results" / f"{result['date']}.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(result, indent=2) + "\n")
    print(f"saved {path}")


if __name__ == "__main__":
    main()
