// 100 clients want the same break at the same moment. Ten breaks, one after
// another. Each has room for exactly 4 spots.
import { sleep } from "k6";
import { data, post, summary, trend, watch } from "./lib.js";

const ROUND_MS = 3000;

export const options = {
  scenarios: {
    hot: { executor: "per-vu-iterations", vus: 100, iterations: data.breaks.length },
  },
  summaryTrendStats: trend,
  thresholds: {
    ...watch(["hold"], { hold: ["ok", "break_full", "lock_timeout"] }),
    "http_req_failed": ["rate==0"],
  },
};

export const setup = () => ({ start: Date.now() + 2000 });

export default function ({ start }) {
  const wait = start + __ITER * ROUND_MS - Date.now();
  if (wait > 0) sleep(wait / 1000);
  post("hold", "/holds", {
    order_line_id: data.lines[__VU - 1],
    spots: [{ break_id: data.breaks[__ITER] }],
  });
}

export const handleSummary = summary;
