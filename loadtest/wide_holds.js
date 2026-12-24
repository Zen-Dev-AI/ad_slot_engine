// 100 clients each hold the same 100 breaks, in their own random order. The
// breaks have room for everyone, so this measures the lock queue alone.
import { data, post, sample, summary, trend, watch } from "./lib.js";

export const options = {
  scenarios: {
    wide: { executor: "per-vu-iterations", vus: 100, iterations: 5, maxDuration: "90s" },
  },
  summaryTrendStats: trend,
  thresholds: watch(["hold", "release"], {
    hold: ["ok", "lock_timeout", "deadlock", "dependency_unavailable", "internal_error"],
    release: ["ok", "lock_timeout", "deadlock", "dependency_unavailable"],
  }),
};

export default function () {
  const placed = post("hold", "/holds", {
    order_line_id: data.lines[__VU - 1],
    spots: sample(data.breaks, 100).map((break_id) => ({ break_id })),
  });
  if (placed.status === 201) {
    post("release", `/holds/${placed.json("id")}/release`);
  }
}

export const handleSummary = summary;
