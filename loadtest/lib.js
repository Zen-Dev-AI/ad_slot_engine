// Shared by the scenarios. The data file is written by loadtest/run.py.
import http from "k6/http";
import { Counter } from "k6/metrics";

export const data = JSON.parse(open("./.data/scenario.json"));
const BASE = `${__ENV.API || "http://127.0.0.1:8011"}/v1/booking`;

export const outcomes = new Counter("outcomes");
// A refusal is a normal answer. Only 5xx and network errors are failures.
http.setResponseCallback(http.expectedStatuses({ min: 200, max: 499 }));

let sequence = 0;

export function post(name, path, body, role = "ae") {
  sequence += 1;
  const response = http.post(`${BASE}${path}`, JSON.stringify(body || {}), {
    headers: {
      Authorization: `Bearer dev-${role}-key`,
      "Content-Type": "application/json",
      "Idempotency-Key": `${data.run}-${__VU}-${sequence}`,
    },
    tags: { name },
  });
  outcomes.add(1, { op: name, outcome: outcomeOf(response) });
  return response;
}

export function get(name, path) {
  return http.get(`${BASE}${path}`, {
    headers: { Authorization: "Bearer dev-ae-key" },
    tags: { name },
  });
}

function outcomeOf(response) {
  if (response.status >= 200 && response.status < 300) return "ok";
  if (response.status === 0) return "no_response";
  return response.json("code") || String(response.status);
}

export function sample(list, count) {
  const picked = new Set();
  while (picked.size < count) {
    picked.add(list[Math.floor(Math.random() * list.length)]);
  }
  return [...picked];
}

// Never expected, so always reported when they happen.
const FAILURES = [
  "internal_error",
  "request_timeout",
  "statement_timeout",
  "lock_timeout",
  "deadlock",
  "dependency_unavailable",
  "no_response",
];

// k6 only reports a tag on its own if a threshold names it.
export function watch(names, ops) {
  const thresholds = {};
  for (const name of names) {
    thresholds[`http_req_duration{name:${name}}`] = ["max>=0"];
  }
  for (const [op, codes] of Object.entries(ops)) {
    for (const code of new Set([...codes, ...FAILURES])) {
      thresholds[`outcomes{op:${op},outcome:${code}}`] = ["count>=0"];
    }
  }
  return thresholds;
}

export const trend = ["min", "med", "p(95)", "p(99)", "max", "count"];

export function summary(result) {
  const lines = {};
  for (const [name, metric] of Object.entries(result.metrics)) {
    if (/^(http_req_duration|outcomes|http_req_failed|dropped)/.test(name)) {
      lines[name] = metric.values;
    }
  }
  return { [`${__ENV.OUT}`]: JSON.stringify(lines, null, 2) + "\n" };
}
