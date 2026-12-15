import json

from tests.conftest import chat


async def test_healthz(client):
    r = await client.get("/healthz")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"


async def test_providers_listed(client):
    r = await client.get("/v1/providers")
    assert r.json() == {
        "providers": [{"name": "mock", "default_model": "mock-1", "circuit": "closed"}]
    }


async def test_chat_completion_shape(client):
    r = await client.post("/v1/chat/completions", json=chat("ping"))
    assert r.status_code == 200
    body = r.json()
    assert body["object"] == "chat.completion"
    assert body["id"].startswith("chatcmpl-")
    assert body["provider"] == "mock"
    assert body["choices"][0]["message"] == {
        "role": "assistant",
        "content": "[mock] You said: ping",
    }
    usage = body["usage"]
    assert usage["total_tokens"] == usage["prompt_tokens"] + usage["completion_tokens"] > 0


async def test_streaming_is_openai_sse(client):
    async with client.stream(
        "POST", "/v1/chat/completions", json=chat("one two", stream=True)
    ) as r:
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/event-stream")
        lines = [ln async for ln in r.aiter_lines() if ln.startswith("data: ")]

    assert lines[-1] == "data: [DONE]"
    events = [json.loads(ln[6:]) for ln in lines[:-1]]
    text = "".join(e["choices"][0]["delta"].get("content", "") for e in events)
    assert text == "[mock] You said: one two"
    assert events[-1]["choices"][0]["finish_reason"] == "stop"
    assert events[-1]["usage"]["total_tokens"] > 0
    assert len({e["id"] for e in events}) == 1


async def test_validation_error_uses_openai_error_shape(client):
    r = await client.post("/v1/chat/completions", json={"model": "x", "messages": []})
    assert r.status_code == 400
    assert r.json()["error"]["type"] == "invalid_request_error"


async def test_bad_role_rejected(client):
    bad = {"model": "x", "messages": [{"role": "wizard", "content": "hi"}]}
    r = await client.post("/v1/chat/completions", json=bad)
    assert r.status_code == 400
