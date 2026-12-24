// Both demo pages: talking to the API and building elements.
export const $ = (id) => document.getElementById(id);
const API = "/v1/booking";
// Development keys, made by `just seed`. They exist nowhere else.
const KEYS = { ae: "dev-ae-key", traffic: "dev-traffic-key" };

export const REFUSED = {
  break_full: "the break is full",
  separation_conflict: "a competitor is already in this break",
  preemption_not_possible: "nothing in this break can be bumped for it",
  break_aired: "the break has already aired",
  hold_expired: "the hold has expired",
  invalid_state: "it has changed in the meantime",
  offer_exists: "there is already an offer",
  lock_timeout: "too many buyers at once, try again",
  dependency_unavailable: "the database didn't answer, try again",
};

export function h(tag, props = {}, ...children) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) {
    if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "style") el.style.cssText = v;
    else if (v === true) el.setAttribute(k, "");
    else if (v !== false && v != null) el.setAttribute(k, v);
  }
  el.append(...children.filter((c) => c != null && c !== false));
  return el;
}

export class Refusal extends Error {
  constructor(status, body) {
    super(body.detail || `HTTP ${status}`);
    this.code = body.code;
    this.blockedBy = body.blocked_by ?? [];
  }
}

export async function call(method, path, { body, role = "ae", key } = {}) {
  const headers = { Authorization: `Bearer ${KEYS[role]}` };
  if (method === "POST") {
    headers["Idempotency-Key"] = key || crypto.randomUUID();
    if (body) headers["Content-Type"] = "application/json";
  }
  const response = await fetch(path, { method, headers, body: body && JSON.stringify(body) });
  const answer = await response.json().catch(() => ({}));
  if (!response.ok) throw new Refusal(response.status, answer);
  return answer;
}
export const get = (path) => call("GET", API + path);
export const post = (path, options) => call("POST", API + path, options);

export const money = (cents) => `$${(cents / 100).toLocaleString("en-US")}`;
export const titled = (code) => code.toLowerCase().replaceAll("_", " ").replace(/^./, (c) => c.toUpperCase());

/** The seeded lists every page starts from. */
export async function reference() {
  const [stations, dayparts, classes, categories, advertisers] = await Promise.all(
    ["/stations", "/dayparts", "/classes-of-time", "/product-categories", "/advertisers"].map(get));
  return { stations, dayparts, classes, categories, advertisers };
}
