/**
 * Sensors tab: one row per sensor (last signal, battery), dimmed when it has
 * not been heard from for a while; click a row for every measurement.
 *
 * api/sensors sends everything at once -- the table and every sensor's
 * detail -- with the values already written out, so this file only lays
 * them out.
 */
import * as api from "../api.js";
import * as ui from "../ui.js";

const { h } = ui;
const REFRESH_MS = 30000;

let poller = null;

/** @param {HTMLElement} container */
export function mount(container) {
  let selected = null;
  let latest = null;

  const errorBox = ui.banner("error");
  const body = h("tbody");
  const table = h("table", { class: "grid" },
    h("thead", null, h("tr", null, ["Key", "Name", "Type", "Last", "Battery"].map((c) => h("th", null, c)))),
    body);
  const detail = h("div", { style: { marginTop: "1.5em" } });

  container.append(ui.title("📡 Sensors"), errorBox, h("div", { style: { overflowX: "auto" } }, table), detail);

  function renderTable() {
    ui.replace(body, latest.sensors.map((s) =>
      h("tr", {
        class: [s.stale ? "stale" : "", s.node === selected ? "selected" : ""].join(" "),
        title: s.stale ? `not heard from for over ${latest.stale_after_sec / 60} minutes` : "",
        onclick: () => { selected = s.node === selected ? null : s.node; renderTable(); renderDetail(); },
      },
      h("td", null, s.node), h("td", null, s.name), h("td", null, s.type),
      h("td", null, s.last_text), h("td", null, s.battery ? s.battery.text : "—"))));
  }

  function renderDetail() {
    const sensor = latest && latest.sensors.find((s) => s.node === selected);
    if (!sensor) {
      ui.replace(detail, h("div", { class: "empty" }, "Select a sensor to see its latest measurements."));
      return;
    }
    ui.replace(detail,
      h("h4", { style: { marginBottom: "0.75em" } }, `${sensor.name} — measurements`),
      h("div", { class: "tiles" }, sensor.measurements.map((m) =>
        h("div", { class: "tile" + (m.value === null ? " nodata" : "") },
          h("div", { class: "k" }, m.field),
          h("div", { class: "v" }, m.text),
          h("div", { class: "t" }, m.time_text)))));
  }

  async function load() {
    try {
      latest = await api.get("sensors");
      ui.showBanner(errorBox, "");
    } catch (e) {
      ui.showBanner(errorBox, `Could not load the sensors: ${ui.errorText(e)}`);
      return;
    }
    renderTable();
    renderDetail();
  }

  poller = ui.poll(load, REFRESH_MS);
}

export function unmount() {
  if (poller) poller.stop();
  poller = null;
}
