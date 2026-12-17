/**
 * The Data tab's forms (designs/model-design.md, "Form helpers"):
 *
 *   openDatasetForm     new data set, from template, edit as new version,
 *                       refresh to now, edit a draft (a draft may be saved
 *                       unfinished; it is built once it has no errors)
 *   openExclusionForm   add or edit a global exclusion
 *   openBehaviourForm   a data set's name and live half-life (no version)
 *   openPortDialog      after a new version: what happens to the models of
 *                       the old one (port, retrain or leave each)
 *
 * The data set form has the most live behaviour in the tab, and none of it
 * is written here. The form keeps one draft. Every change marks its path
 * as touched and, after a short pause, posts {draft, touched} to
 * api/models/datasets/resolve; the answer is the draft with every default
 * filled in (max_gap following the horizons, fill and scale following the
 * chosen sensor, the applicable global exclusions), the errors and hints by
 * field, and what is locked. The page shows the answer in every field the
 * user is not typing in. Saving posts the draft as it was last shown, and
 * the server resolves it once more, so what is saved is what the form showed.
 *
 * A channel is a sensor, a formula variable (ƒ, frozen by the server into
 * a program whose inputs get their own fill and max gap here) or a model
 * output (◆, an input only). In a new version, "Replace with…" swaps a
 * channel for another signal and records what it stands in for, so the
 * port can map the models' fitted inputs to it.
 */
import * as api from "../api.js";
import * as ui from "../ui.js";
import { explained, formSlots, getPath, labelled, messageBoard, refusal, setPath } from "./form-kit.js";

const { h } = ui;
const RESOLVE_DEBOUNCE_MS = 300;
const TARGET_ROLES = ["target", "both"];

const forms = formSlots();
const register = forms.register;

/** Close every form (the tab unmounts). */
export const closeAll = forms.closeAll;

/** "2026-10-12T00:00:00+02:00" -> "2026-10-12T00:00", what a datetime-local field shows. */
const localInput = (iso) => (typeof iso === "string" ? iso.slice(0, 16) : "");
const localText = (iso) => localInput(iso).replace("T", " ") || "—";
const listText = (value) => (Array.isArray(value) ? value.join(", ") : value || "");
const listValue = (text) => text.split(/[,;\s]+/).filter(Boolean);

/**
 * A channel's reference (what identifies it), whatever its kind, with its
 * keys in one fixed order, so two references compare as JSON text (the
 * server's JSON comes with its keys sorted).
 */
function refOf(c) {
  if (c.model) {
    const out = { model: c.model, uid: c.uid, output: c.output };
    if (c.view && c.view !== "target") out.view = c.view;
    return out;
  }
  if (c.var) return { var: c.var, output: c.output };
  return { node: c.node, field: c.field };
}
const keyOf = (c) => JSON.stringify(refOf(c));
const kindOf = (c) => (c.model ? "model" : c.var ? "var" : "sensor");
const hasRef = (c) => !!(c && ((c.node && c.field) || (c.var && c.output) || (c.model && c.output)));
/** Everything that follows from the reference, dropped when it changes. */
const DERIVED = ["node", "field", "var", "output", "model", "uid", "view", "fill", "max_gap", "scale",
  "program", "source_hash", "replaces"];
const numberValue = (text) => (text.trim() === "" ? null : Number(text));

const EXPLAIN = {
  horizons: "How far ahead the models predict. Every target channel is predicted at every " +
    "horizon, e.g. 15min, 1h, 8h, 24h: a few points ahead, not a curve. Each must be a " +
    "multiple of the frequency.\n\nHorizons and targets define what the data set is: " +
    "changing them later makes a new data set (from template), not a new version.",
  frequency: "The time grid every channel is resampled to: readings are averaged (or, for step " +
    "channels, the last value is held) into bins of this length, and gaps are determined based on it.\n\n" +
    "Lags, horizons and the stride are counted in these steps, so each must be a multiple of " +
    "it. A finer grid keeps more detail and makes the data set bigger; it rarely needs to be " +
    "finer than your shortest horizon divided by 15.",
  channels: "The sensors the data set is made of." +
    "Role: input (what models see), target (what they predict) or both.\n" +
    "Fill: linear interpolates between readings (sensors that report on a fixed interval); " +
    "step holds the last value (sensors that report on change).\n" +
    "Max gap: the longest silence still bridged; longer and the data breaks into a new " +
    "segment. The default follows the horizons for targets (1.5 × the shortest).\n" +
    "Scaled: standardised before training; off for yes/no and on/off values.",
  lags: "How far back the inputs look, in the same format as the horizons. For every input " +
    "channel, a model can see its value at each lag before the moment it predicts from: 0 is " +
    "the value now, 1h the value an hour earlier.\n\nSeveral lags let a model see trends " +
    "(rising, falling, how fast), e.g. 0, 15min, 1h, 3h. Each model can use a subset of what " +
    "is defined here.",
  calendar: "Inputs computed from the time itself, so a model can learn routines. Each is " +
    "encoded as a sine and a cosine, so the end of a cycle sits next to its start (23:59 next " +
    "to 00:00, Sunday next to Monday).\n\n" +
    "Hour of day (local): wall-clock time in your timezone, minutes included. It jumps by an " +
    "hour at a clock change in order to follow daily routines.\n" +
    "Hour of day (UTC): close to solar time, for what the sun drives.\n" +
    "Day of week: Monday to Sunday, local.\n" +
    "Day of year: the position in the year (leap years included); it tells a model little " +
    "unless the data set spans a year or more.",
  testset: "The most recent part of the data, held back from training. Every model on the " +
    "data set is scored on exactly these samples: data it has never seen, the same for all " +
    "models, so their scores compare.\n\nIt is the given fraction of the samples, but at " +
    "most the given number, so a long data set does not spend weeks on testing. A gap as " +
    "long as the longest horizon separates it from the training part, so no training target " +
    "falls inside the test period.",
  exclusions: "Time periods left out of this data set: no segment contains them.\n\n" +
    "Global exclusions that overlap the time range and concern these sensors are added on " +
    "automatically; Remove them or add your own that apply to this data set only.",
  stride: "How often a training sample is built from the grid. Each datum is one moment t: the " +
    "inputs at t (and their lags) and the targets at t + each horizon. At 5min, one sample " +
    "per 5 minutes.\n\nNeighbouring samples are almost the same, so a stride above the " +
    "frequency costs little accuracy and saves memory and training time. The test set's cap " +
    "counts examples, so the stride also decides how much time the test set spans.",
  halflife: "How fast the live metric forgets. Each model's error on live predictions is an " +
    "average in which an error one half-life old counts half as much as a new one.\n\n" +
    "Short: reacts quickly when a model gets worse, but is noisy. Long: steady. It can be " +
    "changed later without a new version.",
};

/* ------------------------------------------------------------------ *
 *  The data set form                                                  *
 * ------------------------------------------------------------------ */
const HEADINGS = {
  new: () => "New data set",
  template: (base) => `New data set from template: ${base.name}`,
  version: (base) => `New version of ${base.id}`,
  refresh: (base) => `Refresh ${base.id} to now`,
  draft: (base) => `Edit draft ${base.id}`,
};
const NOTES = {
  new: "Every default is filled in as you go and written into the file. A draft can be " +
    "saved unfinished and edited later; the data set is frozen once it is built.",
  template: "A new data set with its own lineage. Models are not copied.",
  version: "Targets and horizons are fixed within a lineage; to change them, use “New data " +
    "set from template”.",
  refresh: "The same data set with its end moved to now. Global exclusions that appeared " +
    "since are offered below.",
  draft: "A draft is edited in place until it is built.",
};

/**
 * Open the data set form in `slot`.
 *
 * @param {HTMLElement} slot
 * @param {{mode: string, from: (string|null), keep?: string}} what
 *   mode: new | template | version | refresh | draft; `from` the data set
 *   it starts from; `keep` (refresh) "start" or "duration"
 * @param {{onDone: (result: ({message: string, id: string}|null)) => void}} hooks
 */
export async function openDatasetForm(slot, { mode, from = null, keep = "start" }, { onDone }) {
  const first = await api.post("modelDatasetResolve", { as: mode, from, keep, options: true });
  const options = first.options;
  const base = first.base || null;
  let draft = structuredClone(first.resolved);
  let prefill = (first.prefill && first.prefill.exclusions) || [];
  const touched = new Set();
  let bindings = [];
  let edits = 0;
  let seq = 0;
  let timer = null;
  let pending = Promise.resolve();
  let closed = false;

  const locked = first.locked || [];
  const lockHorizons = locked.includes("horizons");
  const lockedKeys = new Set(locked.includes("channels[role=target|both]")
    ? (draft.channels || []).filter((c) => TARGET_ROLES.includes(c.role)).map(keyOf)
    : []);
  const canReplace = mode === "version" || mode === "refresh";

  const close = register(slot, () => {
    closed = true;
    clearTimeout(timer);
  });

  const top = h("div", { class: "errors", hidden: true });
  const board = messageBoard(top);
  const nodeLabel = Object.fromEntries(options.nodes.map((n) => [n.value, n.label]));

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
    pending = api.post("modelDatasetResolve", { as: mode, from, draft, touched: [...touched] })
      .then((result) => {
        // An answer to an older draft is dropped: a newer request follows.
        if (closed || mine !== seq || edits !== at) return;
        apply(result);
      })
      .catch((e) => {
        if (!closed && mine === seq) board.note(`Could not check the form: ${ui.errorText(e)}`);
      });
    return pending;
  }

  /** Wait until the draft has been resolved with every change made so far. */
  async function flush() {
    if (timer) await resolveNow();
    else await pending;
  }

  /** What the channel rows are drawn from: a change re-draws them. */
  const channelShape = () => JSON.stringify((draft.channels || []).map((c) => [keyOf(c), c.role,
    Object.keys((c.program && c.program.inputs) || {}), c.replaces ? keyOf(c.replaces) : null]));
  let shownShape = null;

  function apply(result) {
    draft = structuredClone(result.resolved);
    prefill = (result.prefill && result.prefill.exclusions) || [];
    if (channelShape() !== shownShape && !channelsBody.contains(document.activeElement)) renderChannels();
    renderExclusionsIfChanged();
    refreshBindings();
    board.show(result.errors, result.hints);
    const count = Object.keys(result.errors || {}).length;
    ui.setText(summary, count
      ? `${count} problem${count === 1 ? "" : "s"}: it can be saved as a draft, and built once fixed`
      : "");
  }

  /* ---- bound inputs --------------------------------------------------- */
  function refreshBindings() {
    bindings = bindings.filter((b) => b.el.isConnected);
    for (const b of bindings) {
      if (b.el === document.activeElement) continue;
      b.show(getPath(draft, b.path));
    }
  }

  /**
   * A text-like input bound to a path of the draft.
   * read: draft value -> shown text; write: typed text -> draft value.
   */
  function input(path, { type = "text", read = (v) => (v === null || v === undefined ? "" : String(v)),
    write = (t) => t, cls = "", placeholder = "", disabled = false, attrs = {} } = {}) {
    const el = h("input", { type, class: cls, placeholder, disabled, ...attrs });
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
    return label ? h("label", { class: "check" }, el, ` ${label}`) : el;
  }

  function choice(path, choices) {
    const el = h("select", null, choices.map((c) => h("option", { value: c.value }, c.label)));
    el.value = getPath(draft, path) || "";
    el.addEventListener("change", () => {
      setPath(draft, path, el.value);
      touch(path);
    });
    bindings.push({ path, el, show: (v) => { el.value = v || ""; } });
    return el;
  }

  /* ---- channels --------------------------------------------------------- */
  // The server's JSON has its keys sorted; refOf puts every reference in the
  // order this page compares in (searchSelect matches values as JSON text).
  const channelOptions = options.channels.map((c) => ({
    label: c.label, value: refOf(c.ref), group: c.group, kind: c.kind,
  }));
  const labelOfRef = new Map(options.channels.map((c) => [JSON.stringify(refOf(c.ref)), c.label]));
  const refLabel = (ref) => labelOfRef.get(JSON.stringify(refOf(ref))) ||
    (ref.model ? `◆ ${ref.model} · ${ref.output}${ref.view === "issued" ? " (issued)" : ""} (gone)`
      : ref.var ? `ƒ var:${ref.var}.${ref.output}` : `${ref.node}.${ref.field}`);
  const channelsBody = h("div", { class: "channel-rows" });

  // Filters for the sensor picker, one per unit (as the dashboard's
  // "Group by"): untick all but Power to find the power channels.
  const shownGroups = new Set(options.groups.map((g) => g.value));
  const groupBoxes = options.groups.map((g) => {
    const el = h("input", {
      type: "checkbox", checked: true,
      onchange: () => { if (el.checked) shownGroups.add(g.value); else shownGroups.delete(g.value); },
    });
    return { value: g.value, el, label: h("label", { class: "check" }, el, ` ${g.label}`) };
  });
  const setAllGroups = (on) => groupBoxes.forEach((g) => {
    g.el.checked = on;
    if (on) shownGroups.add(g.value); else shownGroups.delete(g.value);
  });
  const groupRow = labelled("show",
    h("div", { class: "days" }, groupBoxes.map((g) => g.label),
      h("button", { class: "btn chip", onclick: () => setAllGroups(true) }, "all"),
      h("button", { class: "btn chip", onclick: () => setAllGroups(false) }, "none")));
  const pickerFilter = (option) => shownGroups.has(option.group);
  /** Row i's list: the shown units, without the signals other rows have. */
  const filterFor = (i, extra = () => true) => (option) => pickerFilter(option) && extra(option) &&
    !(draft.channels || []).some((c, j) => j !== i && keyOf(c) === JSON.stringify(option.value));

  // The signal picked last: a new row's list opens there.
  let lastPicked = null;
  const anchorFor = (i) => () => {
    if (lastPicked) return lastPicked;
    for (let j = i - 1; j >= 0; j -= 1) {
      const c = draft.channels[j];
      if (hasRef(c)) return refOf(c);
    }
    return null;
  };

  function untouchChannel(i) {
    for (const path of [...touched]) if (path.startsWith(`channels.${i}.`)) touched.delete(path);
  }

  /** After channel `i` is removed, the touched paths of the ones after it move up. */
  function shiftTouched(i) {
    for (const path of [...touched]) {
      const m = /^channels\.(\d+)(\..*)?$/.exec(path);
      if (!m) continue;
      const n = Number(m[1]);
      if (n < i) continue;
      touched.delete(path);
      if (n > i) touched.add(`channels.${n - 1}${m[2] || ""}`);
    }
  }

  /** Put another signal in row i; its fill, scale and max gap follow its own defaults. */
  function setSignal(i, ref, extra = {}) {
    const c = draft.channels[i];
    DERIVED.forEach((k) => delete c[k]);
    Object.assign(c, ref, extra);
    if (ref.model) c.role = "input";
    lastPicked = refOf(ref);
    untouchChannel(i);
    touch(`channels.${i}.signal`);
    renderChannels();
    renderExclusionsIfChanged();
  }

  /** A formula channel's inputs: each with its own fill and max gap. */
  function leafRows(ch, p) {
    const program = ch.program || {};
    const leaves = Object.entries(program.inputs || {});
    if (!leaves.length) {
      return h("div", { class: "leaf-rows meta" }, ch.program ? "no inputs" : "the formula is frozen when the form is checked…");
    }
    return h("div", { class: "leaf-rows" },
      leaves.map(([alias, leaf]) => h("div", { class: "cells" },
        h("span", { class: "meta" }, `${alias} =`), h("span", null, refLabel(leaf)),
        choice(`${p}.program.inputs.${alias}.fill`, options.fills),
        h("label", { class: "inline" }, "max gap ", input(`${p}.program.inputs.${alias}.max_gap`, { cls: "short" })))),
      (program.steps || []).length ? h("div", { class: "meta" }, "computes: ",
        program.steps.map((st) => h("code", null, `${st.name} = ${st.expr}`)).flatMap((c, k) => (k ? ["; ", c] : [c])))
        : null,
      board.slot(`${p}.program`));
  }

  function channelRow(ch, i) {
    const p = `channels.${i}`;
    const kind = kindOf(ch);
    const key = hasRef(ch) ? keyOf(ch) : null;
    const isLocked = key !== null && lockedKeys.has(key);
    const picker = ui.searchSelect(channelOptions, key ? refOf(ch) : null, (value) => setSignal(i, value),
      { placeholder: "sensor, variable or forecast", filter: filterFor(i), anchor: anchorFor(i) });
    if (key && !labelOfRef.has(key)) picker.querySelector("input").value = refLabel(ch);
    if (isLocked) {
      picker.querySelector("input").disabled = true;
      picker.title = "a target of this lineage";
    }
    let roles = isLocked ? options.roles.filter((r) => TARGET_ROLES.includes(r.value)) : options.roles;
    if (kind === "model") roles = options.roles.filter((r) => r.value === "input");
    const remove = h("button", {
      class: "arrow", disabled: isLocked,
      title: isLocked ? "the targets are fixed within a lineage" : "Remove this channel",
    }, "✕");
    remove.addEventListener("click", () => {
      draft.channels.splice(i, 1);
      shiftTouched(i);
      edits += 1;
      renderChannels();
      renderExclusionsIfChanged();
      schedule();
    });
    // Replace with… (a new version): another signal stands in for this one.
    let replaceBox = null;
    let replaceButton = null;
    if (canReplace && key && !isLocked && !TARGET_ROLES.includes(ch.role)) {
      replaceBox = h("div", { class: "cells", hidden: true });
      replaceButton = h("button", { class: "btn chip", title: "Another signal stands in for this one: " +
        "the models on the previous version are ported to it as if it were the same input" }, "Replace with…");
      replaceButton.addEventListener("click", () => {
        if (!replaceBox.hidden) { replaceBox.hidden = true; return; }
        const old = refOf(ch.replaces || ch);
        ui.replace(replaceBox, h("span", { class: "meta" }, "stands in for it:"),
          ui.searchSelect(channelOptions, null, (value) => setSignal(i, value, { role: ch.role, replaces: old }),
            { placeholder: "the signal that replaces it", filter: filterFor(i, (o) => JSON.stringify(o.value) !== key) }));
        replaceBox.hidden = false;
        replaceBox.querySelector("input").focus();
      });
    }
    const cells = [picker, choice(`${p}.role`, roles)];
    if (kind === "var") {
      cells.push(h("span", { class: "meta", title: "a formula's fill and max gap are its inputs', below" }, "formula"));
    } else {
      cells.push(choice(`${p}.fill`, options.fills),
        h("label", { class: "inline" }, "max gap ", input(`${p}.max_gap`, { cls: "short" })));
    }
    cells.push(checkbox(`${p}.scale`, "scaled"), replaceButton, remove);
    return h("div", { class: "channel-row" },
      h("div", { class: "cells" }, cells),
      ch.replaces ? h("div", { class: "meta" }, `↳ stands in for ${refLabel(ch.replaces)}`) : null,
      replaceBox,
      kind === "var" ? leafRows(ch, p) : null,
      board.slot(p));
  }

  /**
   * The empty row at the end. It is not part of the draft: picking a signal
   * in it adds the channel, and a new empty row appears below.
   */
  function newChannelRow() {
    const i = (draft.channels || []).length;
    const picker = ui.searchSelect(channelOptions, null, (value) => {
      draft.channels = draft.channels || [];
      draft.channels.push({ ...value, role: "input" });
      lastPicked = refOf(value);
      touch(`channels.${i}.signal`);
      renderChannels();
      renderExclusionsIfChanged();
    }, { placeholder: "add a sensor, variable or forecast…", filter: filterFor(i), anchor: anchorFor(i) });
    const remove = h("button", { class: "arrow", disabled: true, title: "nothing chosen yet" }, "✕");
    return h("div", { class: "channel-row new" }, h("div", { class: "cells" }, picker, remove));
  }

  function renderChannels() {
    bindings = bindings.filter((b) => !b.path.startsWith("channels."));
    board.drop("channels.");
    ui.replace(channelsBody, (draft.channels || []).map(channelRow), newChannelRow());
    shownShape = channelShape();
  }

  /* ---- exclusions -------------------------------------------------------- */
  const exclusionsBox = h("div");
  let exclusionsShown = null;

  /** The sensors' nodes the draft reads, directly or as formula inputs. */
  function draftNodes() {
    const nodes = [];
    (draft.channels || []).forEach((c) => {
      if (kindOf(c) === "sensor" && c.node) nodes.push(c.node);
      Object.values((c.program && c.program.inputs) || {}).forEach((leaf) => {
        if (!leaf.model && leaf.node) nodes.push(leaf.node);
      });
    });
    return [...new Set(nodes)];
  }

  function exclusionRow(ex, i) {
    const p = `exclusions.${i}`;
    const remove = h("button", { class: "arrow", title: "Leave this span in the data set" }, "✕");
    remove.addEventListener("click", () => {
      draft.exclusions.splice(i, 1);
      touch("exclusions");
      renderExclusions();
    });
    if (ex.source) {
      const nodes = (ex.nodes || []).map((n) => nodeLabel[n] || n).join(", ") || "all channels";
      return h("div", { class: "exclusion-row" },
        h("div", { class: "cells" },
          h("span", null, `${localText(ex.start)} – ${localText(ex.end)}`),
          h("span", { class: "meta" }, `${nodes}${ex.note ? ` · ${ex.note}` : ""} · global ${ex.source}`),
          remove),
        board.slot(p));
    }
    const nodes = draftNodes();
    const chosen = new Set(ex.nodes || []);
    const nodeBoxes = nodes.map((node) => h("label", { class: "check" },
      h("input", {
        type: "checkbox", checked: chosen.has(node),
        onchange: (e) => {
          if (e.target.checked) chosen.add(node);
          else chosen.delete(node);
          draft.exclusions[i].nodes = nodes.filter((n) => chosen.has(n));
          touch(`${p}.nodes`);
          touch("exclusions");
        },
      }), ` ${nodeLabel[node] || node}`));
    const local = { type: "datetime-local", read: localInput };
    return h("div", { class: "exclusion-row" },
      h("div", { class: "cells" },
        input(`${p}.start`, local), "–", input(`${p}.end`, local),
        input(`${p}.note`, { placeholder: "why", cls: "grow-input" }),
        remove),
      h("div", { class: "cells meta" }, "only for: ", nodeBoxes.length ? nodeBoxes : "—",
        " (none ticked: every channel)"),
      board.slot(p));
  }

  function renderExclusions() {
    bindings = bindings.filter((b) => !b.path.startsWith("exclusions."));
    board.drop("exclusions.");
    const own = h("button", { class: "btn", title: "Exclude a span from this data set only" }, "+ Own exclusion");
    own.addEventListener("click", () => {
      draft.exclusions = draft.exclusions || [];
      draft.exclusions.push({ source: null, start: draft.start || "", end: draft.start || "", nodes: [], note: "" });
      touch("exclusions");
      renderExclusions();
    });
    const offered = prefill.map((ex) => {
      const add = h("button", { class: "btn chip", title: "Apply this global exclusion" }, "+ apply");
      add.addEventListener("click", () => {
        draft.exclusions = [...(draft.exclusions || []), ex];
        prefill = prefill.filter((x) => x !== ex);
        touch("exclusions");
        renderExclusions();
      });
      return h("div", { class: "exclusion-row offered" }, h("div", { class: "cells" },
        h("span", null, `${localText(ex.start)} – ${localText(ex.end)}`),
        h("span", { class: "meta" }, `${ex.note || ""} · global ${ex.source}, not applied`), add));
    });
    ui.replace(exclusionsBox,
      (draft.exclusions || []).length
        ? draft.exclusions.map(exclusionRow)
        : h("div", { class: "empty section-note" }, "No exclusions."),
      offered,
      h("div", { class: "row" }, own));
    exclusionsShown = exclusionsKey();
  }

  function exclusionsKey() {
    return JSON.stringify([draft.exclusions || [], prefill, draftNodes()]);
  }

  function renderExclusionsIfChanged() {
    if (exclusionsBox.contains(document.activeElement)) return;
    if (exclusionsKey() !== exclusionsShown) renderExclusions();
  }

  /* ---- calendar ------------------------------------------------------------ */
  const calendarBoxes = options.calendar.map((c) => {
    const el = h("input", {
      type: "checkbox",
      onchange: () => {
        const chosen = calendarBoxes.filter((x) => x.el.checked).map((x) => x.value);
        setPath(draft, "inputs.calendar", chosen);
        touch("inputs.calendar");
      },
    });
    return { value: c.value, el, label: h("label", { class: "check" }, el, ` ${c.label}`) };
  });
  const calendarBox = h("div", { class: "days" }, calendarBoxes.map((c) => c.label));
  const showCalendar = (list) => {
    calendarBoxes.forEach((x) => { x.el.checked = (list || []).includes(x.value); });
  };
  showCalendar(getPath(draft, "inputs.calendar"));
  bindings.push({ path: "inputs.calendar", el: calendarBox, show: showCalendar });

  /* ---- the form ---------------------------------------------------------- */
  const summary = h("span", { class: "meta warn save-summary" });
  const isDraft = mode === "draft";
  const saveRoute = isDraft ? "modelDatasetUpdate" : "modelDatasetCreate";
  const saveButton = h("button", { class: "btn primary" }, isDraft ? "Save draft" : "Save as draft");
  ui.needs(saveButton, saveRoute, "write_config");
  const buildButton = h("button", { class: "btn primary", title: "Save, then build the data set" },
    "Save and build");
  ui.needs(buildButton, saveRoute, "models_runtime");
  const cancel = h("button", { class: "btn" }, "Cancel");
  cancel.addEventListener("click", () => { close(); onDone(null); });

  async function save(button, build) {
    await ui.busy(button, async () => {
      await flush();
      ui.setText(summary, "");
      try {
        const result = isDraft
          ? await api.post("modelDatasetUpdate", { draft, build }, { id: from })
          : await api.post("modelDatasetCreate", { as: mode, from, draft, build });
        close();
        onDone({ message: result.message, id: result.dataset.id });
      } catch (e) {
        const errors = refusal(e);
        board.show(errors, {});
        const count = Object.keys(errors).length;
        ui.setText(summary, build
          ? `Not saved: ${count} problem${count === 1 ? "" : "s"} to fix before it can be built ` +
            "(marked above). “Save as draft” keeps it unfinished."
          : `Not saved: ${count === 1 ? "this needs" : "these need"} fixing first (marked above).`);
      }
    });
  }
  saveButton.addEventListener("click", () => save(saveButton, false));
  buildButton.addEventListener("click", () => save(buildButton, true));

  let keepRow = null;
  if (mode === "refresh") {
    const radio = (value, label) => h("label", { class: "check" },
      h("input", {
        type: "radio", name: "refresh-keep", checked: keep === value,
        onchange: () => openDatasetForm(slot, { mode, from, keep: value }, { onDone })
          .catch((e) => board.note(ui.errorText(e))),
      }), ` ${label}`);
    keepRow = labelled("keep", radio("start", "the start (a longer data set)"),
      radio("duration", "the duration (a sliding window)"));
  }

  const timeInput = { type: "datetime-local", read: localInput };
  ui.replace(slot, h("div", { class: "editor model-form" },
    h("div", { class: "heading" }, HEADINGS[mode](base), ui.info(NOTES[mode])),
    top,
    keepRow,
    labelled("name", input("name", { cls: "wide", placeholder: "what this data set is for" })),
    board.slot("name"),
    labelled("from", input("start", timeInput), "to", input("end", timeInput),
      h("span", { class: "unit" }, options.timezone)),
    board.slot("start"), board.slot("end"),
    labelled(explained("horizons", EXPLAIN.horizons), input("horizons", {
      read: listText, write: listValue, cls: "wide", disabled: lockHorizons,
      placeholder: "how far ahead to predict, e.g. 15min, 1h, 8h, 24h",
    })),
    board.slot("horizons"),
    labelled(explained("frequency", EXPLAIN.frequency), input("frequency", { cls: "short" })),
    board.slot("frequency"),
    h("div", { class: "part" }, "Channels", ui.info(EXPLAIN.channels)),
    groupRow,
    board.slot("channels"),
    channelsBody,
    h("div", { class: "part" }, "Inputs the data set offers"),
    labelled(explained("lags", EXPLAIN.lags), input("inputs.lags", {
      read: listText, write: listValue, cls: "wide",
      placeholder: "how far back to look, e.g. 0, 15min, 1h, 3h" })),
    board.slot("inputs.lags"),
    labelled(explained("calendar", EXPLAIN.calendar), calendarBox),
    board.slot("inputs.calendar"),
    board.slot("inputs"),
    h("div", { class: "part" }, "Test set", ui.info(EXPLAIN.testset)),
    labelled("fraction", input("split.test_fraction", {
      type: "number", write: numberValue, attrs: { step: "0.05", min: "0.05", max: "0.95" } }),
    h("span", { class: "unit" }, "of the samples, the most recent ones"),
    h("span", { class: "lbl" }, "at most"),
    input("split.test_max_samples", { type: "number", write: numberValue, attrs: { step: "1", min: "1" } }),
    h("span", { class: "unit" }, "samples")),
    board.slot("split.test_fraction"), board.slot("split.test_max_samples"), board.slot("split"),
    h("div", { class: "part" }, "Exclusions", ui.info(EXPLAIN.exclusions)),
    board.slot("exclusions"),
    exclusionsBox,
    h("div", { class: "part" }, "Sampling and live metrics"),
    labelled(explained("stride", EXPLAIN.stride), input("sample_stride", { cls: "short" })),
    board.slot("sample_stride"),
    labelled(explained("half-life", EXPLAIN.halflife), input("live_half_life", { cls: "short" })),
    board.slot("live_half_life"),
    h("div", { class: "row", style: { marginTop: "1.2em" } }, saveButton, buildButton, cancel, summary)));

  renderChannels();
  renderExclusions();
  board.show(first.errors, first.hints);
}

/* ------------------------------------------------------------------ *
 *  A global exclusion                                                 *
 * ------------------------------------------------------------------ */

/**
 * @param {HTMLElement} slot
 * @param {Object|null} ex  the exclusion to edit, or null for a new one
 * @param {Array<{value: string, label: string}>} nodes
 * @param {{onDone: (message: (string|null)) => void}} hooks
 */
export function openExclusionForm(slot, ex, nodes, { onDone }) {
  const close = register(slot, () => {});
  const top = h("div", { class: "errors", hidden: true });
  const board = messageBoard(top);
  const chosen = new Set((ex && ex.nodes) || []);
  const start = h("input", { type: "datetime-local", value: localInput(ex && ex.start) });
  const end = h("input", { type: "datetime-local", value: localInput(ex && ex.end) });
  const note = h("input", { type: "text", class: "wide", value: (ex && ex.note) || "",
    placeholder: "what was wrong, e.g. on holiday, heating off" });
  const nodeBoxes = nodes.map((n) => h("label", { class: "check" },
    h("input", {
      type: "checkbox", checked: chosen.has(n.value),
      onchange: (e) => { if (e.target.checked) chosen.add(n.value); else chosen.delete(n.value); },
    }), ` ${n.label}`));

  const route = ex ? "modelExclusionUpdate" : "modelExclusionAdd";
  const save = h("button", { class: "btn primary" }, ex ? "Save" : "Add");
  ui.needs(save, route, "write_config");
  const cancel = h("button", { class: "btn" }, "Cancel");
  cancel.addEventListener("click", () => { close(); onDone(null); });
  save.addEventListener("click", () => ui.busy(save, async () => {
    const body = { start: start.value, end: end.value, note: note.value,
      nodes: nodes.map((n) => n.value).filter((v) => chosen.has(v)) };
    try {
      const result = ex
        ? await api.post(route, body, { id: ex.id })
        : await api.post(route, body);
      close();
      onDone(`${ex ? "Saved" : "Added"} ${result.exclusion.id}.`);
    } catch (e) {
      board.show(refusal(e), {});
    }
  }));

  ui.replace(slot, h("div", { class: "editor" },
    h("div", { class: "heading" }, ex ? `Edit exclusion ${ex.id}` : "New exclusion"),
    top,
    labelled("from", start, "to", end),
    board.slot("start"), board.slot("end"),
    labelled("only for", h("div", { class: "days" }, nodeBoxes.length ? nodeBoxes : "—")),
    h("div", { class: "section-note", style: { marginLeft: "80px" } },
      "None ticked: every data set. Ticked: only data sets that use one of these sensors."),
    board.slot("nodes"),
    labelled("note", note),
    board.slot("note"),
    h("div", { class: "row", style: { marginTop: "1em" } }, save, cancel)));
  start.focus();
}

/* ------------------------------------------------------------------ *
 *  Behaviour fields: name and live half-life                         *
 * ------------------------------------------------------------------ */

/**
 * @param {HTMLElement} slot
 * @param {Object} detail  the api/models/datasets/<id> document
 * @param {{onDone: (message: (string|null)) => void}} hooks
 */
export function openBehaviourForm(slot, detail, { onDone }) {
  const close = register(slot, () => {});
  const top = h("div", { class: "errors", hidden: true });
  const board = messageBoard(top);
  const name = h("input", { type: "text", class: "wide", value: detail.config.name || "" });
  const half = h("input", { type: "text", class: "short", value: detail.config.live_half_life || "" });
  const save = h("button", { class: "btn primary" }, "Save");
  ui.needs(save, "modelDatasetPatch", "write_config");
  const cancel = h("button", { class: "btn" }, "Cancel");
  cancel.addEventListener("click", () => { close(); onDone(null); });
  save.addEventListener("click", () => ui.busy(save, async () => {
    try {
      const result = await api.post("modelDatasetPatch", { name: name.value, live_half_life: half.value },
        { id: detail.id });
      close();
      onDone(result.message);
    } catch (e) {
      board.show(refusal(e), {});
    }
  }));
  ui.replace(slot, h("div", { class: "editor" },
    h("div", { class: "heading" }, `${detail.id}: name and live half-life`),
    ui.note("These two change nothing that is built: no new version, no rebuild, the models stay as " +
      "they are."),
    top,
    labelled("name", name), board.slot("name"),
    labelled("half-life", half, h("span", { class: "unit" }, "e.g. 7d, 72h")), board.slot("live_half_life"),
    h("div", { class: "row", style: { marginTop: "1em" } }, save, cancel)));
  name.focus();
}

/* ------------------------------------------------------------------ *
 *  After a new version: the models of the old one                    *
 * ------------------------------------------------------------------ */

/**
 * The port dialog. For each model on the previous version: port it here
 * (weights untouched), retrain it here (fitted afresh, then moved), or
 * leave it. Whether port and retrain are possible, and why not, comes
 * from the server (the data set detail's `parent.models[].compat`). Port
 * and retrain queue jobs (the Models tab's strip shows them); an
 * untrained model is ported at once. "Delete the old version once no
 * models are left on it" goes with the jobs: the last one to move a model
 * away deletes it.
 *
 * @param {HTMLElement} slot
 * @param {{dataset: string, parent: {id: string, name: string, models: Array}}} what
 * @param {{onDone: (message: (string|null)) => void}} hooks
 */
export function openPortDialog(slot, { dataset, parent }, { onDone }) {
  const close = register(slot, () => {});
  const choices = new Map();       // model id -> "port" | "retrain" | "leave"
  const notes = new Map();         // model id -> its message cell
  const rows = parent.models.map((m) => {
    const name = `port-${m.id}`;
    const compat = m.compat || { port: { ok: false, blocked: ["not checked"], warnings: [] },
      retrain: { ok: false, blocked: ["not checked"], warnings: [] } };
    choices.set(m.id, "leave");
    const option = (value, label, check, route, feature) => {
      const allowed = !m.busy && (!check || check.ok);
      const why = m.busy ? "a job for this model is queued or running"
        : check && !check.ok ? check.blocked.join("; ") : "";
      const input = h("input", {
        type: "radio", name, value, checked: value === "leave", disabled: !allowed,
        onchange: () => choices.set(m.id, value),
      });
      if (allowed && route) ui.needs(input, route, feature);
      return h("label", { class: `check${allowed ? "" : " unavailable"}`, title: why }, input, ` ${label}`);
    };
    const trained = m.state !== "untrained";
    const warnings = [...new Set([...compat.port.warnings, ...compat.retrain.warnings])]
      .filter((w) => !/^untrained/.test(w));
    const note = h("div", { class: "meta" },
      !compat.port.ok && !m.busy ? h("div", null, `port: ${compat.port.blocked.join("; ")}`) : null,
      !compat.retrain.ok && !m.busy ? h("div", null, `retrain: ${compat.retrain.blocked.join("; ")}`) : null,
      warnings.map((w) => h("div", { class: "warn" }, `⚠ ${w}`)));
    notes.set(m.id, note);
    return h("tr", null,
      h("td", null, m.name),
      h("td", null, `${m.model} · ${m.state}${m.active ? " · active" : ""}`),
      h("td", null,
        option("port", "port", compat.port, "modelPort", trained ? "models_runtime" : "write_config"), " ",
        option("retrain", "retrain", compat.retrain, "modelRetrain", "models_runtime"), " ",
        option("leave", "leave", null, null, null),
        note));
  });
  const deleteOld = h("input", { type: "checkbox" });
  const feedback = h("div", { class: "feedback" });
  const apply = h("button", { class: "btn primary" }, "Apply");
  const cancel = h("button", { class: "btn" }, "Close");
  cancel.addEventListener("click", () => { close(); onDone(null); });
  apply.addEventListener("click", () => ui.busy(apply, async () => {
    const moving = parent.models.filter((m) => choices.get(m.id) !== "leave");
    const staying = parent.models.length - moving.length;
    if (deleteOld.checked && staying) {
      ui.setText(feedback, `${parent.id} keeps ${staying} model${staying === 1 ? "" : "s"} ` +
        "(“leave”), so it cannot be deleted. Untick the box, or move every model.");
      return;
    }
    if (deleteOld.checked && !parent.models.length) {
      try {
        const result = await api.post("modelDatasetDelete", {}, { id: parent.id });
        close();
        onDone(result.message);
      } catch (e) {
        ui.setText(feedback, ui.errorText(e));
      }
      return;
    }
    if (!moving.length) {
      close();
      onDone(null);
      return;
    }
    const messages = [];
    let failed = 0;
    for (const m of moving) {
      const route = choices.get(m.id) === "port" ? "modelPort" : "modelRetrain";
      const body = { to: dataset };
      if (deleteOld.checked) body.delete_when_empty = parent.id;
      try {
        const result = await api.post(route, body, { id: m.id });
        messages.push(result.message);
      } catch (e) {
        failed += 1;
        notes.get(m.id).append(h("div", { class: "error" }, ui.errorText(e)));
      }
    }
    if (failed) {
      ui.setText(feedback, `${messages.join(" ")} ${failed} could not be moved (marked above).`.trim());
      return;
    }
    close();
    onDone(messages.join(" ") + (deleteOld.checked
      ? ` ${parent.id} is deleted once the last model has moved.` : ""));
  }));
  ui.needs(deleteOld, "modelDatasetDelete", "write_config");

  ui.replace(slot, h("div", { class: "editor" },
    h("div", { class: "heading" }, `${dataset} is built. The models on ${parent.id}:`,
      ui.info("Port: the model moves here as it is; its weights and scaler stay, its test " +
        "metrics are recomputed on this version's test part, its live metrics are kept.\n\n" +
        "Retrain: it is fitted afresh on this version's training part, then moves here; its " +
        "live metrics start over.\n\nLeave: it stays on the old version, shown as obsolete.")),
    parent.models.length
      ? h("table", { class: "grid compact" },
        h("thead", null, h("tr", null, h("th", null, "Model"), h("th", null, "Type · state"), h("th", null, ""))),
        h("tbody", null, rows))
      : h("div", { class: "empty section-note" }, `No models on ${parent.id}.`),
    h("label", { class: "check", style: { display: "block", marginTop: "1em" } }, deleteOld,
      ` Delete ${parent.id} once no models are left on it`),
    feedback,
    h("div", { class: "row", style: { marginTop: "1em" } }, apply, cancel)));
}
