/**
 * The Data, Models and Variables tabs in the demo, and the dashboard's
 * variables and model outputs (designs/model-design.md, "Demo";
 * designs/variables-design.md, "Demo").
 *
 * The export (app/demo/models.py) built the demo's data sets, trained its
 * models and ran the execution loop over the whole replay loop, as if the
 * models had been active. Here nothing is computed that the server would
 * decide: the documents are the API's answers, and what changes with time
 * is *picked* for the current position in the loop:
 *
 *   data/models/live/<day>.json     an hourly snapshot per model: metrics
 *                                   (test / live), last run, latest predictions
 *   data/signals/model/<id>.json    every prediction, per output and tick
 *   data/signals/var/<id>.json      every formula output, per minute
 *   data/models/forecast/<ds>.json  the forecast's actuals, per channel
 *
 * Times in a snapshot are seconds from the loop start (at_s, issued_s) and
 * are written here for the cycle shown, like every replayed time.
 *
 * Activate / Deactivate is a local switch (simulate.js): the predictions
 * were made ahead of time, so it only shows or hides a model.
 */
import { ApiError } from "../api.js";
import * as replay from "./replay.js";
import * as simulate from "./simulate.js";

/* ------------------------------------------------------------------ *
 *  Shared                                                             *
 * ------------------------------------------------------------------ */

const UNIT_SECONDS = { s: 1, min: 60, h: 3600, d: 86400 };

/** "15min" -> 900, "1h" -> 3600, "0" -> 0 (the schema's spelling). */
export function seconds(text) {
  const match = String(text).trim().match(/^(\d+(?:\.\d+)?)(s|min|h|d)?$/);
  if (!match) return NaN;
  return Number(match[1]) * (match[2] ? UNIT_SECONDS[match[2]] : 1);
}

/** A file the export wrote; a missing one is a 404, as the live route answers. */
async function file(path, what) {
  try {
    return await replay.doc(path);
  } catch (e) {
    throw new ApiError(`no ${what}`, { status: 404 });
  }
}

const copy = (doc) => structuredClone(doc);
export const index = () => replay.doc("data/models/index.json");

/**
 * Where `now` falls: the loop position and the snapshot that holds for it
 * (the one taken after the last tick at or before now).
 */
async function where(now) {
  const [s, idx] = await Promise.all([replay.settings(), index()]);
  const p = replay.position(s, now);
  const k = Math.max(0, Math.min(idx.snapshots - 1, Math.floor(p.offset / idx.snapshot_sec)));
  return { ...p, k, s, idx, tz: s.timezone, now };
}

/** A model's snapshot at w (null when the export has none). */
async function snapshot(w, modelId) {
  if (!w.idx.snapshots) return null;
  const perDay = Math.round(w.s.data.day_sec / w.idx.snapshot_sec);
  const day = Math.floor(w.k / perDay);
  const doc = await replay.doc(`data/models/live/${day}.json`);
  const list = doc.models[modelId];
  return list ? list[w.k - day * perDay] || null : null;
}

/** "dd.mm.yyyy HH:MM", as app/models/views.when writes a time. */
function whenText(ms, tz) {
  const t = replay.localString(ms, tz);          // "yyyy-mm-dd HH:MM:SS"
  return `${t.slice(8, 10)}.${t.slice(5, 7)}.${t.slice(0, 4)} ${t.slice(11, 16)}`;
}

/** A snapshot's last run, written for this cycle. */
function lastRun(run, w) {
  if (!run) return null;
  const ms = w.cycleStart + run.at_s * 1000;
  const clock = replay.localString(ms, w.tz).slice(11, 16);
  const { at_s: _, ...rest } = run;
  return { ...rest, at: whenText(ms, w.tz), time: clock, text: clock + run.text.slice(5) };
}

/** A snapshot's latest predictions, written for this cycle. */
function latest(value, w) {
  if (!value) return null;
  const { issued_s: _, ...rest } = value;
  return { ...rest, issued_at: whenText(w.cycleStart + value.issued_s * 1000, w.tz) };
}

/** The Activate / Deactivate action for a locally switched model. */
function activeAction(active) {
  return active
    ? { ok: true, reason: "", label: "Deactivate", active: true }
    : { ok: true, reason: "", label: "Activate", active: false };
}

/** app/signals/views.value_text: "2.99 °C", "yes" / "no". */
function valueText(value, unitDisplay, rawUnit) {
  if (value === null || value === undefined || Number.isNaN(value)) return null;
  if (rawUnit === "bool" || rawUnit === "onoff") return value ? "yes" : "no";
  const magnitude = Math.abs(value);
  const digits = magnitude >= 1000 ? 0 : magnitude >= 100 ? 1 : magnitude >= 1 ? 2 : 3;
  return `${value.toFixed(digits)} ${unitDisplay || rawUnit || ""}`.trim();
}

/* ------------------------------------------------------------------ *
 *  Data tab                                                           *
 * ------------------------------------------------------------------ */

export const dataset = (id) => file(`data/models/dataset/${encodeURIComponent(id)}.json`, `data set ${id}`);

/* ------------------------------------------------------------------ *
 *  Models tab                                                         *
 * ------------------------------------------------------------------ */

/** api/models/models?dataset=: the table, live parts for now. */
export async function table(dsId, now) {
  if (!dsId) throw new ApiError("which data set? ?dataset=<id>", { status: 400 });
  const doc = copy(await file(`data/models/table/${encodeURIComponent(dsId)}.json`, `data set ${dsId}`));
  const w = await where(now);
  await Promise.all(doc.rows.map(async (row) => {
    const snap = await snapshot(w, row.id);
    row.active = simulate.modelActive(row.id, row.active);
    if (!snap) return;
    row.metrics = snap.metrics;
    row.last_run = lastRun(snap.last_run, w);
  }));
  doc.version = `${doc.version}:${w.k}:${simulate.modelsKey()}`;
  return doc;
}

/** api/models/models/<id>: the detail, live parts for now. */
export async function detail(id, now) {
  const doc = copy(await file(`data/models/model/${encodeURIComponent(id)}.json`, `model ${id}`));
  const w = await where(now);
  const snap = await snapshot(w, id);
  doc.active = simulate.modelActive(id, doc.active);
  doc.actions.active = activeAction(doc.active);
  if (snap) {
    doc.metrics = snap.metrics;
    doc.last_run = lastRun(snap.last_run, w);
    doc.latest = latest(snap.latest, w);
  }
  doc.page_version = `${doc.page_version}:${w.k}:${simulate.modelsKey()}`;
  return doc;
}

/** POST api/models/models/<id>/active, in this browser only. */
export async function setActive(id, body) {
  await file(`data/models/model/${encodeURIComponent(id)}.json`, `model ${id}`);
  if (!body || typeof body.active !== "boolean") {
    throw new ApiError("active must be true or false", { status: 400 });
  }
  simulate.setModelActive(id, body.active);
  return {
    ok: true,
    active: body.active,
    message: body.active
      ? `${id} is active again (in this browser): it is back in the forecast. ` +
        "The demo's predictions were made ahead of time, so nothing else changes."
      : `${id} is no longer active (in this browser): it is left out of the forecast.`,
  };
}

/** api/models/all: the read-only list, last runs for now. */
export async function all(now) {
  const doc = copy(await file("data/models/all.json", "model list"));
  const w = await where(now);
  await Promise.all(doc.models.map(async (row) => {
    const snap = await snapshot(w, row.id);
    row.active = simulate.modelActive(row.id, row.active);
    if (snap) row.last_run = lastRun(snap.last_run, w);
  }));
  doc.active = doc.models.filter((m) => m.active).length;
  doc.runtime = { executing: true };
  doc.version = `${doc.version}:${w.k}:${simulate.modelsKey()}`;
  return doc;
}

/**
 * api/models/forecast: the last 24 h of actuals and every active model's
 * latest prediction with its error bar, as app/models/views.forecast_doc
 * puts them together, from the snapshot for now.
 */
export async function forecast(params, now) {
  const dsId = params.dataset;
  if (!dsId) throw new ApiError("which data set? ?dataset=<id>", { status: 400 });
  const base = await file(`data/models/forecast/${encodeURIComponent(dsId)}.json`, `data set ${dsId}`);
  const w = await where(now);
  const local = (ms) => replay.localString(ms, w.tz);
  const option = base.channels.find((c) => c.value === params.channel) || base.channels[0];
  const channel = option.value;

  // Actuals: the last 24 h on the data set's grid, labelled at each bin's
  // end; before the loop's start they come from its end (the loop wraps),
  // with a break at the seam.
  const step = base.actual.step;
  const values = base.actual.series[channel] || [];
  const length = w.s.loop.length_sec;
  const lastLabel = Math.floor(w.offset / step) * step;
  const actual = { t: [], v: [] };
  for (let label = lastLabel - 24 * 3600 + step; label <= lastLabel; label += step) {
    const wrapped = ((label - step) % length + length) % length;      // index of the bin
    if (label === step && actual.t.length) { actual.t.push(local(w.cycleStart)); actual.v.push(null); }
    const v = values[Math.round(wrapped / step)];
    actual.t.push(local(w.cycleStart + label * 1000));
    actual.v.push(v === undefined ? null : v);
  }

  const shown = [];
  for (const m of base.models) {
    if (!simulate.modelActive(m.id, m.active)) continue;
    const snap = await snapshot(w, m.id);
    const entry = { id: m.id, name: m.name, issued_at: null, stale: false, points: [], note: null };
    const value = snap && snap.latest;
    if (!value) {
      entry.note = "no prediction yet";
    } else {
      const issued = w.cycleStart + value.issued_s * 1000;
      entry.issued_at = local(issued);
      entry.stale = (now - issued) / 1000 > 2 * m.every + 60;
      if (entry.stale) {
        const run = lastRun(snap.last_run, w);
        entry.note = `latest prediction from ${whenText(issued, w.tz)}` +
          (run && run.reason ? `; last run: ${run.reason}` : "");
      }
      const row = value.rows.find((r) => r.key === channel);
      for (const cell of (row ? row.cells : [])) {
        if (cell.value === null || cell.value === undefined) continue;
        const target = issued + seconds(cell.horizon) * 1000;
        entry.points.push({ horizon: cell.horizon, time: local(target), value: cell.value,
          error: cell.error, error_from: cell.error_from, target });
      }
    }
    shown.push(entry);
  }
  // Side by side around the target time, as the live page shows them.
  const n = shown.length;
  shown.forEach((entry, i) => {
    const offset = Math.trunc((i - (n - 1) / 2) * base.x_step) * 1000;
    for (const p of entry.points) {
      p.x = local(p.target + offset);
      delete p.target;
    }
  });
  return {
    ok: true,
    dataset: base.dataset,
    channels: base.channels,
    channel,
    label: option.label,
    unit: option.unit,
    now: local(now),
    actual,
    actual_error: null,
    models: shown,
    version: `${channel}:${w.k}:${lastLabel}:${simulate.modelsKey()}`,
  };
}

/* ------------------------------------------------------------------ *
 *  Variables tab                                                      *
 * ------------------------------------------------------------------ */

/** A formula output's value at w: the minute that ended last. */
async function variableValue(w, varId, name) {
  let doc;
  try {
    doc = await replay.doc(`data/signals/var/${encodeURIComponent(varId)}.json`);
  } catch (e) {
    return null;
  }
  const values = (doc.outputs || {})[name];
  if (!values || !values.length) return null;
  const j = Math.floor(w.offset / doc.step) - 1;
  const v = values[(j % values.length + values.length) % values.length];
  return v === undefined ? null : v;
}

async function fillOutputs(w, entry) {
  await Promise.all(entry.outputs.map(async (o) => {
    const value = await variableValue(w, entry.id, o.name);
    o.value = value;
    o.value_text = valueText(value, o.unit_display, o.unit);
    o.reason = value === null ? "an input has no data" : null;
  }));
}

/** api/variables: the list, values for now. */
export async function variables(now) {
  const doc = copy(await file("data/variables/list.json", "variables"));
  const w = await where(now);
  await Promise.all(doc.variables.map((v) => fillOutputs(w, v)));
  return doc;
}

/** api/variables/<id>. */
export async function variable(id, now) {
  const doc = copy(await file(`data/variables/variable/${encodeURIComponent(id)}.json`, `variable ${id}`));
  await fillOutputs(await where(now), doc);
  return doc;
}

/**
 * A model output's latest prediction for a time at or before `offset`
 * (target view): {value, age} in seconds, or null.
 */
function predictionAt(series, output, offset, length) {
  const out = series.outputs[output];
  if (!out || !out.v.length) return null;
  for (const shift of [0, length]) {             // this cycle, else the one before
    const i = Math.min(out.v.length - 1, Math.floor((offset + shift - out.h - series.first_s) / series.every));
    if (i < 0) continue;
    for (let j = i; j >= 0 && j > i - 3; j--) {   // a skipped tick: the one before
      if (out.v[j] !== null) {
        return { value: out.v[j], age: offset + shift - (series.first_s + j * series.every + out.h) };
      }
    }
  }
  return null;
}

/** api/variables/model-outputs: values for now (target view, held 1.5 × every). */
export async function modelOutputs(now) {
  const doc = copy(await file("data/variables/model_outputs.json", "model outputs"));
  const w = await where(now);
  await Promise.all(doc.models.map(async (m) => {
    if (m.state === "untrained") return;
    const active = simulate.modelActive(m.id, m.state === "active");
    m.state = active ? "active" : "not running";
    let series = null;
    try {
      series = await replay.doc(`data/signals/model/${encodeURIComponent(m.id)}.json`);
    } catch (e) { /* no predictions: every value is missing */ }
    for (const o of m.outputs) {
      const hit = series ? predictionAt(series, o.name, w.offset, w.s.loop.length_sec) : null;
      const fresh = hit && hit.age <= 1.5 * series.every;
      o.value = active && fresh ? hit.value : null;
      o.value_text = valueText(o.value, o.unit_display, null);
      o.reason = !active ? "not running" : fresh ? null : "no prediction for now";
    }
  }));
  doc.version = `${doc.version}:${w.k}:${simulate.modelsKey()}`;
  return doc;
}

/* ------------------------------------------------------------------ *
 *  Dashboard: variables and model outputs as plot lines               *
 * ------------------------------------------------------------------ */

/**
 * A formula output's values between `from` and `to` (ms), one per minute,
 * stamped at the end of its minute, with a break at each seam of the loop.
 */
async function variableWindow(s, doc, name, from, to) {
  const values = (doc.outputs || {})[name] || [];
  const step = doc.step;
  const length = s.loop.length_sec;
  const out = { t: [], v: [] };
  const first = replay.position(s, from);
  const last = replay.position(s, to);
  for (let cycle = first.cycle; cycle <= last.cycle; cycle++) {
    const cycleStart = s.loop.start_ms + cycle * length * 1000;
    const a = cycle === first.cycle ? first.offset : 0;
    const b = cycle === last.cycle ? last.offset : length;
    if (cycle > first.cycle) { out.t.push(cycleStart); out.v.push(null); }
    for (let j = Math.max(0, Math.ceil(a / step) - 1); j < values.length; j++) {
      const end = (j + 1) * step;
      if (end < a) continue;
      if (end > b) break;
      out.t.push(cycleStart + end * 1000);
      out.v.push(values[j]);
    }
  }
  return out;
}

/**
 * A model output's points: at target time (the default) or at issue time
 * (`issued`), only those issued at or before now, between `from` and
 * `until` (ms). A break where two points are further apart than `gap`
 * seconds, and at each seam of the loop.
 */
function modelWindow(s, series, output, issuedView, from, until, now, gap) {
  const out = series.outputs[output];
  const line = { t: [], v: [] };
  if (!out) return line;
  const length = s.loop.length_sec * 1000;
  const lastCycle = replay.position(s, now).cycle;
  const firstCycle = replay.position(s, from - out.h * 1000).cycle;
  let previous = null;
  for (let cycle = firstCycle; cycle <= lastCycle; cycle++) {
    const cycleStart = s.loop.start_ms + cycle * length;
    for (let i = 0; i < out.v.length; i++) {
      const issued = cycleStart + (series.first_s + i * series.every) * 1000;
      if (issued > now) break;
      const t = issuedView ? issued : issued + out.h * 1000;
      if (t < from || t > until || out.v[i] === null) continue;
      if (previous && (t - previous.t > gap * 1000 || previous.cycle !== cycle)) {
        line.t.push(t);
        line.v.push(null);
      }
      line.t.push(t);
      line.v.push(out.v[i]);
      previous = { t, cycle };
    }
  }
  return line;
}

const SIGNAL = /^(var|model):([A-Za-z0-9_-]+)\.(.+?)(\[issued\])?$/;

/**
 * The ``signals`` part of api/series (app/signals/series.py): formula
 * outputs evaluated per minute by the export, averaged to the plot's
 * resolution like a sensor line; model outputs at target time, reaching
 * past now up to their horizon for a relative range.
 *
 * @param {Object} q  {texts, from, to, now, ahead, points, aggregate, tz}
 *   aggregate(line, seconds) is the sensors' averaging
 * @returns {Promise<{signals: Object, aggregate_seconds: number|null, ahead_stop: number|null}>}
 */
export async function signalLines(q) {
  const s = await replay.settings();
  const local = (ms) => replay.localString(ms, q.tz);
  const span = Math.max((q.to - q.from) / 1000, 1);
  let agg = Math.floor(span / q.points);
  agg = agg >= 1 && agg > 1.5 * 60 ? agg : null;
  const until = Math.min(q.to, q.now);
  const out = {};
  let aheadStop = null;
  for (const text of q.texts) {
    const match = text.match(SIGNAL);
    if (!match) { out[text] = { error: `not a variable or model output: ${text}` }; continue; }
    const [, kind, id, output, issued] = match;
    try {
      if (kind === "var") {
        if (issued) { out[text] = { error: `${text}: only model outputs have an issued view` }; continue; }
        const doc = await replay.doc(`data/signals/var/${encodeURIComponent(id)}.json`)
          .catch(() => { throw new Error(`unknown variable ${id}`); });
        if (!(output in (doc.outputs || {}))) throw new Error(`variable ${id} has no output ${output}`);
        let line = until > q.from ? await variableWindow(s, doc, output, q.from, until) : { t: [], v: [] };
        if (agg) line = q.aggregate(line, agg);
        // The last window is still filling: drawn at now, not at its end.
        if (line.t.length && line.t[line.t.length - 1] > until) line.t[line.t.length - 1] = until;
        out[text] = line.v.some((v) => v !== null)
          ? { t: line.t.map(local), v: line.v.map((v) => (v === null ? null : Math.round(v * 1e4) / 1e4)) }
          : {};
      } else {
        const series = await replay.doc(`data/signals/model/${encodeURIComponent(id)}.json`)
          .catch(() => { throw new Error(`model ${id} deleted`); });
        const o = series.outputs[output];
        if (!o) throw new Error(`model ${id} has no output ${output}`);
        const stop = issued ? until : q.ahead ? Math.max(q.to, q.now) + o.h * 1000 : q.to;
        const step = agg || 60;
        const gap = Math.max(1.5 * series.every, step) + step;
        const line = modelWindow(s, series, output, Boolean(issued), q.from, stop, q.now, gap);
        out[text] = line.t.length ? { t: line.t.map(local), v: line.v } : {};
        if (!issued && q.ahead && line.t.length) {
          const last = line.t[line.t.length - 1];
          if (last > q.to && (aheadStop === null || last > aheadStop)) aheadStop = last;
        }
      }
    } catch (e) {
      out[text] = { error: e.message };
    }
  }
  return { signals: out, aggregate_seconds: agg, ahead_stop: aheadStop };
}
