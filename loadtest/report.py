"""Turn the newest file in loadtest/results/ into the numbers shown in README.md.

    python loadtest/report.py           # print them
    python loadtest/report.py --write   # update README.md

The performance numbers in the README come from here and nowhere else, and a test
(tests/test_readme.py) fails if the README and the results file disagree.
"""

import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).parent
README = HERE.parent / "README.md"

ROWS = [
    ("instant", "Instant provider, run 1"),
    ("instant_run_2", "Instant provider, run 2"),
    ("instant_run_3", "Instant provider, run 3"),
    ("slow_provider", "Provider takes 200 ms"),
    ("streaming", "Streaming, provider takes 200 ms"),
    ("provider_down", "First provider down"),
    ("provider_flaky", "First provider fails 30% of requests"),
]
FAILOVER_ROWS = [
    ("error_with_one_retry", "Provider returns 503 (with 1 retry)"),
    ("circuit_open", "Circuit already open, so no call is made"),
    ("stream_hangs_500ms_timeout", "Stream hangs, `GATEWAY_FIRST_TOKEN_TIMEOUT_S=0.5`"),
]


def newest() -> Path:
    return max((HERE / "results").glob("*.json"))


def ms(x: float) -> str:
    return f"{x:.1f}" if x < 10 else f"{x:.0f}"


def sustained(r: dict) -> int | None:
    """The highest tested rate the gateway kept up with."""
    ok = [s["target_rps"] for s in r["saturation"] if s["kept_up"]]
    return max(ok) if ok else None


def headline(r: dict) -> str:
    runs = [v for k, v in r["scenarios"].items() if k.startswith("instant")]
    down = r["scenarios"]["provider_down"]
    p50 = max(x["overhead_ms"]["p50"] for x in runs)
    p99 = max(x["overhead_ms"]["p99"] for x in runs)
    failed, total = sum(x["failed"] for x in runs), sum(x["requests"] for x in runs)
    return (
        f"- **Measured.** At {runs[0]['target_rps']:,} requests a second on one CPU core, the "
        f"gateway adds {ms(p50)} ms at the median and {ms(p99)} ms at p99 (worst of "
        f"{len(runs)} runs), with {failed} of {total:,} requests failed. With the first provider "
        f"down, {down['failed']} of {down['requests']:,} failed. "
        f"[Method and raw results](#performance)."
    )


def performance(r: dict) -> str:
    m = r["machine"]
    lines = [
        f"Measured on {r['date']} at commit `{r['commit']}`, on a {m['cores']}-core cloud VM "
        f"({m['cpu']}, {m['os']}, Python {m['python']}, Redis {m['redis']}, k6 {m['k6']}). "
        f"Raw results: [`loadtest/results/{newest().name}`](loadtest/results/{newest().name}).",
        "",
        "| Test | Requests/s | Failed | Client latency p50 / p99 | Gateway overhead p50 / p99 |",
        "|---|---|---|---|---|",
    ]
    for key, label in ROWS:
        s = r["scenarios"][key]
        lat, over = s["latency_ms"], s["overhead_ms"]
        # The slowest bucket of the histogram ends at 100 ms, so anything above reads as 100.
        p99 = "over 100" if over["p99"] >= 100 else ms(over["p99"])
        dropped = f", {s['dropped']} not sent" if s["dropped"] else ""
        lines.append(
            f"| {label} | {s['target_rps']:,} | {s['failed']} of {s['requests']:,}{dropped} "
            f"| {ms(lat['med'])} / {ms(lat['p(99)'])} ms | {ms(over['p50'])} / {p99} ms |"
        )
    top, last = sustained(r), r["saturation"][-1]
    if top and not last["kept_up"]:
        limit = f"**Limit of one core:** it kept up with {top:,} requests a second and fell "
        limit += f"behind at {last['target_rps']:,}"
    elif top:
        limit = f"**Limit of one core:** not reached; {top:,} requests a second was the last step"
    else:
        limit = f"**Limit of one core:** below {last['target_rps']:,} requests a second"
    lines += [
        "",
        f"{limit}. Keeping up means no failed or unsent requests and a client p99 under 100 ms.",
    ]
    return "\n".join(lines)


def failover(r: dict) -> str:
    lines = ["| Failure | Median | Slowest |", "|---|---|---|"]
    for key, label in FAILOVER_ROWS:
        f = r["failover"][key]
        lines.append(f"| {label} | {ms(f['median_ms'])} ms | {ms(f['max_ms'])} ms |")
    n = r["failover"][FAILOVER_ROWS[0][0]]["n"]
    return "\n".join([*lines, "", f"One request at a time, {n} requests per row."])


def render(readme: str, r: dict) -> str:
    for name, block in (
        ("headline", headline),
        ("performance", performance),
        ("failover", failover),
    ):
        start, end = f"<!-- loadtest:{name} -->", f"<!-- /loadtest:{name} -->"
        pattern = re.compile(re.escape(start) + ".*?" + re.escape(end), re.S)
        assert pattern.search(readme), f"README.md has no {start} block"
        text = f"{start}\n{block(r)}\n{end}"
        readme = pattern.sub(lambda _, text=text: text, readme)
    return readme


if __name__ == "__main__":
    results = json.loads(newest().read_text())
    if "--write" in sys.argv:
        README.write_text(render(README.read_text(), results))
        print(f"README.md updated from {newest().name}")
    else:
        print(headline(results), performance(results), failover(results), sep="\n\n")
