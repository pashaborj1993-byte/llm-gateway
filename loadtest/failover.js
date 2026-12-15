// Failover test: the first provider in the chain fails, the backup must answer.
//
// Start the gateway with GATEWAY_PROVIDERS=chaos,mock and then:
//   k6 run -e RATE=500 loadtest/failover.js
//
// Every request must succeed (served by the backup), and the X-Gateway-* headers tell us
// how each one was served. With GATEWAY_CHAOS_FAIL_RATE=1 the circuit opens after a few
// failures and later requests skip the broken provider without calling it.
import http from "k6/http";
import { check } from "k6";
import { Counter, Trend } from "k6/metrics";

const BASE = __ENV.BASE_URL || "http://localhost:8080";
const KEY = __ENV.API_KEY || "gw-load-test-key";
const RATE = parseInt(__ENV.RATE || "500");

const servedByBackup = new Counter("served_by_backup");
const failoverLatency = new Trend("failover_request_duration", true);

export const options = {
  scenarios: {
    failover: {
      executor: "constant-arrival-rate",
      rate: RATE,
      timeUnit: "1s",
      duration: __ENV.DURATION || "30s",
      preAllocatedVUs: Math.max(50, RATE / 2),
      maxVUs: RATE * 2,
    },
  },
  thresholds: {
    http_req_failed: ["rate<0.001"],
    failover_request_duration: ["p(99)<1000"], // the "failover in under 1 s" target
  },
  summaryTrendStats: ["avg", "med", "p(95)", "p(99)", "max"],
};

const body = JSON.stringify({ model: "auto", messages: [{ role: "user", content: "hi" }] });
const params = {
  headers: { "Content-Type": "application/json", Authorization: `Bearer ${KEY}` },
};

export default function () {
  const res = http.post(`${BASE}/v1/chat/completions`, body, params);
  check(res, { "status is 200": (r) => r.status === 200 });
  if (res.headers["X-Gateway-Fallback"] === "true") {
    servedByBackup.add(1);
    failoverLatency.add(res.timings.duration);
  }
}
