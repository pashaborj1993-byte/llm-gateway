// Throughput and latency test for one gateway instance.
//
//   k6 run -e RATE=1000 -e DURATION=60s loadtest/chat.js
//
// Sends a constant arrival rate (requests per second, independent of how fast the gateway
// answers), so a slow gateway shows up as latency and dropped iterations, not as a
// politely lower request rate.
import http from "k6/http";
import { check } from "k6";

const BASE = __ENV.BASE_URL || "http://localhost:8080";
const KEY = __ENV.API_KEY || "gw-load-test-key";
const RATE = parseInt(__ENV.RATE || "1000");
const DURATION = __ENV.DURATION || "60s";
const STREAM = (__ENV.STREAM || "false") === "true";

export const options = {
  discardResponseBodies: false,
  scenarios: {
    chat: {
      executor: "constant-arrival-rate",
      rate: RATE,
      timeUnit: "1s",
      duration: DURATION,
      preAllocatedVUs: Math.max(50, RATE / 2),
      maxVUs: RATE * 2,
    },
  },
  thresholds: {
    http_req_failed: ["rate<0.001"],
    http_req_duration: ["p(99)<100"],
    dropped_iterations: ["count<10"],
  },
  summaryTrendStats: ["avg", "med", "p(90)", "p(95)", "p(99)", "max"],
};

const body = JSON.stringify({
  model: "auto",
  stream: STREAM,
  messages: [
    { role: "system", content: "You are a helpful assistant." },
    { role: "user", content: "Summarise the benefits of an LLM gateway in one sentence." },
  ],
});

const params = {
  headers: { "Content-Type": "application/json", Authorization: `Bearer ${KEY}` },
};

export default function () {
  const res = http.post(`${BASE}/v1/chat/completions`, body, params);
  check(res, { "status is 200": (r) => r.status === 200 });
}
