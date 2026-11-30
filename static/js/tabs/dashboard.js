/**
 * Dashboard tab: the sections listed in dashboard.json, in that order.
 *
 * "plots" is the time-series block; every other section is a widget from
 * assets/ in an iframe, as under Dash. A section is shown only if it is
 * listed, so an installation without the humidity advisor simply has none.
 *
 * The plots share one time range. Three things change it:
 *
 *   the preset buttons (1H, 1D, ... All)     -> a relative range
 *   the From/To boxes + Apply                 -> an absolute range
 *   zooming or panning any plot               -> an absolute range
 *
 * Every change re-queries api/series, which picks the aggregation for the
 * new span (coarse for a month, full resolution for the last hour) and
 * returns the resolved window; all plots are then pinned to it, so zooming
 * one moves them all. Double-clicking a plot goes back to the default range.
 */
import * as api from "../api.js";
import * as ui from "../ui.js";

const { h } = ui;

let poller = null;
let plotEls = [];

/** @param {HTMLElement} container @param {{config: Object}} app */
export async function mount(container, app) {
  const dash = app.config.dashboard || {};
  const components = dash.components || {};
  container.append(ui.title("🌡️ Environment Dashboard"));

  for (const section of dash.sections || ["plots"]) {
    if (section === "plots") {
      if (!dash.plots) continue;
      const plots = await buildPlots(dash.plots);
      container.append(plots.root);
      // Plotly measures its element when the plot is created, so the plots
      // are created only once they are on the page.
      plots.start();
      continue;
    }
    const comp = components[section];
    if (!comp) {
      console.warn(`dashboard.sections lists '${section}' but no component is configured`);
      continue;
    }
    container.append(h("iframe", {
      class: "widget",
      src: `widgets/${comp.src}?refresh=${comp.refresh_sec || 0}`,
      style: { height: `${comp.height || 300}px` },
      title: section,
    }));
  }
}

export function unmount() {
  if (poller) poller.stop();
  poller = null;
  if (window.Plotly) plotEls.forEach((el) => window.Plotly.purge(el));
  plotEls = [];
}

/* ------------------------------------------------------------------ *
 *  Plots                                                              *
 * ------------------------------------------------------------------ */
async function buildPlots(cfg) {
  const presets = cfg.presets || [];
  const panels = cfg.panels || [];
  const defaultRange = cfg.default_range || "-24h";
  const template = await loadTemplate();
  const colorway = (template && template.layout && template.layout.colorway) || [];

  // The one shared range: {mode: "relative", value} or {mode: "absolute", start, stop}.
  let range = { mode: "relative", value: defaultRange };
  let picked = (panels.find((p) => p.selectable) || {}).field || null;
  let requestNo = 0;
  const nodeColors = {};

  const errorBox = ui.banner("error");
  const startInput = h("input", { type: "datetime-local" });
  const stopInput = h("input", { type: "datetime-local" });
  const presetButtons = presets.map((preset) =>
    h("button", {
      class: "btn",
      onclick: () => setRange({ mode: "relative", value: preset.value }),
    }, preset.label));

  const bar = h("div", { class: "range-bar" },
    presetButtons,
    h("span", { class: "label first" }, "From"), startInput,
    h("span", { class: "label" }, "to"), stopInput,
    h("button", {
      class: "btn",
      onclick: () => {
        if (startInput.value && stopInput.value) {
          setRange({ mode: "absolute", start: startInput.value, stop: stopInput.value });
        }
      },
    }, "Apply"));

  plotEls = panels.map(() => h("div", { class: "plot" }));
  const blocks = panels.map((panel, index) => {
    if (!panel.selectable) return plotEls[index];
    const fieldOptions = (cfg.available_fields || []).map((f) => ({ label: f, value: f }));
    return h("div", null,
      h("div", { class: "field-picker" },
        h("label", null, "Field: "),
        ui.select(fieldOptions, picked, (value) => { picked = value; load(); })),
      plotEls[index]);
  });

  const root = h("div", null, bar, errorBox, blocks);

  function start() {
    // Empty plots first, so the page has its shape before the data arrives.
    panels.forEach((panel, index) => {
      window.Plotly.newPlot(plotEls[index], [], layoutFor(panel, null, template),
        { responsive: true, displaylogo: false });
      plotEls[index].on("plotly_relayout", (event) => onRelayout(event));
    });
    poller = ui.poll(load, Math.max(10, Number(cfg.refresh_sec || 300)) * 1000);
  }

  function setRange(next) {
    range = next;
    load();
  }

  function onRelayout(event) {
    if (!event) return;
    if (event["xaxis.autorange"]) {
      setRange({ mode: "relative", value: defaultRange });
      return;
    }
    let r0 = event["xaxis.range[0]"];
    let r1 = event["xaxis.range[1]"];
    if ((r0 === undefined || r1 === undefined) && event["xaxis.range"]) {
      [r0, r1] = event["xaxis.range"];
    }
    if (r0 === undefined || r1 === undefined) return;
    // Plotly reports the naive local strings it drew; the server reads naive
    // times as local time, so they go back unchanged.
    setRange({ mode: "absolute", start: String(r0), stop: String(r1) });
  }

  function highlightPreset() {
    presetButtons.forEach((button, index) => button.classList.toggle("active",
      range.mode === "relative" && presets[index].value === range.value));
  }

  async function load() {
    highlightPreset();
    const fields = [...new Set(panels.map((p) => (p.selectable ? picked : p.field)).filter(Boolean))];
    const params = { fields: fields.join(",") };
    if (range.mode === "absolute") Object.assign(params, { start: range.start, stop: range.stop });
    else params.range = range.value;

    const mine = ++requestNo;
    let data;
    try {
      data = await api.get("series", params);
    } catch (e) {
      if (mine === requestNo) ui.showBanner(errorBox, `Could not load the plots: ${ui.errorText(e)}`);
      return;
    }
    if (mine !== requestNo) return;           // a newer range was asked for meanwhile
    ui.showBanner(errorBox, data.series.filter((s) => s.error).map((s) => `${s.name}: ${s.error}`));

    data.series.forEach((s) => {
      if (!(s.node in nodeColors)) nodeColors[s.node] = colorway[Object.keys(nodeColors).length % (colorway.length || 1)];
    });
    startInput.value = data.window.input_start;
    stopInput.value = data.window.input_stop;

    panels.forEach((panel, index) => {
      const field = panel.selectable ? picked : panel.field;
      const traces = data.series
        .filter((s) => s.fields[field])
        .map((s) => ({
          type: "scattergl",
          mode: "lines",
          name: s.name,
          x: s.fields[field].t,
          y: s.fields[field].v,
          line: nodeColors[s.node] ? { color: nodeColors[s.node] } : undefined,
        }));
      window.Plotly.react(plotEls[index], traces, layoutFor(panel, data.window, template));
    });
  }

  return { root, start };
}

/**
 * The layout of one panel. The x axis is pinned to the resolved window; its
 * own uirevision changes with that window, so a new range always wins over a
 * zoom the user made before, while the y axis and the legend keep whatever
 * the user did to them across refreshes.
 */
function layoutFor(panel, window_, template) {
  const unit = panel.unit || "";
  const layout = {
    title: { text: unit ? `${panel.title} (${unit})` : panel.title },
    height: 320,
    margin: { l: 50, r: 20, t: 40, b: 30 },
    yaxis: { title: { text: unit } },
    xaxis: { type: "date" },
    uirevision: "keep",
    showlegend: true,
  };
  if (template) layout.template = template;
  if (window_) {
    layout.xaxis.range = [window_.start, window_.stop];
    layout.xaxis.uirevision = `${window_.start}|${window_.stop}`;
  }
  return layout;
}

let templatePromise = null;

/** Plotly's "plotly_dark" template, vendored from the Python package Dash uses. */
function loadTemplate() {
  if (!templatePromise) {
    templatePromise = fetch("vendor/plotly_dark.json")
      .then((r) => (r.ok ? r.json() : null))
      .catch(() => null);
  }
  return templatePromise;
}
