/**
 * What a visitor changes in the demo, kept in this browser's localStorage so
 * it survives a reload ("Reset demo" forgets it): the automation list
 * (arm/disarm, reorder, edit), the groups and their modes, and which models
 * are active (a local toggle: the predictions were made by the export, so
 * activating only shows or hides a model in the forecast).
 *
 * Devices are never switched. The data was simulated ahead of time and is
 * replayed as it is: a command from the floorplan, the Actuators tab, a mode
 * or "Run now" is accepted, but no device confirms it, so the control shows
 * its pending state and then the recorded state again -- exactly what the
 * live app shows when a device does not answer.
 */
import * as clock from "../clock.js";

const KEY = "homeview-demo";

function fresh() {
  return { automations: null, toggledAt: {}, modes: null, modesVersion: 0, models: {} };
}

function load() {
  try {
    const stored = JSON.parse(localStorage.getItem(KEY));
    if (!stored || typeof stored !== "object") return fresh();
    const { commands, ...kept } = stored;          // switches of older demo versions
    return { ...fresh(), ...kept };
  } catch (e) {
    return fresh();
  }
}

let state = load();

function save() {
  try {
    localStorage.setItem(KEY, JSON.stringify(state));
  } catch (e) {
    // Private browsing or storage full: the demo still works, it just forgets.
  }
}

/**
 * Forget what was done "after" `ms`. The demo's clock jumps back one loop
 * length now and then (js/clock.js); without this, an automation armed or
 * disarmed before the jump would show a "last fired" from the future.
 */
export function forgetAfter(ms) {
  const toggled = Object.entries(state.toggledAt).filter(([, at]) => at <= ms);
  if (toggled.length === Object.keys(state.toggledAt).length) return;
  state.toggledAt = Object.fromEntries(toggled);
  save();
}

/** Forget everything changed in this browser. */
export function reset() {
  state = fresh();
  try { localStorage.removeItem(KEY); } catch (e) { /* see save() */ }
}

/* ------------------------------------------------------------------ *
 *  Automations                                                        *
 * ------------------------------------------------------------------ */

/** The automation list as edited in this browser, or null if untouched. */
export function automations() {
  return state.automations ? structuredClone(state.automations) : null;
}

/** Keep `list` as this browser's automation list. */
export function saveAutomations(list) {
  state.automations = structuredClone(list);
  save();
}

/** When an automation was last armed or disarmed here (ms), or null. */
export function toggledAt(id) {
  return state.toggledAt[id] || null;
}

export function markToggled(id, ms = clock.now()) {
  state.toggledAt[id] = ms;
  save();
}

/* ------------------------------------------------------------------ *
 *  Groups and their modes                                             *
 * ------------------------------------------------------------------ */

/** The groups as edited in this browser, or null if untouched. */
export function modes() {
  return state.modes ? structuredClone(state.modes) : null;
}

/** Keep `groups` as this browser's config/modes.json. */
export function saveModes(groups) {
  state.modes = structuredClone(groups);
  state.modesVersion = (state.modesVersion || 0) + 1;
  save();
}

/** Changes with every edit here (the floorplan rebuilds its buttons on it). */
export function modesVersion() {
  return state.modesVersion || 0;
}

/* ------------------------------------------------------------------ *
 *  Models                                                             *
 * ------------------------------------------------------------------ */

/** Whether a model is active here: as switched in this browser, else `exported`. */
export function modelActive(id, exported) {
  const models = state.models || {};
  return id in models ? models[id] : Boolean(exported);
}

/** Switch a model on or off in this browser. */
export function setModelActive(id, active) {
  state.models = { ...(state.models || {}), [id]: Boolean(active) };
  save();
}

/** A short key of the local switches, for the documents' versions. */
export function modelsKey() {
  return Object.entries(state.models || {}).sort().map(([id, on]) => `${id}=${on ? 1 : 0}`).join(",");
}
