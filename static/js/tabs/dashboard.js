/**
 * Dashboard tab: the sections listed in dashboard.json, in that order,
 * under the heading in dashboard.title.
 *
 * "plots" is the time-series block; every other section is a widget from
 * widgets/ in an iframe. A section is shown only if it is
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
 *
 * A panel shows one field, every field of one unit ("Group by"), or one
 * device·field ("Database Explorer"); see resolvePanel. What can be plotted
 * is every numeric field in devices.json, derived ones included -- nothing
 * in dashboard.json lists it. In every panel a device has the same colour,
 * and a field its own line style.
 *
 * Formula variables (ƒ) and model outputs (◆) come from api/signals and are
 * plotted like fields (designs/variables-design.md, "Dashboard"): grouped
 * by unit, and in the series picker after the sensors. The server computes
 * them (api/series ?signals=): a variable is evaluated over the window, a
 * model output is drawn at its target time, so a forecast lies over the
 * actual it predicts, in that device's colour, and runs past now. The x axis
 * then ends at the last forecast point (window.view_stop), with a line at
 * now. Unit groups take the target view only; the issued view and a
 * model's own standard error (.std) are in the series picker.
 */
import * as api from "../api.js";
import * as ui from "../ui.js";
import * as clock from "../clock.js";

const { h } = ui;

let poller = null;
let plotEls = [];

/** @param {HTMLElement} container @param {{config: Object}} app */
export async function mount(container, app) {
  const dash = app.config.dashboard || {};
  const components = dash.components || {};
  container.append(ui.title(dash.title || "🌡️ Environment Dashboard"));

  for (const section of dash.sections || ["plots"]) {
    if (section === "plots") {
      if (!dash.plots) continue;
      const plots = await buildPlots(dash.plots, app.config.devices);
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
      // The widgets poll on their own; in the demo the clock runs faster, so they do too.
      src: `widgets/${comp.src}?refresh=${comp.refresh_sec ? clock.wallMs(comp.refresh_sec * 1000) / 1000 : 0}`,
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

/** Plotly line styles; within a panel each field gets the next one. */
const DASHES = ["solid", "dash", "dot", "dashdot", "longdash", "longdashdot"];

/**
 * Every numeric (device, field) of the installation -- numbers, and on/off
 * fields, which are stored as 1/0 -- in the order api/config
 * lists them, with the units it sends: `unit` as devices.json writes it (the
 * grouping key), `shown` as displayed, `quantity` what the unit measures.
 */
function plottable(devices) {
  const out = [];
  for (const [node, device] of Object.entries(devices || {})) {
    for (const [field, info] of Object.entries(device.fields || {})) {
      if (info.kind !== "number" && info.kind !== "onoff") continue;
      const unit = info.raw_unit || "";
      out.push({
        node,
        field,
        name: device.name || node,
        unit,
        shown: info.unit || "",
        quantity: info.quantity || unit,
        derived: Boolean(info.derived),
      });
    }
  }
  return out;
}

/**
 * Formula variables and model outputs as plottable entries (api/signals).
 * `node` is the colour key: a variable's own, or for a model output the
 * device it forecasts (so a forecast has the actual's colour). `field` is
 * the line-style key. Untrained models have nothing to draw and are left
 * out; outputs that do not resolve, too.
 */
function signalEntries(doc) {
  const groupLabels = Object.fromEntries(((doc && doc.groups) || []).map((g) => [g.value, g.label]));
  const out = [];
  for (const s of (doc && doc.signals) || []) {
    if (s.error || (s.kind !== "var" && s.kind !== "model") || s.state === "untrained") continue;
    const ref = s.ref;
    let color = `var:${ref.var}`;
    let style = ref.output;
    let unitGroup = true;
    if (s.kind === "model") {
      // "<target channel>+<horizon>[.std]": a sensor target is "node.field".
      const target = ref.output.replace(/\.std$/, "").replace(/\+[^+]*$/, "");
      const varTarget = target.match(/^var:([^.]+)\./);
      color = varTarget ? `var:${varTarget[1]}` : target.startsWith("model:") ? `model:${ref.model}` : target.split(".")[0];
      style = `${s.text}`;
      unitGroup = ref.view !== "issued" && !ref.output.endsWith(".std");
    }
    out.push({
      signal: s.text,
      kind: s.kind,
      node: color,
      field: style,
      name: s.label,
      legend: s.label,
      unit: s.group || "",
      groupLabel: groupLabels[s.group || ""],
      derived: true,
      unitGroup,
      step: s.group === "bool" || s.group === "onoff",
    });
  }
  return out;
}

const KIND_PREFIX = { var: "ƒ ", model: "◆ " };

/** "Temperature (C)"; just "C" when the unit is not in the dictionary, "(no unit)" without one. */
function groupLabel(entry) {
  if (entry.groupLabel) return entry.groupLabel;
  if (!entry.unit) return "(no unit)";
  return entry.quantity && entry.quantity !== entry.unit ? `${entry.quantity} (${entry.unit})` : entry.unit;
}

/**
 * One colour per device, the same in every panel: its position in the
 * device list picks it. The template's colourway first, then hues spaced by
 * the golden angle, so an installation with more devices than the colourway
 * has colours still gets one colour per device.
 */
function deviceColors(devices, colorway, extra = []) {
  const colors = {};
  [...Object.keys(devices || {}), ...extra].forEach((node, index) => {
    colors[node] = index < colorway.length
      ? colorway[index]
      : `hsl(${Math.round(((index - colorway.length) * 137.508) % 360)}, 60%, 62%)`;
  });
  return colors;
}

/**
 * A panel of dashboard.plots.panels, resolved against the installation.
 *
 *   {"field": "Temperature", "title": ..., "unit": ...}     one field, every device that has it
 *   {"by": "unit", "default": "C", "selectable": true}      every field with that unit; the
 *                                                           picker lists the units
 *   {"by": "series", "selectable": true}                    one device·field at a time
 *
 * A {"field": ..., "selectable": true} panel without "by" (the old form)
 * picks among the numeric field names.
 *
 * Returns the picker's options and label, the initial choice, and
 * `view(choice)` -> {title, unit, pairs: [{node, field, name}]}.
 */
function resolvePanel(panel, entries) {
  const by = panel.by || "field";

  const sensors = entries.filter((e) => !e.signal);

  if (by === "unit") {
    const grouped = entries.filter((e) => !e.signal || e.unitGroup);
    const groups = new Map();
    // Sensors first, so a unit they share keeps the sensors' label.
    for (const entry of grouped) if (!groups.has(entry.unit)) groups.set(entry.unit, groupLabel(entry));
    const options = [...groups].map(([value, label]) => ({ label, value }))
      .sort((a, b) => a.label.localeCompare(b.label));
    const choice = groups.has(panel.default) ? panel.default : (options[0] || {}).value;
    return {
      kind: "select",
      label: panel.title || "Group by",
      options,
      choice,
      view: (unit) => ({
        title: groups.get(unit) || "",
        unit: unit || "",
        pairs: grouped.filter((e) => e.unit === unit),
      }),
    };
  }

  if (by === "series") {
    // Sensors, then variables, then model outputs, each sorted by label.
    const byLabel = (a, b) => a.label.localeCompare(b.label);
    const options = [
      ...sensors.map((e) => ({ label: `${e.name} · ${e.field}`, value: { node: e.node, field: e.field } })).sort(byLabel),
      ...["var", "model"].flatMap((k) => entries.filter((e) => e.kind === k)
        .map((e) => ({ label: `${KIND_PREFIX[k]}${e.legend}`, value: { signal: e.signal } })).sort(byLabel)),
    ];
    return {
      kind: "search",
      label: panel.title || "Series",
      // One line whose name the picker already shows: a legend adds nothing.
      legend: false,
      options,
      choice: (options[0] || {}).value || null,
      view: (pick) => {
        const entry = pick && (pick.signal
          ? entries.find((e) => e.signal === pick.signal)
          : sensors.find((e) => e.node === pick.node && e.field === pick.field));
        if (!entry) return { title: "", unit: "", pairs: [] };
        return {
          title: entry.signal ? entry.legend : `${entry.name} · ${entry.field}`,
          unit: entry.unit,
          pairs: [entry],
        };
      },
    };
  }

  const fixed = (field) => ({
    title: panel.selectable ? field || "" : panel.title || field,
    unit: panel.selectable ? (sensors.find((e) => e.field === field) || {}).unit || "" : panel.unit || "",
    pairs: sensors.filter((e) => e.field === field),
  });
  if (!panel.selectable) return { kind: null, choice: panel.field, view: fixed };
  const names = [...new Set(sensors.map((e) => e.field))].sort((a, b) => a.localeCompare(b));
  return {
    kind: "select",
    label: "Field",
    options: names.map((f) => ({ label: f, value: f })),
    choice: names.includes(panel.field) ? panel.field : names[0],
    view: fixed,
  };
}

/**
 * The fields of a panel in the order they get line styles: measured before
 * derived, then the field most devices have, so in the temperature group
 * Temperature is solid and DewPoint is not.
 */
function lineStyleOrder(pairs) {
  const stats = new Map();
  for (const p of pairs) {
    const s = stats.get(p.field) || { field: p.field, derived: p.derived, count: 0 };
    s.count += 1;
    stats.set(p.field, s);
  }
  return [...stats.values()]
    .sort((a, b) => (a.derived - b.derived) || (b.count - a.count) || a.field.localeCompare(b.field))
    .map((s) => s.field);
}

async function buildPlots(cfg, devices) {
  const presets = cfg.presets || [];
  const defaultRange = cfg.default_range || "-24h";
  const [template, signalDoc] = await Promise.all([loadTemplate(), loadSignals()]);
  const colorway = (template && template.layout && template.layout.colorway) || [];
  const signals = signalEntries(signalDoc);
  const entries = [...plottable(devices), ...signals];
  const colors = deviceColors(devices, colorway,
    [...new Set(signals.map((e) => e.node))].filter((key) => !(devices || {})[key]));

  // The one shared range: {mode: "relative", value} or {mode: "absolute", start, stop}.
  let range = { mode: "relative", value: defaultRange };
  let requestNo = 0;

  const panels = (cfg.panels || []).map((panel) => {
    const resolved = resolvePanel(panel, entries);
    return { ...resolved, current: resolved.view(resolved.choice) };
  });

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
    if (!panel.kind) return plotEls[index];
    const pick = (value) => {
      panel.choice = value;
      panel.current = panel.view(value);
      load();
    };
    const picker = panel.options.length === 0
      ? h("span", { style: { color: "var(--muted)" } }, "nothing to plot")
      : panel.kind === "search"
        ? ui.searchSelect(panel.options, panel.choice, pick)
        : ui.select(panel.options, panel.choice, pick);
    return h("div", null,
      h("div", { class: "field-picker" }, h("label", null, `${panel.label}: `), picker),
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
    const pairs = panels.flatMap((panel) => panel.current.pairs);
    if (!pairs.length) {                      // nothing configured that exists
      panels.forEach((panel, index) => window.Plotly.react(plotEls[index], [], layoutFor(panel, null, template)));
      return;
    }
    // Only the devices some panel shows, and the union of their fields;
    // variables and model outputs by their text form.
    const fieldPairs = pairs.filter((p) => !p.signal);
    const params = {};
    if (fieldPairs.length) {
      params.fields = [...new Set(fieldPairs.map((p) => p.field))].join(",");
      params.nodes = [...new Set(fieldPairs.map((p) => p.node))].join(",");
    }
    const wantedSignals = [...new Set(pairs.filter((p) => p.signal).map((p) => p.signal))];
    if (wantedSignals.length) params.signals = wantedSignals.join(",");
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
    if (mine !== requestNo) return;           // a newer range or pick was asked for meanwhile
    const signalData = data.signals || {};
    const signalErrors = wantedSignals.filter((t) => signalData[t] && signalData[t].error)
      .map((t) => `${(signals.find((e) => e.signal === t) || {}).legend || t}: ${signalData[t].error}`);
    ui.showBanner(errorBox, [
      ...data.series.filter((s) => s.error).map((s) => `${s.name}: ${s.error}`),
      ...signalErrors,
    ]);

    const byNode = Object.fromEntries(data.series.map((s) => [s.node, s]));
    startInput.value = data.window.input_start;
    stopInput.value = data.window.input_stop;

    panels.forEach((panel, index) => {
      const { pairs: shown } = panel.current;
      // Colour says which device, line style which field.
      const fieldOrder = lineStyleOrder(shown);
      const several = fieldOrder.length > 1;
      const traces = [];
      for (const pair of shown) {
        const line = pair.signal
          ? signalData[pair.signal]
          : (byNode[pair.node] || { fields: {} }).fields[pair.field];
        if (!line || !line.t) continue;
        traces.push({
          type: "scattergl",
          mode: "lines",
          name: pair.signal ? pair.legend : several ? `${pair.name} · ${pair.field}` : pair.name,
          x: line.t,
          y: line.v,
          line: {
            color: colors[pair.node],
            dash: DASHES[fieldOrder.indexOf(pair.field) % DASHES.length],
            // Recorded on change only (a bulb's state): a value holds until
            // the next one, and null breaks the line (the other colour mode).
            ...(line.step ? { shape: "hv" } : {}),
          },
        });
      }
      window.Plotly.react(plotEls[index], traces, layoutFor(panel, data.window, template));
    });
  }

  return { root, start };
}

/**
 * The layout of one panel. The x axis is pinned to the resolved window; its
 * own uirevision changes with that window, so a new range always wins over a
 * zoom the user made before, while the y axis and the legend keep whatever
 * the user did to them across refreshes -- until another group or series is
 * picked, which starts them afresh.
 */
function layoutFor(panel, window_, template) {
  const { title, unit } = panel.current;
  const layout = {
    title: { text: unit && !title.includes(`(${unit})`) ? `${title} (${unit})` : title },
    height: 320,
    margin: { l: 50, r: 20, t: 40, b: 30 },
    yaxis: { title: { text: unit } },
    xaxis: { type: "date" },
    uirevision: `keep|${JSON.stringify(panel.choice ?? null)}`,
    showlegend: panel.legend !== false,
  };
  if (template) layout.template = template;
  if (window_) {
    // A forecast runs past now: the axis then ends at its last point, and a
    // dotted line marks now.
    const stop = window_.view_stop || window_.stop;
    layout.xaxis.range = [window_.start, stop];
    layout.xaxis.uirevision = `${window_.start}|${stop}`;
    if (window_.view_stop) {
      layout.shapes = [{
        type: "line", xref: "x", yref: "paper", x0: window_.stop, x1: window_.stop, y0: 0, y1: 1,
        line: { dash: "dot", width: 1, color: "rgba(255, 255, 255, 0.4)" },
      }];
    }
  }
  return layout;
}

/**
 * Formula variables and model outputs for the pickers. Without them (the
 * Models runtime is not configured, or the request fails) the dashboard
 * shows the sensors as before.
 */
async function loadSignals() {
  try {
    return await api.get("signals");
  } catch (e) {
    console.warn(`dashboard: no variables or model outputs (${ui.errorText(e)})`);
    return null;
  }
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
