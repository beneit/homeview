/**
 * Which mode a group is in, and what to send to switch it: the rules of
 * app/modes/core.py, for the demo (designs/modes-design.md). Pure.
 *
 * A record is what a device shows: {state_on, brightness, color_mode,
 * color_temp, hue, saturation}, or null when unknown. An unreachable device
 * is an off device.
 */

export const TOLERANCE = { brightness: 1, color_temp: 50, hue: 2, saturation: 2 };

function distance(field, a, b) {
  const d = Math.abs(Number(a) - Number(b));
  return field === "hue" ? Math.min(d, 360 - d) : d;
}

/** Does a device show this setting? true | false | null (unknown). */
export function settingMatches(setting, record) {
  if (!record) return null;
  const on = Boolean(record.state_on);
  if (on !== Boolean(setting.state_on)) return false;
  if (!on) return true;
  const mode = record.color_mode;
  for (const [field, want] of Object.entries(setting)) {
    if (field === "state_on") continue;
    if (field === "color_temp" && mode && mode !== "white") return false;
    if ((field === "hue" || field === "saturation") && mode && mode !== "color") return false;
    const have = record[field];
    if (have === null || have === undefined) return null;
    if (distance(field, have, want) > (TOLERANCE[field] || 0)) return false;
  }
  return true;
}

/** {status: mode|custom|off|unknown, mode} from {node: record|null}. */
export function groupState(group, records) {
  if (group.devices.some((n) => !records[n])) return { status: "unknown", mode: null };
  for (const mode of group.modes) {
    if (group.devices.every((n) => settingMatches(mode.settings[n], records[n]) === true)) {
      return { status: "mode", mode: mode.id };
    }
  }
  const allOff = group.devices.every((n) => !records[n].state_on);
  return { status: allOff ? "off" : "custom", mode: null };
}

/**
 * What to send for {mode} or {command: next|previous|off}:
 * {mode, commands: [[node, generic]]}. Throws an Error for an unknown mode.
 */
export function plan(group, spec, records) {
  const command = spec.command || (spec.mode != null ? "apply" : "next");
  if (command === "off") return { mode: null, commands: group.devices.map((n) => [n, { state_on: 0 }]) };
  let mode;
  if (command === "apply") {
    mode = group.modes.find((m) => m.id === spec.mode);
    if (!mode) throw new Error(`group '${group.id}' has no mode '${spec.mode}'`);
  } else {
    if (!group.modes.length) throw new Error(`group '${group.id}' has no modes to cycle through`);
    const ids = group.modes.map((m) => m.id);
    const current = groupState(group, records).mode;
    const step = command === "next" ? 1 : -1;
    const index = ids.includes(current) ? (ids.indexOf(current) + step + ids.length) % ids.length
      : step === 1 ? 0 : ids.length - 1;
    mode = group.modes[index];
  }
  return { mode: mode.id, commands: group.devices.map((n) => [n, { ...mode.settings[n] }]) };
}

/** A device's current state as a mode setting, limited to its capabilities. */
export function settingFromRecord(record, caps) {
  if (!record || !record.state_on) return { state_on: 0 };
  const out = { state_on: 1 };
  const take = (field) => {
    const spec = (caps || {})[field];
    const value = record[field];
    if (value === null || value === undefined || !spec) return;
    let v = Number(value);
    if (spec.min != null) v = Math.max(spec.min, v);
    if (spec.max != null) v = Math.min(spec.max, v);
    out[field] = Math.round(v);
  };
  take("brightness");
  if (record.color_mode === "color") {
    take("hue");
    take("saturation");
  } else {
    take("color_temp");
  }
  return out;
}

/** A readable id from a name, not in `taken` (app/modes/store.slug). */
export function slug(name, taken, fallback = "mode") {
  let base = String(name || "").toLowerCase().replace(/[^a-z0-9]+/g, "_").replace(/^_+|_+$/g, "").slice(0, 32) || fallback;
  if (!/^[a-z]/.test(base)) base = `${fallback}_${base}`.slice(0, 32);
  let candidate = base;
  for (let n = 2; taken.has(candidate); n++) candidate = `${base}_${n}`;
  return candidate;
}
