/**
 * The variable form (designs/variables-design.md, "The Variables tab" 2).
 *
 * Name; inputs (an alias bound to a signal of any kind, with an optional
 * max gap); params (named numbers); outputs (name, expression, unit),
 * evaluated in order. Like the data set form, nothing here knows the
 * rules: every change marks its path touched and, after a pause, posts
 * {draft, touched} to api/variables/resolve. The answer is the draft with
 * what the server fills in (an alias for a picked signal, the bool unit
 * for a comparison), the errors by field (an expression's with the
 * column), the hints (unused inputs), and once the draft is valid a
 * preview: each output's current value and its last 24 h.
 */
import * as api from "../api.js";
import * as ui from "../ui.js";
import { explained, formSlots, getPath, labelled, messageBoard, refusal, setPath } from "./form-kit.js";

const { h } = ui;
const RESOLVE_DEBOUNCE_MS = 400;

const forms = formSlots();
export const closeAll = forms.closeAll;

const EXPLAIN = {
  inputs: "The signals the formula reads, each under a short name (its alias) that the " +
    "expressions use. A sensor, another variable's output, or a model's forecast.\n\n" +
    "Max gap: how old an input's last value may be and still count, live and in the " +
    "dashboard. Older, and every output that uses it is invalid. Empty: the signal's " +
    "default (sensors 60 min, a forecast 1.5 × its model's interval). Data sets set their " +
    "own when they freeze the formula.",
  params: "Named constants you set by hand.",
  outputs: "Each output is a signal of its own (var:<id>.<name>), usable in plots, data " +
    "sets and other variables. They are computed in order: an output may use the ones above it.\n\n" +
    "Unit: optional; it groups the output with sensors of the same unit, and “bool” marks a " +
    "yes/no value (not scaled in data sets).",
  language: "Python-style expressions over the current values of the inputs:\n" +
    "+ - * / ** %, comparisons (< <= > >= == !=, chained: 0 < x < 5) and and / or / not " +
    "give 1 or 0; a if condition else b.\n\n" +
    "Functions: abs, min, max, clamp(x, lo, hi), round, floor, ceil, sqrt, exp, log, log10, " +
    "sin, cos; dewpoint(t, rh), abs_humidity(t, rh), rel_humidity(t, ah).\n" +
    "Missing data: isvalid(x) is 1 or 0; coalesce(a, b, …) is the first valid one. Otherwise a " +
    "missing input makes the output missing.\n" +
    "Calendar: hour_local, hour_utc (0–24, minutes as a fraction), day_of_week (Monday 0), " +
    "day_of_year (1 = 1 January).",
};

const KIND_PREFIX = { sensor: "", var: "ƒ ", model: "◆ " };

function signalLabel(s) {
  const unit = s.unit_display ? ` (${s.unit_display})` : "";
  const state = s.kind === "model" && s.state && s.state !== "active" ? ` · ${s.state}` : "";
  return `${KIND_PREFIX[s.kind] || ""}${s.label}${unit}${state}`;
}

/** An input row's reference, its keys in one fixed order (compared as JSON text). */
function refOf(row) {
  if (row.model) {
    const out = { model: row.model, uid: row.uid, output: row.output };
    if (row.view && row.view !== "target") out.view = row.view;
    return out;
  }
  if (row.var) return { var: row.var, output: row.output };
  return { node: row.node, field: row.field };
}

/** A small line chart of the last 24 h: an SVG polyline, gaps left open. */
export function sparkline(series, { width = 180, height = 28 } = {}) {
  const values = (series && series.values) || [];
  const valid = values.filter((v) => v !== null);
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("width", width);
  svg.setAttribute("height", height);
  svg.setAttribute("class", "sparkline");
  if (!valid.length) return svg;
  const lo = Math.min(...valid);
  const hi = Math.max(...valid);
  const span = hi - lo || 1;
  const x = (i) => (values.length > 1 ? (i / (values.length - 1)) * (width - 2) + 1 : width / 2);
  const y = (v) => height - 2 - ((v - lo) / span) * (height - 4);
  let d = "";
  let pen = false;
  values.forEach((v, i) => {
    if (v === null) { pen = false; return; }
    d += `${pen ? "L" : "M"}${x(i).toFixed(1)},${y(v).toFixed(1)} `;
    pen = true;
  });
  const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
  path.setAttribute("d", d.trim());
  svg.append(path);
  const title = document.createElementNS("http://www.w3.org/2000/svg", "title");
  const times = series.times || [];
  title.textContent = `last 24 h: ${lo.toPrecision(4)} … ${hi.toPrecision(4)}` +
    (times.length ? `\n${times[0]} – ${times[times.length - 1]}` : "");
  svg.append(title);
  return svg;
}

/**
 * Open the variable form in `slot`.
 *
 * @param {HTMLElement} slot
 * @param {{mode: string, from: (string|null)}} what  mode: new | edit | duplicate
 * @param {{onDone: (result: ({message: string, id: string}|null)) => void}} hooks
 */
export async function openVariableForm(slot, { mode, from = null }, { onDone }) {
  const first = await api.post("variableResolve", { as: mode, from, options: true });
  const options = first.options;
  let draft = structuredClone(first.resolved);
  const touched = new Set();
  let bindings = [];
  let edits = 0;
  let seq = 0;
  let timer = null;
  let pending = Promise.resolve();
  let closed = false;

  const close = forms.register(slot, () => { closed = true; clearTimeout(timer); });
  const top = h("div", { class: "errors", hidden: true });
  const board = messageBoard(top);
  const summary = h("span", { class: "meta warn save-summary" });
  const previewBox = h("div", { class: "var-preview" });

  // The server's JSON has its keys sorted; refOf puts a reference in the
  // order this page compares in (searchSelect matches values as JSON text).
  const signalOptions = options.signals.map((s) => ({ label: signalLabel(s), value: refOf(s.ref), group: s.group }));
  const defaults = new Map(options.signals.map((s) => [JSON.stringify(refOf(s.ref)), s]));
  const unitList = h("datalist", { id: `units-${Math.random().toString(36).slice(2)}` },
    options.units.map((u) => h("option", { value: u })));

  /* ---- resolve ----------------------------------------------------- */
  function schedule() {
    clearTimeout(timer);
    timer = setTimeout(resolveNow, RESOLVE_DEBOUNCE_MS);
  }
  function touch(path) {
    touched.add(path);
    edits += 1;
    schedule();
  }
  function resolveNow() {
    clearTimeout(timer);
    timer = null;
    const mine = ++seq;
    const at = edits;
    pending = api.post("variableResolve", { as: mode, from, draft, touched: [...touched] })
      .then((result) => {
        if (closed || mine !== seq || edits !== at) return;
        apply(result);
      })
      .catch((e) => { if (!closed && mine === seq) board.note(`Could not check the form: ${ui.errorText(e)}`); });
    return pending;
  }
  async function flush() {
    if (timer) await resolveNow();
    else await pending;
  }
  function apply(result) {
    draft = structuredClone(result.resolved);
    if ((draft.inputs || []).length + 1 !== inputsBody.children.length) renderInputs();
    if ((draft.params || []).length !== paramsBody.children.length) renderParams();
    if ((draft.outputs || []).length !== outputsBody.children.length) renderOutputs();
    refreshBindings();
    board.show(result.errors, result.hints);
    renderPreview(result);
    const count = Object.keys(result.errors || {}).length;
    ui.setText(summary, count ? `${count} problem${count === 1 ? "" : "s"} to fix before saving` : "");
  }

  /* ---- bound inputs ------------------------------------------------- */
  function refreshBindings() {
    bindings = bindings.filter((b) => b.el.isConnected);
    for (const b of bindings) {
      if (b.el === document.activeElement) continue;
      b.show(getPath(draft, b.path));
    }
  }
  function input(path, { cls = "", placeholder = "", type = "text", attrs = {},
    read = (v) => (v === null || v === undefined ? "" : String(v)), write = (t) => t } = {}) {
    const el = h("input", { type, class: cls, placeholder, ...attrs });
    const show = (v) => { el.value = read(v); };
    show(getPath(draft, path));
    el.addEventListener("input", () => { setPath(draft, path, write(el.value)); touch(path); });
    el.addEventListener("blur", () => show(getPath(draft, path)));
    bindings.push({ path, el, show });
    return el;
  }
  const removeButton = (title, onclick) => h("button", { class: "arrow", title, onclick }, "✕");

  /** Removing row i of a list: the touched paths after it move up. */
  function dropRow(part, i) {
    draft[part].splice(i, 1);
    for (const path of [...touched]) {
      const m = new RegExp(`^${part}\\.(\\d+)(\\..*)?$`).exec(path);
      if (!m) continue;
      const n = Number(m[1]);
      if (n < i) continue;
      touched.delete(path);
      if (n > i) touched.add(`${part}.${n - 1}${m[2] || ""}`);
    }
    edits += 1;
    schedule();
  }

  /* ---- inputs ---------------------------------------------------------- */
  const inputsBody = h("div", { class: "channel-rows" });
  function inputRow(row, i) {
    const p = `inputs.${i}`;
    const current = row.node || row.var || row.model ? refOf(row) : null;
    const picker = ui.searchSelect(signalOptions, current, (ref) => {
      const old = draft.inputs[i];
      draft.inputs[i] = { alias: old.alias, ...ref };
      if (old.max_gap) draft.inputs[i].max_gap = old.max_gap;
      touch(`${p}.signal`);
    }, { placeholder: "sensor, variable or forecast…" });
    const info = defaults.get(JSON.stringify(current));
    return h("div", { class: "channel-row" },
      h("div", { class: "cells" },
        input(`${p}.alias`, { cls: "short", placeholder: "name" }),
        "=", picker,
        h("label", { class: "inline" }, "max gap ",
          input(`${p}.max_gap`, { cls: "short", placeholder: info && info.max_gap ? info.max_gap : "default" })),
        removeButton("Remove this input", () => { dropRow("inputs", i); renderInputs(); })),
      board.slot(p));
  }
  function newInputRow() {
    const picker = ui.searchSelect(signalOptions, null, (ref) => {
      draft.inputs = draft.inputs || [];
      draft.inputs.push({ alias: "", ...ref });
      touch(`inputs.${draft.inputs.length - 1}.signal`);
      renderInputs();
    }, { placeholder: "add an input: a sensor, variable or forecast…" });
    return h("div", { class: "channel-row new" }, h("div", { class: "cells" }, picker));
  }
  function renderInputs() {
    bindings = bindings.filter((b) => !b.path.startsWith("inputs."));
    board.drop("inputs.");
    ui.replace(inputsBody, (draft.inputs || []).map(inputRow), newInputRow());
  }

  /* ---- params ------------------------------------------------------------ */
  const paramsBody = h("div", { class: "channel-rows" });
  function paramRow(row, i) {
    const p = `params.${i}`;
    return h("div", { class: "channel-row" },
      h("div", { class: "cells" },
        input(`${p}.name`, { cls: "short", placeholder: "name" }), "=",
        input(`${p}.value`, { cls: "short", placeholder: "number" }),
        removeButton("Remove this parameter", () => { dropRow("params", i); renderParams(); })),
      board.slot(p));
  }
  function renderParams() {
    bindings = bindings.filter((b) => !b.path.startsWith("params."));
    board.drop("params.");
    ui.replace(paramsBody, (draft.params || []).map(paramRow));
  }
  const addParam = h("button", { class: "btn chip" }, "+ parameter");
  addParam.addEventListener("click", () => {
    draft.params = draft.params || [];
    draft.params.push({ name: "", value: "" });
    touch(`params.${draft.params.length - 1}.name`);
    renderParams();
  });

  /* ---- outputs ----------------------------------------------------------- */
  const outputsBody = h("div", { class: "channel-rows" });
  function outputRow(row, i) {
    const p = `outputs.${i}`;
    return h("div", { class: "channel-row" },
      h("div", { class: "cells" },
        input(`${p}.name`, { cls: "short", placeholder: "name" }), "=",
        input(`${p}.expr`, { cls: "grow-input formula", placeholder: "e.g. storage room - outside",
          attrs: { spellcheck: "false" } }),
        input(`${p}.unit`, { cls: "short", placeholder: "unit", attrs: { list: unitList.id } }),
        removeButton("Remove this output", () => { dropRow("outputs", i); renderOutputs(); })),
      board.slot(p));
  }
  function renderOutputs() {
    bindings = bindings.filter((b) => !b.path.startsWith("outputs."));
    board.drop("outputs.");
    ui.replace(outputsBody, (draft.outputs || []).map(outputRow));
  }
  const addOutput = h("button", { class: "btn chip" }, "+ output");
  addOutput.addEventListener("click", () => {
    draft.outputs = draft.outputs || [];
    draft.outputs.push({ name: "", expr: "" });
    touch(`outputs.${draft.outputs.length - 1}.name`);
    renderOutputs();
  });

  /* ---- preview ------------------------------------------------------------ */
  function renderPreview(result) {
    const preview = result.preview;
    if (!preview) {
      ui.replace(previewBox, h("div", { class: "empty section-note" },
        Object.keys(result.errors || {}).length ? "The preview appears once the form has no errors."
          : "No preview."));
      return;
    }
    if (preview.reason && !(preview.outputs || []).length) {
      ui.replace(previewBox, h("div", { class: "empty section-note" }, preview.reason));
      return;
    }
    ui.replace(previewBox, h("table", { class: "grid compact" },
      h("tbody", null, preview.outputs.map((o) => h("tr", null,
        h("td", null, o.name),
        h("td", { class: o.value_text ? "" : "warn" }, o.value_text || o.reason || "—"),
        h("td", null, o.sparkline ? sparkline(o.sparkline) : null))))));
  }

  /* ---- save ---------------------------------------------------------------- */
  const isEdit = mode === "edit";
  const route = isEdit ? "variableUpdate" : "variableCreate";
  const save = h("button", { class: "btn primary" }, "Save");
  ui.needs(save, route, "write_config");
  const cancel = h("button", { class: "btn" }, "Cancel");
  cancel.addEventListener("click", () => { close(); onDone(null); });
  save.addEventListener("click", () => ui.busy(save, async () => {
    await flush();
    try {
      const result = isEdit
        ? await api.post(route, { draft }, { id: from })
        : await api.post(route, { as: mode, from, draft });
      close();
      onDone({ message: result.message, id: result.variable.id });
    } catch (e) {
      const errors = refusal(e);
      board.show(errors, {});
      const n = Object.keys(errors).length;
      ui.setText(summary, `Not saved: ${n === 1 ? "this needs" : "these need"} fixing first (marked above).`);
    }
  }));

  const heading = mode === "edit" ? `Edit variable ${from}`
    : mode === "duplicate" ? `New variable from ${from}` : "New variable";
  ui.replace(slot, h("div", { class: "editor model-form" },
    h("div", { class: "heading" }, heading, ui.info(EXPLAIN.language)),
    mode === "edit" ? ui.note("Editing changes the variable's whole history at once, everywhere it " +
      "is shown live. Data sets keep the copy they froze and are flagged “variable changed”.") : null,
    top, unitList,
    labelled("name", input("name", { cls: "wide", placeholder: "e.g. Storage room vs outside" })),
    board.slot("name"),
    h("div", { class: "part" }, "Inputs", ui.info(EXPLAIN.inputs)),
    board.slot("inputs"),
    inputsBody,
    h("div", { class: "part" }, "Parameters", ui.info(EXPLAIN.params)),
    board.slot("params"),
    paramsBody,
    h("div", { class: "row" }, addParam),
    h("div", { class: "part" }, "Outputs", ui.info(EXPLAIN.outputs)),
    board.slot("outputs"),
    outputsBody,
    h("div", { class: "row" }, addOutput),
    h("div", { class: "part" }, explained("Preview", "Each output now, and over the last 24 hours, " +
      "computed by the server from the recorded data with the inputs held by their max gap.")),
    previewBox,
    h("div", { class: "row", style: { marginTop: "1.2em" } }, save, cancel, summary)));

  renderInputs();
  renderParams();
  renderOutputs();
  board.show(first.errors, first.hints);
  renderPreview(first);
  if (mode !== "new") resolveNow();      // the preview of an existing variable
}
