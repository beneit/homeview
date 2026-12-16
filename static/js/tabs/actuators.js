/**
 * Actuators tab: a switch per plug and bulb, the remotes' last button press,
 * and the automations section below them (js/tabs/automations.js), so an
 * automation and the devices it drives are on one page.
 *
 * State comes from api/actuators, which reads each device's live view (the
 * Zigbee client's cache, the web service's poll of the Tapo bulbs): it is
 * right whoever switched the device -- this page, the remote, the wall
 * switch, the Tapo app -- and costs no database query, so it is polled briskly.
 * A bulb also shows its reception, firmware and device settings, warnings
 * (overheated, not supported) and "unreachable since", and offers a firmware
 * check/update, greyed out while the bulb has no internet access.
 */
import * as api from "../api.js";
import * as ui from "../ui.js";
import * as automations from "./automations.js";
import * as modes from "./modes.js";
import { createLightControls, stateFromRecord } from "../widgets/light-controls.js";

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
    h("h4", { style: { marginTop: "2em", marginBottom: "0.5em", color: "#aaa" } }, "Remotes",
      ui.info("Read-only. Button mappings live on each remote's \"actions\" block in devices.json " +
        "and are executed by recorder.py.")),
    remotesBox);
  const automationsBox = h("div");
  const modesBox = h("div", { style: { marginBottom: "1em" } });

  container.append(ui.title("🔌 Actuators"), connection, modesBox, list, feedback,
    remotesSection, automationsBox);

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
      ui.needs(pill, "actuatorSet", a.feature || "zigbee");
      pill.addEventListener("click", () => toggle(a.node, pill));
      const meta = h("div", { class: "meta" });
      const warn = h("div", { class: "meta warn", hidden: true });
      const details = h("div", { class: "meta", hidden: true });
      const firmware = h("button", { class: "btn", hidden: true, style: { marginRight: "10px" } },
        "Check firmware");
      firmware.addEventListener("click", () => firmwareAction(a.node, firmware));
      const dimmable = Object.keys(a.capabilities || {}).some((k) => k !== "state_on");
      const lightButton = h("button", { class: "btn", hidden: !dimmable, style: { marginRight: "10px" },
        title: "Brightness and colour" }, "Light ▾");
      const panel = h("div", { class: "card block", hidden: true, style: { marginTop: "-6px" } });
      cards[a.node] = { pill, meta, warn, details, firmware, entry: a, panel, controls: null };
      lightButton.addEventListener("click", () => toggleLight(a.node, lightButton));
      return [h("div", { class: "card" },
        h("div", { class: "grow" }, h("div", { class: "name" }, a.name), meta, warn, details),
        lightButton, firmware, pill), panel];
    }));
  }

  /** A bulb's extras: warnings, details and the firmware button. */
  function updateBulb(card, entry) {
    const warnings = [...(entry.warnings || [])];
    if (entry.updating) warnings.unshift("updating firmware…");
    else if (entry.switch === "offline" && entry.unreachable_since) {
      warnings.unshift(`unreachable since ${new Date(entry.unreachable_since * 1000).toLocaleString()}`);
    }
    ui.setText(card.warn, warnings.join(" · "));
    card.warn.hidden = !warnings.length;
    const details = [entry.details, entry.settings].filter(Boolean).join(" · ");
    ui.setText(card.details, details);
    card.details.hidden = !details;

    const fw = entry.firmware || {};
    card.firmware.hidden = false;
    card.firmware.textContent = fw.update_available ? `Install ${fw.latest || "update"}` : "Check firmware";
    card.firmware.dataset.action = fw.update_available ? "install" : "check";
    ui.needs(card.firmware, "actuatorFirmware", "tapo");
    if (card.firmware.dataset.busy !== "1" && !card.firmware.classList.contains("unavailable")) {
      const blocked = fw.cloud === false ? "no internet access, lift the router block to update"
        : entry.switch === "offline" ? "the bulb is not reachable"
        : fw.updating ? "updating" : "";
      card.firmware.disabled = Boolean(blocked);
      card.firmware.title = blocked || (fw.update_available
        ? `Install firmware ${fw.latest} (the bulb restarts)` : "Ask TP-Link for newer firmware");
    }
  }

  /** Open or close a bulb's brightness and colour controls. */
  function toggleLight(node, button) {
    const card = cards[node];
    card.panel.hidden = !card.panel.hidden;
    button.textContent = card.panel.hidden ? "Light ▾" : "Light ▴";
    if (card.panel.hidden || card.controls) return;
    const entry = card.entry;
    card.controls = createLightControls({
      caps: entry.capabilities,
      state: stateFromRecord(entry.state, { on: entry.switch === "on", reachable: entry.reachable }),
      onSet: async (cmd) => {
        const result = await api.post("actuatorSet", { target: node, set: cmd });
        update(result.actuator);
      },
    });
    if (!api.routeAvailable("actuatorSet")) card.controls.setDisabled("not available in the demo");
    card.controls.el.style.maxWidth = "520px";
    card.panel.append(card.controls.el);
  }

  async function firmwareAction(node, button) {
    const action = button.dataset.action || "check";
    if (action === "install" && !window.confirm("Install the new firmware? The bulb restarts and " +
      "is unreachable for a few minutes.")) return;
    ui.setText(feedback, "");
    await ui.busy(button, async () => {
      try {
        const result = await api.post("actuatorFirmware", { target: node, action });
        ui.setText(feedback, result.message);
        update(result.actuator);
      } catch (e) {
        ui.setText(feedback, `Firmware: ${ui.errorText(e)}`);
      }
    });
  }

  function update(entry) {
    const card = cards[entry.node];
    if (!card) return;
    if (card.pill.dataset.busy !== "1") {
      ui.setPill(card.pill, entry.switch);
      // An unreachable device cannot be switched, whatever the capabilities
      // say; once it is back, the usual availability rule applies again.
      if (entry.switch === "offline") card.pill.disabled = true;
      else ui.needs(card.pill, "actuatorSet", entry.feature || "zigbee");
    }
    ui.setText(card.meta, [...entry.telemetry, ui.ago(entry.last_seen)].join(" · "));
    card.entry = entry;
    if (card.controls) {
      card.controls.update(stateFromRecord(entry.state,
        { on: entry.switch === "on", reachable: entry.reachable }), entry.capabilities);
    }
    if (entry.type === "tapo") updateBulb(card, entry);
  }

  function renderRemotes(remotes) {
    remotesSection.hidden = !remotes.length;
    ui.replace(remotesBox, remotes.map((r) =>
      h("div", { class: "card block" },
        h("div", null, h("span", { class: "dot" + (r.online ? "" : " off") }, "●"),
          h("span", { style: { fontWeight: 600 } }, r.name)),
        h("div", { class: "meta" },
          `last action: ${r.last_action || "—"} · ${ui.ago(r.last_seen)} · ` +
          `battery ${r.battery_text} · ${r.mapped} mapped`),
        (r.buttons || []).length ? h("div", { class: "meta", style: { marginTop: "6px" } },
          r.buttons.map((b) => h("div", null, h("code", null, b.action), " → ", b.does))) : null)));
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
    ui.showBanner(connection, data.connected || data.zigbee === false ? "" :
      "⚠ Not connected to Zigbee2MQTT — control and status of the Zigbee devices are unavailable.");
    const key = JSON.stringify([data.actuators.map((a) => [a.node, a.name]), data.remotes.length]);
    if (key !== structure) {
      structure = key;
      build(data);
    }
    data.actuators.forEach(update);
    renderRemotes(data.remotes);
  }

  poller = ui.poll(load, REFRESH_MS);
  await modes.mount(modesBox);
  await automations.mount(automationsBox, app);
}

export function unmount() {
  if (poller) poller.stop();
  poller = null;
  modes.unmount();
  automations.unmount();
}
