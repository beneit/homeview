/**
 * What a visitor changes in the demo: switching plugs and bulbs (with a
 * bulb's brightness and colour), the automation list (arm/disarm, reorder,
 * edit) and the groups and their modes. Kept in this browser's localStorage, so
 * it survives a reload; "Reset demo" forgets it.
 *
 * A plug's state is "whoever switched it last": a click here holds until the
 * replayed plug next *changes* (an automation or a person in the recorded
 * data switching it), exactly as a real plug follows the last command. The
 * actuator pills, the floorplan switches and "Run now" all go through
 * command(), so they always agree.
 *
 * Effects (demo.json) are a toy, not a model: while a simulated switch holds
 * a plug ON, a field drifts at a fixed rate toward a target, and drifts back
 * once the switch lets go.
 */
import * as replay from "./replay.js";

const KEY = "homeview-demo";
const MAX_COMMANDS = 500;

function fresh() {
  return { commands: [], automations: null, toggledAt: {}, modes: null, modesVersion: 0 };
}

function load() {
  try {
    const stored = JSON.parse(localStorage.getItem(KEY));
    return stored && Array.isArray(stored.commands) ? { ...fresh(), ...stored } : fresh();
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
 * length now and then (js/clock.js); without this, a switch made before the
 * jump would replay itself when the clock gets to that moment again.
 */
export function forgetAfter(ms) {
  const commands = state.commands.filter((c) => c.at <= ms);
  const toggled = Object.entries(state.toggledAt).filter(([, at]) => at <= ms);
  if (commands.length === state.commands.length && toggled.length === Object.keys(state.toggledAt).length) return;
  state.commands = commands;
  state.toggledAt = Object.fromEntries(toggled);
  save();
}

/** Forget everything changed in this browser. */
export function reset() {
  state = fresh();
  try { localStorage.removeItem(KEY); } catch (e) { /* see save() */ }
}

/* ------------------------------------------------------------------ *
 *  Plugs                                                              *
 * ------------------------------------------------------------------ */

function lastCommand(node, ms) {
  let hit = null;
  for (const c of state.commands) {
    if (c.node === node && c.at <= ms && (!hit || c.at >= hit.at)) hit = c;
  }
  return hit;
}

/**
 * A plug's state at `ms`: the later of the last replayed change and the last
 * simulated command.
 * @returns {Promise<{state: string, time: number, simulated: boolean}|null>}
 */
export async function switchState(node, ms) {
  const replayed = await replay.replayedSwitch(node, ms);
  const user = lastCommand(node, ms);
  if (user && (!replayed || user.at >= replayed.time)) {
    return { state: user.state, time: user.at, simulated: true };
  }
  return replayed ? { ...replayed, simulated: false } : null;
}

/**
 * Switch a plug: "on", "off" or "toggle".
 * @returns {Promise<string>} the new state, "ON" or "OFF"
 */
export async function command(node, cmd, ms = clock.now()) {
  let next;
  if (cmd === "toggle") {
    const current = await switchState(node, ms);
    next = current && current.state === "ON" ? "OFF" : "ON";
  } else {
    next = String(cmd).toUpperCase();
  }
  state.commands.push({ node, state: next, at: ms });
  if (state.commands.length > MAX_COMMANDS) state.commands.splice(0, state.commands.length - MAX_COMMANDS);
  save();
  return next;
}

/** The light fields a generic command sets: brightness, colour temperature, colour. */
const LIGHT_FIELDS = ["brightness", "color_temp", "hue", "saturation"];

/**
 * A generic command for a bulb (the light popup, a mode):
 * {state_on?, brightness?, color_temp?, hue?, saturation?}. A colour
 * temperature puts the bulb into white mode, a hue into colour mode.
 * @returns {Promise<string>} the new on/off state, "ON" or "OFF"
 */
export async function setLight(node, generic, ms = clock.now()) {
  const current = await switchState(node, ms);
  let next = current && current.state === "ON" ? "ON" : "OFF";
  const on = generic.state_on;
  if (on === "toggle") next = next === "ON" ? "OFF" : "ON";
  else if (on !== undefined && on !== null) next = Number(on) ? "ON" : "OFF";
  const light = {};
  for (const field of LIGHT_FIELDS) if (generic[field] !== undefined) light[field] = Number(generic[field]);
  if ("color_temp" in light) light.color_mode = "white";
  if ("hue" in light) light.color_mode = "color";
  state.commands.push({ node, state: next, at: ms, ...(Object.keys(light).length ? { light } : {}) });
  if (state.commands.length > MAX_COMMANDS) state.commands.splice(0, state.commands.length - MAX_COMMANDS);
  save();
  return next;
}

/**
 * A bulb's brightness and colour as set here after `since` (the last
 * replayed change) and up to `ms`, or null when nothing was set.
 */
export function lightSince(node, since, ms) {
  let out = null;
  const mine = state.commands.filter((c) => c.node === node && c.light && c.at > since && c.at <= ms)
    .sort((a, b) => a.at - b.at);
  for (const c of mine) out = { ...(out || {}), ...c.light };
  return out;
}

/**
 * The stretches during which a simulated command held a plug:
 * [{start, end, state}], from each command until the next command or the
 * next replayed change, whichever comes first.
 */
async function heldIntervals(node) {
  const mine = state.commands.filter((c) => c.node === node).sort((a, b) => a.at - b.at);
  const out = [];
  for (let i = 0; i < mine.length; i++) {
    const nextCommand = i + 1 < mine.length ? mine[i + 1].at : Infinity;
    const nextChange = await replay.nextSwitchChange(node, mine[i].at);
    out.push({ start: mine[i].at, end: Math.min(nextCommand, nextChange), state: mine[i].state });
  }
  return out;
}

/**
 * Prepare the effects for one request.
 *
 * @param {Array} effects  demo.json "effects"
 * @returns {Promise<{offset: (node, field, ms, base) => number, touches: (node, field) => boolean}>}
 *   offset() is what to add to the replayed value of node.field at `ms`,
 *   given that value as `base`
 */
export async function effects(effects) {
  const active = [];
  for (const effect of effects || []) {
    const plug = effect.while && effect.while.node;
    if (!plug || !state.commands.some((c) => c.node === plug)) continue;
    active.push({ ...effect, intervals: await heldIntervals(plug) });
  }

  function offset(node, field, ms, base) {
    let total = 0;
    for (const effect of active) {
      if (effect.node !== node || effect.field !== field) continue;
      const want = String((effect.while && effect.while.state) || "ON").toUpperCase();
      const rate = Number(effect.rate_per_h) / 3600000;          // per ms
      const room = Number(effect.toward) - base;                  // how far it may go
      const clamp = (value) => (rate > 0 ? Math.min(value, Math.max(0, room)) : Math.max(value, Math.min(0, room)));
      const decay = (value, ms_) => Math.sign(value) * Math.max(0, Math.abs(value) - Math.abs(rate) * ms_);

      let value = 0;
      let t = null;
      for (const held of effect.intervals) {
        if (held.start >= ms) break;
        if (t !== null) value = decay(value, held.start - t);
        const end = Math.min(held.end, ms);
        value = held.state === want ? clamp(value + rate * (end - held.start)) : decay(value, end - held.start);
        t = end;
      }
      if (t !== null && t < ms) value = decay(value, ms - t);
      total += value;
    }
    return total;
  }

  const touched = new Set(active.map((e) => `${e.node}.${e.field}`));
  return { offset, touches: (node, field) => touched.has(`${node}.${field}`) };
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
