/**
 * The automations section of the Actuators tab: the list, arm/disarm,
 * "Run now", reordering, and the editor (js/tabs/automation-editor.js).
 *
 * An automation looks like an actuator -- a card with a pill -- because to
 * the user it is the same kind of thing: something with a state to switch.
 *
 * The cards are rebuilt only when api/automations reports a different
 * `config_version` (an automation added, edited, moved, armed). Between
 * rebuilds only the "last fired" lines change, in place, so a rebuild never
 * lands between a click and its handler.
 */
import * as api from "../api.js";
import * as ui from "../ui.js";
import * as editor from "./automation-editor.js";

const { h } = ui;

// The engine ticks every 5 s; nothing in its status file is fresher than that.
const REFRESH_MS = 5000;

const EMPTY_NOTE = "No automations yet. Use “+ New automation” above, or add them to " +
  "config/automations.json by hand — see manual/AUTOMATIONS.md. Either way the engine " +
  "picks up the change within a few seconds, without a restart.";

let poller = null;

/** @param {HTMLElement} container */
export async function mount(container) {
  const newButton = h("button", { class: "btn", title: "Create an automation" }, "+ New automation");
  ui.needs(newButton, "automationCreate", "write_config");
  const engineBanner = ui.banner("warn");
  const problems = ui.banner("error");
  const editorSlot = h("div");
  const list = h("div");
  const feedback = h("div", { class: "feedback" });

  container.append(
    ui.sectionHead(["⚙ Automations", ui.info("Triggers fire at a moment (a time, a sensor " +
      "change); a condition must hold at that moment for the actions to run. Executed by " +
      "recorder.py.")], newButton),
    engineBanner, problems, editorSlot, list, feedback);

  let version = null;
  let metas = {};              // id -> meta line element
  let editing = false;

  function say(text) { ui.setText(feedback, text || ""); }

  async function act(button, route, id, body) {
    say("");
    await ui.busy(button, async () => {
      try {
        const result = await api.post(route, body || {}, { id });
        if (result.message) say(result.message);
      } catch (e) {
        say(ui.errorText(e));
      }
    });
    await load();
  }

  function card(a, index, total) {
    const meta = h("div", { class: "meta" });
    metas[a.id] = meta;

    const up = h("button", { class: "arrow", title: "Move up", disabled: index === 0 }, "▲");
    const down = h("button", { class: "arrow", title: "Move down", disabled: index >= total - 1 }, "▼");
    if (index > 0) ui.needs(up, "automationMove", "write_config");
    if (index < total - 1) ui.needs(down, "automationMove", "write_config");
    up.addEventListener("click", () => act(up, "automationMove", a.id, { offset: -1 }));
    down.addEventListener("click", () => act(down, "automationMove", a.id, { offset: 1 }));

    const run = h("button", {
      class: "btn",
      title: "Run this automation's actions now, ignoring its trigger and condition",
    }, "▶ Run now");
    ui.needs(run, "automationRun", "zigbee");
    run.addEventListener("click", () => act(run, "automationRun", a.id));

    const edit = h("button", { class: "btn", title: "Change this automation" }, "✎ Edit");
    ui.needs(edit, "automationCatalog", null);
    edit.addEventListener("click", () => openEditor(a));

    const pill = h("button", { title: "Arm or disarm this automation" });
    ui.setPill(pill, a.enabled ? "on" : "off");
    ui.needs(pill, "automationToggle", "write_config");
    pill.addEventListener("click", () => act(pill, "automationToggle", a.id));

    return h("div", { class: "card" + (a.enabled ? "" : " disabled") },
      h("div", { class: "grow" },
        h("div", { class: "name" }, a.name || a.id),
        h("div", { class: "summary" }, a.summary),
        meta),
      h("div", { class: "arrows" }, up, down),
      h("div", { class: "buttons" }, run, edit, pill));
  }

  function phrase(meta) {
    if (meta.kind === "skipped") return [`⚠ skipped ${ui.ago(meta.at)} — ${meta.reason}`, "warn"];
    if (meta.kind === "fired") {
      const times = meta.count === 1 ? "once" : `${meta.count} times`;
      return [`last fired ${ui.ago(meta.at)} · ${times}${meta.detail ? ` · ${meta.detail}` : ""}`, ""];
    }
    if (meta.kind === "off") return ["switched off", ""];
    return ["has not fired yet", ""];
  }

  function engineText(engine) {
    if (engine.state === "ok") return "";
    if (engine.state === "never") {
      return "⚠ The automation engine has not reported yet. It runs inside recorder.py — " +
        "restart that service if you have just added automations.";
    }
    return `⚠ The automation engine stopped reporting ${ui.ago(engine.heartbeat)} — ` +
      "is recorder.py running? Automations are not being evaluated.";
  }

  async function load() {
    let data;
    try {
      data = await api.get("automations");
    } catch (e) {
      ui.showBanner(problems, `Could not load the automations: ${ui.errorText(e)}`);
      return;
    }
    ui.showBanner(engineBanner, engineText(data.engine));
    ui.showBanner(problems, data.problems);

    if (data.config_version !== version) {
      version = data.config_version;
      metas = {};
      const items = data.automations;
      ui.replace(list, items.length
        ? items.map((a, i) => card(a, i, items.length))
        : h("div", { class: "section-note", style: { fontStyle: "italic" } }, EMPTY_NOTE));
    }
    for (const a of data.automations) {
      const el = metas[a.id];
      if (!el) continue;
      const [text, tone] = phrase(a.meta);
      ui.setText(el, text);
      el.className = "meta" + (tone ? ` ${tone}` : "");
    }
  }

  async function openEditor(automation) {
    if (editing) editor.close();
    editing = true;
    say("");
    try {
      await editor.open(editorSlot, automation, {
        onDone: async (message) => {
          editing = false;
          if (message) say(message);
          await load();
        },
      });
      editorSlot.scrollIntoView({ behavior: "smooth", block: "nearest" });
    } catch (e) {
      editing = false;
      say(`Could not open the editor: ${ui.errorText(e)}`);
    }
  }

  newButton.addEventListener("click", () => openEditor(null));
  poller = ui.poll(load, REFRESH_MS);
}

export function unmount() {
  if (poller) poller.stop();
  poller = null;
  editor.close();
}
