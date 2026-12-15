import httpx
from prometheus_client.parser import text_string_to_metric_families

from gateway.config import Settings
from gateway.main import create_app
from tests.conftest import chat
from tests.fakes import ScriptedProvider


def samples(text: str) -> dict[tuple[str, frozenset], float]:
    out = {}
    for fam in text_string_to_metric_families(text):
        for s in fam.samples:
            out[(s.name, frozenset(s.labels.items()))] = s.value
    return out


def value(m: dict, name: str, **labels) -> float:
    return m.get((name, frozenset(labels.items())), 0.0)


async def test_metrics_cover_requests_attempts_fallbacks_and_circuits():
    a = ScriptedProvider("a", ["error"] * 10)
    b = ScriptedProvider("b")
    s = Settings(
        _env_file=None, retries_per_provider=0, retry_backoff_ms=1, breaker_failure_threshold=2
    )
    app = create_app(s, providers=[a, b])
    async with app.router.lifespan_context(app):
        c = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")
        for _ in range(3):
            assert (await c.post("/v1/chat/completions", json=chat())).status_code == 200
        r = await c.get("/metrics")

    assert r.status_code == 200
    m = samples(r.text)
    assert (
        value(
            m,
            "gateway_requests_total",
            team="anonymous",
            provider="b",
            status="200",
            stream="false",
        )
        == 3
    )
    assert value(m, "gateway_provider_attempts_total", provider="a", outcome="error") == 2
    assert (
        value(m, "gateway_provider_attempts_total", provider="a", outcome="skipped_open_circuit")
        == 1
    )
    assert value(m, "gateway_fallbacks_total", served_by="b") == 3
    assert value(m, "gateway_circuit_state", provider="a") == 2
    assert value(m, "gateway_circuit_state", provider="b") == 0
    assert value(m, "gateway_overhead_seconds_count", stream="false") == 3
    assert value(m, "gateway_tokens_total", team="anonymous", provider="b", kind="prompt") > 0


async def test_attempt_spans_are_emitted():
    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    from gateway import router as router_mod
    from gateway.router import Router
    from gateway.schemas import ChatCompletionRequest

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    old = router_mod.tracer
    router_mod.tracer = provider.get_tracer("test")
    try:
        r = Router(
            [ScriptedProvider("a", ["error"]), ScriptedProvider("b")],
            Settings(_env_file=None, retries_per_provider=0),
        )
        req = ChatCompletionRequest(model="auto", messages=[{"role": "user", "content": "x"}])
        await r.complete(req)
    finally:
        router_mod.tracer = old
    spans = exporter.get_finished_spans()
    assert [(s.attributes["llm.provider"], s.attributes["llm.outcome"]) for s in spans] == [
        ("a", "error"),
        ("b", "ok"),
    ]
    assert spans[0].status.status_code == trace.StatusCode.ERROR
