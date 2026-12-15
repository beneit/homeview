/**
 * The Models tab's forms (designs/model-design.md, "Form helpers"):
 *
 *   openDatasetForm     new data set, from template, edit as new version,
 *                       refresh to now, edit a draft (a draft may be saved
 *                       unfinished; it is built once it has no errors)
 *   openExclusionForm   add or edit a global exclusion
 *   openBehaviourForm   a data set's name and live half-life (no version)
 *   openPortDialog      after a new version: what happens to the models of
 *                       the old one (a shell for now: port and retrain come
 *                       with the models part of the tab)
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
 */
import * as api from "../api.js";
import * as ui from "../ui.js";

const { h } = ui;
const RESOLVE_DEBOUNCE_MS = 300;
const TARGET_ROLES = ["target", "both"];

/** slot -> close function of the form open in it */
const openForms = new Map();

function closeSlot(slot) {
  const close = openForms.get(slot);
  if (close) close();
}

/** Close every form (the tab unmounts). */
export function closeAll() {
  [...openForms.values()].forEach((close) => close());
}

function register(slot, close) {
  closeSlot(slot);
  const wrapped = () => {
    if (openForms.get(slot) !== wrapped) return;
    openForms.delete(slot);
    close();
    slot.replaceChildren();
  };
  openForms.set(slot, wrapped);
  return wrapped;
}

/* ------------------------------------------------------------------ *
 *  Paths into the draft ("channels.2.max_gap")                       *
 * ------------------------------------------------------------------ */
function getPath(obj, path) {
  return path.split(".").reduce((o, key) => (o === null || o === undefined ? undefined : o[key]), obj);
}

function setPath(obj, path, value) {
  const keys = path.split(".");
  let o = obj;
  keys.slice(0, -1).forEach((key, i) => {
    if (o[key] === null || o[key] === undefined || typeof o[key] !== "object") {
      o[key] = /^\d+$/.test(keys[i + 1]) ? [] : {};
    }
    o = o[key];
  });
  o[keys[keys.length - 1]] = value;
}

/* ------------------------------------------------------------------ *
 *  Errors and hints next to the fields they name                     *
 * ------------------------------------------------------------------ */

/**
 * Message slots by path. A message for "channels.1.max_gap" goes to the
 * slot "channels.1.max_gap" if there is one, else "channels.1" (as
 * "max_gap: ..."), else "channels", else the top of the form.
 */
function messageBoard(top) {
  const slots = new Map();
  return {
    slot(path) {
      const el = h("div", { class: "field-msg", hidden: true });
      slots.set(path, el);
      return el;
    },
    drop(prefix) {
      for (const path of [...slots.keys()]) if (path.startsWith(prefix)) slots.delete(path);
    },
    show(errors = {}, hints = {}) {
      for (const el of slots.values()) {
        el.replaceChildren();
        el.hidden = true;
      }
      top.replaceChildren();
      top.hidden = true;
      const place = (path, text, kind) => {
        let p = path;
        while (p) {
          const el = slots.get(p);
          if (el && el.isConnected) {
            const rest = path.slice(p.length + 1);
            el.append(h("div", { class: kind }, rest ? `${rest}: ${text}` : text));
            el.hidden = false;
            return;
          }
          p = p.includes(".") ? p.slice(0, p.lastIndexOf(".")) : "";
        }
        top.append(h("div", { class: kind }, path ? `${path}: ${text}` : text));
        top.hidden = false;
      };
      Object.entries(errors || {}).forEach(([path, text]) => place(path, text, "error"));
      Object.entries(hints || {}).forEach(([path, text]) => place(path, text, "hint"));
    },
    note(text, kind = "error") {
      top.replaceChildren(h("div", { class: kind }, text));
      top.hidden = false;
    },
  };
}

/** The `errors` an API refusal carries, or one message for the top. */
function refusal(e) {
  const errors = e instanceof api.ApiError && e.body && e.body.errors;
  return errors && Object.keys(errors).length ? errors : { "": ui.errorText(e) };
}

/** "2026-10-12T00:00:00+02:00" -> "2026-10-12T00:00", what a datetime-local field shows. */
const localInput = (iso) => (typeof iso === "string" ? iso.slice(0, 16) : "");
const localText = (iso) => localInput(iso).replace("T", " ") || "—";
const listText = (value) => (Array.isArray(value) ? value.join(", ") : value || "");
const listValue = (text) => text.split(/[,;\s]+/).filter(Boolean);
const numberValue = (text) => (text.trim() === "" ? null : Number(text));

function labelled(label, ...content) {
  return h("div", { class: "row" }, h("span", { class: "lbl" }, label), ...content);
}

/** A label with its (i) explanation. */
const explained = (label, text) => [label, ui.info(text)];

const EXPLAIN = {
  horizons: "How far ahead the models predict. Every target channel is predicted at every " +
    "horizon, e.g. 15min, 1h, 8h, 24h: a few points ahead, not a curve. Each must be a " +
    "multiple of the frequency.\n\nHorizons and targets define what the data set is: " +
    "changing them later makes a new data set (from template), not a new version.",
  frequency: "The time grid every channel is resampled to: readings are averaged (or, for step " +
    "channels, the last value is held) into bins of this length, and gaps are judged on it.\n\n" +
    "Lags, horizons and the stride are counted in these steps, so each must be a multiple of " +
    "it. A finer grid keeps more detail and makes the data set bigger; it rarely needs to be " +
    "finer than your shortest horizon divided by 15.",
  channels: "The sensors the data set is made of. Pick one in the last row and a new empty " +
    "row appears; already chosen sensors are not offered again. The unit boxes filter the " +
    "list.\n\n" +
    "Role: input (what models see), target (what they predict) or both.\n" +
    "Fill: linear interpolates between readings (sensors that report on a fixed interval); " +
    "step holds the last value (sensors that report on change).\n" +
    "Max gap: the longest silence still bridged; longer and the data breaks into a new " +
    "segment. It follows the horizons for targets (1.5 × the shortest) until you change it.\n" +
    "Scaled: standardised before training; off for yes/no and on/off values.",
  lags: "How far back the inputs look, in the same format as the horizons. For every input " +
    "channel, a model can see its value at each lag before the moment it predicts from: 0 is " +
    "the value now, 1h the value an hour earlier.\n\nSeveral lags let a model see trends " +
    "(rising, falling, how fast), e.g. 0, 15min, 1h, 3h. Each model can use a subset of what " +
    "is offered here.",
  calendar: "Inputs computed from the time itself, so a model can learn routines. Each is " +
    "encoded as a sine and a cosine, so the end of a cycle sits next to its start (23:59 next " +
    "to 00:00, Sunday next to Monday).\n\n" +
    "Hour of day (local): wall-clock time in your timezone, minutes included. It jumps by an " +
    "hour at a clock change, on purpose: routines follow the clock.\n" +
    "Hour of day (UTC): close to solar time, for what the sun drives (outdoor temperature).\n" +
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
    "their own while you have not changed the list; any others are offered below with " +
    "“+ apply”. Own exclusions apply to this data set only.",
  stride: "How often a training example is cut from the grid. Each example is one moment t: the " +
    "inputs at t (and their lags) and the targets at t + each horizon. At 5min, one example " +
    "per 5 minutes.\n\nNeighbouring examples are almost the same, so a stride above the " +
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
    ? (draft.channels || []).filter((c) => TARGET_ROLES.includes(c.role)).map((c) => `${c.node}.${c.field}`)
    : []);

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

  function apply(result) {
    draft = structuredClone(result.resolved);
    prefill = (result.prefill && result.prefill.exclusions) || [];
    // (+1: the empty row at the end)
    if ((draft.channels || []).length + 1 !== channelsBody.children.length) renderChannels();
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
  const channelOptions = options.channels.map((c) => ({
    label: c.label, value: { node: c.node, field: c.field }, group: c.group,
  }));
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
  /** Row i's list: the shown units, without the sensors other rows have. */
  const filterFor = (i) => (option) => pickerFilter(option) && !(draft.channels || []).some((c, j) =>
    j !== i && c.node === option.value.node && c.field === option.value.field);

  // The sensor picked last: a new row's list opens there.
  let lastPicked = null;
  const anchorFor = (i) => () => {
    if (lastPicked) return lastPicked;
    for (let j = i - 1; j >= 0; j -= 1) {
      const c = draft.channels[j];
      if (c && c.node && c.field) return { node: c.node, field: c.field };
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

  function channelRow(ch, i) {
    const p = `channels.${i}`;
    const key = ch.node && ch.field ? `${ch.node}.${ch.field}` : null;
    const isLocked = key !== null && lockedKeys.has(key);
    const picker = ui.searchSelect(channelOptions, key ? { node: ch.node, field: ch.field } : null, (value) => {
      const c = draft.channels[i];
      c.node = value.node;
      c.field = value.field;
      // A different sensor: its fill, scale and max_gap follow its own defaults.
      delete c.fill;
      delete c.scale;
      delete c.max_gap;
      lastPicked = { node: value.node, field: value.field };
      untouchChannel(i);
      touch(`${p}.node`);
      renderExclusionsIfChanged();
    }, { placeholder: "sensor · field", filter: filterFor(i), anchor: anchorFor(i) });
    if (isLocked) {
      picker.querySelector("input").disabled = true;
      picker.title = "a target of this lineage";
    }
    const roles = isLocked ? options.roles.filter((r) => TARGET_ROLES.includes(r.value)) : options.roles;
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
    return h("div", { class: "channel-row" },
      h("div", { class: "cells" },
        picker,
        choice(`${p}.role`, roles),
        choice(`${p}.fill`, options.fills),
        h("label", { class: "inline" }, "max gap ",
          input(`${p}.max_gap`, { cls: "short" })),
        checkbox(`${p}.scale`, "scaled"),
        remove),
      board.slot(p));
  }

  /**
   * The empty row at the end. It is not part of the draft: picking a sensor
   * in it adds the channel, and a new empty row appears below.
   */
  function newChannelRow() {
    const i = (draft.channels || []).length;
    const picker = ui.searchSelect(channelOptions, null, (value) => {
      draft.channels = draft.channels || [];
      draft.channels.push({ node: value.node, field: value.field, role: "input" });
      lastPicked = { node: value.node, field: value.field };
      touch(`channels.${i}.node`);
      renderChannels();
      renderExclusionsIfChanged();
    }, { placeholder: "add a sensor · field…", filter: filterFor(i), anchor: anchorFor(i) });
    const remove = h("button", { class: "arrow", disabled: true, title: "nothing chosen yet" }, "✕");
    return h("div", { class: "channel-row new" }, h("div", { class: "cells" }, picker, remove));
  }

  function renderChannels() {
    bindings = bindings.filter((b) => !b.path.startsWith("channels."));
    board.drop("channels.");
    ui.replace(channelsBody, (draft.channels || []).map(channelRow), newChannelRow());
  }

  /* ---- exclusions -------------------------------------------------------- */
  const exclusionsBox = h("div");
  let exclusionsShown = null;

  function draftNodes() {
    return [...new Set((draft.channels || []).map((c) => c.node).filter(Boolean))];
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
 * The port dialog. For each model on the previous version: port, retrain
 * or leave. Port and retrain need the models part of the tab and are
 * shown greyed out until then; the old version can be deleted here once
 * no model is left on it.
 *
 * @param {HTMLElement} slot
 * @param {{dataset: string, parent: {id: string, name: string, models: Array}}} what
 * @param {{onDone: (message: (string|null)) => void}} hooks
 */
export function openPortDialog(slot, { dataset, parent }, { onDone }) {
  const close = register(slot, () => {});
  const later = "port and retrain become available with the models part of this tab";
  const rows = parent.models.map((m) => {
    const name = `port-${m.id}`;
    const option = (value, label, enabled) => h("label", { class: "check", title: enabled ? "" : later },
      h("input", { type: "radio", name, value, checked: value === "leave", disabled: !enabled }), ` ${label}`);
    return h("tr", null,
      h("td", null, m.name), h("td", null, `${m.model} · ${m.state}${m.active ? " · active" : ""}`),
      h("td", null, option("port", "port", false), " ", option("retrain", "retrain", false), " ",
        option("leave", "leave", true)));
  });
  const deleteOld = h("input", { type: "checkbox" });
  const feedback = h("div", { class: "feedback" });
  const apply = h("button", { class: "btn primary" }, "Apply");
  const cancel = h("button", { class: "btn" }, "Close");
  cancel.addEventListener("click", () => { close(); onDone(null); });
  apply.addEventListener("click", () => ui.busy(apply, async () => {
    if (!deleteOld.checked) {
      close();
      onDone(null);
      return;
    }
    if (parent.models.length) {
      ui.setText(feedback, `${parent.id} keeps its ${parent.models.length} model` +
        `${parent.models.length === 1 ? "" : "s"}, so it is not deleted.`);
      return;
    }
    try {
      const result = await api.post("modelDatasetDelete", {}, { id: parent.id });
      close();
      onDone(result.message);
    } catch (e) {
      ui.setText(feedback, ui.errorText(e));
    }
  }));
  ui.needs(deleteOld, "modelDatasetDelete", "write_config");

  ui.replace(slot, h("div", { class: "editor" },
    h("div", { class: "heading" }, `${dataset} is built. The models on ${parent.id}:`),
    parent.models.length
      ? h("table", { class: "grid compact" },
        h("thead", null, h("tr", null, h("th", null, "Model"), h("th", null, "Type · state"), h("th", null, ""))),
        h("tbody", null, rows))
      : h("div", { class: "empty section-note" }, `No models on ${parent.id}.`),
    parent.models.length ? ui.note(`Every model stays on ${parent.id} for now: ${later}.`) : null,
    h("label", { class: "check", style: { display: "block", marginTop: "1em" } }, deleteOld,
      ` Delete ${parent.id} once no models are left on it`),
    feedback,
    h("div", { class: "row", style: { marginTop: "1em" } }, apply, cancel)));
}
