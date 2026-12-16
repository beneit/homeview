/**
 * The modes section of the Actuators tab (designs/modes-design.md).
 *
 * A group is a set of devices and the modes they can be in
 * (config/modes.json). Each group gets a card with one button per mode; the
 * mode the devices are in right now is lit. That is worked out from the live
 * state on every poll, so it is right whoever switched the lamps: this page,
 * the floorplan, the remote, the wall switch. "custom" means the devices
 * show none of the modes (someone dimmed a bulb by hand).
 *
 * A mode is made from the lamps as they are: set them up (the light
 * controls on the bulb cards above), then "Save as new mode". "Update"
 * stores the current state into an existing mode again.
 *
 * The cards are rebuilt only when the file changes (`config_version`);
 * between rebuilds only the lit button and the status line change, so a
 * rebuild never lands between a click and its handler.
 */
import * as api from "../api.js";
import * as ui from "../ui.js";

const { h } = ui;
const REFRESH_MS = 2000;

let poller = null;

const STATUS_TEXT = { custom: "custom (none of its modes)", off: "off", unknown: "state unknown" };

/** @param {HTMLElement} container */
export async function mount(container) {
  const newButton = h("button", { class: "btn", title: "A new group of devices with modes" }, "+ New group");
  ui.needs(newButton, "modeGroupCreate", "write_config");
  const problems = ui.banner("error");
  const editorSlot = h("div");
  const list = h("div");
  const feedback = h("div", { class: "feedback" });
  container.append(
    ui.sectionHead(["💡 Modes", ui.info("A group's devices are switched between its modes " +
      "together. Set the actuators up, then save them as a mode. Remotes, automations and the " +
      "floorplan can switch modes too.")], newButton),
    problems, editorSlot, list, feedback);

  let version = null;
  let cards = {};                 // group id -> {buttons: {mode: el}, status, devices}
  const open = new Set();         // groups whose edit area is open

  function say(text) { ui.setText(feedback, text || ""); }

  async function act(button, route, params, body, after) {
    say("");
    let result = null;
    await ui.busy(button, async () => {
      try {
        result = await api.post(route, body || {}, params);
        if (after) after(result);
      } catch (e) {
        say(ui.errorText(e));
      }
    });
    version = null;               // a change: rebuild on the next load
    await load();
    return result;
  }

  async function actuatorChoices() {
    try {
      const data = await api.get("actuators");
      return data.actuators.map((a) => ({ node: a.node, name: a.name }));
    } catch (e) {
      return [];
    }
  }

  /** Checkboxes for the devices of a group; devices of other groups are greyed out. */
  async function devicePicker(groups, own, chosen) {
    const taken = {};
    groups.forEach((g) => g.devices.forEach((d) => { if (g.id !== own) taken[d.node] = g.name; }));
    const boxes = {};
    const items = (await actuatorChoices()).map((a) => {
      const box = h("input", { type: "checkbox", checked: chosen.includes(a.node),
        disabled: Boolean(taken[a.node]) });
      boxes[a.node] = box;
      return h("label", { style: { display: "inline-block", marginRight: "14px", opacity: taken[a.node] ? 0.5 : 1 },
        title: taken[a.node] ? `already in ${taken[a.node]}` : "" }, box, " ", a.name);
    });
    return { el: h("div", { style: { margin: "6px 0" } }, items),
      value: () => Object.keys(boxes).filter((n) => boxes[n].checked) };
  }

  async function openNewGroup(groups) {
    const name = h("input", { type: "text", placeholder: "Name, e.g. Corner light", class: "input" });
    const picker = await devicePicker(groups, null, []);
    const save = h("button", { class: "btn primary" }, "Create group");
    const cancel = h("button", { class: "btn", style: { marginLeft: "8px" } }, "Cancel");
    cancel.addEventListener("click", () => ui.replace(editorSlot));
    save.addEventListener("click", () => act(save, "modeGroupCreate", {},
      { name: name.value, devices: picker.value() }, () => ui.replace(editorSlot)));
    ui.replace(editorSlot, h("div", { class: "card block" },
      h("div", { class: "name" }, "New group"), name, picker.el,
      ui.note("Then set the lamps the way you want them and save each mode."), save, cancel));
    name.focus();
  }
  newButton.addEventListener("click", async () => {
    const data = await api.get("modes").catch(() => ({ groups: [] }));
    openNewGroup(data.groups);
  });

  function modeButton(group, mode) {
    const button = h("button", { class: "btn chip", title: `Switch ${group.name} to ${mode.name}` }, mode.name);
    ui.needs(button, "modeSet", null);
    button.addEventListener("click", () => act(button, "modeSet", { group: group.id }, { mode: mode.id }));
    return button;
  }

  async function editArea(group, groups) {
    const rows = group.modes.map((mode, i) => {
      const update = h("button", { class: "btn", title: "Store the devices' current state in this mode" }, "Update");
      const rename = h("button", { class: "btn" }, "Rename");
      const up = h("button", { class: "btn", disabled: i === 0, title: "Move up" }, "↑");
      const down = h("button", { class: "btn", disabled: i === group.modes.length - 1, title: "Move down" }, "↓");
      const del = h("button", { class: "btn danger" }, "Delete");
      [update, rename, del].forEach((b) => ui.needs(b, "modeUpdate", "write_config"));
      update.addEventListener("click", () => {
        if (window.confirm(`Store the current state of ${group.name} as "${mode.name}"?`)) {
          act(update, "modeUpdate", { group: group.id, mode: mode.id }, { refresh: true },
            () => say(`"${mode.name}" updated.`));
        }
      });
      rename.addEventListener("click", () => {
        const name = window.prompt("New name", mode.name);
        if (name && name.trim()) act(rename, "modeUpdate", { group: group.id, mode: mode.id }, { name });
      });
      up.addEventListener("click", () => act(up, "modeMove", { group: group.id, mode: mode.id }, { offset: -1 }));
      down.addEventListener("click", () => act(down, "modeMove", { group: group.id, mode: mode.id }, { offset: 1 }));
      del.addEventListener("click", () => {
        if (window.confirm(`Delete the mode "${mode.name}"?`)) {
          act(del, "modeDelete", { group: group.id, mode: mode.id });
        }
      });
      return h("div", { class: "card", style: { padding: "6px 10px", margin: "4px 0" } },
        h("div", { class: "grow" }, mode.name, h("span", { class: "meta" }, "  " + describeMode(group, mode))),
        h("div", { class: "buttons" }, update, rename, up, down, del));
    });

    const newName = h("input", { type: "text", placeholder: "Name of the new mode", class: "input" });
    const saveNew = h("button", { class: "btn primary", style: { marginLeft: "8px" } }, "Save as new mode");
    ui.needs(saveNew, "modeSave", "write_config");
    saveNew.addEventListener("click", () => act(saveNew, "modeSave", { group: group.id },
      { name: newName.value }, (r) => {
        const shown = r.group && r.group.mode && r.group.mode !== r.mode
          ? r.group.modes.find((m) => m.id === r.group.mode) : null;
        say(`Saved "${newName.value}".` + (shown ? ` The lamps look the same in "${shown.name}", ` +
          "which comes first, so that one is lit; change the lamps and press Update." : ""));
      }));

    const picker = await devicePicker(groups, group.id, group.devices.map((d) => d.node));
    const saveDevices = h("button", { class: "btn" }, "Save devices");
    const renameGroup = h("button", { class: "btn", style: { marginLeft: "8px" } }, "Rename group");
    const deleteGroup = h("button", { class: "btn danger", style: { marginLeft: "8px" } }, "Delete group");
    [saveDevices, renameGroup, deleteGroup].forEach((b) => ui.needs(b, "modeGroupUpdate", "write_config"));
    saveDevices.addEventListener("click", () => act(saveDevices, "modeGroupUpdate", { group: group.id },
      { devices: picker.value() }, () => say("Devices saved. A device added took its current state into every mode.")));
    renameGroup.addEventListener("click", () => {
      const name = window.prompt("New name", group.name);
      if (name && name.trim()) act(renameGroup, "modeGroupUpdate", { group: group.id }, { name });
    });
    deleteGroup.addEventListener("click", () => {
      if (window.confirm(`Delete the group "${group.name}" and its ${group.modes.length} mode(s)? ` +
        "Remotes and automations that switch it stop working.")) {
        open.delete(group.id);
        act(deleteGroup, "modeGroupDelete", { group: group.id });
      }
    });

    return h("div", { style: { marginTop: "10px", borderTop: "1px solid #333", paddingTop: "8px" } },
      rows.length ? rows : ui.note("No modes yet."),
      h("div", { style: { margin: "8px 0" } }, newName, saveNew),
      h("div", { class: "meta" }, "Devices of this group:"), picker.el,
      h("div", null, saveDevices, renameGroup, deleteGroup));
  }

  function build(data) {
    cards = {};
    if (!data.groups.length) {
      ui.replace(list, h("p", { class: "empty" },
        "No groups yet. Use “+ New group”, or write config/modes.json by hand " +
        "(config/modes_template.json, manual/DEVICE_SETUP.md)."));
      return;
    }
    ui.replace(list, data.groups.map((group) => {
      const buttons = {};
      group.modes.forEach((m) => { buttons[m.id] = modeButton(group, m); });
      const status = h("div", { class: "meta" });
      const editToggle = h("button", { class: "btn", title: "Modes and devices of this group" },
        open.has(group.id) ? "Done" : "Edit");
      const edit = h("div");
      editToggle.addEventListener("click", () => {
        if (open.has(group.id)) open.delete(group.id); else open.add(group.id);
        version = null;
        load();
      });
      if (open.has(group.id)) editArea(group, data.groups).then((el) => ui.replace(edit, el));
      cards[group.id] = { buttons, status };
      return h("div", { class: "card block" },
        h("div", { style: { display: "flex", alignItems: "center", gap: "10px" } },
          h("div", { class: "grow" }, h("div", { class: "name" }, group.name), status),
          editToggle),
        h("div", { style: { display: "flex", flexWrap: "wrap", gap: "8px", marginTop: "8px" } },
          Object.values(buttons).length ? Object.values(buttons) : ui.note("No modes yet: “Edit” to save one.")),
        edit);
    }));
  }

  function update(data) {
    for (const group of data.groups) {
      const card = cards[group.id];
      if (!card) continue;
      for (const [id, button] of Object.entries(card.buttons)) {
        button.classList.toggle("active", group.mode === id);
      }
      const devices = group.devices.map((d) => d.name).join(" · ");
      const where = group.mode ? `in ${group.modes.find((m) => m.id === group.mode).name}`
        : STATUS_TEXT[group.status] || group.status;
      ui.setText(card.status, `${devices} — ${where}`);
    }
  }

  async function load() {
    let data;
    try {
      data = await api.get("modes");
    } catch (e) {
      ui.showBanner(problems, `Could not load the modes: ${ui.errorText(e)}`);
      return;
    }
    ui.showBanner(problems, (data.errors || []).map((m) => `config/modes.json: ${m}`));
    if (data.config_version !== version) {
      version = data.config_version;
      build(data);
    }
    update(data);
  }

  poller = ui.poll(load, REFRESH_MS);
}

/** "bulb_1 35 % 2700 K, bulb_2 off" in short. */
function describeMode(group, mode) {
  return group.devices.map((d) => {
    const s = mode.settings[d.node] || {};
    if (!s.state_on) return `${d.name} off`;
    const bits = [];
    if (s.brightness != null) bits.push(`${s.brightness} %`);
    if (s.color_temp != null) bits.push(`${s.color_temp} K`);
    if (s.hue != null) bits.push(`hue ${s.hue}°/${s.saturation} %`);
    return `${d.name} ${bits.join(" ") || "on"}`;
  }).join(", ");
}

export function unmount() {
  if (poller) poller.stop();
  poller = null;
}
