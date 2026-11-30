/**
 * The only file that knows URLs.
 *
 * Every tab asks for data by *route name* ("sensors", "actuatorSet") and gets
 * the same document shape whether the page runs on the Pi (live) or as the
 * static demo. The route table below says, per name, where the live API
 * answers and what the demo uses instead:
 *
 *   demo: "data/x.json"   a file written by the demo export
 *   demo: someFunction    computed in the browser (replay, simulation)
 *   demo: null            not available in the demo: the control is greyed out
 *
 * The demo half arrives with build step 10; until then every demo source is
 * null and only the live half is used.
 *
 * All URLs are relative, because the page may be served at /, at /app/, or
 * under a sub-path on GitHub Pages.
 */
import { MODE } from "./mode.js";

export { MODE };

/** @typedef {{live: string, method?: string, demo: (string|Function|null)}} Route */

/** @type {Object<string, Route>} */
const ROUTES = {
  capabilities:      { live: "api/capabilities",               demo: "data/capabilities.json" },
  config:            { live: "api/config",                     demo: "data/config.json" },
  series:            { live: "api/series",                     demo: null },
  sensors:           { live: "api/sensors",                    demo: null },
  actuators:         { live: "api/actuators",                  demo: null },
  actuatorSet:       { live: "api/actuators/set",              method: "POST", demo: null },
  automations:       { live: "api/automations",                demo: null },
  automationToggle:  { live: "api/automations/{id}/toggle",    method: "POST", demo: null },
  automationRun:     { live: "api/automations/{id}/run",       method: "POST", demo: null },
  automationMove:    { live: "api/automations/{id}/move",      method: "POST", demo: null },
  automationCatalog: { live: "api/automations/catalog",        demo: null },
  automationPreview: { live: "api/automations/preview",        method: "POST", demo: null },
  automationCreate:  { live: "api/automations",                method: "POST", demo: null },
  automationUpdate:  { live: "api/automations/{id}",           method: "PUT", demo: null },
  automationDelete:  { live: "api/automations/{id}",           method: "DELETE", demo: null },
  system:            { live: "api/system",                     demo: null },
  systemUpdate:      { live: "api/system/update",              method: "POST", demo: null },
};

/** An API answer that was not ok. `feature` is set for a 503 "not available". */
export class ApiError extends Error {
  constructor(message, { status = 0, feature = null, body = null } = {}) {
    super(message);
    this.status = status;
    this.feature = feature;
    this.body = body;
  }
}

/** True when the route can be used in this deployment at all. */
export function routeAvailable(name) {
  const route = ROUTES[name];
  if (!route) return false;
  return MODE === "live" || route.demo !== null;
}

/** Fill "{id}" placeholders from params; the rest become the query string. */
function buildUrl(template, params, withQuery) {
  const rest = { ...(params || {}) };
  const path = template.replace(/\{(\w+)\}/g, (_, key) => {
    const value = rest[key];
    delete rest[key];
    return encodeURIComponent(value);
  });
  if (!withQuery) return path;
  const query = new URLSearchParams();
  for (const [key, value] of Object.entries(rest)) {
    if (value !== undefined && value !== null && value !== "") query.set(key, value);
  }
  const text = query.toString();
  return text ? `${path}?${text}` : path;
}

async function send(name, { params, body } = {}) {
  const route = ROUTES[name];
  if (!route) throw new ApiError(`unknown route ${name}`);

  if (MODE !== "live") {
    if (route.demo === null) {
      throw new ApiError("not available in the demo", { status: 503, feature: "demo" });
    }
    if (typeof route.demo === "function") return route.demo(params || {}, body);
    return fetchJson(route.demo, {});
  }

  const method = route.method || "GET";
  const init = { method, headers: {} };
  if (body !== undefined && method !== "GET") {
    init.headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(body);
  }
  return fetchJson(buildUrl(route.live, params, method === "GET"), init);
}

async function fetchJson(url, init) {
  let response;
  try {
    response = await fetch(url, init);
  } catch (e) {
    throw new ApiError("the Pi is not reachable", { status: 0 });
  }
  let data = null;
  try {
    data = await response.json();
  } catch (e) {
    data = null;
  }
  if (!response.ok || (data && data.ok === false)) {
    const message = (data && data.error) || `HTTP ${response.status}`;
    const error = new ApiError(message, {
      status: response.status,
      feature: data && data.feature,
      body: data,
    });
    if (response.status === 503 && error.feature) markUnavailable(error.feature);
    throw error;
  }
  return data;
}

/**
 * Read a route.
 * @param {string} name route name from the table above
 * @param {Object} [params] query parameters and {placeholders}
 */
export function get(name, params) {
  return send(name, { params });
}

/**
 * Change something. The HTTP method comes from the route table.
 * @param {string} name
 * @param {Object} [body] sent as JSON
 * @param {Object} [params] {placeholders}, e.g. {id: "auto_1"}
 */
export function post(name, body, params) {
  return send(name, { params, body: body === undefined ? {} : body });
}

/* ------------------------------------------------------------------ *
 *  Capabilities                                                       *
 * ------------------------------------------------------------------ */
let capabilities = { mode: MODE, features: {}, reasons: {} };
const listeners = new Set();

/** The last known capabilities document. */
export function currentCapabilities() {
  return capabilities;
}

/** Call fn(capabilities) whenever they change. Returns an unsubscribe function. */
export function onCapabilities(fn) {
  listeners.add(fn);
  return () => listeners.delete(fn);
}

function publish(next) {
  const changed = JSON.stringify(next) !== JSON.stringify(capabilities);
  capabilities = next;
  if (changed) listeners.forEach((fn) => fn(capabilities));
}

/** Fetch the capabilities again (live: api/capabilities). */
export async function refreshCapabilities() {
  try {
    const data = await get("capabilities");
    publish({ mode: data.mode, features: data.features || {}, reasons: data.reasons || {} });
  } catch (e) {
    // The Pi is gone: everything that needs it is unavailable.
    const features = {};
    for (const key of Object.keys(capabilities.features)) features[key] = false;
    publish({ ...capabilities, features, unreachable: true });
  }
  return capabilities;
}

function markUnavailable(feature) {
  if (capabilities.features[feature] === false) return;
  publish({ ...capabilities, features: { ...capabilities.features, [feature]: false } });
}

/** The sentence to show when a feature (or the demo) is the reason something is off. */
export function featureReason(feature) {
  if (MODE !== "live" || feature === "demo") return "not available in the demo";
  if (capabilities.unreachable) return "the Pi is not reachable";
  return (capabilities.reasons && capabilities.reasons[feature]) || `${feature} is not available`;
}

/**
 * Can a control that calls `route` and needs `feature` be used right now?
 *
 * In the demo only the route matters (a simulated route works although every
 * feature is false); live, the feature has to be up. Unknown features count
 * as working, so a control is never greyed out by a missing capability entry.
 *
 * @param {string|null} route  route name, or null
 * @param {string|null} feature  capability name, or null
 * @returns {{ok: boolean, reason: string}}
 */
export function usable(route, feature) {
  if (route && !routeAvailable(route)) return { ok: false, reason: featureReason("demo") };
  if (MODE === "live" && feature && capabilities.features[feature] === false) {
    return { ok: false, reason: featureReason(feature) };
  }
  return { ok: true, reason: "" };
}
