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
 * The demo's functions live in js/demo/adapters.js (replay of the exported
 * data, commands no device answers, edits kept in this browser). They are imported
 * only when the page runs as the demo, so the live page never loads them.
 *
 * All URLs are relative, because the page is served at / on the Pi and
 * under a sub-path on GitHub Pages.
 */
import { MODE } from "./mode.js";

export { MODE };

/** @typedef {{live: string, method?: string, demo: (string|Function|null)}} Route */

/** A demo source computed in the browser: the function of that name in js/demo/adapters.js. */
const adapter = (name) => async (params, body) => {
  const adapters = await import("./demo/adapters.js");
  return adapters[name](params || {}, body);
};

/** @type {Object<string, Route>} */
const ROUTES = {
  capabilities:      { live: "api/capabilities",               demo: "data/capabilities.json" },
  config:            { live: "api/config",                     demo: "data/config.json" },
  series:            { live: "api/series",                     demo: adapter("series") },
  sensors:           { live: "api/sensors",                    demo: adapter("sensors") },
  actuators:         { live: "api/actuators",                  demo: adapter("actuators") },
  actuatorSet:       { live: "api/actuators/set",              method: "POST", demo: adapter("actuatorSet") },
  actuatorFirmware:  { live: "api/actuators/firmware",         method: "POST", demo: null },
  automations:       { live: "api/automations",                demo: adapter("automations") },
  automationToggle:  { live: "api/automations/{id}/toggle",    method: "POST", demo: adapter("automationToggle") },
  automationRun:     { live: "api/automations/{id}/run",       method: "POST", demo: adapter("automationRun") },
  automationMove:    { live: "api/automations/{id}/move",      method: "POST", demo: adapter("automationMove") },
  automationCatalog: { live: "api/automations/catalog",        demo: "data/catalog.json" },
  automationPreview: { live: "api/automations/preview",        method: "POST", demo: adapter("automationPreview") },
  automationCreate:  { live: "api/automations",                method: "POST", demo: adapter("automationCreate") },
  automationUpdate:  { live: "api/automations/{id}",           method: "PUT", demo: adapter("automationUpdate") },
  automationDelete:  { live: "api/automations/{id}",           method: "DELETE", demo: adapter("automationDelete") },
  modes:             { live: "api/modes",                      demo: adapter("modes") },
  modeSet:           { live: "api/modes/{group}/set",          method: "POST", demo: adapter("modeSet") },
  modeGroupCreate:   { live: "api/modes",                      method: "POST", demo: adapter("modeGroupCreate") },
  modeGroupUpdate:   { live: "api/modes/{group}",              method: "PUT", demo: adapter("modeGroupUpdate") },
  modeGroupDelete:   { live: "api/modes/{group}",              method: "DELETE", demo: adapter("modeGroupDelete") },
  modeSave:          { live: "api/modes/{group}/modes",        method: "POST", demo: adapter("modeSave") },
  modeUpdate:        { live: "api/modes/{group}/modes/{mode}", method: "PUT", demo: adapter("modeUpdate") },
  modeDelete:        { live: "api/modes/{group}/modes/{mode}", method: "DELETE", demo: adapter("modeDelete") },
  modeMove:          { live: "api/modes/{group}/modes/{mode}/move", method: "POST", demo: adapter("modeMove") },
  // Data and Models tabs (designs/model-design.md). Every change needs the
  // server; in the demo, Activate / Deactivate is a local switch.
  modelExclusions:       { live: "api/models/exclusions",              demo: "data/models/exclusions.json" },
  modelExclusionAdd:     { live: "api/models/exclusions",              method: "POST", demo: null },
  modelExclusionUpdate:  { live: "api/models/exclusions/{id}",         method: "PUT", demo: null },
  modelExclusionDelete:  { live: "api/models/exclusions/{id}",         method: "DELETE", demo: null },
  modelDatasets:         { live: "api/models/datasets",                demo: "data/models/datasets.json" },
  modelDataset:          { live: "api/models/datasets/{id}",           demo: adapter("modelDataset") },
  modelDatasetResolve:   { live: "api/models/datasets/resolve",        method: "POST", demo: null },
  modelDatasetCreate:    { live: "api/models/datasets",                method: "POST", demo: null },
  modelDatasetUpdate:    { live: "api/models/datasets/{id}",           method: "PUT", demo: null },
  modelDatasetPatch:     { live: "api/models/datasets/{id}",           method: "PATCH", demo: null },
  modelDatasetBuild:     { live: "api/models/datasets/{id}/build",     method: "POST", demo: null },
  modelDatasetRebuild:   { live: "api/models/datasets/{id}/rebuild",   method: "POST", demo: null },
  modelDatasetRevert:    { live: "api/models/datasets/{id}/revert",    method: "POST", demo: null },
  modelDatasetEditsAsVersion: { live: "api/models/datasets/{id}/edits-as-version", method: "POST", demo: null },
  modelDatasetDeleteData:{ live: "api/models/datasets/{id}/data",      method: "DELETE", demo: null },
  modelDatasetDelete:    { live: "api/models/datasets/{id}",           method: "DELETE", demo: null },
  modelJobs:             { live: "api/models/jobs",                    demo: adapter("modelJobs") },
  modelRegistry:         { live: "api/models/registry",                demo: "data/models/registry.json" },
  modelModels:           { live: "api/models/models",                  demo: adapter("modelModels") },
  modelModel:            { live: "api/models/models/{id}",             demo: adapter("modelModel") },
  modelResolve:          { live: "api/models/models/resolve",          method: "POST", demo: null },
  modelCreate:           { live: "api/models/models",                  method: "POST", demo: null },
  modelUpdate:           { live: "api/models/models/{id}",             method: "PUT", demo: null },
  modelDelete:           { live: "api/models/models/{id}",             method: "DELETE", demo: null },
  modelDependents:       { live: "api/models/models/{id}/dependents",  demo: null },
  modelCompat:           { live: "api/models/models/{id}/compat",      demo: null },
  modelTrain:            { live: "api/models/models/{id}/train",       method: "POST", demo: null },
  modelRetrain:          { live: "api/models/models/{id}/retrain",     method: "POST", demo: null },
  modelPort:             { live: "api/models/models/{id}/port",        method: "POST", demo: null },
  modelDuplicate:        { live: "api/models/models/{id}/duplicate",   method: "POST", demo: null },
  modelActive:           { live: "api/models/models/{id}/active",      method: "POST", demo: adapter("modelActive") },
  modelForecast:         { live: "api/models/forecast",                demo: adapter("modelForecast") },
  modelAll:              { live: "api/models/all",                     demo: adapter("modelAll") },
  modelJobRestart:       { live: "api/models/jobs/{id}/restart",       method: "POST", demo: null },
  modelJobDismiss:       { live: "api/models/jobs/{id}/dismiss",       method: "POST", demo: null },
  // Variables tab (designs/variables-design.md). Every change needs the server.
  variables:             { live: "api/variables",                      demo: adapter("variables") },
  variable:              { live: "api/variables/{id}",                 demo: adapter("variable") },
  variableModelOutputs:  { live: "api/variables/model-outputs",        demo: adapter("variableModelOutputs") },
  variableResolve:       { live: "api/variables/resolve",              method: "POST", demo: null },
  variableCreate:        { live: "api/variables",                      method: "POST", demo: null },
  variableUpdate:        { live: "api/variables/{id}",                 method: "PUT", demo: null },
  variableDependents:    { live: "api/variables/{id}/dependents",      demo: null },
  variableDelete:        { live: "api/variables/{id}",                 method: "DELETE", demo: null },
  signals:               { live: "api/signals",                        demo: "data/signals.json" },
  system:            { live: "api/system",                     demo: adapter("system") },
  systemUpdate:      { live: "api/system/update",              method: "POST", demo: null },
  // Asked for by the widgets (through window.homeview below), not by the tabs.
  floorplan:         { live: "api/floorplan",                  demo: adapter("floorplan") },
  floorplanSet:      { live: "api/floorplan/set",              method: "POST", demo: adapter("floorplanSet") },
  overview:          { live: "api/overview",                   demo: adapter("overview") },
  advisor:           { live: "api/advisor",                    demo: adapter("advisor") },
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

/* ------------------------------------------------------------------ *
 *  The demo                                                           *
 * ------------------------------------------------------------------ */
let demoPromise = null;

/**
 * demo.json (banner, loop, build) when this copy is the demo; null live.
 * @returns {Promise<Object|null>}
 */
export function demoInfo() {
  if (MODE === "live") return Promise.resolve(null);
  if (!demoPromise) demoPromise = fetch("demo.json").then((r) => (r.ok ? r.json() : null)).catch(() => null);
  return demoPromise;
}

/** Forget what was switched and edited in this browser (demo only). */
export async function resetDemo() {
  if (MODE === "live") return;
  const simulate = await import("./demo/simulate.js");
  simulate.reset();
}

/*
 * The widgets (widgets/*.html) are separate pages in iframes that fetch
 * ../api/... themselves. In the demo there is no API, so this page answers
 * for them: a widget calls window.parent.homeview.fetch(path, init) instead
 * of fetch() when the parent says it is the demo, and gets a Response just
 * as fetch would give it.
 */
const WIDGET_ROUTES = {
  floorplan: "floorplan",
  "floorplan/set": "floorplanSet",
  overview: "overview",
  advisor: "advisor",
};

function jsonResponse(data, status) {
  return new Response(JSON.stringify(data), { status, headers: { "Content-Type": "application/json" } });
}

window.homeview = {
  mode: MODE,
  async fetch(path, init = {}) {
    const name = WIDGET_ROUTES[path];
    if (!name) return jsonResponse({ ok: false, error: `no such API route: ${path}` }, 404);
    try {
      const data = (init.method || "GET").toUpperCase() === "GET"
        ? await get(name)
        : await post(name, init.body ? JSON.parse(init.body) : {});
      return jsonResponse(data, 200);
    } catch (e) {
      const status = e instanceof ApiError && e.status >= 200 ? e.status : 500;
      return jsonResponse((e && e.body) || { ok: false, error: (e && e.message) || String(e) }, status);
    }
  },
};
