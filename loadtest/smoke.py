"""Check a running gateway end to end, in about a second. No provider keys needed.

    docker compose up -d --build gateway redis
    python loadtest/smoke.py http://localhost:8080

Uses only the standard library, so it runs anywhere Python does. Expects the mock provider
and teams.example.yaml, which is what docker compose starts by default.
"""

import json
import sys
import time
import urllib.error
import urllib.request

KEY = "gw-demo-key-change-me"
CHAT = {"model": "auto", "messages": [{"role": "user", "content": "smoke test"}]}


def call(url: str, body: dict | None = None, key: str | None = None, **headers: str):
    h = {"Content-Type": "application/json", **headers}
    if key:
        h["Authorization"] = f"Bearer {key}"
    data = json.dumps(body).encode() if body is not None else None
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data, h), timeout=10) as r:
            return r.status, r.headers, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.headers, e.read().decode()


def main(base: str) -> int:
    chat_url = f"{base}/v1/chat/completions"
    failed = 0

    def check(name: str, ok: bool, detail: object = "") -> None:
        nonlocal failed
        failed += not ok
        print(f"{'ok  ' if ok else 'FAIL'} {name}{'' if ok else f'  ->  {detail}'}")

    status, _, text = call(f"{base}/healthz")
    check("alive", status == 200, text)
    status, _, text = call(f"{base}/readyz")
    check("ready, Redis reachable", status == 200 and json.loads(text)["redis"] == "ok", text)

    status, _, text = call(chat_url, CHAT)
    check("no key is refused with 401", status == 401, text)

    status, headers, text = call(chat_url, CHAT, KEY, **{"X-Request-ID": "smoke-1"})
    check("chat answers", status == 200 and "smoke test" in text, text)
    check("request id is echoed", headers["X-Request-ID"] == "smoke-1", headers)
    check("rate limit headers are present", "X-RateLimit-Remaining-Requests" in headers, headers)

    status, _, text = call(chat_url, {**CHAT, "stream": True}, KEY)
    check("stream finishes", status == 200 and text.rstrip().endswith("data: [DONE]"), text)

    status, _, text = call(chat_url, {"model": "auto", "messages": []}, KEY)
    check("bad request is a 400", status == 400, text)

    for _ in range(20):  # spend is written just after the answer is sent
        status, _, text = call(f"{base}/v1/usage", key=KEY)
        spent = json.loads(text).get("spent_usd_this_month", 0)
        if spent:
            break
        time.sleep(0.05)
    check("spend was recorded", status == 200 and spent > 0, text)

    status, _, text = call(f"{base}/metrics")
    check("metrics count the requests", 'gateway_requests_total{provider="mock"' in text)

    print("all checks passed" if not failed else f"{failed} checks failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main((sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8080").rstrip("/")))
