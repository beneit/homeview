/**
 * The automation editor: a sentence-shaped form that edits the automation's
 * JSON directly.
 *
 *     When  [ Living Room · Temperature ▾ ]  [ rises above ▾ ]  [ 24 ] °C
 *           currently 21.4 °C (3s ago) — below the threshold
 *
 *     Only run if  [ TV · state ▾ ]  [ is ▾ ]  [ ON ▾ ]
 *           currently OFF (2s ago) — condition does not hold right now
 *
 *     then  [TV] [Corner Light]  [ turn ON ▾ ]  ✕
 *
 * The "When" and "Only run if" lists are searchable: typing "kitchen hum"
 * finds the right one of some sixty device fields. The *kind* of trigger
 * follows from what was picked -- a number gets a threshold, anything else a
 * state change -- so "threshold" and "state_change" stay the file's words,
 * not the user's.
 *
 * Everything that needs knowledge of the installation comes from the server:
 * the field list and their value labels (api/automations/catalog), the live
 * readout and whether the condition holds (api/automations/preview, which
 * uses the engine's own evaluator), and validation on save (the same rules
 * the engine applies; errors come back per part of the form where possible).
 *
 * The form keeps one draft object. Inputs write into it; a part of the form
 * is redrawn only when its shape changes (another trigger kind, an action
 * row added), so typing never loses focus.
 */
import * as api from "../api.js";
import * as ui from "../ui.js";

const { h } = ui;
const PREVIEW_MS = 5000;
const ALL_DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"];

// The keys of an automation the form knows; anything else is carried through.
const LIST_ONLY_KEYS = ["summary", "status", "meta"];

let session = null;     // the open editor, or null

/** Close the editor without saving (also called when the tab unmounts). */
export function close() {
  if (!session) return;
  if (session.poller) session.poller.stop();
  clearTimeout(session.debounce);
  session.slot.replaceChildren();
  session = null;
}

/**
 * Open the editor in `slot`.
 *
 * @param {HTMLElement} slot
 * @param {Object|null} automation  the automation to edit, or null for a new one
 * @param {{onDone: (message: string|null) => void}} hooks  called after save,
 *   delete or cancel
 */
export async function open(slot, automation, { onDone }) {
  close();
  const catalog = await api.get("automationCatalog");
  const draft = structuredClone(automation || catalog.new);
  for (const key of LIST_ONLY_KEYS) delete draft[key];
  const isNew = !automation;

  session = { slot, poller: null, debounce: null };
  const s = session;

  /* ---- lookups --------------------------------------------------- */
  const keyOf = (device, field) => `${device}::${field}`;
  const fields = catalog.fields.map((f) => ({ ...f, key: keyOf(f.device, f.field) }));
  const fieldByKey = Object.fromEntries(fields.map((f) => [f.key, f]));
  const fieldOptions = fields.map((f) => ({ label: f.label, value: f.key }));
  const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);
  const offered = (value, options) => options.some((o) => same(o.value, value));

  /* ---- the draft, split into what the form edits ------------------- */
  const conditions = Array.isArray(draft.conditions) ? draft.conditions : [];
  let condition = conditions[0] || null;
  const otherConditions = conditions.slice(1);     // hand-written extras, kept as they are
  const groups = catalog.groups || [];
  const groupChoices = (groupId) => {
    const group = groups.find((g) => g.value === groupId);
    return [
      ...(group ? group.modes.map((m) => ({ label: `switch to ${m.label}`, value: `mode:${m.value}` })) : []),
      ...(catalog.group_commands || []).map((c) => ({ label: c.label, value: `cmd:${c.value}` })),
    ];
  };
  let rows = (draft.actions || []).map((action) =>
    action.group
      ? { group: action.group, choice: action.mode != null ? `mode:${action.mode}` : `cmd:${action.command}` }
      : action.payload || action.set
        ? { fixed: action }
        : { targets: action.targets || (action.target ? [action.target] : []), command: action.command || null });
  if (!rows.length) rows.push({ targets: [], command: null });

  function triggerWhat(trigger) {
    if (!trigger) return null;
    if (trigger.kind === "time_of_day" || trigger.kind === "interval") return trigger.kind;
    if (trigger.device && trigger.field) return keyOf(trigger.device, trigger.field);
    return null;
  }
  function conditionWhat(cond) {
    if (!cond) return "none";
    if (cond.kind === "device") return keyOf(cond.device, cond.field);
    return cond.kind;
  }

  /* ---- the form ---------------------------------------------------- */
  const errorsTop = h("div", { class: "errors", hidden: true });
  const errorSlots = {
    name: h("div", { class: "field-error", hidden: true }),
    trigger: h("div", { class: "field-error", hidden: true }),
    "conditions.0": h("div", { class: "field-error", hidden: true }),
    actions: h("div", { class: "field-error", hidden: true }),
  };
  const triggerParams = h("div");
  const triggerPreview = h("div", { class: "meta" });
  const conditionParams = h("div");
  const conditionPreview = h("div", { class: "meta" });
  const actionsBox = h("div");

  const nameInput = h("input", {
    type: "text", class: "wide", value: draft.name || "",
    placeholder: "what this automation is for",
    oninput: (e) => { draft.name = e.target.value; },
  });
  const notesInput = h("input", {
    type: "text", class: "wide", value: draft.notes || "",
    placeholder: "optional, ignored by the engine",
    oninput: (e) => { draft.notes = e.target.value; },
  });
  const enabledBox = h("input", {
    type: "checkbox", checked: !!draft.enabled,
    onchange: (e) => { draft.enabled = e.target.checked; },
  });

  const triggerSelect = ui.searchSelect(
    [...catalog.trigger_fixed, ...fieldOptions], triggerWhat(draft.trigger),
    (what) => { draft.trigger = triggerFor(what, draft.trigger); drawTrigger(); changed(); },
    { placeholder: "a time, or a device value…" });

  const conditionSelect = ui.searchSelect(
    [...catalog.condition_fixed, ...fieldOptions, ...catalog.condition_time], conditionWhat(condition),
    (what) => { condition = conditionFor(what, condition); drawCondition(); changed(); },
    { placeholder: "always, or a device value or time…" });

  const saveButton = h("button", { class: "btn primary" }, "Save");
  ui.needs(saveButton, isNew ? "automationCreate" : "automationUpdate", "write_config");
  const cancelButton = h("button", { class: "btn" }, "Cancel");
  const deleteButton = h("button", { class: "btn danger", hidden: isNew }, "Delete");
  if (!isNew) ui.needs(deleteButton, "automationDelete", "write_config");

  const root = h("div", { class: "editor" },
    h("div", { class: "heading" }, isNew ? "New automation" : `Editing “${draft.name || draft.id}”`),
    row("Name", nameInput, h("label", { class: "days" }, enabledBox, " switched on")),
    errorSlots.name,
    row("Notes", notesInput),

    part("Trigger — the moment something happens"),
    row("When", triggerSelect),
    triggerParams, errorSlots.trigger, triggerPreview,

    part("Condition — must hold at that moment, or nothing runs"),
    row("Only run if", conditionSelect),
    conditionParams,
    otherConditions.length ? h("div", { class: "fixed", style: { marginLeft: "80px" } },
      `+ ${otherConditions.length} more condition(s) from the file, kept as they are`) : null,
    errorSlots["conditions.0"], conditionPreview,

    part("Actions — grouped, so one automation can switch several things at once"),
    actionsBox, errorSlots.actions,
    h("button", { class: "btn", onclick: () => { rows.push({ targets: [], command: null }); drawActions(); } },
      "+ Add action"),
    groups.length ? h("button", { class: "btn", style: { marginLeft: "8px" },
      title: "Switch a group of devices to one of its modes (config/modes.json)",
      onclick: () => { rows.push({ group: groups[0].value, choice: null }); drawActions(); } },
    "+ Add mode action") : null,

    errorsTop,
    h("div", { class: "row", style: { marginTop: "1.2em" } },
      saveButton, cancelButton, h("div", { style: { flex: 1 } }), deleteButton));

  /* ---- small builders --------------------------------------------- */
  function row(label, ...children) {
    return h("div", { class: "row" }, h("div", { class: "lbl" }, label), children);
  }
  function part(text) {
    return h("div", { class: "part" }, text);
  }
  function numberInput(value, onValue, attrs = {}) {
    return h("input", {
      type: "number", step: "any", value: value === null || value === undefined ? "" : value, ...attrs,
      oninput: (e) => { onValue(e.target.value === "" ? null : Number(e.target.value)); changed(); },
    });
  }
  function timeInput(value, onValue) {
    return h("input", { type: "time", value: value || "", oninput: (e) => onValue(e.target.value) });
  }

  /* ---- trigger ------------------------------------------------------ */
  function triggerFor(what, prev) {
    prev = prev || {};
    const days = prev.days || [...ALL_DAYS];
    if (what === "time_of_day") return { kind: what, at: prev.at || "08:00", days };
    if (what === "interval") return { kind: what, every_sec: prev.every_sec || 900, days };
    const f = fieldByKey[what];
    if (!f) return null;
    if (f.kind === "number") {
      const keep = prev.kind === "threshold";
      return {
        kind: "threshold", device: f.device, field: f.field,
        direction: keep ? prev.direction : "above",
        value: keep ? prev.value : null,
        hysteresis: keep ? prev.hysteresis || 0 : 0,
      };
    }
    const out = { kind: "state_change", device: f.device, field: f.field, to: null };
    if (prev.kind === "state_change" && offered(prev.to, f.options)) out.to = prev.to;
    return out;
  }

  function drawTrigger() {
    const t = draft.trigger;
    if (!t) { triggerParams.replaceChildren(); return; }
    if (t.kind === "time_of_day") {
      ui.replace(triggerParams,
        row("at", timeInput(t.at, (v) => { t.at = v; })),
        row("on", ui.dayPicker(catalog.days, t.days, (d) => { t.days = d; })));
    } else if (t.kind === "interval") {
      // Shown in the largest unit that divides evenly: 3600 s -> 1 hours.
      let unit = [3600, 60, 1].find((u) => t.every_sec && t.every_sec % u === 0) || 1;
      let amount = t.every_sec ? t.every_sec / unit : null;
      const recompute = () => { t.every_sec = amount === null ? null : Math.round(amount * unit); };
      ui.replace(triggerParams,
        row("every",
          numberInput(amount, (v) => { amount = v; recompute(); }, { min: 1, style: { width: "90px" } }),
          ui.select(catalog.interval_units, unit, (v) => { unit = v; recompute(); })),
        row("on", ui.dayPicker(catalog.days, t.days, (d) => { t.days = d; })));
    } else if (t.kind === "threshold") {
      const f = fieldByKey[keyOf(t.device, t.field)] || {};
      ui.replace(triggerParams, row("",
        ui.select(catalog.directions, t.direction, (v) => { t.direction = v; changed(); }),
        numberInput(t.value, (v) => { t.value = v; }),
        h("span", { class: "unit" }, f.unit || ""),
        h("span", { class: "lbl" }, "deadband ±", ui.info("After firing, the value must come back past " +
          "the threshold by this much before another crossing counts (e.g. 0.5: above 24 fires, " +
          "then it has to drop below 23.5 first). Without a deadband, a value hovering on the " +
          "threshold fires again and again.")),
        numberInput(t.hysteresis, (v) => { t.hysteresis = v === null ? 0 : v; }, { min: 0, style: { width: "90px" } })));
    } else if (t.kind === "state_change") {
      const f = fieldByKey[keyOf(t.device, t.field)] || { options: [] };
      ui.replace(triggerParams, row("becomes",
        ui.select(f.options, t.to, (v) => { t.to = v; }, { placeholder: "value…" }),
        h("span", { class: "lbl" }, "coming from"),
        ui.select([{ label: "anything", value: null }, ...f.options], t.from === undefined ? null : t.from,
          (v) => { if (v === null) delete t.from; else t.from = v; })));
    } else {
      ui.replace(triggerParams, h("div", { class: "fixed" }, `trigger kind ${t.kind} (edit in the file)`));
    }
  }

  /* ---- condition ---------------------------------------------------- */
  function conditionFor(what, prev) {
    prev = prev || {};
    if (what === "none" || !what) return null;
    if (what === "time_range") return { kind: what, after: prev.after || "15:00", before: prev.before || "23:00" };
    if (what === "weekday") return { kind: what, days: prev.kind === "weekday" ? prev.days : ["sat", "sun"] };
    const f = fieldByKey[what];
    if (!f) return null;
    const ops = f.kind === "number" ? catalog.ops_number : catalog.ops_discrete;
    const op = offered(prev.op, ops) ? prev.op : f.kind === "number" ? ">" : "==";
    let value = null;
    if (prev.kind === "device") {
      const prevField = fieldByKey[keyOf(prev.device, prev.field)];
      if (f.kind === "number" && prevField && prevField.kind === "number") value = prev.value;
      if (f.kind !== "number" && offered(prev.value, f.options)) value = prev.value;
    }
    return { kind: "device", device: f.device, field: f.field, op, value };
  }

  function drawCondition() {
    const c = condition;
    if (!c) { conditionParams.replaceChildren(); return; }
    if (c.kind === "time_range") {
      ui.replace(conditionParams, row("between",
        timeInput(c.after, (v) => { c.after = v; }),
        h("span", { class: "lbl" }, "and"),
        timeInput(c.before, (v) => { c.before = v; })));
    } else if (c.kind === "weekday") {
      ui.replace(conditionParams, row("one of", ui.dayPicker(catalog.days, c.days, (d) => { c.days = d; })));
    } else if (c.kind === "device") {
      const f = fieldByKey[keyOf(c.device, c.field)] || { kind: "number", options: [] };
      const isNumber = f.kind === "number";
      ui.replace(conditionParams, row("",
        ui.select(isNumber ? catalog.ops_number : catalog.ops_discrete, c.op, (v) => { c.op = v; changed(); }),
        isNumber
          ? numberInput(c.value, (v) => { c.value = v; })
          : ui.select(f.options, c.value, (v) => { c.value = v; changed(); }, { placeholder: "value…" }),
        h("span", { class: "unit" }, isNumber ? f.unit || "" : "")));
    }
  }

  /* ---- actions ------------------------------------------------------ */
  function drawActions() {
    ui.replace(actionsBox, rows.map((r, index) => {
      const label = index === 0 ? "then" : "and";
      const remove = h("button", {
        class: "btn", title: "Remove this action",
        onclick: () => {
          rows.splice(index, 1);
          if (!rows.length) rows.push({ targets: [], command: null });
          drawActions();
        },
      }, "✕");
      r.error = h("div", { class: "field-error", hidden: true });
      if (r.fixed) {
        // A raw payload (power_on_behavior, ...) or a generic "set"
        // (brightness, colour) written by hand: shown and kept, but only
        // editable in the file.
        const what = Object.entries(r.fixed.payload || r.fixed.set).map(([k, v]) => `${k}=${v}`).join(", ");
        const targets = r.fixed.targets || [r.fixed.target];
        return h("div", null, row(label,
          h("span", { class: "fixed wide" },
            `${targets.join(", ")}: ${r.fixed.payload ? "custom payload" : "set"} ${what} (edit in the file)`),
          remove), r.error);
      }
      if ("group" in r) {
        // Switch a group between its modes.
        const choice = ui.select(groupChoices(r.group), r.choice, (v) => { r.choice = v; }, { placeholder: "do what…" });
        const group = ui.select(groups.map((g) => ({ label: g.label, value: g.value })), r.group, (v) => {
          r.group = v;
          r.choice = null;
          drawActions();
        }, { placeholder: "group…" });
        return h("div", null, row(label, h("span", { class: "fixed" }, "modes of"), group, choice, remove), r.error);
      }
      const chips = catalog.targets.map((target) => {
        const chip = h("button", {
          class: "btn chip" + (r.targets.includes(target.value) ? " on" : ""),
          onclick: () => {
            r.targets = r.targets.includes(target.value)
              ? r.targets.filter((t) => t !== target.value)
              : [...r.targets, target.value];
            chip.classList.toggle("on", r.targets.includes(target.value));
          },
        }, target.label);
        return chip;
      });
      return h("div", null,
        row(label,
          h("div", { class: "targets" }, chips.length ? chips : h("span", { class: "fixed" }, "no actuators configured")),
          ui.select(catalog.commands, r.command, (v) => { r.command = v; }, { placeholder: "do what…" }),
          remove),
        r.error);
    }));
  }

  /* ---- collecting the draft back into a document ------------------- */
  function collect() {
    const kept = [];          // index in the sent list -> index in rows
    const actions = [];
    rows.forEach((r, index) => {
      if (r.fixed) { actions.push(r.fixed); kept.push(index); return; }
      if ("group" in r) {
        if (!r.choice) { if (r.group) { actions.push({ group: r.group }); kept.push(index); } return; }
        const [kind, value] = r.choice.split(":");
        actions.push(kind === "mode" ? { group: r.group, mode: value } : { group: r.group, command: value });
        kept.push(index);
        return;
      }
      if (!r.targets.length && !r.command) return;          // an empty row is just unused
      const spec = r.targets.length > 1 ? { targets: r.targets } : r.targets.length ? { target: r.targets[0] } : {};
      if (r.command) spec.command = r.command;
      actions.push(spec);
      kept.push(index);
    });
    const automation = { ...draft, actions, conditions: [...(condition ? [condition] : []), ...otherConditions] };
    automation.name = (automation.name || "").trim();
    automation.notes = (automation.notes || "").trim();
    return { automation, kept };
  }

  /* ---- errors --------------------------------------------------------- */
  function showErrors(messages, byField, kept) {
    for (const slot of Object.values(errorSlots)) ui.showBanner(slot, "");
    rows.forEach((r) => r.error && ui.showBanner(r.error, ""));
    if (!messages.length) { errorsTop.hidden = true; return; }
    for (const [key, list] of Object.entries(byField || {})) {
      const match = key.match(/^actions\.(\d+)$/);
      if (match && kept && rows[kept[Number(match[1])]]) {
        ui.showBanner(rows[kept[Number(match[1])]].error, list);
      } else if (errorSlots[key]) {
        ui.showBanner(errorSlots[key], list);
      } else if (key === "conditions") {
        ui.showBanner(errorSlots["conditions.0"], list);
      }
    }
    ui.replace(errorsTop, messages.length === 1 ? messages[0]
      : h("ul", null, messages.map((m) => h("li", null, m))));
    errorsTop.hidden = false;
  }

  /* ---- buttons ---------------------------------------------------------- */
  saveButton.addEventListener("click", () => ui.busy(saveButton, async () => {
    const { automation, kept } = collect();
    try {
      const result = isNew
        ? await api.post("automationCreate", automation)
        : await api.post("automationUpdate", automation, { id: draft.id });
      close();
      onDone(`Saved “${result.automation.name}”.`);
    } catch (e) {
      const body = (e && e.body) || {};
      showErrors(body.errors || [ui.errorText(e)], body.field_errors, kept);
    }
  }));

  cancelButton.addEventListener("click", () => { close(); onDone(null); });

  // Two clicks to delete: the first arms the button, any other click disarms it.
  let armed = false;
  function arm(on) {
    armed = on;
    deleteButton.classList.toggle("armed", on);
    ui.setText(deleteButton, on ? "Click again to delete" : "Delete");
  }
  deleteButton.addEventListener("click", (e) => {
    e.stopPropagation();
    if (!armed) { arm(true); return; }
    ui.busy(deleteButton, async () => {
      try {
        await api.post("automationDelete", undefined, { id: draft.id });
        close();
        onDone(`Deleted “${draft.name || draft.id}”.`);
      } catch (err) {
        arm(false);
        showErrors([ui.errorText(err)], {});
      }
    });
  });
  root.addEventListener("click", () => { if (armed) arm(false); });

  /* ---- live readout ----------------------------------------------------- */
  async function refreshPreview() {
    if (session !== s) return;
    const usable = api.usable("automationPreview", null);
    if (!usable.ok) {
      ui.setText(triggerPreview, "");
      ui.setText(conditionPreview, "");
      return;
    }
    try {
      const result = await api.post("automationPreview", { trigger: draft.trigger, condition });
      if (session !== s) return;
      ui.setText(triggerPreview, result.trigger.text);
      triggerPreview.className = `meta ${result.trigger.tone}`;
      ui.setText(conditionPreview, result.condition.text);
      conditionPreview.className = `meta ${result.condition.tone}`;
    } catch (e) {
      ui.setText(triggerPreview, "");
      ui.setText(conditionPreview, "");
    }
  }
  function changed() {
    clearTimeout(s.debounce);
    s.debounce = setTimeout(refreshPreview, 300);
  }
  // Typing into a number box changes the verdict too.
  root.addEventListener("input", changed);

  /* ---- go ------------------------------------------------------------- */
  drawTrigger();
  drawCondition();
  drawActions();
  slot.replaceChildren(root);
  s.poller = ui.poll(refreshPreview, PREVIEW_MS);
  if (isNew) nameInput.focus();
}
