/**
 * Actuators tab: a switch per plug, the remotes' last button press, and the
 * automations section below them (js/tabs/automations.js), so an automation
 * and the plugs it drives are on one page.
 *
 * State comes from api/actuators, which reads the Zigbee client's cache: it
 * is right whoever switched the plug -- this page, the remote, or the button
 * on the plug -- and costs no database query, so it is polled briskly.
 */
import * as api from "../api.js";
import * as ui from "../ui.js";
import * as automations from "./automations.js";

const { h } = ui;
const REFRESH_MS = 2000;

let poller = null;

/** @param {HTMLElement} container @param {{config: Object}} app */
export async function mount(container, app) {
  const connection = ui.banner("warn");
  const feedback = h("div", { class: "feedback" });
  const list = h("div");
  const remotesBox = h("div");
  const remotesSection = h("div", { hidden: true },
    h("h4", { style: { marginTop: "2em", marginBottom: "0.5em", color: "#aaa" } }, "Remotes"),
    ui.note("Read-only. Button mappings live on each remote's \"actions\" block in devices.json " +
      "and are executed by recorder.py."),
    remotesBox);
  const automationsBox = h("div");

  container.append(ui.title("🔌 Actuators"), connection, list, feedback, remotesSection, automationsBox);

  let structure = null;          // node keys the cards were built for
  const cards = {};              // node -> {pill, meta}

  function build(data) {
    for (const key of Object.keys(cards)) delete cards[key];
    if (!data.actuators.length && !data.remotes.length) {
      ui.replace(list, h("p", { class: "empty", style: { textAlign: "center" } },
        "No actuators configured yet. Pair a smart plug and add it to config/devices.json " +
        "with \"role\": \"actuator\" — see manual/DEVICE_SETUP.md."));
      return;
    }
    ui.replace(list, data.actuators.map((a) => {
      const pill = h("button", { class: "pill unknown", title: "Switch on or off" }, "…");
      ui.needs(pill, "actuatorSet", "zigbee");
      pill.addEventListener("click", () => toggle(a.node, pill));
      const meta = h("div", { class: "meta" });
      cards[a.node] = { pill, meta };
      return h("div", { class: "card" },
        h("div", { class: "grow" }, h("div", { class: "name" }, a.name), meta),
        pill);
    }));
  }

  function update(entry) {
    const card = cards[entry.node];
    if (!card) return;
    if (card.pill.dataset.busy !== "1") {
      ui.setPill(card.pill, entry.switch);
      // An unreachable plug cannot be switched, whatever the capabilities say.
      if (entry.switch === "offline") card.pill.disabled = true;
    }
    ui.setText(card.meta, [...entry.telemetry, ui.ago(entry.last_seen)].join(" · "));
  }

  function renderRemotes(remotes) {
    remotesSection.hidden = !remotes.length;
    ui.replace(remotesBox, remotes.map((r) =>
      h("div", { class: "card block" },
        h("div", null, h("span", { class: "dot" + (r.online ? "" : " off") }, "●"),
          h("span", { style: { fontWeight: 600 } }, r.name)),
        h("div", { class: "meta" },
          `last action: ${r.last_action || "—"} · ${ui.ago(r.last_seen)} · ` +
          `battery ${r.battery_text} · ${r.mapped} mapped`))));
  }

  async function toggle(node, pill) {
    if (pill.classList.contains("offline")) return;
    ui.setText(feedback, "");
    await ui.busy(pill, async () => {
      ui.setPill(pill, "pending");
      try {
        const result = await api.post("actuatorSet", { target: node, command: "toggle" });
        pill.dataset.busy = "0";
        update(result.actuator);
      } catch (e) {
        ui.setText(feedback, `Could not switch it: ${ui.errorText(e)}`);
      }
    });
    poller && poller.now();
  }

  async function load() {
    let data;
    try {
      data = await api.get("actuators");
    } catch (e) {
      ui.showBanner(connection, `⚠ Could not load the actuators: ${ui.errorText(e)}`);
      return;
    }
    ui.showBanner(connection, data.connected ? "" :
      "⚠ Not connected to Zigbee2MQTT — control and status are unavailable.");
    const key = JSON.stringify([data.actuators.map((a) => [a.node, a.name]), data.remotes.length]);
    if (key !== structure) {
      structure = key;
      build(data);
    }
    data.actuators.forEach(update);
    renderRemotes(data.remotes);
  }

  poller = ui.poll(load, REFRESH_MS);
  await automations.mount(automationsBox, app);
}

export function unmount() {
  if (poller) poller.stop();
  poller = null;
  automations.unmount();
}
