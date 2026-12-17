/**
 * Variables tab (designs/variables-design.md, "The Variables tab").
 *
 *   1. Formula variables: each with its outputs' current values (or why
 *      there is none), what it uses and what uses it; add, edit,
 *      duplicate, delete. The form is in variables-forms.js.
 *   2. Model outputs: read-only, grouped by model, with the model's state.
 *      The Models tab owns them.
 *
 * Every value, reason and "used by" comes from the server
 * (api/variables, api/variables/model-outputs). Polling: every 30 s; a
 * list is rebuilt only when its content changed, values are updated in
 * place.
 */
import * as api from "../api.js";
import * as ui from "../ui.js";
import * as forms from "./variables-forms.js";

const { h } = ui;
const POLL_MS = 30000;

const EXPLAIN = {
  variables: "A variable is a derived signal: a number computed from other signals, used " +
    "like any sensor channel — in the dashboard, as a model input or target, in other variables.\n\n" +
    "A formula variable is computed from the current values of its inputs only: nothing is " +
    "learned and nothing is stored, so it has a value for every moment its inputs have one. " +
    "Editing it changes its whole history at once; data sets keep the copy they froze.",
  models: "What every model predicts, as signals other variables, data sets and plots can use: " +
    "<target channel>+<horizon>, at the time it predicts (a +1h forecast made at 14:00 is " +
    "the value at 15:00).\n\nThey are listed here read-only; the Models tab owns them. A " +
    "model that is not running keeps its outputs listed, so nothing that uses them vanishes.",
};

let session = null;

function badge(text, kind = "") {
  return h("span", { class: `badge ${kind}` }, text);
}

/** @param {HTMLElement} container */
export async function mount(container) {
  const s = { listVersion: null, outputsVersion: null, pollers: [] };
  session = s;

  const feedback = h("div", { class: "feedback" });
  const problems = ui.banner("error");
  const formSlot = h("div");
  const list = h("div");
  const outputs = h("div");
  const add = h("button", { class: "btn", title: "A new formula over sensors, variables and forecasts" },
    "+ New variable");
  ui.needs(add, "variableResolve", "write_config");
  const say = (text) => ui.setText(feedback, text || "");

  function openForm(mode, from = null) {
    say("");
    forms.openVariableForm(formSlot, { mode, from }, {
      onDone: async (result) => {
        if (result && result.message) say(result.message);
        await loadList(true);
      },
    }).then(() => formSlot.scrollIntoView({ behavior: "smooth", block: "nearest" }))
      .catch((e) => say(`Could not open the form: ${ui.errorText(e)}`));
  }
  add.addEventListener("click", () => openForm("new"));

  /** Delete: the first click asks the server what it affects and says so. */
  function deleteButton(v) {
    const button = h("button", { class: "btn danger" }, "Delete");
    ui.needs(button, "variableDelete", "write_config");
    let armedUntil = 0;
    const note = h("div", { class: "meta warn" });
    button.addEventListener("click", () => ui.busy(button, async () => {
      if (Date.now() > armedUntil) {
        let lines = [];
        try {
          lines = (await api.get("variableDependents", { id: v.id })).lines;
        } catch (e) {
          lines = [`(could not check what uses it: ${ui.errorText(e)})`];
        }
        ui.replace(note, lines.length ? lines.map((l) => h("div", null, l)) : "Nothing uses it.");
        ui.setText(button, "Click again to delete");
        armedUntil = Date.now() + 6000;
        setTimeout(() => { if (Date.now() >= armedUntil) { ui.setText(button, "Delete"); note.replaceChildren(); } }, 6100);
        return;
      }
      armedUntil = 0;
      try {
        const result = await api.post("variableDelete", {}, { id: v.id });
        say(result.message);
      } catch (e) {
        say(ui.errorText(e));
      }
      await loadList(true);
    }));
    return [button, note];
  }

  function usedBy(u) {
    const parts = [];
    u.variables.forEach((x) => parts.push(h("span", { class: "meta" }, `var:${x.id}`)));
    u.datasets.forEach((d) => parts.push(h("a", { href: `#data/${encodeURIComponent(d.id)}` }, d.id)));
    u.models.forEach((m) => parts.push(h("a", {
      href: `#models/${encodeURIComponent(m.dataset)}/${encodeURIComponent(m.id)}`,
    }, `${m.name} (active)`)));
    if (!parts.length) return h("span", { class: "meta" }, "nothing");
    return parts.flatMap((p, i) => (i ? [", ", p] : [p]));
  }

  function variableCard(v) {
    const valueCells = new Map();
    const rows = v.outputs.map((o) => {
      const cell = h("td", { class: o.value_text ? "value" : "warn" }, o.value_text || o.reason || "—");
      valueCells.set(o.name, cell);
      return h("tr", null,
        h("td", null, h("code", null, o.name)),
        cell,
        h("td", { class: "meta" }, h("code", null, o.expr || "")),
        h("td", { class: "meta" }, o.unit_display || ""));
    });
    const edit = h("button", { class: "btn" }, "✎ Edit");
    ui.needs(edit, "variableResolve", "write_config");
    edit.addEventListener("click", () => openForm("edit", v.id));
    const dup = h("button", { class: "btn" }, "⧉ Duplicate");
    ui.needs(dup, "variableResolve", "write_config");
    dup.addEventListener("click", () => openForm("duplicate", v.id));
    const card = h("div", { class: "card block detail", dataset: { id: v.id } },
      h("div", { class: "detail-head" }, h("div", { class: "grow" },
        h("div", { class: "detail-title" }, v.name, " ",
          v.errors.length ? badge("errors", "error") : null),
        h("div", { class: "meta" }, `var:${v.id}${v.created ? ` · created ${v.created}` : ""}`))),
      v.errors.length ? h("div", { class: "notice error" }, v.errors.map((e) => h("div", null, e))) : null,
      h("table", { class: "grid compact" },
        h("thead", null, h("tr", null, ["Output", "Now", "Expression", "Unit"].map((t) => h("th", null, t)))),
        h("tbody", null, rows)),
      h("dl", { class: "facts" },
        h("dt", null, "Uses"),
        h("dd", null, v.uses.length ? v.uses.flatMap((u, i) => [i ? ", " : "",
          h("span", { class: u.error ? "warn" : "", title: u.error || u.text || "" },
            `${u.alias} = ${u.label}${u.max_gap ? ` (max gap ${u.max_gap})` : ""}${u.error ? ` ⚠ ${u.error}` : ""}`)])
          : h("span", { class: "meta" }, "no inputs")),
        Object.keys(v.params).length ? [h("dt", null, "Parameters"),
          h("dd", null, Object.entries(v.params).map(([k, x]) => `${k} = ${x}`).join(", "))] : null,
        h("dt", null, "Used by"), h("dd", null, usedBy(v.used_by))),
      h("div", { class: "actions" }, edit, dup, deleteButton(v)));
    card.updateValues = (fresh) => fresh.outputs.forEach((o) => {
      const cell = valueCells.get(o.name);
      if (!cell) return;
      ui.setText(cell, o.value_text || o.reason || "—");
      cell.className = o.value_text ? "value" : "warn";
    });
    return card;
  }

  async function loadList(force = false) {
    let doc;
    try {
      doc = await api.get("variables");
    } catch (e) {
      ui.showBanner(problems, `Could not load the variables: ${ui.errorText(e)}`);
      return;
    }
    ui.showBanner(problems, doc.unreadable.map((u) => `${u.id}.json: ${u.error}`));
    if (!force && doc.version === s.listVersion) {
      doc.variables.forEach((v) => {
        const card = list.querySelector(`[data-id="${CSS.escape(v.id)}"]`);
        if (card && card.updateValues) card.updateValues(v);
      });
      return;
    }
    s.listVersion = doc.version;
    ui.replace(list, doc.variables.length ? doc.variables.map(variableCard)
      : h("div", { class: "empty section-note" },
        "No variables yet. “+ New variable” starts one; they can also be written by hand in " +
        "config/variables/<id>.json."));
    ui.applyAvailability(list);
  }

  async function loadOutputs() {
    let doc;
    try {
      doc = await api.get("variableModelOutputs");
    } catch (e) {
      ui.replace(outputs, h("div", { class: "banner error" }, `Could not load the model outputs: ${ui.errorText(e)}`));
      return;
    }
    if (doc.version === s.outputsVersion) return;
    s.outputsVersion = doc.version;
    const stateKind = { active: "state-built", "not running": "muted", untrained: "warn" };
    ui.replace(outputs, doc.models.length ? doc.models.map((m) => h("div", { class: "card block detail" },
      h("div", { class: "detail-head" }, h("div", { class: "grow" },
        h("div", { class: "detail-title" },
          h("a", { href: `#models/${encodeURIComponent(m.dataset || "")}/${encodeURIComponent(m.id)}`,
            title: "Open it in the Models tab" }, m.name), " ", badge(m.state, stateKind[m.state] || "")),
        h("div", { class: "meta" }, `model:${m.id} · data set ${m.dataset || "—"} · every ${m.every}` +
          (m.generation ? ` · generation ${m.generation}` : "")))),
      m.outputs.length
        ? h("table", { class: "grid compact" },
          h("thead", null, h("tr", null, ["Output", "Signal", "Now"].map((t) => h("th", null, t)))),
          h("tbody", null, m.outputs.map((o) => h("tr", null,
            h("td", null, o.label, o.unit_display ? h("span", { class: "unit" }, ` ${o.unit_display}`) : null),
            h("td", { class: "meta" }, h("code", null, o.text)),
            h("td", { class: "meta" }, o.value_text || o.reason || "—")))))
        : h("div", { class: "empty section-note" }, "No outputs: its data set is missing or has no targets."),
      (m.used_by.variables.length || m.used_by.datasets.length)
        ? h("div", { class: "meta" }, "Used by: ",
          [...m.used_by.variables.map((x) => `var:${x}`), ...m.used_by.datasets].join(", "))
        : null))
      : h("div", { class: "empty section-note" }, "No models yet. They are made in the ",
        h("a", { href: "#models" }, "Models tab"), "."));
  }

  container.append(
    ui.title("🧮 Variables"),
    ui.sectionHead(["Formula variables", ui.info(EXPLAIN.variables)], add),
    problems, feedback, formSlot, list,
    ui.sectionHead(["Model outputs", ui.info(EXPLAIN.models)]),
    outputs);

  await Promise.all([loadList(true), loadOutputs()]);
  s.pollers.push(ui.poll(async () => { await loadList(); await loadOutputs(); }, POLL_MS));
}

export function unmount() {
  if (!session) return;
  session.pollers.forEach((p) => p.stop());
  session = null;
  forms.closeAll();
}
