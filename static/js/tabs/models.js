/**
 * Models tab (designs/model-design.md, "The tab, top to bottom" sections
 * 3-6, and "Three tabs"; build steps 8 and 11).
 *
 * Top to bottom: the job strip (training and porting; js/tabs/job-strip.js),
 * a data set selector grouped by lineage (linked both ways with the Data
 * tab), the table of the models on the selected data set (with whether
 * each is active and its last run), and the selected model's detail:
 * Activate / Deactivate, its latest predictions, configuration, inputs,
 * the full cell grid of test / live metrics, history, and its actions.
 * Below: the forecast (the last 24 h of a target channel and every active
 * model's latest prediction at each horizon, with error bars) and the
 * read-only list of all models. The forms (add and edit a model, port to
 * another version) are in models-forms.js.
 *
 * Every number arrives display-ready: scaled with the data set's sigma and
 * summarised by the server. This file draws and calls routes.
 *
 * Address: #models/<data set>/<model>.
 */
import * as api from "../api.js";
import * as ui from "../ui.js";
import * as forms from "./models-forms.js";
import { jobStrip } from "./job-strip.js";

const { h } = ui;

const JOBS_MS = 2000;
const LISTS_MS = 15000;

const EXPLAIN = {
  jobs: "Training and porting a model are jobs. Jobs run in the background, one at a time " +
    "and at low priority; they keep running when you leave this tab. Data set builds run in " +
    "the same queue: the Data tab shows them.",
  datasets: "Models belong to a data set: they learn from its training part and are scored on " +
    "its test part. Choose one to see its models. Data sets are made in the Data tab.",
  table: "Every model on a data set predicts the same cells: each target channel at each " +
    "horizon. The numbers are a scaled RMS (the error divided by the channel's standard " +
    "deviation in the data set), so channels in different units compare and 1.0 is about as " +
    "good as always guessing the mean. Lower is better.\n\n" +
    "test / live: on the data set's test part, and on live predictions (from the first " +
    "matured one, decaying with the data set's live half-life). Overall weights every cell " +
    "equally.\n\nActive models predict at every multiple of their “every” (from 00:00 UTC); " +
    "Last run says when, or why it skipped (an input with no recent data).",
  latest: "What the model said at its last run, per target channel and horizon, in the " +
    "channel's units. ± is one RMS: of the live errors once a prediction in that cell has " +
    "matured, of the test part before that (or the model's own standard error, if it writes one).",
  forecast: "The last 24 hours of a target channel (the data set's own resampling) and the " +
    "latest prediction of every active model on the data set, at each horizon, with ±1 RMS " +
    "error bars. The dashed line is now.",
  all: "Every model, on any data set. Click one to open it.",
  cells: "Each cell is one target channel at one horizon, as test / live scaled RMS. The last " +
    "column and row summarise a channel over its horizons and a horizon over the channels; " +
    "the corner is the overall value.",
};

let session = null;

/** #models/<data set>/<model> -> [data set, model] (either may be null). */
function fromHash() {
  const parts = location.hash.replace(/^#/, "").split("/");
  if (parts[0] !== "models") return [null, null];
  return [parts[1] ? decodeURIComponent(parts[1]) : null, parts[2] ? decodeURIComponent(parts[2]) : null];
}

function remember(ds, model) {
  let hash = "#models";
  if (ds) hash += `/${encodeURIComponent(ds)}`;
  if (ds && model) hash += `/${encodeURIComponent(model)}`;
  if (location.hash !== hash) history.replaceState(null, "", hash);
}

/** "0.23 / 0.31", "0.23 / —", "—". */
function pairText(pair) {
  if (!pair) return "—";
  const f = (x) => (x === null || x === undefined ? "—" : x.toFixed(2));
  return `${f(pair.test)} / ${f(pair.live)}`;
}

function badge(text, kind = "", title = "") {
  return h("span", { class: `badge ${kind}`, title }, text);
}

/** A button for an action the server allows or refuses (with its reason). */
function actionButton(label, action, route, feature, onClick, opts = {}) {
  const button = h("button", { class: `btn${opts.danger ? " danger" : ""}`, title: opts.title || "" }, label);
  if (action && !action.ok) {
    button.disabled = true;
    button.classList.add("unavailable");
    button.title = action.reason;
    return button;
  }
  ui.needs(button, route, feature);
  if (onClick) button.addEventListener("click", (e) => onClick(button, e));
  return button;
}

/** Two clicks for anything that deletes: the first arms, the second acts. */
function armed(button, confirmLabel, action) {
  const label = button.textContent;
  let armedNow = false;
  const disarm = () => {
    armedNow = false;
    ui.setText(button, label);
    button.classList.remove("armed");
  };
  return async () => {
    if (!armedNow) {
      armedNow = true;
      ui.setText(button, confirmLabel);
      button.classList.add("armed");
      setTimeout(disarm, 4000);
      return;
    }
    disarm();
    await action();
  };
}

/** The last run in a table cell: "14:15 ✓", or "14:15 skipped" with the reason. */
function lastRunCell(run) {
  if (!run) return h("td", { class: "muted", title: "it has not run yet" }, "—");
  return h("td", { class: run.ok && !run.reason ? "" : "warn",
    title: [run.at, run.reason || (run.ok ? `${run.predictions} predictions` : "")].filter(Boolean).join("\n") },
  run.text);
}

/** "21.4 ± 0.3". */
function valueText(cell) {
  if (!cell || cell.value === null || cell.value === undefined) return "—";
  const digits = Math.abs(cell.value) >= 100 ? 1 : 2;
  return cell.error === null || cell.error === undefined
    ? cell.value.toFixed(digits)
    : `${cell.value.toFixed(digits)} ± ${cell.error.toFixed(digits)}`;
}

let templatePromise = null;

/** Plotly's dark template, as the dashboard uses it. */
function loadTemplate() {
  if (!templatePromise) {
    templatePromise = fetch("vendor/plotly_dark.json")
      .then((r) => (r.ok ? r.json() : null))
      .catch(() => null);
  }
  return templatePromise;
}

const COLORS = ["#636efa", "#ef553b", "#00cc96", "#ab63fa", "#ffa15a", "#19d3f3", "#ff6692", "#b6e880"];

/** The badges a model's state calls for, in the table and the detail. */
function stateBadges(m) {
  const out = [badge(m.state_label, `model-${m.state}`, m.reason || "")];
  if (m.job) out.push(badge(m.job, "warn"));
  if (m.obsolete) out.push(badge("data set superseded", "muted",
    "a newer version of this data set has been built: port or retrain the model there"));
  if (m.changed) out.push(badge("changed since training", "warn",
    "its config differs from what it was fitted with: retrain to apply it"));
  if (m.invalid) out.push(badge("config has errors", "error"));
  if (m.stranded) out.push(badge("data set stranded", "error",
    "a model output its data set reads was deleted: it cannot be activated until it is " +
    "ported to a version that removes or replaces that channel"));
  return out;
}

/** @param {HTMLElement} container */
export async function mount(container) {
  const [hashDs, hashModel] = fromHash();
  const s = {
    dataset: hashDs,
    model: hashModel,
    view: "horizon",             // per-horizon or per-channel columns
    listVersion: null,
    tableVersion: null,
    detailVersion: null,
    detail: null,
    table: null,
    channel: null,
    forecastVersion: null,
    allVersion: null,
    pollers: [],
  };
  session = s;

  /* ---- skeleton ---------------------------------------------------- */
  const jobBox = h("div", { class: "job-strip" });
  const selector = h("div", { class: "lineages" });
  const dsProblems = ui.banner("error");
  const toData = h("a", { class: "tab-link", href: "#data", title: "Open this data set in the Data tab" },
    "← in the Data tab");
  const addModel = h("button", { class: "btn", title: "A new model on this data set" }, "+ Add model");
  const viewToggle = h("div", { class: "view-toggle" });
  const formSlot = h("div");
  const tableBox = h("div");
  const feedback = h("div", { class: "feedback" });
  const detailBox = h("div");
  const tableHead = h("span", null, "Models");
  const forecastPicker = h("div", { class: "field-picker" });
  const forecastNote = h("div", { class: "meta" });
  const forecastPlot = h("div", { class: "forecast-plot" });
  const allBox = h("div");

  container.append(
    ui.title("📈 Models"),
    jobBox,
    ui.sectionHead(["Data set", ui.info(EXPLAIN.datasets)], toData),
    dsProblems, selector,
    ui.sectionHead([tableHead, ui.info(EXPLAIN.table)], viewToggle, addModel),
    formSlot, tableBox, feedback, detailBox,
    ui.sectionHead(["Forecast", ui.info(EXPLAIN.forecast)], forecastPicker),
    forecastNote, forecastPlot,
    ui.sectionHead(["All models", ui.info(EXPLAIN.all)]),
    allBox);

  const say = (text) => ui.setText(feedback, text || "");

  /* ---- jobs ---------------------------------------------------------- */
  const strip = jobStrip(jobBox, {
    scope: "models",
    explain: EXPLAIN.jobs,
    say,
    onChange: async () => {
      await loadTable(true);
      await loadDetail(true);
    },
  });

  /* ---- the data set selector -------------------------------------------- */
  function chooseDataset(id) {
    if (s.dataset !== id) {
      s.channel = null;
      s.forecastVersion = null;
      s.model = null;
      s.detail = null;
      s.detailVersion = null;
      detailBox.replaceChildren();
      forms.closeAll();
    }
    s.dataset = id;
    remember(id, s.model);
    toData.href = id ? `#data/${encodeURIComponent(id)}` : "#data";
    selector.querySelectorAll(".version-chip").forEach((chip) =>
      chip.classList.toggle("active", chip.dataset.id === id));
  }

  function versionChip(v) {
    const chip = h("button", {
      class: `btn chip version-chip state-${v.state}${v.superseded ? " superseded" : ""}` +
        (v.id === s.dataset ? " active" : ""),
      dataset: { id: v.id },
      title: [`${v.id} · ${v.state_label}`, v.range, v.superseded ? "superseded by a newer version" : ""]
        .filter(Boolean).join("\n"),
      onclick: async () => {
        chooseDataset(v.id);
        await loadTable(true);
        await loadForecast(true);
      },
    }, `v${v.version}`, h("span", { class: "chip-state" },
      ` ${v.models} model${v.models === 1 ? "" : "s"}`));
    return chip;
  }

  async function loadDatasets() {
    let doc;
    try {
      doc = await api.get("modelDatasets");
    } catch (e) {
      ui.showBanner(dsProblems, `Could not load the data sets: ${ui.errorText(e)}`);
      return;
    }
    ui.showBanner(dsProblems, "");
    const versions = doc.lineages.flatMap((l) => l.versions);
    if (!s.dataset || !versions.some((v) => v.id === s.dataset)) {
      // Default: the newest built version with models, else the newest built one.
      const built = versions.filter((v) => v.state === "built" || v.state === "data_deleted");
      const pick = built.find((v) => v.models) || built[0] || versions[0];
      chooseDataset(pick ? pick.id : null);
    } else {
      chooseDataset(s.dataset);
    }
    if (doc.version === s.listVersion) return;
    s.listVersion = doc.version;
    ui.replace(selector, doc.lineages.length
      ? doc.lineages.map((l) => h("div", { class: "lineage" },
        h("div", { class: "lineage-name" }, l.name, h("span", { class: "lineage-key" }, l.lineage)),
        h("div", { class: "lineage-versions" }, l.versions.map(versionChip))))
      : h("div", { class: "empty section-note" }, "No data sets yet. Models learn from a data set: ",
        h("a", { href: "#data" }, "make one in the Data tab"), "."));
  }

  /* ---- the table --------------------------------------------------------- */
  function renderToggle() {
    const chip = (value, label) => h("button", {
      class: `btn chip${s.view === value ? " on" : ""}`,
      onclick: () => {
        s.view = value;
        renderToggle();
        if (s.table) renderTable(s.table);
      },
    }, label);
    ui.replace(viewToggle, chip("horizon", "per horizon"), chip("channel", "per channel"));
  }

  function renderTable(doc) {
    const columns = s.view === "horizon"
      ? doc.columns.horizons.map((hz) => ({ label: `+${hz}`, title: `every target channel at +${hz}`,
        get: (m) => m.metrics && m.metrics.per_horizon[hz] }))
      : doc.columns.channels.map((c) => ({ label: c.label, title: `${c.label} over every horizon`,
        get: (m) => m.metrics && m.metrics.per_channel[c.key] }));
    const head = ["Name", "Type", "State", "Active", "Inputs", "Last run", "Overall"];
    const rows = doc.rows.map((m) => {
      const tr = h("tr", {
        class: m.id === s.model ? "selected" : "",
        onclick: () => selectModel(m.id),
      },
      h("td", null, h("span", { class: "name" }, m.name)),
      h("td", null, m.type_label),
      h("td", null, stateBadges(m)),
      h("td", { title: m.active ? "predicting live" : "not running" }, m.active ? "✓" : "—"),
      h("td", null, m.inputs === null ? "—" : String(m.inputs)),
      lastRunCell(m.last_run),
      h("td", { class: "metric overall", title: m.overlaps ? "the test part overlaps the period it was fitted on: optimistic" : "" },
        pairText(m.metrics && m.metrics.overall), m.overlaps ? "*" : ""),
      columns.map((c) => h("td", { class: "metric" }, pairText(c.get(m)))));
      return tr;
    });
    ui.replace(tableBox, doc.rows.length
      ? h("div", { class: "table-scroll" }, h("table", { class: "grid models-table" },
        h("thead", null, h("tr", null, head.map((t) => h("th", null, t)),
          columns.map((c) => h("th", { class: "metric", title: c.title }, c.label)))),
        h("tbody", null, rows)))
      : h("div", { class: "empty section-note" },
        doc.actions.add.ok ? "No models on this data set yet. “+ Add model” starts one."
          : `No models on this data set: ${doc.actions.add.reason}.`));
  }

  async function loadTable(force = false) {
    if (!s.dataset) {
      s.table = null;
      tableBox.replaceChildren();
      ui.setText(tableHead, "Models");
      addModel.disabled = true;
      addModel.classList.add("unavailable");
      addModel.title = "choose a data set first";
      return;
    }
    const id = s.dataset;
    let doc;
    try {
      doc = await api.get("modelModels", { dataset: id });
    } catch (e) {
      if (id !== s.dataset) return;
      ui.replace(tableBox, h("div", { class: "banner error" }, `Could not load the models: ${ui.errorText(e)}`));
      return;
    }
    if (id !== s.dataset) return;
    s.table = doc;
    ui.setText(tableHead, `Models on ${doc.dataset.name} (${id})`);
    // Add model: the server's verdict first, then the route and the feature.
    delete addModel.dataset.needsRoute;
    delete addModel.dataset.needsFeature;
    delete addModel.dataset.titleWhenOk;
    if (!doc.actions.add.ok) {
      addModel.disabled = true;
      addModel.classList.add("unavailable");
      addModel.title = doc.actions.add.reason;
    } else {
      addModel.title = "A new model on this data set";
      addModel.classList.remove("unavailable");
      ui.needs(addModel, "modelResolve", "write_config");
    }
    if (s.model && !doc.rows.some((m) => m.id === s.model) && !(s.detail && s.detail.dataset.id !== id)) {
      // The model moved away (ported) or is gone.
      s.model = null;
      remember(id, null);
      detailBox.replaceChildren();
    }
    if (!force && doc.version === s.tableVersion) return;
    s.tableVersion = doc.version;
    renderTable(doc);
  }

  /* ---- one model -------------------------------------------------------- */
  function selectModel(id) {
    s.model = id;
    remember(s.dataset, id);
    tableBox.querySelectorAll("tbody tr").forEach((tr, i) =>
      tr.classList.toggle("selected", s.table && s.table.rows[i] && s.table.rows[i].id === id));
    loadDetail(true).then(() => detailBox.scrollIntoView({ behavior: "smooth", block: "nearest" }));
  }

  function facts(pairs) {
    return h("dl", { class: "facts" }, pairs.map(([k, v]) => [h("dt", null, k), h("dd", null, v)]));
  }

  function cellGrid(d) {
    if (!d.metrics) {
      return h("div", { class: "empty section-note" },
        d.state === "untrained" ? "Not trained yet: no metrics." : "No metrics.");
    }
    const hz = d.columns.horizons;
    return h("div", { class: "table-scroll" }, h("table", { class: "grid compact cell-grid" },
      h("thead", null, h("tr", null, h("th", null, "Channel \\ horizon"),
        hz.map((x) => h("th", { class: "metric" }, `+${x}`)), h("th", { class: "metric" }, "all horizons"))),
      h("tbody", null,
        d.columns.channels.map((c) => h("tr", null,
          h("td", null, c.label, c.unit ? h("span", { class: "unit" }, ` ${c.unit}`) : null),
          hz.map((x) => h("td", { class: "metric" }, pairText((d.metrics.cells[c.key] || {})[x]))),
          h("td", { class: "metric sum" }, pairText(d.metrics.per_channel[c.key])))),
        h("tr", { class: "summary-row" }, h("td", null, "all channels"),
          hz.map((x) => h("td", { class: "metric sum" }, pairText(d.metrics.per_horizon[x]))),
          h("td", { class: "metric overall" }, pairText(d.metrics.overall))))));
  }

  function inputsView(inputs) {
    if (!inputs) return h("div", { class: "empty section-note" }, "The data set is missing or has errors.");
    const part = (label, p) => [label, p.all
      ? `all (${p.chosen.length}): ${p.chosen.join(", ") || "none"}`
      : `${p.chosen.length} of ${p.offered}: ${p.chosen.join(", ") || "none"}`];
    return [
      facts([part("Channels", inputs.channels), part("Lags", inputs.lags),
        part("Calendar", inputs.calendar), ["Features", inputs.features === null ? "—" : String(inputs.features)]]),
      inputs.errors.length ? h("div", { class: "notice error" }, inputs.errors.join("\n")) : null,
    ];
  }

  async function act(button, route, body, then) {
    say("");
    await ui.busy(button, async () => {
      try {
        const result = await api.post(route, body, { id: s.model });
        say(result.message || "");
        if (then) await then(result);
      } catch (e) {
        say(ui.errorText(e));
      }
    });
    await refreshAll();
  }

  function openForm(what) {
    say("");
    forms.openModelForm(formSlot, what, {
      onDone: async (result) => {
        if (result && result.message) say(result.message);
        if (result && result.id) {
          s.model = result.id;
          remember(s.dataset, result.id);
        }
        await refreshAll();
      },
    }).then(() => formSlot.scrollIntoView({ behavior: "smooth", block: "nearest" }))
      .catch((e) => say(`Could not open the form: ${ui.errorText(e)}`));
  }

  function actionsRow(d) {
    const a = d.actions;
    const train = actionButton(a.train.label === "Retrain" ? "↻ Retrain" : "▶ Train", a.train,
      "modelTrain", "models_runtime", (b) => act(b, "modelTrain", {}),
      { title: a.train.label === "Retrain"
        ? "Fit it again on this data set's training part (a new generation; live metrics start over)"
        : "Fit it on this data set's training part" });
    const edit = actionButton("✎ Edit", a.edit, "modelResolve", "write_config",
      () => openForm({ mode: "edit", from: d.id }));
    const port = actionButton("Port to…", a.port, "modelCompat", null, () => {
      say("");
      forms.openPortPanel(formSlot, d, {
        onDone: async (message) => { if (message) say(message); await refreshAll(); },
      });
      formSlot.scrollIntoView({ behavior: "smooth", block: "nearest" });
    }, { title: "Move it to another version of this lineage, or retrain it there" });
    const dup = actionButton("⧉ Duplicate", a.duplicate, "modelDuplicate", "write_config",
      (b) => act(b, "modelDuplicate", {}, async (result) => {
        s.model = result.model.id;
        remember(s.dataset, s.model);
      }), { title: "A copy with its artifact, under a new id (to keep this one before a retrain)" });
    const del = actionButton("Delete", a.delete, "modelDelete", "write_config", null, { danger: true,
      title: "Delete the model's config, artifact and predictions" });
    // Deleting is never refused for what uses the model's outputs: the
    // first click asks the server what it affects and lists it.
    const delNote = h("div", { class: "notice warn", hidden: true });
    if (a.delete.ok) {
      let armedUntil = 0;
      del.addEventListener("click", () => ui.busy(del, async () => {
        if (Date.now() > armedUntil) {
          let lines;
          try {
            lines = (await api.get("modelDependents", { id: d.id })).lines;
          } catch (e) {
            lines = [`(could not check what uses it: ${ui.errorText(e)})`];
          }
          ui.replace(delNote, lines.map((l) => h("div", null, l)));
          delNote.hidden = false;
          ui.setText(del, "Click again to delete");
          del.classList.add("armed");
          armedUntil = Date.now() + 8000;
          setTimeout(() => {
            if (Date.now() < armedUntil) return;
            ui.setText(del, "Delete");
            del.classList.remove("armed");
            delNote.hidden = true;
          }, 8100);
          return;
        }
        armedUntil = 0;
        await act(del, "modelDelete", {});
        s.model = null;
        remember(s.dataset, null);
        detailBox.replaceChildren();
        await refreshAll();
      }));
    }
    const activate = actionButton(a.active.label === "Deactivate" ? "⏸ Deactivate" : "⏵ Activate",
      a.active, "modelActive", "write_config",
      (b) => act(b, "modelActive", { active: a.active.label !== "Deactivate" }),
      { title: a.active.label === "Deactivate"
        ? "Stop predicting live (what uses its outputs goes stale, as with a sensor that stops)"
        : "Predict live at every multiple of “every”, writing to the predictions bucket" });
    return [h("div", { class: "actions" }, activate, train, edit, port, dup, del), delNote];
  }

  function renderDetail(d) {
    const parts = [];
    parts.push(h("div", { class: "detail-head" },
      h("div", { class: "grow" },
        h("div", { class: "detail-title" }, d.name, " ", stateBadges(d)),
        h("div", { class: "meta" }, `${d.id} · uid ${d.uid || "—"} · on `,
          h("a", { href: `#data/${encodeURIComponent(d.dataset.id)}` }, d.dataset.id)))));
    if (d.errors.length) {
      parts.push(h("div", { class: "banner error" }, ["The config has errors:", ...d.errors].join("\n")));
    }
    if (d.last_job && (d.last_job.state === "failed" || d.last_job.state === "interrupted")) {
      parts.push(h("div", { class: "notice error" },
        `${d.last_job.label} ${d.last_job.state} (${d.last_job.finished || d.last_job.created}): ` +
        `${d.last_job.error || ""}`));
    }
    if (d.reason) parts.push(h("div", { class: "notice warn" }, `⚠ ${d.reason}`));
    if (d.stranded) {
      parts.push(h("div", { class: "notice error" },
        "⚠ Its data set is stranded: a model output it reads was deleted. Training on its built " +
        "data still works, but the model cannot run live. Make a new version of the data set " +
        "that removes or replaces the channel (Data tab), then port the model there."));
    }
    if (d.obsolete) {
      parts.push(h("div", { class: "notice warn" },
        "⚠ A newer version of this data set has been built. “Port to…” moves the model there, " +
        "or retrains it there."));
    }
    if (d.changed) {
      parts.push(h("div", { class: "notice warn" },
        "⚠ Changed since training: the config differs from what the model was fitted with. " +
        "Retrain to apply it; until then the metrics are those of the fitted model."));
    }
    parts.push(actionsRow(d));
    if (d.last_run && d.last_run.reason) {
      parts.push(h("div", { class: `notice ${d.last_run.ok ? "warn" : "error"}` },
        `Last run ${d.last_run.at}: ${d.last_run.ok ? "" : "skipped, "}${d.last_run.reason}`));
    } else if (d.last_run) {
      parts.push(h("div", { class: "meta" },
        `Last run ${d.last_run.at}: ${d.last_run.predictions} predictions.`));
    } else if (d.active) {
      parts.push(h("div", { class: "meta" }, "Active: the first predictions come at its next tick."));
    }
    if (d.latest) {
      const hz = d.columns.horizons;
      parts.push(h("div", { class: "part" }, `Latest predictions (issued ${d.latest.issued_at})`,
        ui.info(EXPLAIN.latest)),
      h("div", { class: "table-scroll" }, h("table", { class: "grid compact" },
        h("thead", null, h("tr", null, h("th", null, "Channel"), hz.map((x) => h("th", { class: "metric" }, `+${x}`)))),
        h("tbody", null, d.latest.rows.map((r) => h("tr", null,
          h("td", null, r.label, r.unit ? h("span", { class: "unit" }, ` ${r.unit}`) : null),
          r.cells.map((c) => h("td", { class: "metric", title: c.error_from ? `± from ${c.error_from}` : "" },
            valueText(c)))))))));
    }
    if (d.actions.train.ok && d.actions.train.warnings.length) {
      parts.push(h("div", { class: "notice warn" },
        d.actions.train.warnings.map((w) => h("div", null, `⚠ ${d.actions.train.label}: ${w}`))));
    }
    parts.push(h("div", { class: "part" }, "Metrics: test / live", ui.info(EXPLAIN.cells)), cellGrid(d));
    if (d.overlaps) {
      parts.push(h("div", { class: "meta warn" },
        "The test part overlaps the period the model was fitted on (it was ported): its test metric is optimistic."));
    }
    if (d.test_elsewhere) {
      parts.push(h("div", { class: "meta warn" }, `The test metrics were computed on ${d.test_elsewhere}.`));
    }
    parts.push(h("div", { class: "detail-columns" },
      h("div", null, h("div", { class: "part" }, "Configuration"), facts(d.facts)),
      h("div", null, h("div", { class: "part" }, "Fit"),
        d.fit.length ? facts(d.fit) : h("div", { class: "empty section-note" }, "Not trained yet."))));
    parts.push(h("div", { class: "part" }, "Inputs"), inputsView(d.inputs));
    parts.push(h("div", { class: "part" }, "History"),
      d.history.length
        ? h("ul", { class: "plain" }, d.history.map((x) => h("li", null,
          h("span", { class: "meta" }, `${x.at} · `), x.text,
          x.warnings.map((w) => h("div", { class: "meta warn" }, `⚠ ${w}`)))))
        : h("div", { class: "empty section-note" }, "Nothing yet."));
    ui.replace(detailBox, h("div", { class: "card block detail" }, parts));
    ui.applyAvailability(detailBox);
  }

  async function loadDetail(force = false) {
    if (!s.model) {
      s.detail = null;
      s.detailVersion = null;
      detailBox.replaceChildren();
      return;
    }
    const id = s.model;
    let d;
    try {
      d = await api.get("modelModel", { id });
    } catch (e) {
      if (id !== s.model) return;
      if (e instanceof api.ApiError && e.status === 404) {
        s.model = null;
        remember(s.dataset, null);
        detailBox.replaceChildren();
        return;
      }
      ui.replace(detailBox, h("div", { class: "banner error" }, `Could not load ${id}: ${ui.errorText(e)}`));
      return;
    }
    if (id !== s.model) return;
    s.detail = d;
    if (d.dataset.id !== s.dataset) {
      // Ported or retrained elsewhere: follow it.
      chooseDataset(d.dataset.id);
      s.model = id;
      remember(d.dataset.id, id);
      await loadTable(true);
    }
    if (!force && d.page_version === s.detailVersion) return;
    s.detailVersion = d.page_version;
    renderDetail(d);
  }

  /* ---- forecast ------------------------------------------------------------ */
  let plotted = false;

  async function loadForecast(force = false) {
    if (!s.dataset) {
      forecastPicker.replaceChildren();
      ui.setText(forecastNote, "Choose a data set above.");
      return;
    }
    const ds = s.dataset;
    let doc;
    try {
      doc = await api.get("modelForecast", { dataset: ds, channel: s.channel || undefined });
    } catch (e) {
      if (ds !== s.dataset) return;
      ui.setText(forecastNote, `Could not load the forecast: ${ui.errorText(e)}`);
      return;
    }
    if (ds !== s.dataset || !session) return;
    if (!force && doc.version === s.forecastVersion) return;
    s.forecastVersion = doc.version;
    s.channel = doc.channel;
    ui.replace(forecastPicker, ui.select(doc.channels, doc.channel, (value) => {
      s.channel = value;
      loadForecast(true);
    }));
    const notes = [];
    if (doc.actual_error) notes.push(doc.actual_error);
    if (!doc.models.length) notes.push("No active model on this data set: activate one to see its forecast.");
    doc.models.filter((m) => m.note).forEach((m) => notes.push(`${m.name}: ${m.note}`));
    ui.setText(forecastNote, notes.join("\n"));
    if (!window.Plotly) return;
    const template = await loadTemplate();
    const traces = [{
      type: "scatter", mode: "lines", name: `${doc.label} (actual)`,
      x: doc.actual.t, y: doc.actual.v, line: { color: "#cccccc", width: 1.5 },
    }];
    doc.models.forEach((m, i) => {
      if (!m.points.length) return;
      traces.push({
        type: "scatter", mode: "markers", name: m.name + (m.stale ? " (stale)" : ""),
        x: m.points.map((p) => p.x), y: m.points.map((p) => p.value),
        marker: { color: COLORS[i % COLORS.length], size: 8, opacity: m.stale ? 0.4 : 1 },
        error_y: { type: "data", array: m.points.map((p) => p.error ?? 0), visible: true,
          color: COLORS[i % COLORS.length] },
        text: m.points.map((p) => `+${p.horizon} → ${p.time}` + (p.error_from ? ` (± from ${p.error_from})` : "")),
        hovertemplate: "%{text}<br>%{y}<extra>%{fullData.name}</extra>",
      });
    });
    const layout = {
      height: 340,
      margin: { l: 50, r: 20, t: 20, b: 30 },
      xaxis: { type: "date" },
      yaxis: { title: { text: doc.unit || "" } },
      shapes: [{ type: "line", xref: "x", yref: "paper", x0: doc.now, x1: doc.now, y0: 0, y1: 1,
        line: { dash: "dash", width: 1, color: "#888888" } }],
      uirevision: `${ds}|${doc.channel}`,
      showlegend: true,
    };
    if (template) layout.template = template;
    if (plotted) window.Plotly.react(forecastPlot, traces, layout);
    else {
      window.Plotly.newPlot(forecastPlot, traces, layout, { responsive: true, displaylogo: false });
      plotted = true;
    }
  }

  /* ---- all models ------------------------------------------------------------ */
  async function loadAll(force = false) {
    let doc;
    try {
      doc = await api.get("modelAll");
    } catch (e) {
      ui.replace(allBox, h("div", { class: "banner error" }, `Could not load the models: ${ui.errorText(e)}`));
      return;
    }
    if (!force && doc.version === s.allVersion) return;
    s.allVersion = doc.version;
    const runtime = doc.runtime || {};
    const warn = doc.active && !runtime.executing && api.MODE === "live"
      ? h("div", { class: "notice warn" },
        "⚠ Models are active, but the models runtime is not executing: they predict once the " +
        "webservice runs it (see its log).")
      : null;
    ui.replace(allBox, warn, doc.models.length
      ? h("div", { class: "table-scroll" }, h("table", { class: "grid compact" },
        h("thead", null, h("tr", null, ["Name", "Type", "Data set", "State", "Active", "Every", "Last run"]
          .map((t) => h("th", null, t)))),
        h("tbody", null, doc.models.map((m) => h("tr", {
          class: m.id === s.model ? "selected" : "",
          onclick: async () => {
            chooseDataset(m.dataset);
            await loadTable(true);
            selectModel(m.id);
            loadForecast(true);
          },
        },
        h("td", null, h("span", { class: "name" }, m.name)),
        h("td", null, m.type_label),
        h("td", { class: "meta" }, m.dataset || "—"),
        h("td", null, badge(m.state_label, `model-${m.state}`)),
        h("td", null, m.active ? "✓" : "—"),
        h("td", null, m.every || "—"),
        lastRunCell(m.last_run))))))
      : h("div", { class: "empty section-note" }, "No models yet."));
  }

  async function refreshAll() {
    await Promise.all([loadDatasets(), strip.poll()]);
    await loadTable(true);
    await loadDetail(true);
    await Promise.all([loadForecast(), loadAll(true)]);
  }

  addModel.addEventListener("click", () => {
    if (s.dataset) openForm({ mode: "new", dataset: s.dataset });
  });

  /* ---- start ----------------------------------------------------------- */
  renderToggle();
  await loadDatasets();
  await loadTable(true);
  await loadDetail(true);
  await Promise.all([loadForecast(true), loadAll(true)]);
  s.pollers.push(ui.poll(() => strip.poll(), JOBS_MS));
  s.pollers.push(ui.poll(async () => {
    await loadDatasets();
    await loadTable();
    await loadDetail();
    await Promise.all([loadForecast(), loadAll()]);
  }, LISTS_MS));
  s.forecastEl = forecastPlot;
}

export function unmount() {
  if (!session) return;
  session.pollers.forEach((p) => p.stop());
  if (window.Plotly && session.forecastEl) window.Plotly.purge(session.forecastEl);
  session = null;
  forms.closeAll();
}
