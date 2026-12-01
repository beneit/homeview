/**
 * The demo's data and its clock: a time-shifted loop over the exported
 * series.
 *
 * The data covers one loop of L = loop.weeks weeks, starting at local
 * midnight (demo.json). For the wall-clock time `now`:
 *
 *     cycle  = floor((now - loop_start) / L)
 *     offset = now - loop_start - cycle * L     position inside the data
 *
 * Everyone sees the same moment of the loop, whenever they opened the page,
 * and the history behind "now" is the previous cycles, so a week or a month
 * back is always full. Only data at or before "now" is ever shown.
 *
 * Files (written by app/demo/export.py):
 *
 *   data/track/<node>/<day>.json   every message of one day of the loop
 *   data/coarse/<node>.json        15-minute means over the whole loop
 *   data/world.json                the baked decisions (units, stale limits, ...)
 *   data/automation_events.json    when each automation fired or was skipped
 *
 * Nothing here decides what a value means; that is in world.json.
 */

const cache = new Map();

/** Fetch a JSON file once; later calls share the same promise. */
export function doc(url) {
  if (!cache.has(url)) {
    cache.set(url, fetch(url).then((response) => {
      if (!response.ok) throw new Error(`${url}: HTTP ${response.status}`);
      return response.json();
    }).catch((error) => {
      cache.delete(url);          // let a later poll try again
      throw error;
    }));
  }
  return cache.get(url);
}

/** demo.json: loop, effects, banner, build. */
export const settings = () => doc("demo.json");
/** data/world.json: the baked decisions. */
export const world = () => doc("data/world.json");

/* ------------------------------------------------------------------ *
 *  Position in the loop                                               *
 * ------------------------------------------------------------------ */

/**
 * Where wall-clock time `ms` falls in the loop.
 * @returns {{cycle: number, offset: number, cycleStart: number}}
 *   offset in seconds from the start of the data; cycleStart in ms
 */
export function position(s, ms) {
  const length = s.loop.length_sec * 1000;
  const relative = ms - s.loop.start_ms;
  const cycle = Math.floor(relative / length);
  const cycleStart = s.loop.start_ms + cycle * length;
  return { cycle, offset: (ms - cycleStart) / 1000, cycleStart };
}

/* ------------------------------------------------------------------ *
 *  Day files                                                          *
 * ------------------------------------------------------------------ */
const days = new Map();

function day(node, index) {
  const key = `${node}/${index}`;
  if (!days.has(key)) {
    days.set(key, doc(`data/track/${node}/${index}.json`).then((raw) => {
      // Message times are delta-coded; undo that once.
      const t = new Array(raw.dt.length + (raw.dt.length || Object.keys(raw.f).length ? 1 : 0));
      if (t.length) {
        t[0] = raw.t0;
        for (let i = 0; i < raw.dt.length; i++) t[i + 1] = t[i] + raw.dt[i];
      }
      return { t, f: raw.f || {}, carry: raw.carry || {} };
    }).catch((error) => {
      days.delete(key);
      throw error;
    }));
  }
  return days.get(key);
}

/** Index of the first element of sorted `list` greater than `value`. */
function upperBound(list, value) {
  let lo = 0;
  let hi = list.length;
  while (lo < hi) {
    const mid = (lo + hi) >> 1;
    if (list[mid] <= value) lo = mid + 1;
    else hi = mid;
  }
  return lo;
}

/**
 * The latest replayed value of each field at or before `ms`.
 *
 * @param {string} node
 * @param {string[]} fields
 * @param {number} ms  wall-clock time
 * @returns {Promise<Object<string, {value: *, time: number}>>} time in ms;
 *   a field that has never reported is missing
 */
export async function latest(node, fields, ms) {
  const s = await settings();
  const p = position(s, ms);
  const data = await day(node, Math.min(s.loop.days - 1, Math.floor(p.offset / s.data.day_sec)));
  const last = upperBound(data.t, p.offset) - 1;
  const out = {};
  for (const field of fields) {
    const column = data.f[field];
    let hit = null;
    if (column) {
      for (let i = last; i >= 0; i--) {
        if (column[i] !== null && column[i] !== undefined) { hit = [data.t[i], column[i]]; break; }
      }
    }
    if (!hit && data.carry[field]) hit = data.carry[field];
    if (hit) out[field] = { value: hit[1], time: p.cycleStart + hit[0] * 1000 };
  }
  return out;
}

/** Walk the cycles that [from, to] touches: fn(cycleStart, a, b) with a, b in seconds. */
function eachCycle(s, from, to, fn) {
  const first = position(s, from);
  const last = position(s, to);
  const length = s.loop.length_sec;
  for (let cycle = first.cycle; cycle <= last.cycle; cycle++) {
    const cycleStart = s.loop.start_ms + cycle * length * 1000;
    const a = cycle === first.cycle ? first.offset : 0;
    const b = cycle === last.cycle ? last.offset : length;
    fn(cycleStart, a, b, cycle > first.cycle);
  }
}

function emptySeries(fields) {
  return Object.fromEntries(fields.map((field) => [field, { t: [], v: [] }]));
}

/**
 * Every replayed point of `fields` between `from` and `to` (ms).
 *
 * Where the window crosses the seam of the loop (late November back to
 * early November) a null point is inserted, so a plot breaks its line
 * there instead of drawing a jump that never happened.
 *
 * @returns {Promise<Object<string, {t: number[], v: Array}>>} t in ms
 */
export async function window(node, fields, from, to) {
  const s = await settings();
  const daySec = s.data.day_sec;
  const plan = [];
  eachCycle(s, from, to, (cycleStart, a, b, seam) => {
    const firstDay = Math.floor(a / daySec);
    const lastDay = Math.min(s.loop.days - 1, Math.floor(Math.max(a, b - 1e-6) / daySec));
    const indices = [];
    for (let d = firstDay; d <= lastDay; d++) indices.push(d);
    plan.push({ cycleStart, a, b, seam, files: indices.map((d) => day(node, d)) });
  });

  const out = emptySeries(fields);
  for (const part of plan) {
    const files = await Promise.all(part.files);
    if (part.seam) {
      for (const field of fields) { out[field].t.push(part.cycleStart); out[field].v.push(null); }
    }
    for (const data of files) {
      const lo = upperBound(data.t, part.a - 1e-9);
      for (let i = lo; i < data.t.length && data.t[i] <= part.b; i++) {
        const ms = part.cycleStart + data.t[i] * 1000;
        for (const field of fields) {
          const column = data.f[field];
          const value = column ? column[i] : null;
          if (value === null || value === undefined) continue;
          out[field].t.push(ms);
          out[field].v.push(value);
        }
      }
    }
  }
  return out;
}

/**
 * Like window(), from the 15-minute means. Each point is stamped with the
 * end of its 15 minutes, as InfluxDB's aggregateWindow does.
 */
export async function coarseWindow(node, fields, from, to) {
  const s = await settings();
  const data = await doc(`data/coarse/${node}.json`);
  const step = data.step;
  const out = emptySeries(fields);
  eachCycle(s, from, to, (cycleStart, a, b, seam) => {
    if (seam) {
      for (const field of fields) { out[field].t.push(cycleStart); out[field].v.push(null); }
    }
    for (const field of fields) {
      const column = data.f[field];
      if (!column) continue;
      const first = Math.max(0, Math.ceil(a / step) - 1);
      for (let k = first; k < column.length; k++) {
        const end = (k + 1) * step;
        if (end < a) continue;
        if (end > b) break;
        if (column[k] === null) continue;
        out[field].t.push(cycleStart + end * 1000);
        out[field].v.push(column[k]);
      }
    }
  });
  return out;
}

/* ------------------------------------------------------------------ *
 *  Plugs and automations                                              *
 * ------------------------------------------------------------------ */

/**
 * The replayed plug's state at `ms` and since when (ms), from its state
 * *changes* -- the moment someone or something last switched it.
 * @returns {Promise<{state: string, time: number}|null>}
 */
export async function replayedSwitch(node, ms) {
  const [s, w] = await Promise.all([settings(), world()]);
  const history = w.actuators.switches[node];
  if (!history || !history.changes.length) return null;
  const changes = history.changes;
  const p = position(s, ms);
  const index = upperBound(changes.map((c) => c[0]), p.offset) - 1;
  if (index >= 0) return { state: changes[index][1], time: p.cycleStart + changes[index][0] * 1000 };
  const last = changes[changes.length - 1];          // from the previous cycle
  return { state: last[1], time: p.cycleStart + (last[0] - s.loop.length_sec) * 1000 };
}

/** The next replayed change of a plug after `ms` (ms), or Infinity. */
export async function nextSwitchChange(node, ms) {
  const [s, w] = await Promise.all([settings(), world()]);
  const history = w.actuators.switches[node];
  if (!history || !history.changes.length) return Infinity;
  const p = position(s, ms);
  const changes = history.changes;
  const next = changes.find((c) => c[0] > p.offset);
  if (next) return p.cycleStart + next[0] * 1000;
  return p.cycleStart + (changes[0][0] + s.loop.length_sec) * 1000;
}

/** [[offset, "fired"|"skipped", id, detail], ...] over one loop. */
export const automationEvents = () => doc("data/automation_events.json");

/* ------------------------------------------------------------------ *
 *  Local time in the installation's zone                              *
 * ------------------------------------------------------------------ */
const zoneFormats = new Map();
const zoneOffsets = new Map();

/** The zone's UTC offset at `ms`, in ms. Cached per hour. */
export function zoneOffset(ms, tz) {
  const hour = Math.floor(ms / 3600000);
  const key = `${tz}|${hour}`;
  if (zoneOffsets.has(key)) return zoneOffsets.get(key);
  if (!zoneFormats.has(tz)) {
    zoneFormats.set(tz, new Intl.DateTimeFormat("en-US", {
      timeZone: tz, hourCycle: "h23", year: "numeric", month: "2-digit", day: "2-digit",
      hour: "2-digit", minute: "2-digit", second: "2-digit",
    }));
  }
  const parts = {};
  for (const part of zoneFormats.get(tz).formatToParts(new Date(hour * 3600000))) parts[part.type] = part.value;
  const asUtc = Date.UTC(+parts.year, +parts.month - 1, +parts.day, +parts.hour % 24, +parts.minute, +parts.second);
  const offset = asUtc - hour * 3600000;
  if (zoneOffsets.size > 5000) zoneOffsets.clear();
  zoneOffsets.set(key, offset);
  return offset;
}

/** ms -> "2026-11-30 18:36:00", the wall clock in `tz`. */
export function localString(ms, tz) {
  return new Date(ms + zoneOffset(ms, tz)).toISOString().slice(0, 19).replace("T", " ");
}

const NAIVE = /^(\d{4})-(\d{2})-(\d{2})(?:[ T](\d{2}):(\d{2})(?::(\d{2})(?:\.(\d+))?)?)?$/;

/**
 * A time from the browser -> ms. Naive strings ("2026-11-30 18:36",
 * Plotly's zoom ranges, the From/To boxes) are wall-clock time in `tz`;
 * strings with Z or an offset are taken as written. NaN if unreadable.
 */
export function parseTime(text, tz) {
  const value = String(text).trim();
  const match = value.match(NAIVE);
  if (!match) return Date.parse(value);
  const [, y, mo, d, h = "0", mi = "0", sec = "0", frac = "0"] = match;
  const guess = Date.UTC(+y, +mo - 1, +d, +h, +mi, +sec, Math.round(Number(`0.${frac}`) * 1000));
  let ms = guess - zoneOffset(guess, tz);
  ms = guess - zoneOffset(ms, tz);
  return ms;
}
