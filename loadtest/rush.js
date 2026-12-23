// The election-season rush: 200 hold requests a second of up to 20 breaks each,
// 100 avails reads a second and 5 preemptions a second, for 40 seconds. One
// hold in ten is confirmed, the others are released, so breaks don't just fill.
import { data, get, post, sample, summary, trend, watch } from "./lib.js";

const duration = __ENV.DURATION || "40s";
const rate = (per_second, vus) => ({
  executor: "constant-arrival-rate",
  rate: per_second,
  timeUnit: "1s",
  duration,
  preAllocatedVUs: vus,
  maxVUs: vus * 4,
});

export const options = {
  scenarios: {
    holds: { ...rate(Number(__ENV.HOLDS || 200), 150), exec: "hold" },
    avails: { ...rate(Number(__ENV.AVAILS || 100), 50), exec: "avails" },
    preemptions: { ...rate(5, 10), exec: "preempt" },
  },
  summaryTrendStats: trend,
  thresholds: watch(["hold", "confirm", "release", "avails", "preempt"], {
    hold: [
      "ok", "break_full", "separation_conflict", "lock_timeout",
      "dependency_unavailable", "request_timeout", "deadlock", "internal_error",
      "no_response",
    ],
    confirm: ["ok"],
    release: ["ok"],
    preempt: ["ok", "preemption_not_possible", "lock_timeout"],
  }),
};

const pick = (list) => list[Math.floor(Math.random() * list.length)];

export function hold() {
  const breaks = sample(data.breaks, 1 + Math.floor(Math.random() * 20));
  const placed = post("hold", "/holds", {
    order_line_id: pick(data.lines),
    spots: breaks.map((break_id) => ({ break_id })),
  });
  if (placed.status !== 201) return;
  const end = Math.random() < 0.1 ? "confirm" : "release";
  post(end, `/holds/${placed.json("id")}/${end}`);
}

export function avails() {
  const [from, to] = pick(data.ranges);
  get("avails", `/avails?daypart_id=${data.daypart}&from=${from}&to=${to}`);
}

export function preempt() {
  post("preempt", "/preemptions", {
    order_line_id: pick(data.strong_lines),
    break_ids: sample(data.breaks, 2),
  });
}

export const handleSummary = summary;
