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


def main(url: str) -> None:
    text = urllib.request.urlopen(url).read().decode()
    for fam in text_string_to_metric_families(text):
        if fam.name != "gateway_overhead_seconds":
            continue
        by_stream: dict[str, list[tuple[float, float]]] = {}
        for s in fam.samples:
            if s.name.endswith("_bucket"):
                by_stream.setdefault(s.labels["stream"], []).append(
                    (float(s.labels["le"]), s.value)
                )
        for stream, buckets in by_stream.items():
            buckets.sort()
            n = int(buckets[-1][1])
            qs = ", ".join(
                f"p{int(q * 100)}={quantile(q, buckets) * 1000:.2f} ms" for q in (0.5, 0.95, 0.99)
            )
            print(f"overhead stream={stream} n={n}: {qs}")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8080/metrics")
