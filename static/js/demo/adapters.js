/**
 * The demo's answers to the API routes: documents of the same shape the
 * live API returns, assembled from baked parts and replayed values.
 *
 * Each export here is named after a route in api.js and called as
 * fn(params, body). Everything that would be a *decision* on the server --
 * units, which boolean means "open", when a value is stale, how a value is
 * written -- is looked up in data/world.json, where the export put what the
 * Python code decided. What is computed here is only what changes with time:
 * the replayed value now, its age, and the simulated switches.
 *
 * Errors are thrown as ApiError with the status the live route would answer,
 * so the pages handle them the same way.
 */
import { ApiError } from "../api.js";
import * as replay from "./replay.js";
import * as simulate from "./simulate.js";
import * as modeRules from "./modes.js";
import * as clock from "../clock.js";

// WorldState's statuses (app/automation/state.py).
const OK = "ok";
const STALE = "stale";
const OFFLINE = "offline";
const UNKNOWN = "unknown";

const COMMANDS = ["on", "off", "toggle"];

/* ------------------------------------------------------------------ *
 *  Shared                                                             *
 * ------------------------------------------------------------------ */

/** What every route needs: settings, decisions, the effects, and "now". */
async function context() {
  const [s, w, config] = await Promise.all([replay.settings(), replay.world(), replay.doc("data/config.json")]);
  const now = clock.now();
  simulate.forgetAfter(now);
  const fx = await simulate.effects(s.effects);
  return { s, w, config, fx, now, tz: w.timezone };
}

const round = (value, digits) => {
  const f = 10 ** digits;
  return Math.round(value * f) / f;
};

/**
 * Read fields of one node at ctx.now, as WorldState.read does:
 * {field: {value, time, status, age}}. Simulated switches replace the
 * replayed state of a plug (its state_on, power and current); effects
 * are added to the values they touch.
 *
 * @param {Object} [limits]  {field: seconds|null} to override the stale limit
 */
async function readNode(ctx, node, fields, limits = {}) {
  const device = ctx.w.devices[node];
  const out = {};
  if (!device) {
    for (const field of fields) out[field] = { value: null, time: null, status: UNKNOWN, age: null };
    return out;
  }
  const values = await replay.latest(node, fields, ctx.now);

  if (device.fields.state_on && device.role === "actuator") {
    const held = await simulate.switchState(node, ctx.now);
    if (held && held.simulated) {
      const typical = (ctx.w.actuators.switches[node] || {}).typical || {};
      const replayed = await replay.replayedSwitch(node, ctx.now);
      const replayedOn = replayed && replayed.state === "ON";
      const set = (field, value) => {
        if (!fields.includes(field) || !device.fields[field]) return;
        const before = values[field];
        values[field] = { value, time: Math.max(held.time, before ? before.time : 0) };
      };
      const typicalOff = (ctx.w.actuators.switches[node] || {}).typical_off || {};
      set("state_on", held.state === "ON" ? 1 : 0);
      for (const field of ["power", "current"]) {
        const now = values[field] ? values[field].value : 0;
        // Off, a bulb still draws standby power (typical_off); a plug nothing.
        set(field, held.state === "ON" ? (replayedOn ? now : typical[field] || 0) : typicalOff[field] || 0);
      }
      // A bulb's brightness and colour as set here (light popup, modes), until
      // the replay next changes it. Only the fields of its colour mode exist.
      const light = simulate.lightSince(node, replayed ? replayed.time : 0, ctx.now);
      if (light) {
        for (const [field, value] of Object.entries(light)) set(field, value);
        const mode = (values.color_mode || {}).value;
        if (mode === "white") { delete values.hue; delete values.saturation; }
        if (mode === "color") delete values.color_temp;
      }
    }
  }

  for (const field of fields) {
    const hit = values[field];
    if (!hit) {
      out[field] = { value: null, time: null, status: UNKNOWN, age: null };
      continue;
    }
    let value = hit.value;
    if (typeof value === "number" && ctx.fx.touches(node, field)) {
      value = round(value + ctx.fx.offset(node, field, ctx.now, value), 2);
    }
    const age = Math.max(0, (ctx.now - hit.time) / 1000);
    const spec = device.fields[field] || {};
    const limit = field in limits ? limits[field] : spec.max_age;
    const status = limit !== null && limit !== undefined && age > limit ? STALE : OK;
    out[field] = { value, time: hit.time, status, age };
  }
  return out;
}

/** Read several {node, field} pairs, one file read per node. */
async function readPairs(ctx, pairs) {
  const byNode = {};
  for (const { node, field } of pairs) (byNode[node] = byNode[node] || new Set()).add(field);
  const results = {};
  await Promise.all(Object.entries(byNode).map(async ([node, fields]) => {
    results[node] = await readNode(ctx, node, [...fields]);
  }));
  return (node, field) => (results[node] || {})[field] || { value: null, time: null, status: UNKNOWN, age: null };
}

/** Python's "{:g}" closely enough for sensor values. */
function g(value) {
  return String(Number(Number(value).toPrecision(6)));
}

/** app/automation/state.format_value, from the baked field description. */
function formatValue(spec, value) {
  if (value === null || value === undefined) return "—";
  if (typeof value === "boolean") return spec && spec.labels ? spec.labels[String(value)] : String(value);
  if (spec && spec.kind === "onoff" && (value === 1 || value === 0)) return value ? "ON" : "OFF";
  if (spec && spec.kind === "number" && typeof value === "number") return `${g(value)} ${spec.unit || ""}`.trim();
  return String(value);
}

/** app/api/sensors.value_text: how a value is written in the Sensors tab. */
function valueText(spec, value) {
  if (value === null || value === undefined) return "—";
  let shown;
  if (typeof value === "boolean") shown = spec && spec.labels ? spec.labels[String(value)] : String(value);
  else if (typeof value === "number") shown = (spec && spec.decimals === 0) ? String(Math.round(value)) : value.toFixed(2);
  else shown = String(value);
  if (!spec || spec.bare || !spec.unit) return shown;
  return `${shown} ${spec.unit}`;
}

/** WorldState._age_phrase */
function agePhrase(age) {
  if (age === null || age === undefined) return "unknown age";
  if (age < 90) return `${Math.floor(age)}s ago`;
  if (age < 5400) return `${Math.floor(age / 60)}m ago`;
  return `${(age / 3600).toFixed(1)}h ago`;
}

/** WorldState.describe: "21.4 °C (3s ago)". */
function describe(ctx, node, field, reading) {
  if (reading.status === UNKNOWN) return "no value yet";
  const spec = ((ctx.w.devices[node] || {}).fields || {})[field];
  const shown = formatValue(spec, reading.value);
  const raw = typeof reading.value === "boolean" ? `${field} = ${String(reading.value)}` : "";
  const age = agePhrase(reading.age);
  if (reading.status === OK) return raw ? `${shown} (${raw}, ${age})` : `${shown} (${age})`;
  const suffix = raw ? ` (${raw})` : "";
  if (reading.status === OFFLINE) return `${shown}${suffix} — device offline (last seen ${age})`;
  return `${shown}${suffix} — stale, last seen ${age}`;
}

const isoUtc = (ms) => new Date(ms).toISOString().replace(".000Z", "+00:00");

function deviceName(ctx, node) {
  return (ctx.w.devices[node] || {}).name || node;
}

/* ------------------------------------------------------------------ *
 *  Sensors                                                            *
 * ------------------------------------------------------------------ */

/** GET api/sensors (app/api/sensors.py) */
export async function sensors() {
  const ctx = await context();
  const { stale_after_sec: staleAfter, lookback_sec: lookback, rows } = ctx.w.sensors;
  const out = await Promise.all(rows.map(async (row) => {
    const device = ctx.w.devices[row.node];
    const readings = await readNode(ctx, row.node, device.measurements);
    const measurements = [];
    let latest = null;
    for (const field of device.measurements) {
      const spec = device.fields[field];
      let r = readings[field];
      if (r.time !== null && r.age > lookback) r = { value: null, time: null, age: null };
      if (r.time !== null) latest = Math.max(latest || 0, r.time);
      measurements.push({
        field,
        unit: spec.unit,
        value: r.time === null ? null : r.value,
        text: r.time === null ? "—" : valueText(spec, r.value),
        time: r.time === null ? null : isoUtc(r.time),
        time_text: r.time === null ? "no data" : replay.localString(r.time, ctx.tz),
        age: r.time === null ? null : round(r.age, 1),
      });
    }
    const age = latest === null ? null : (ctx.now - latest) / 1000;
    let battery = null;
    if (row.battery) {
      const r = measurements.find((m) => m.field === row.battery);
      if (r && r.value !== null) {
        const number = Number(r.value).toFixed(0);
        battery = { value: r.value, text: row.battery_unit === "12BitADC" ? number : `${number} ${row.battery_unit}` };
      }
    }
    return {
      node: row.node,
      name: device.name,
      type: device.type,
      last: latest === null ? null : isoUtc(latest),
      last_text: latest === null ? "—" : replay.localString(latest, ctx.tz),
      age: age === null ? null : round(age, 1),
      stale: age === null || age > staleAfter,
      battery,
      measurements,
    };
  }));
  return { ok: true, stale_after_sec: staleAfter, sensors: out };
}

/* ------------------------------------------------------------------ *
 *  Actuators                                                          *
 * ------------------------------------------------------------------ */

const TELEMETRY = [
  ["brightness", (v) => `${v.toFixed(0)} %`],
  ["color_temp", (v) => `${v.toFixed(0)} K`],
  ["hue", (v) => `hue ${v.toFixed(0)}°`],
  ["saturation", (v) => `sat ${v.toFixed(0)} %`],
  ["power", (v) => `${v.toFixed(1)} W`],
  ["voltage", (v) => `${v.toFixed(0)} V`],
  ["energy", (v) => `${v.toFixed(2)} kWh`],
  ["linkquality", (v) => `lqi ${v.toFixed(0)}`],
];

/** app/api/actuators.actuator_entry */
async function actuatorEntry(ctx, node) {
  const device = ctx.w.devices[node];
  const readings = await readNode(ctx, node, Object.keys(device.fields));
  const times = Object.values(readings).map((r) => r.time).filter((t) => t !== null);
  const lastSeen = times.length ? Math.max(...times) : null;
  const bulb = device.bulb || null;
  // ZigbeeClient.is_online(node, stale_after): silence that long is offline.
  // A bulb is polled (the demo's are always reachable); it records on change only.
  const online = bulb ? true
    : lastSeen === null ? null : (ctx.now - lastSeen) / 1000 < ctx.w.actuators.stale_after_sec;
  let state = "unknown";
  if (online === false) state = "offline";
  else if (readings.state_on && readings.state_on.value !== null) {
    const v = readings.state_on.value;
    state = v === 1 ? "on" : v === 0 ? "off" : "unknown";
  }
  const telemetry = [];
  const mode = readings.color_mode ? readings.color_mode.value : null;
  for (const [field, fmt] of TELEMETRY) {
    if (field === "color_temp" && mode === "color") continue;
    if ((field === "hue" || field === "saturation") && mode === "white") continue;
    const r = readings[field];
    if (r && typeof r.value === "number") telemetry.push(fmt(r.value));
  }
  const snapshot = {};
  for (const [field, r] of Object.entries(readings)) if (r.value !== null) snapshot[field] = r.value;
  return {
    entry: {
      node, name: device.name, switch: state, telemetry, last_seen: lastSeen === null ? null : lastSeen / 1000,
      type: device.type, feature: device.type === "tapo" ? "tapo" : "zigbee",
      reachable: online !== false,
      capabilities: bulb ? bulb.capabilities : device.fields.state_on ? { state_on: { kind: "onoff" } } : {},
      state: snapshot,
      // app/api/actuators._bulb_details, with made-up details; the firmware
      // button is greyed out (no TP-Link cloud in the demo).
      ...(bulb ? {
        warnings: [], details: bulb.details, settings: bulb.settings,
        firmware: { version: "1.0.9", cloud: false, latest: null, update_available: false, updating: false },
        unreachable_since: null, updating: false,
      } : {}),
    },
    raw: { node, name: device.name, role: device.role, online, last_seen: lastSeen === null ? null : lastSeen / 1000, state: snapshot },
  };
}

/** GET api/actuators */
export async function actuators() {
  const ctx = await context();
  const results = await Promise.all(ctx.w.actuators.nodes.map((node) => actuatorEntry(ctx, node)));
  const remotes = ctx.w.remotes.map((r) => ({
    node: r.node, name: deviceName(ctx, r.node), online: true, last_action: null,
    last_seen: null, battery_text: "—", mapped: r.mapped,
  }));
  return {
    ok: true,
    connected: true,
    devices: results.map((r) => r.raw),
    actuators: results.map((r) => r.entry),
    remotes,
  };
}

function checkCommand(body) {
  const command = String((body && body.command) || "toggle").trim().toLowerCase();
  if (!COMMANDS.includes(command)) {
    throw new ApiError(`unknown command '${command}'; use on, off or toggle`, { status: 400 });
  }
  return command;
}

/** What a device may be set to (app/devices: capabilities()). */
function capsOf(w, node) {
  const device = w.devices[node] || {};
  return device.bulb ? device.bulb.capabilities : device.fields && device.fields.state_on ? { state_on: { kind: "onoff" } } : {};
}

/** Device.check_command: every field must be one the device takes, in range. */
function checkGeneric(w, node, generic) {
  const caps = capsOf(w, node);
  if (!generic || typeof generic !== "object" || !Object.keys(generic).length) {
    throw new ApiError(`empty command for ${node}`, { status: 400 });
  }
  for (const [key, value] of Object.entries(generic)) {
    const spec = caps[key];
    if (!spec) throw new ApiError(`${node} does not accept '${key}' (it accepts ${Object.keys(caps).join(", ")})`, { status: 400 });
    if (key !== "state_on" && ((spec.min != null && value < spec.min) || (spec.max != null && value > spec.max))) {
      throw new ApiError(`${node}: ${key} ${value} is outside ${spec.min}..${spec.max}`, { status: 400 });
    }
  }
}

/** Send a generic command to a simulated device: a bulb keeps its settings. */
async function applyGeneric(w, node, generic) {
  if ((w.devices[node] || {}).bulb) return simulate.setLight(node, generic);
  const on = generic.state_on;
  return simulate.command(node, on === "toggle" ? "toggle" : Number(on) ? "on" : "off");
}

/** POST api/actuators/set {target, command} or {target, set: {...}} */
export async function actuatorSet(params, body) {
  const w = await replay.world();
  const target = body && body.target;
  if (!w.actuators.nodes.includes(target)) {
    throw new ApiError(`'${target}' is not an actuator`, { status: 403 });
  }
  if (body.set) {
    checkGeneric(w, target, body.set);
    await applyGeneric(w, target, body.set);
  } else {
    await simulate.command(target, checkCommand(body));
  }
  const ctx = await context();
  return { ok: true, sent: 1, actuator: (await actuatorEntry(ctx, target)).entry };
}

/* ------------------------------------------------------------------ *
 *  Floorplan                                                          *
 * ------------------------------------------------------------------ */

/** GET api/floorplan: the exported geometry plus the live part of each element. */
export async function floorplan() {
  const ctx = await context();
  const base = structuredClone(await replay.doc("data/floorplan.json"));
  const openValue = ctx.w.floorplan.open_value;

  // Every binding, with the stale limit each one is read under.
  const reads = [];
  for (const element of base.elements) {
    if (element.kind === "climate") {
      for (const bind of Object.values(element.bind || {})) {
        const spec = ((ctx.w.devices[bind.node] || {}).fields || {})[bind.field] || {};
        let limit = spec.max_age;
        const extra = element.stale_after_sec;
        if (extra) limit = limit === null || limit === undefined ? Number(extra) : Math.min(limit, Number(extra));
        reads.push({ ...bind, limit });
      }
    } else if (element.bind && element.bind.node) {
      reads.push({ ...element.bind });
    }
  }
  const results = {};
  await Promise.all(reads.map(async (r) => {
    const limits = "limit" in r ? { [r.field]: r.limit } : {};
    results[`${r.node}.${r.field}.${r.limit}`] = (await readNode(ctx, r.node, [r.field], limits))[r.field];
  }));
  const reading = (bind, limit) => results[`${bind.node}.${bind.field}.${limit}`];
  const age = (r) => (r.age === null ? null : round(r.age, 1));

  for (const element of base.elements) {
    if (element.kind === "climate") {
      const values = {};
      for (const [slot, bind] of Object.entries(element.bind || {})) {
        const read = reads.find((x) => x.node === bind.node && x.field === bind.field && "limit" in x);
        const r = reading(bind, read.limit);
        const spec = ((ctx.w.devices[bind.node] || {}).fields || {})[bind.field] || {};
        values[slot] = { node: bind.node, field: bind.field, value: r.value, unit: spec.unit || "", status: r.status, age: age(r) };
      }
      element.values = values;
    } else if (element.kind === "door" || element.kind === "window") {
      if (!element.bind) {
        element.state = "unsensored";
        element.age = null;
        continue;
      }
      const r = reading(element.bind, undefined);
      if (r.status !== OK || typeof r.value !== "boolean") element.state = "unknown";
      else element.state = r.value === openValue[`${element.bind.node}.${element.bind.field}`] ? "open" : "closed";
      element.age = age(r);
    } else if (element.kind === "switch") {
      if (!element.bind) {
        element.state = "unknown";
        element.age = null;
        continue;
      }
      const r = reading(element.bind, undefined);
      let state = "unknown";
      if (r.status === OFFLINE) state = "offline";
      else if (r.status !== UNKNOWN) {
        // state_on is 1/0 (app/floorplan/live.switch_state).
        const v = typeof r.value === "boolean" ? (r.value ? 1 : 0) : Number(r.value);
        state = v === 1 ? "on" : v === 0 ? "off" : "unknown";
      }
      element.state = state;
      element.age = age(r);
    } else if (element.kind === "light") {
      Object.assign(element, await lightElement(ctx, element.bind.nodes));
    } else if (element.kind === "modes") {
      const group = (await groupList()).find((g) => g.id === element.group);
      if (!group) {
        Object.assign(element, { state: "unknown", mode: null, modes: [] });
        continue;
      }
      const st = modeRules.groupState(group, await records(ctx, group.devices));
      Object.assign(element, { state: st.status, mode: st.mode,
        modes: group.modes.map((m) => ({ id: m.id, name: m.name })) });
      element.label = element.label || group.name;
    }
  }
  // An edit of the modes here changes the buttons: rebuild the overlay.
  base.config_version = `${base.config_version}|demo-${simulate.modesVersion()}`;
  return base;
}

/** app/floorplan/live.light_state: on if any bulb is on, the first one's light. */
async function lightElement(ctx, nodes) {
  let shown = null;
  let onAny = false;
  const perNode = {};
  for (const node of nodes) {
    const rec = await record(ctx, node);
    if (!rec) { perNode[node] = "unknown"; continue; }
    const on = Boolean(rec.state_on);
    perNode[node] = on ? "on" : "off";
    const light = {};
    for (const k of ["brightness", "color_mode", "color_temp", "hue", "saturation"]) {
      if (rec[k] !== undefined && rec[k] !== null) light[k] = rec[k];
    }
    if (on && !onAny) { shown = light; onAny = true; } else if (!shown) shown = light;
  }
  const states = Object.values(perNode);
  const state = onAny ? "on" : states.includes("unknown") ? "unknown" : "off";
  return { state, light: shown || {}, nodes: perNode };
}

/** POST api/floorplan/set: a switch {target, command}, a lamp {targets, command | set}, a group {group, mode} */
export async function floorplanSet(params, body) {
  const w = await replay.world();
  if (body && body.group) {
    if (!(w.floorplan.mode_groups || []).includes(body.group)) {
      throw new ApiError(`'${body.group}' has no mode buttons on the floorplan`, { status: 403 });
    }
    return modeSet({ group: body.group }, body);
  }
  if (body && (body.targets || body.set)) {
    const targets = body.targets || [body.target];
    for (const t of targets) {
      if (!(w.floorplan.lights || []).includes(t)) {
        throw new ApiError(`'${t}' is not a light on the floorplan`, { status: 403 });
      }
    }
    let generic = body.set;
    if (generic) targets.forEach((t) => checkGeneric(w, t, generic));
    else {
      let command = checkCommand(body);
      if (command === "toggle") {
        const ctx = await context();
        const recs = await records(ctx, targets);
        command = targets.some((t) => recs[t] && recs[t].state_on) ? "off" : "on";
      }
      generic = { state_on: command === "on" ? 1 : 0 };
    }
    for (const t of targets) await applyGeneric(w, t, generic);
    return { ok: true, sent: targets.length };
  }
  const target = body && body.target;
  if (!w.floorplan.commandable.includes(target)) {
    throw new ApiError(`'${target}' is not a switch on the floorplan`, { status: 403 });
  }
  await simulate.command(target, checkCommand(body));
  return { ok: true, sent: 1, connected: true };
}

/* ------------------------------------------------------------------ *
 *  Overview and advisor widgets                                       *
 * ------------------------------------------------------------------ */

const UNIT_SECONDS = { m: 60, h: 3600, d: 86400, w: 604800 };

function relativeSeconds(value) {
  const text = String(value).trim().replace(/^-/, "");
  return Number(text.slice(0, -1)) * UNIT_SECONDS[text.slice(-1)];
}

/** GET api/overview */
export async function overview() {
  const ctx = await context();
  const ov = (ctx.config.dashboard || {}).overview;
  if (!ov) throw new ApiError("overview not configured", { status: 404 });
  const fields = ov.fields || ["Temperature", "Humidity"];
  const lookback = relativeSeconds(ov.lookback || "-1h");
  const sensorsOnly = (node) => (ctx.w.devices[node] || {}).role === "sensor";
  const out = await Promise.all((ov.sensor_order || []).filter(sensorsOnly).map(async (node) => {
    const readings = await readNode(ctx, node, fields);
    const entry = { node, name: deviceName(ctx, node) };
    for (const field of fields) {
      const r = readings[field];
      const fresh = r.time !== null && r.age <= lookback;
      entry[field] = fresh ? r.value : null;
      entry[`${field}__time`] = fresh ? isoUtc(r.time) : null;
    }
    return entry;
  }));
  return { ok: true, sensors: out, fields, color_scale: ov.color_scale || null };
}

/** GET api/advisor */
export async function advisor() {
  const ctx = await context();
  const adv = (ctx.config.dashboard || {}).advisor;
  if (!adv) throw new ApiError("advisor not configured", { status: 404 });
  const lookback = relativeSeconds(adv.lookback || "-1h");
  async function pair(node) {
    if (!node || (ctx.w.devices[node] || {}).role !== "sensor") return { temp: null, rh: null };
    const r = await readNode(ctx, node, ["Temperature", "Humidity"]);
    const fresh = (x) => (x.time !== null && x.age <= lookback ? x.value : null);
    return { temp: fresh(r.Temperature), rh: fresh(r.Humidity) };
  }
  return { ok: true, indoor: await pair(adv.indoor_sensor), outdoor: await pair(adv.outdoor_sensor) };
}

/* ------------------------------------------------------------------ *
 *  Plots                                                              *
 * ------------------------------------------------------------------ */

const RELATIVE = /^-?\d+[mhdw]$/;
const FIELD = /^[A-Za-z0-9_]{1,64}$/;

/** Average points into windows of `seconds`, stamped with each window's end. */
function aggregate(series, seconds) {
  const step = seconds * 1000;
  const t = [];
  const v = [];
  let bucket = null;
  let sum = 0;
  let n = 0;
  const flush = () => {
    if (n) { t.push((bucket + 1) * step); v.push(sum / n); }
    sum = 0; n = 0;
  };
  for (let i = 0; i < series.t.length; i++) {
    if (series.v[i] === null) {             // the loop's seam: keep the break
      flush();
      bucket = null;
      t.push(series.t[i]);
      v.push(null);
      continue;
    }
    const b = Math.floor(series.t[i] / step);
    if (b !== bucket) { flush(); bucket = b; }
    sum += series.v[i];
    n += 1;
  }
  flush();
  return { t, v };
}

/**
 * GET api/series (app/api/dashboard.py): the same parameters, range rules
 * and aggregation decision, over the replayed loop.
 */
export async function series(params) {
  const ctx = await context();
  const plots = (ctx.config.dashboard || {}).plots || {};
  const defaultRange = plots.default_range || "-24h";

  const fields = String(params.fields || "").split(",").map((f) => f.trim()).filter(Boolean);
  // Variables and model outputs (?signals=): the demo has none until the
  // export provides them (model design, build step 14); each comes back empty.
  const wantedSignals = String(params.signals || "").split(",").map((t) => t.trim()).filter(Boolean);
  if (!fields.length && !wantedSignals.length) {
    throw new ApiError("give at least one field, e.g. ?fields=Temperature", { status: 400 });
  }
  const bad = fields.filter((f) => !FIELD.test(f));
  if (bad.length) throw new ApiError(`not a field name: ${bad.join(", ")}`, { status: 400 });
  let points = Number(params.points || plots.target_max_points || 1500);
  if (!Number.isFinite(points)) throw new ApiError("points must be a whole number", { status: 400 });
  points = Math.max(10, Math.min(Math.floor(points), 20000));

  let from;
  let to;
  if (params.start && params.stop) {
    from = replay.parseTime(params.start, ctx.tz);
    to = replay.parseTime(params.stop, ctx.tz);
    if (!Number.isFinite(from) || !Number.isFinite(to)) {
      throw new ApiError(`cannot read the time range '${params.start}' – '${params.stop}'`, { status: 400 });
    }
    from = Math.floor(from / 1000) * 1000;
    to = Math.floor(to / 1000) * 1000;
    if (from >= to) throw new ApiError("the start of the range must be before its end", { status: 400 });
  } else {
    const value = String(params.range || defaultRange).trim();
    to = ctx.now;
    if (value === "0" || value === "all") from = to - ctx.s.loop.length_sec * 1000;    // "All" is one loop
    else if (RELATIVE.test(value)) from = to - relativeSeconds(value) * 1000;
    else throw new ApiError(`range must look like -24h, -7d or 0, got '${value}'`, { status: 400 });
  }
  const span = Math.max((to - from) / 1000, 1);
  const until = Math.min(to, ctx.now);              // nothing from the future

  const wantedNodes = new Set(String(params.nodes || "").split(",").map((n) => n.trim()).filter(Boolean));
  const nodes = fields.length ? ctx.w.series.nodes.filter((n) => !wantedNodes.size || wantedNodes.has(n.node)) : [];
  const out = await Promise.all(nodes.map(async (node) => {
    const device = ctx.w.devices[node.node];
    let agg = Math.floor(span / points);
    agg = agg >= 1 && agg > 1.5 * Number(node.read_interval || 0) ? agg : null;
    const entry = { node: node.node, name: device.name, aggregate_seconds: agg, fields: {} };
    const wanted = fields.filter((f) => device.fields[f] && node.fields.includes(f));
    if (!wanted.length || until <= from) return entry;
    try {
      // Fields recorded on change only (a bulb's): a step line from the
      // value in force at the window's start to its end, never aggregated
      // (app/api/dashboard.step_line; the demo's bulbs stay in white mode,
      // so the colour-mode breaks are not needed here).
      const isStep = (f) => device.fields[f].on_change || device.fields[f].kind === "onoff";
      const stepped = wanted.filter(isStep);
      if (stepped.length) {
        const raw = await replay.window(node.node, stepped, from, until);
        const before = await replay.latest(node.node, stepped, from);
        for (const field of stepped) {
          const t = [];
          const v = [];
          if (before[field]) { t.push(from); v.push(before[field].value); }
          // Changes only: a plug repeats its state with every power report.
          let previous = v.length ? v[0] : undefined;
          raw[field].t.forEach((ms, i) => {
            const x = raw[field].v[i];
            if (x !== null && x === previous) return;
            t.push(ms);
            v.push(x);
            previous = x === null ? undefined : x;
          });
          const last = [...v].reverse().find((x) => x !== null);
          if (last !== undefined) { t.push(until); v.push(last); }
          if (!t.length) continue;
          entry.fields[field] = {
            t: t.map((ms) => replay.localString(ms, ctx.tz)),
            v: v.map((x) => (x === null ? null : round(x, 4))),
            step: true,
          };
        }
      }
      const plain = wanted.filter((f) => !isStep(f));
      // The coarsest resolution that still gives `points` over the span.
      const source = agg && agg >= ctx.s.data.coarse_step ? replay.coarseWindow : replay.window;
      const data = plain.length ? await source(node.node, plain, from, until) : {};
      for (const field of plain) {
        let line = data[field];
        if (ctx.fx.touches(node.node, field)) {
          line = { t: line.t, v: line.v.map((v, i) => (v === null ? null : v + ctx.fx.offset(node.node, field, line.t[i], v))) };
        }
        if (agg) line = aggregate(line, agg);
        if (!line.v.some((v) => v !== null)) continue;
        entry.fields[field] = {
          t: line.t.map((ms) => replay.localString(ms, ctx.tz)),
          v: line.v.map((v) => (v === null ? null : round(v, 4))),
        };
      }
    } catch (e) {
      entry.error = e.message;
    }
    return entry;
  }));

  const local = (ms) => replay.localString(ms, ctx.tz);
  const utc = (ms) => new Date(ms).toISOString().slice(0, 19) + "Z";
  return {
    ok: true,
    window: {
      start: local(from),
      stop: local(to),
      input_start: local(from).slice(0, 16).replace(" ", "T"),
      input_stop: local(to).slice(0, 16).replace(" ", "T"),
      start_utc: utc(from),
      stop_utc: utc(to),
      span_seconds: span,
    },
    fields,
    series: out,
    signals: Object.fromEntries(wantedSignals.map((t) => [t, {}])),
  };
}

/* ------------------------------------------------------------------ *
 *  Automations                                                        *
 * ------------------------------------------------------------------ */

const LOCAL_NOTE = "changed in this browser — not validated, and the summary needs the server";

/** The list as this browser has it: the exported one, or the local edit of it. */
async function automationList() {
  const base = await replay.doc("data/automations.json");
  const local = simulate.automations();
  if (local) return local;
  return base.automations.map(({ summary, status, meta, ...a }) => a);
}

/** JSON with sorted keys and one spelling per action target, to compare automations. */
function canonical(value) {
  if (Array.isArray(value)) return `[${value.map(canonical).join(",")}]`;
  if (value && typeof value === "object") {
    const keys = Object.keys(value).filter((k) => value[k] !== undefined).sort();
    return `{${keys.map((k) => `${JSON.stringify(k)}:${canonical(value[k])}`).join(",")}}`;
  }
  return JSON.stringify(value);
}

/** What the summary is made of: trigger, conditions, actions. */
function structure(a) {
  const actions = (a.actions || []).map(({ target, targets, ...rest }) =>
    ({ ...rest, targets: targets || (target ? [target] : []) }));
  return canonical([a.trigger || null, a.conditions || [], actions]);
}

/** app/api/automations.config_version */
function configVersion(list) {
  return JSON.stringify(list.map((a) => [a.id, a.name, a.enabled, a.trigger, a.conditions, a.actions]));
}

/**
 * The engine's status entry for one automation, replayed from the events
 * the simulation recorded: the last fire and skip at or before now, and the
 * fires during the last loop length. Disarming an automation here hides the
 * events after that moment, as the engine would stop firing it.
 */
function replayedStatus(ctx, events, automation) {
  const length = ctx.s.loop.length_sec * 1000;
  const p = replay.position(ctx.s, ctx.now);
  const toggled = simulate.toggledAt(automation.id);
  const cutoff = !automation.enabled && toggled ? Math.min(toggled, ctx.now) : ctx.now;
  let fire = null;
  let skip = null;
  let count = 0;
  for (const cycle of [p.cycle - 1, p.cycle]) {
    const start = ctx.s.loop.start_ms + cycle * length;
    for (const [offset, kind, , detail] of events) {
      const ms = start + offset * 1000;
      if (ms > cutoff) break;
      if (kind === "fired") {
        if (ms > ctx.now - length) count += 1;
        fire = { at: ms / 1000, detail };
      } else {
        skip = { at: ms / 1000, reason: detail };
      }
    }
  }
  return {
    last_fired: fire ? fire.at : null,
    fire_count: count,
    last_detail: fire ? fire.detail : "",
    last_skipped: skip && (!fire || skip.at > fire.at) ? skip : null,
  };
}

/** app/api/automations.meta_state */
function metaState(automation, entry) {
  const skipped = entry.last_skipped;
  if (skipped && (!entry.last_fired || skipped.at >= entry.last_fired)) {
    return { kind: "skipped", at: skipped.at, reason: skipped.reason || "" };
  }
  if (entry.last_fired) {
    return { kind: "fired", at: entry.last_fired, count: entry.fire_count || 0, detail: entry.last_detail || "" };
  }
  if (!automation.enabled) return { kind: "off" };
  return { kind: "never" };
}

/** GET api/automations */
export async function automations() {
  const ctx = await context();
  const base = await replay.doc("data/automations.json");
  const events = await replay.automationEvents();
  const byId = {};
  for (const event of events) (byId[event[2]] = byId[event[2]] || []).push(event);
  const list = await automationList();

  const items = list.map((a) => {
    const exported = base.automations.find((b) => b.id === a.id);
    const summary = exported && structure(exported) === structure(a) ? exported.summary : LOCAL_NOTE;
    const status = replayedStatus(ctx, byId[a.id] || [], a);
    return { ...a, summary, status, meta: metaState(a, status) };
  });
  const engine = { state: "ok", heartbeat: ctx.now / 1000, heartbeat_age: 0 };
  return {
    ok: true,
    config_version: configVersion(list),
    engine,
    problems: [],
    engine_alive: true,
    heartbeat_age: 0,
    config_error: null,
    load_errors: [],
    automations: items,
  };
}

async function findAutomation(id) {
  const list = await automationList();
  const index = list.findIndex((a) => a.id === id);
  if (index < 0) throw new ApiError(`automation ${id} no longer exists`, { status: 404 });
  return { list, index, automation: list[index] };
}

/** POST api/automations/<id>/toggle */
export async function automationToggle(params) {
  const { list, automation } = await findAutomation(params.id);
  automation.enabled = !automation.enabled;
  simulate.saveAutomations(list);
  simulate.markToggled(automation.id);
  return { ok: true, message: `'${automation.name}' ${automation.enabled ? "armed" : "disarmed"}.`, automation };
}

/** POST api/automations/<id>/move {offset} */
export async function automationMove(params, body) {
  const { list, index, automation } = await findAutomation(params.id);
  const offset = body && body.offset;
  if (offset !== -1 && offset !== 1) throw new ApiError("offset must be -1 (up) or 1 (down)", { status: 400 });
  const other = index + offset;
  if (other < 0 || other >= list.length) return { ok: true, message: null };
  [list[index], list[other]] = [list[other], list[index]];
  simulate.saveAutomations(list);
  return { ok: true, message: `'${automation.name}' moved ${offset < 0 ? "up" : "down"}.` };
}

/** app/automation/schema.describe_actions, for the "Run now" message. */
function describeActions(ctx, actions) {
  const parts = (actions || []).map((action) => {
    if (action.group) {
      const group = (ctx.groups || []).find((g) => g.id === action.group);
      const gname = group ? group.name : action.group;
      if (action.mode) {
        const mode = group && group.modes.find((m) => m.id === action.mode);
        return `${gname}: ${mode ? mode.name : action.mode}`;
      }
      return ["next", "previous"].includes(action.command) ? `${gname}: ${action.command} mode` : `${gname} OFF`;
    }
    const targets = action.targets || (action.target ? [action.target] : []);
    const names = targets.map((t) => deviceName(ctx, t)).join(", ");
    const what = action.payload
      ? Object.entries(action.payload).map(([k, v]) => `${k}=${v}`).join(", ")
      : String(action.command || "").toUpperCase();
    return `${names} ${what}`.trim();
  });
  return parts.length ? parts.join(" + ") : "(no actions)";
}

/** POST api/automations/<id>/run: the actions, on the simulated plugs. */
export async function automationRun(params) {
  const ctx = await context();
  const { automation } = await findAutomation(params.id);
  ctx.groups = await groupList();
  const described = describeActions(ctx, automation.actions);
  let sent = 0;
  for (const action of automation.actions || []) {
    if (action.group) {
      sent += (await modeSet({ group: action.group }, action).catch(() => ({ sent: 0 }))).sent;
      continue;
    }
    if (action.payload || !COMMANDS.includes(String(action.command || "").toLowerCase())) continue;
    for (const target of action.targets || (action.target ? [action.target] : [])) {
      if (!ctx.w.actuators.nodes.includes(target)) continue;
      await simulate.command(target, String(action.command).toLowerCase());
      sent += 1;
    }
  }
  if (!sent) throw new ApiError(`Nothing was sent — check the targets of ${described}.`, { status: 502 });
  return { ok: true, message: `Ran '${automation.name}': ${described} (${sent} command(s)).` };
}

function newId(list) {
  const taken = new Set(list.map((a) => a.id));
  for (;;) {
    const id = `auto_${Math.floor(Math.random() * 0xffffff).toString(16).padStart(6, "0")}`;
    if (!taken.has(id)) return id;
  }
}

function needsName(draft) {
  const name = String(draft.name || "").trim();
  if (!name) {
    throw new ApiError('"name" must not be empty', {
      status: 400,
      body: { ok: false, errors: ['"name" must not be empty'], field_errors: { name: ['"name" must not be empty'] } },
    });
  }
  return name;
}

/** POST api/automations: kept in this browser, not validated. */
export async function automationCreate(params, body) {
  const list = await automationList();
  const automation = { ...structuredClone(body || {}), id: newId(list) };
  automation.name = needsName(automation);
  list.push(automation);
  simulate.saveAutomations(list);
  return { ok: true, automation };
}

/** PUT api/automations/<id> */
export async function automationUpdate(params, body) {
  const { list, index, automation } = await findAutomation(params.id);
  const saved = { ...automation, ...structuredClone(body || {}), id: automation.id };
  saved.name = needsName(saved);
  if (saved.enabled !== automation.enabled) simulate.markToggled(saved.id);
  list[index] = saved;
  simulate.saveAutomations(list);
  return { ok: true, automation: saved };
}

/** DELETE api/automations/<id> */
export async function automationDelete(params) {
  const { list, index } = await findAutomation(params.id);
  list.splice(index, 1);
  simulate.saveAutomations(list);
  return { ok: true };
}

/**
 * POST api/automations/preview: the replayed current value. The verdict
 * ("condition holds right now") needs the engine's evaluator, so the demo
 * leaves it out.
 */
export async function automationPreview(params, body) {
  const ctx = await context();
  const trigger = (body && body.trigger) || {};
  const condition = (body && body.condition) || {};
  const out = {
    trigger: { text: "", tone: "muted" },
    condition: { text: "", tone: "muted", holds: null },
  };
  const pairs = [];
  if (["threshold", "state_change"].includes(trigger.kind) && trigger.device && trigger.field) {
    pairs.push({ node: trigger.device, field: trigger.field });
  }
  if (condition.kind === "device" && condition.device && condition.field) {
    pairs.push({ node: condition.device, field: condition.field });
  }
  const read = await readPairs(ctx, pairs);
  if (["threshold", "state_change"].includes(trigger.kind) && trigger.device && trigger.field) {
    out.trigger.text = `currently ${describe(ctx, trigger.device, trigger.field, read(trigger.device, trigger.field))}`;
  }
  if (condition.kind === "device" && condition.device && condition.field) {
    out.condition.text = `currently ${describe(ctx, condition.device, condition.field,
      read(condition.device, condition.field))} — not evaluated in the demo`;
  }
  return { ok: true, ...out };
}

/* ------------------------------------------------------------------ *
 *  System                                                             *
 * ------------------------------------------------------------------ */

/** GET api/system: the demo's build instead of the Pi's uptime. */
export async function system() {
  const s = await replay.settings();
  const build = s.build || {};
  const version = build.version ? `${build.version} · ${build.commit || ""}`.trim() : build.commit;
  return {
    ok: true,
    platform: "static demo — no server behind this page",
    commit: version || null,
    commit_date: build.date ? build.date.slice(0, 10) : null,
    built: build.unix || null,
    update_pending: false,
  };
}

/* ------------------------------------------------------------------ *
 *  Groups and their modes (app/api/modes.py)                          *
 * ------------------------------------------------------------------ */

const LIGHT_KEYS = ["state_on", "brightness", "color_mode", "color_temp", "hue", "saturation"];

/** What a device shows now, for the mode rules: a record, or null when unknown. */
async function record(ctx, node) {
  const device = ctx.w.devices[node];
  if (!device) return null;
  const fields = LIGHT_KEYS.filter((f) => device.fields[f]);
  const readings = await readNode(ctx, node, fields);
  if (!readings.state_on || readings.state_on.value === null) return null;
  if (readings.state_on.status === OFFLINE) return { state_on: 0 };
  const out = {};
  for (const f of fields) if (readings[f].value !== null) out[f] = readings[f].value;
  return out;
}

async function records(ctx, nodes) {
  const out = {};
  for (const node of nodes) out[node] = await record(ctx, node);
  return out;
}

/** The groups: as edited in this browser, else as exported (config/modes.json). */
async function groupList() {
  const edited = simulate.modes();
  if (edited) return edited;
  const doc = await replay.doc("data/modes.json");
  return (doc.groups || []).map((g) => ({
    id: g.id, name: g.name, devices: g.devices.map((d) => d.node), modes: structuredClone(g.modes),
  }));
}

function summary(rec) {
  if (!rec) return { known: false };
  const out = { known: true, on: Boolean(rec.state_on) };
  for (const k of LIGHT_KEYS.slice(1)) if (rec[k] !== undefined) out[k] = rec[k];
  return out;
}

async function groupEntry(ctx, group) {
  const recs = await records(ctx, group.devices);
  const st = modeRules.groupState(group, recs);
  return {
    id: group.id, name: group.name,
    devices: group.devices.map((n) => ({ node: n, name: deviceName(ctx, n), state: summary(recs[n]) })),
    modes: group.modes, status: st.status, mode: st.mode,
  };
}

/** GET api/modes */
export async function modes() {
  const ctx = await context();
  const groups = await groupList();
  return {
    ok: true, config_version: `demo-${simulate.modesVersion()}`, errors: [],
    groups: await Promise.all(groups.map((g) => groupEntry(ctx, g))),
  };
}

async function findGroup(id) {
  const groups = await groupList();
  const group = groups.find((g) => g.id === id);
  if (!group) throw new ApiError(`no group '${id}'`, { status: 404 });
  return { groups, group };
}

/** POST api/modes/<group>/set {mode} | {command} */
export async function modeSet(params, body) {
  const ctx = await context();
  const { group } = await findGroup(params.group);
  const spec = body && body.mode != null ? { mode: body.mode } : { command: (body && body.command) || "next" };
  let planned;
  try {
    planned = modeRules.plan(group, spec, await records(ctx, group.devices));
  } catch (e) {
    throw new ApiError(e.message, { status: 404 });
  }
  for (const [node, generic] of planned.commands) await applyGeneric(ctx.w, node, generic);
  return { ok: true, sent: planned.commands.length, group: await groupEntry(await context(), group) };
}

function refuse(message) {
  throw new ApiError(message, { status: 400 });
}

/** The store's rules: actuators only, each in at most one group. */
function checkGroups(w, groups) {
  const seen = new Set();
  for (const g of groups) {
    if (!g.devices.length) refuse(`group '${g.name}': it has no devices`);
    for (const n of g.devices) {
      if (!w.actuators.nodes.includes(n)) refuse(`group '${g.name}': ${n} is not an actuator`);
      if (seen.has(n)) refuse(`group '${g.name}': ${n} is already in another group (a device belongs to at most one)`);
      seen.add(n);
    }
  }
}

async function currentSettings(nodes) {
  const ctx = await context();
  const out = {};
  for (const n of nodes) {
    const rec = await record(ctx, n);
    if (!rec) refuse(`the state of ${n} is not known yet; try again when it has reported`);
    out[n] = modeRules.settingFromRecord(rec, capsOf(ctx.w, n));
  }
  return out;
}

async function answer(groupId) {
  const ctx = await context();
  const group = (await groupList()).find((g) => g.id === groupId);
  return { ok: true, group: group ? await groupEntry(ctx, group) : null };
}

/** POST api/modes {name, devices} */
export async function modeGroupCreate(params, body) {
  const w = await replay.world();
  const groups = await groupList();
  const name = String((body && body.name) || "").trim() || "Group";
  const id = modeRules.slug(name, new Set(groups.map((g) => g.id)), "group");
  groups.push({ id, name, devices: [...((body && body.devices) || [])], modes: [] });
  checkGroups(w, groups);
  simulate.saveModes(groups);
  return answer(id);
}

/** PUT api/modes/<group> {name?, devices?} */
export async function modeGroupUpdate(params, body) {
  const w = await replay.world();
  const { groups, group } = await findGroup(params.group);
  if (body && body.name != null && String(body.name).trim()) group.name = String(body.name).trim();
  if (body && Array.isArray(body.devices)) {
    const added = body.devices.filter((n) => !group.devices.includes(n));
    const current = await currentSettings(added);
    for (const mode of group.modes) {
      const settings = {};
      for (const n of body.devices) settings[n] = mode.settings[n] || current[n];
      mode.settings = settings;
    }
    group.devices = [...body.devices];
  }
  checkGroups(w, groups);
  simulate.saveModes(groups);
  return answer(group.id);
}

/** DELETE api/modes/<group> */
export async function modeGroupDelete(params) {
  const groups = (await groupList()).filter((g) => g.id !== params.group);
  simulate.saveModes(groups);
  return { ok: true };
}

/** POST api/modes/<group>/modes {name}: the devices' current state as a new mode */
export async function modeSave(params, body) {
  const { groups, group } = await findGroup(params.group);
  const name = String((body && body.name) || "").trim();
  if (!name) refuse("a new mode needs a name");
  const id = modeRules.slug(name, new Set(group.modes.map((m) => m.id)));
  group.modes.push({ id, name, settings: await currentSettings(group.devices) });
  simulate.saveModes(groups);
  return { ...(await answer(group.id)), mode: id };
}

function findMode(group, id) {
  const mode = group.modes.find((m) => m.id === id);
  if (!mode) throw new ApiError(`group '${group.id}' has no mode '${id}'`, { status: 404 });
  return mode;
}

/** PUT api/modes/<group>/modes/<mode> {name?} / {refresh: true} */
export async function modeUpdate(params, body) {
  const { groups, group } = await findGroup(params.group);
  const mode = findMode(group, params.mode);
  if (body && body.refresh) mode.settings = await currentSettings(group.devices);
  if (body && body.name != null) {
    if (!String(body.name).trim()) refuse("the name is empty");
    mode.name = String(body.name).trim();
  }
  simulate.saveModes(groups);
  return answer(group.id);
}

/** DELETE api/modes/<group>/modes/<mode> */
export async function modeDelete(params) {
  const { groups, group } = await findGroup(params.group);
  group.modes = group.modes.filter((m) => m.id !== params.mode);
  simulate.saveModes(groups);
  return answer(group.id);
}

/** POST api/modes/<group>/modes/<mode>/move {offset} */
export async function modeMove(params, body) {
  const { groups, group } = await findGroup(params.group);
  findMode(group, params.mode);
  const i = group.modes.findIndex((m) => m.id === params.mode);
  const j = Math.max(0, Math.min(group.modes.length - 1, i + Number((body && body.offset) || 0)));
  group.modes.splice(j, 0, group.modes.splice(i, 1)[0]);
  simulate.saveModes(groups);
  return answer(group.id);
}

/* ------------------------------------------------------------------ *
 *  Data and Models tabs                                               *
 * ------------------------------------------------------------------ */

/*
 * The demo has no data sets or models yet: the export bakes them with the
 * real pipeline in build step 14 (designs/model-design.md, "Demo"), and
 * these routes then read its documents. Until then the tabs show their
 * empty states, and every action is greyed out (its route has demo: null).
 */
export async function modelExclusions() {
  return { ok: true, exclusions: [], errors: [], nodes: [], version: "demo" };
}

export async function modelDatasets() {
  return { ok: true, lineages: [], unreadable: [], version: "demo" };
}

export async function modelDataset(params) {
  throw new ApiError(`no data set ${params.id}`, { status: 404 });
}

export async function modelJobs() {
  return { ok: true, jobs: [], active: 0, elsewhere: null, runtime: false,
    note: "Jobs run on the live installation." };
}

export async function modelRegistry() {
  return { ok: true, types: [] };
}

export async function modelModels(params) {
  throw new ApiError(`no data set ${params.dataset}`, { status: 404 });
}

export async function modelModel(params) {
  throw new ApiError(`no model ${params.id}`, { status: 404 });
}

export async function modelForecast(params) {
  throw new ApiError(`no data set ${params.dataset}`, { status: 404 });
}

export async function modelAll() {
  return { ok: true, models: [], active: 0, runtime: { executing: false }, version: "demo" };
}

/* ------------------------------------------------------------------ *
 *  Variables tab                                                      *
 * ------------------------------------------------------------------ *
 * Until the export bakes the demo variables (model design, build step
 * 14), the tab shows its empty states, with every change greyed out.
 */
export async function variables() {
  return { ok: true, variables: [], unreadable: [], version: "demo", source: false };
}

export async function variable(params) {
  throw new ApiError(`no variable ${params.id}`, { status: 404 });
}

export async function variableModelOutputs() {
  return { ok: true, models: [], version: "demo" };
}

export async function signals() {
  return { ok: true, signals: [], groups: [] };
}
