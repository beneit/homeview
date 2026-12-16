/**
 * The Models tab's forms (designs/model-design.md, "Step 2 — Models" and
 * "Form helpers"):
 *
 *   openModelForm   add a model (blank, or "copy settings from" any model)
 *                   or edit one
 *   openPortPanel   port a model to another version of its lineage, or
 *                   retrain it there
 *
 * Like the data set form, the model form keeps one draft and none of the
 * rules: every change marks its path as touched and, after a short pause,
 * posts {draft, touched} to api/models/models/resolve. The answer fills
 * in the defaults (a new type's parameters, `every` from the data set's
 * frequency), the errors and hints by field (an input the data set does
 * not offer, a model that could be saved but not trained). The parameter
 * fields are generated from the registry entry of the chosen type.
 */
import * as api from "../api.js";
import * as ui from "../ui.js";
import { explained, formSlots, getPath, labelled, messageBoard, refusal, setPath } from "./form-kit.js";

const { h } = ui;
const RESOLVE_DEBOUNCE_MS = 300;
const PARTS = [
  { key: "channels", label: "channels" },
  { key: "lags", label: "lags" },
  { key: "calendar", label: "calendar" },
];

const forms = formSlots();
const register = forms.register;

/** Close every form (the tab unmounts). */
export const closeAll = forms.closeAll;

const EXPLAIN = {
  type: "What kind of model. Persistence and seasonal persistence are yardsticks: they " +
    "learn nothing and show what a real model has to beat. Types that need a library which " +
    "is not installed are listed, but cannot be chosen.",
  target_mode: "Level: the model predicts the value at t + h. Delta: it predicts the change " +
    "from now, which is added to the current value. Tree models (gradient boosting) cannot " +
    "predict levels they never saw in training; delta mode often helps them.",
  inputs: "What the model sees: a subset of what the data set offers. “all” follows the " +
    "data set, also when a new version offers more. The targets and horizons are always all " +
    "of the data set's, so every model in the table predicts the same cells.",
  every: "How often the model predicts, once it is active. It must divide 24 h and be a " +
    "multiple of the data set's frequency; models with the same `every` run together.",
  copy: "Copies the type, parameters, target mode, options and `every` of any model, also " +
    "from another data set. Never its inputs: those come from this data set (all of them, " +
    "to start with).",
};

/* ------------------------------------------------------------------ *
 *  The model form                                                     *
 * ------------------------------------------------------------------ */

/**
 * Open the model form in `slot`.
 *
 * @param {HTMLElement} slot
 * @param {{mode: string, dataset?: string, from?: string, copy?: string, name?: string}} what
 *   mode "new" (on `dataset`, optionally copying settings from model `copy`)
 *   or "edit" (model `from`); `name` keeps a typed name when the form is
 *   reopened with another model to copy from
 * @param {{onDone: (result: ({message: string, id: string}|null)) => void}} hooks
 */
export async function openModelForm(slot, { mode, dataset = null, from = null, copy = null, name = "" },
  { onDone }) {
  const request = { as: mode, dataset, from, copy };
  const first = await api.post("modelResolve", { ...request, options: true });
  const options = first.options;
  const types = Object.fromEntries(options.types.map((t) => [t.type, t]));
  let draft = structuredClone(first.resolved);
  if (name && !draft.name) draft.name = name;
  const touched = new Set(name ? ["name"] : []);
  let bindings = [];
  let edits = 0;
  let seq = 0;
  let timer = null;
  let pending = Promise.resolve();
  let closed = false;

  const close = register(slot, () => {
    closed = true;
    clearTimeout(timer);
  });
  const top = h("div", { class: "errors", hidden: true });
  const board = messageBoard(top);

  /* ---- talking to resolve ------------------------------------------- */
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
    pending = api.post("modelResolve", { ...request, draft, touched: [...touched] })
      .then((result) => {
        if (closed || mine !== seq || edits !== at) return;
        apply(result);
      })
      .catch((e) => {
        if (!closed && mine === seq) board.note(`Could not check the form: ${ui.errorText(e)}`);
      });
    return pending;
  }

  async function flush() {
    if (timer) await resolveNow();
    else await pending;
  }

  let shownType = draft.model;
  function apply(result) {
    draft = structuredClone(result.resolved);
    if (draft.model !== shownType) renderType();
    refreshBindings();
    board.show(result.errors, result.hints);
    const count = Object.keys(result.errors || {}).length;
    ui.setText(summary, count ? `${count} problem${count === 1 ? "" : "s"} to fix before it can be saved` : "");
  }

  /* ---- bound inputs --------------------------------------------------- */
  function refreshBindings() {
    bindings = bindings.filter((b) => b.el.isConnected);
    for (const b of bindings) {
      if (b.el === document.activeElement) continue;
      b.show(getPath(draft, b.path));
    }
  }

  function input(path, { type = "text", read = (v) => (v === null || v === undefined ? "" : String(v)),
    write = (t) => t, cls = "", placeholder = "", attrs = {} } = {}) {
    const el = h("input", { type, class: cls, placeholder, ...attrs });
    const show = (value) => { el.value = read(value); };
    show(getPath(draft, path));
    el.addEventListener("input", () => {
      setPath(draft, path, write(el.value));
      touch(path);
    });
    el.addEventListener("blur", () => show(getPath(draft, path)));
    bindings.push({ path, el, show });
    return el;
  }

  function checkbox(path, label) {
    const el = h("input", { type: "checkbox", checked: !!getPath(draft, path) });
    el.addEventListener("change", () => {
      setPath(draft, path, el.checked);
      touch(path);
    });
    bindings.push({ path, el, show: (v) => { el.checked = !!v; } });
    return h("label", { class: "check" }, el, ` ${label}`);
  }

  function choice(path, choices, { onPick } = {}) {
    const el = h("select", null, choices.map((c) => h("option", { value: c.value, disabled: !!c.disabled }, c.label)));
    el.value = getPath(draft, path) || "";
    el.addEventListener("change", () => {
      setPath(draft, path, el.value);
      if (onPick) onPick(el.value);
      touch(path);
    });
    bindings.push({ path, el, show: (v) => { el.value = v || ""; } });
    return el;
  }

  /* ---- type, parameters, options -------------------------------------- */
  const typeChoices = [{ value: "", label: "choose a type…", disabled: true },
    ...options.types.map((t) => ({ value: t.type, disabled: !t.available,
      label: t.available ? t.label : `${t.label} — ${t.reason}` }))];
  const typeBox = h("div");

  /** A parameter's field, by the type the registry gives it. */
  function paramField(p) {
    const path = `params.${p.name}`;
    if (p.type === "bool") return checkbox(path, p.name);
    const numeric = p.type === "int" || p.type === "float";
    const attrs = numeric ? { step: p.type === "int" ? "1" : "any",
      min: p.min === null || p.min === undefined ? undefined : String(p.min),
      max: p.max === null || p.max === undefined ? undefined : String(p.max) } : {};
    return h("label", { class: "inline" }, `${p.name} `,
      input(path, {
        type: numeric ? "number" : "text", cls: "short", attrs,
        write: numeric ? (t) => (t.trim() === "" ? null : Number(t)) : (t) => t,
        placeholder: String(p.default),
      }),
      h("span", { class: "unit" }, p.type === "duration" ? " e.g. 24h" : ""));
  }

  function renderType() {
    shownType = draft.model;
    bindings = bindings.filter((b) => !b.path.startsWith("params.") && !b.path.startsWith("options."));
    board.drop("params");
    board.drop("options");
    const t = types[draft.model];
    ui.replace(typeBox,
      t && t.description ? h("div", { class: "section-note type-note" }, t.description) : null,
      t && t.params.length
        ? [labelled("parameters", h("div", { class: "days" }, t.params.map(paramField))), board.slot("params")]
        : t ? labelled("parameters", h("span", { class: "meta" }, "none")) : null,
      t && t.options.length
        ? [labelled("options", h("div", { class: "days" }, t.options.map((o) => checkbox(`options.${o.name}`, o.name)))),
          board.slot("options")]
        : null);
  }

  /* ---- inputs ----------------------------------------------------------- */
  /**
   * One part of the input selection: "all", or a subset of what the data
   * set offers. Unticking "all" starts the subset at everything, so the
   * user takes away rather than rebuilds.
   */
  function inputPart(part, offered) {
    const path = `inputs.${part}`;
    const allBox = h("input", { type: "checkbox" });
    const boxes = offered.map((o) => ({ value: o.value, el: h("input", { type: "checkbox" }), label: o.label }));
    function show(value) {
      const all = value === "all";
      allBox.checked = all;
      const chosen = new Set(all ? offered.map((o) => o.value) : value || []);
      boxes.forEach((b) => {
        b.el.checked = chosen.has(b.value);
        b.el.disabled = all;
      });
    }
    allBox.addEventListener("change", () => {
      setPath(draft, path, allBox.checked ? "all" : offered.map((o) => o.value));
      show(getPath(draft, path));
      touch(path);
    });
    boxes.forEach((b) => b.el.addEventListener("change", () => {
      setPath(draft, path, boxes.filter((x) => x.el.checked).map((x) => x.value));
      touch(path);
    }));
    const el = h("div", { class: "days" },
      h("label", { class: "check" }, allBox, " all"),
      offered.length
        ? boxes.map((b) => h("label", { class: "check" }, b.el, ` ${b.label}`))
        : h("span", { class: "meta" }, "the data set offers none"));
    show(getPath(draft, path));
    bindings.push({ path, el, show });
    return el;
  }

  /* ---- copy settings from ------------------------------------------- */
  let copyRow = null;
  if (mode === "new") {
    const picker = ui.select([{ label: "nothing (start blank)", value: null }, ...options.copyable], copy,
      (value) => {
        openModelForm(slot, { mode, dataset, copy: value, name: draft.name }, { onDone })
          .catch((e) => board.note(ui.errorText(e)));
      });
    picker.disabled = !options.copyable.length;
    copyRow = labelled(explained("copy from", EXPLAIN.copy), picker);
  }

  /* ---- buttons ------------------------------------------------------- */
  const summary = h("span", { class: "meta warn save-summary" });
  const saveRoute = mode === "edit" ? "modelUpdate" : "modelCreate";
  const saveButton = h("button", { class: "btn primary" }, "Save");
  ui.needs(saveButton, saveRoute, "write_config");
  const trainButton = mode === "new"
    ? h("button", { class: "btn primary", title: "Save, then queue its training" }, "Save and train")
    : null;
  if (trainButton) ui.needs(trainButton, saveRoute, "models_runtime");
  const cancel = h("button", { class: "btn" }, "Cancel");
  cancel.addEventListener("click", () => { close(); onDone(null); });

  async function save(button, train) {
    await ui.busy(button, async () => {
      await flush();
      ui.setText(summary, "");
      try {
        const result = mode === "edit"
          ? await api.post("modelUpdate", { draft }, { id: from })
          : await api.post("modelCreate", { dataset, draft, train });
        close();
        onDone({ message: result.message, id: result.model.id });
      } catch (e) {
        const errors = refusal(e);
        board.show(errors, {});
        const count = Object.keys(errors).length;
        ui.setText(summary, `Not saved: ${count === 1 ? "this needs" : "these need"} fixing first (marked above).`);
      }
    });
  }
  saveButton.addEventListener("click", () => save(saveButton, false));
  if (trainButton) trainButton.addEventListener("click", () => save(trainButton, true));

  const heading = mode === "edit" ? `Edit model ${from}` : `New model on ${first.dataset.id}`;
  ui.replace(slot, h("div", { class: "editor model-form" },
    h("div", { class: "heading" }, heading,
      ui.info(mode === "edit"
        ? "Changing the type, parameters, target mode, inputs or options marks a trained model " +
          "“changed since training”: retrain it to apply them. The name and `every` change nothing that is fitted."
        : "A model learns from the training part of this data set and is scored on its test part, " +
          "the same samples for every model here.")),
    top,
    copyRow,
    labelled("name", input("name", { cls: "wide", placeholder: "what this model is, e.g. Living room GBM" })),
    board.slot("name"),
    labelled(explained("type", EXPLAIN.type), choice("model", typeChoices)),
    board.slot("model"),
    typeBox,
    labelled(explained("target mode", EXPLAIN.target_mode), choice("target_mode", options.target_modes)),
    board.slot("target_mode"),
    h("div", { class: "part" }, "Inputs", ui.info(EXPLAIN.inputs)),
    PARTS.map((p) => [labelled(p.label, inputPart(p.key, options[p.key])), board.slot(`inputs.${p.key}`)]),
    board.slot("inputs"),
    h("div", { class: "part" }, "Execution"),
    labelled(explained("every", EXPLAIN.every), input("every", { cls: "short" }),
      h("span", { class: "unit" }, "predictions start with execution, in a later step")),
    board.slot("every"),
    h("div", { class: "row", style: { marginTop: "1.2em" } }, saveButton, trainButton, cancel, summary)));

  renderType();
  board.show(first.errors, first.hints);
  slot.querySelector("input.wide")?.focus();
}

/* ------------------------------------------------------------------ *
 *  Port to another version / retrain there                           *
 * ------------------------------------------------------------------ */

/**
 * The other built versions of the model's lineage, each with what the
 * compatibility check says about porting the model there (weights kept)
 * or retraining it there (fitted afresh, then moved).
 *
 * @param {HTMLElement} slot
 * @param {Object} detail  the api/models/models/<id> document
 * @param {{onDone: (message: (string|null)) => void}} hooks
 */
export function openPortPanel(slot, detail, { onDone }) {
  const close = register(slot, () => {});
  const feedback = h("div", { class: "feedback" });
  const trained = detail.state !== "untrained";

  function action(label, check, route, feature, to) {
    const button = h("button", { class: "btn", title: check.ok ? "" : check.blocked.join("; ") }, label);
    if (!check.ok) {
      button.disabled = true;
      button.classList.add("unavailable");
      return button;
    }
    ui.needs(button, route, feature);
    button.addEventListener("click", () => ui.busy(button, async () => {
      try {
        const result = await api.post(route, { to }, { id: detail.id });
        close();
        onDone(result.message);
      } catch (e) {
        ui.setText(feedback, ui.errorText(e));
      }
    }));
    return button;
  }

  const rows = detail.targets.map((t) => {
    const warnings = [...new Set([...t.port.warnings, ...t.retrain.warnings])].filter((w) => !/^untrained/.test(w));
    return h("tr", null,
      h("td", null, t.id),
      h("td", null,
        h("div", { class: "row" },
          action("Port here", t.port, "modelPort", trained ? "models_runtime" : "write_config", t.id),
          action(trained ? "Retrain here" : "Train here", t.retrain, "modelRetrain", "models_runtime", t.id)),
        !t.port.ok ? h("div", { class: "meta" }, `port: ${t.port.blocked.join("; ")}`) : null,
        !t.retrain.ok ? h("div", { class: "meta" }, `retrain: ${t.retrain.blocked.join("; ")}`) : null,
        warnings.map((w) => h("div", { class: "meta warn" }, `⚠ ${w}`))));
  });

  const cancel = h("button", { class: "btn" }, "Close");
  cancel.addEventListener("click", () => { close(); onDone(null); });
  ui.replace(slot, h("div", { class: "editor" },
    h("div", { class: "heading" }, `Move ${detail.name} to another version of its lineage`,
      ui.info("Port: the model moves as it is; its weights and scaler stay, its test metrics are " +
        "recomputed on the version's test part, its live metrics are kept.\n\nRetrain: it is " +
        "fitted afresh on the version's training part, then moves; its live metrics start over.")),
    h("div", { class: "meta" }, `It is on ${detail.dataset.id} now.`),
    h("table", { class: "grid compact" },
      h("thead", null, h("tr", null, h("th", null, "Version"), h("th", null, ""))),
      h("tbody", null, rows)),
    feedback,
    h("div", { class: "row", style: { marginTop: "1em" } }, cancel)));
}
