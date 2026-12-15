"""Prometheus metrics.

Labels are kept to bounded sets (team ids from config, provider names, outcomes), never
model names or user input, so the number of time series can't explode.
"""

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram

# Buckets tuned for "how much time does the gateway itself add": mostly sub-10 ms.
OVERHEAD_BUCKETS = (0.0005, 0.001, 0.0025, 0.005, 0.0075, 0.01, 0.015, 0.02, 0.03, 0.05, 0.1)
LATENCY_BUCKETS = (0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10, 20, 30, 60)

CIRCUIT_VALUE = {"closed": 0, "half_open": 1, "open": 2}


class Metrics:
    def __init__(self, registry: CollectorRegistry | None = None) -> None:
        self.registry = registry or CollectorRegistry()
        r = self.registry
        self.requests = Counter(
            "gateway_requests",
            "Chat completion requests, by outcome",
            ["team", "provider", "status", "stream"],
            registry=r,
        )
        self.latency = Histogram(
            "gateway_request_duration_seconds",
            "Total request time as seen by the client (until headers for streams)",
            ["provider", "stream"],
            buckets=LATENCY_BUCKETS,
            registry=r,
        )
        self.overhead = Histogram(
            "gateway_overhead_seconds",
            "Time the gateway adds: total time minus time spent waiting on providers",
            ["stream"],
            buckets=OVERHEAD_BUCKETS,
            registry=r,
        )
        self.ttft = Histogram(
            "gateway_time_to_first_token_seconds",
            "Streaming: time until the first token, including any failover",
            ["provider"],
            buckets=LATENCY_BUCKETS,
            registry=r,
        )
        self.attempts = Counter(
            "gateway_provider_attempts",
            "Calls to providers, by outcome (ok, error, timeout, skipped_open_circuit, rejected)",
            ["provider", "outcome"],
            registry=r,
        )
        self.fallbacks = Counter(
            "gateway_fallbacks",
            "Requests served by a provider other than the first one tried",
            ["served_by"],
            registry=r,
        )
        self.circuit = Gauge(
            "gateway_circuit_state",
            "Circuit breaker state per provider: 0 closed, 1 half open, 2 open",
            ["provider"],
            registry=r,
        )
        self.tokens = Counter(
            "gateway_tokens", "LLM tokens used", ["team", "provider", "kind"], registry=r
        )
        self.cost = Counter("gateway_cost_usd", "Spend in US dollars", ["team"], registry=r)
        self.limited = Counter(
            "gateway_rate_limited",
            "Requests refused by a limit (requests, tokens, budget, unavailable)",
            ["team", "reason"],
            registry=r,
        )
        self.limiter_degraded = Counter(
            "gateway_limiter_degraded",
            "Requests let through without a limit check because Redis was unavailable",
            registry=r,
        )
