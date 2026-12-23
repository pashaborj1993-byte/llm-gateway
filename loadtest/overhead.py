"""Read gateway_overhead_seconds from /metrics and print p50/p95/p99 (approximate, from
histogram buckets, the same way Prometheus's histogram_quantile does).

    python loadtest/overhead.py http://localhost:8080/metrics
"""

import sys
import urllib.request

from prometheus_client.parser import text_string_to_metric_families


def quantile(q: float, buckets: list[tuple[float, float]]) -> float:
    total = buckets[-1][1]
    rank = q * total
    prev_le, prev_count = 0.0, 0.0
    for le, count in buckets:
        if count >= rank:
            if le == float("inf"):
                return prev_le
            span = count - prev_count
            frac = (rank - prev_count) / span if span else 0
            return prev_le + (le - prev_le) * frac
        prev_le, prev_count = le, count
    return prev_le


def read_overhead(url: str) -> dict[str, float]:
    """p50, p95 and p99 of the gateway's own time in ms, over all requests so far."""
    text = urllib.request.urlopen(url).read().decode()
    totals: dict[float, float] = {}
    for fam in text_string_to_metric_families(text):
        for s in fam.samples:
            if s.name == "gateway_overhead_seconds_bucket":
                le = float(s.labels["le"])
                totals[le] = totals.get(le, 0) + s.value
    buckets = sorted(totals.items())
    return {f"p{int(q * 100)}": round(quantile(q, buckets) * 1000, 2) for q in (0.5, 0.95, 0.99)}


if __name__ == "__main__":
    print(read_overhead(sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8080/metrics"))
