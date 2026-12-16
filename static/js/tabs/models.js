/**
 * Models tab (designs/model-design.md, "The tab, top to bottom").
 *
 * Part 1 (build step 6): the job strip, the global exclusions and the data
 * sets -- a selector grouped by lineage, and the selected data set's
 * summary, coverage strip and actions. The forms (data set, exclusion,
 * name and half-life, the port dialog) are in models-forms.js.
 *
 * Every rule comes from the server: which actions are possible and why
 * not, the flags, the strip already as fractions of the time range, dates
 * already written for reading. This file draws and calls routes.
 *
 * Polling: the jobs every 2 s (they drive the "building" states), the lists
 * every 15 s (hand edits of the files show up). A list or the detail is
 * rebuilt only when its `version` changes, so a rebuild never lands
 * between a click and its handler. Everything that is edited lives in the
 * form slot, which the polling never touches.
 */
import * as api from "../api.js";
import * as ui from "../ui.js";
import * as forms from "./models-forms.js";

const { h } = ui;

const JOBS_MS = 2000;

const EXPLAIN = {
  jobs: "Building a data set and training a model is a job. Jobs run in the " +
    "background, one at a time and at low priority; they keep running when you leave this tab.",
  exclusions: "Time spans that have bad data you'll probably want to exclude for all future data sets." + 
    "A new data set initializes with every exclusion that " +
    "overlaps its time range and concerns its sensors, and keeps its own copy. Exclusions " +
    "added or changed later are flagged on the data sets they would affect.",
  channels: "What the data looked like when the data set was built (or when its last build " +
    "failed).\n\n" +
    "Coverage: the share of the time range where the channel is valid: it has data, with " +
    "no silence longer than its max gap.\n" +
    "Gaps: how many times it went invalid. Every gap ends a segment.\n" +
    "Missing alone: the share of the range where this channel is the only one without " +
    "data. That time is lost because of it alone, so it is the first column to look at " +
    "when segments are short or missing.\n" +
    "Longest gap: its longest invalid stretch.",
  datasets: "A data set is a frozen selection of sensor history: which sensors, which " +
    "time range, resampled to a grid and cut into gap-free segments. Models learn from it " +
    "and are scored on its test part.\n\nOnce built it never changes. Changing it makes " +
    "a new version (v2, v3, …); changing its targets or horizons makes a new data set, " +
    "because models could no longer be compared.",
};
const LISTS_MS = 15000;

let session = null;

/** The data set named in the address (#models/<id>), if any. */
function idFromHash() {
  const parts = location.hash.replace(/^#/, "").split("/");
  return parts[0] === "models" && parts[1] ? decodeURIComponent(parts[1]) : null;
}

function rememberSelection(id) {
  const hash = id ? `#models/${encodeURIComponent(id)}` : "#models";
  if (location.hash !== hash) history.replaceState(null, "", hash);
}

/**
 * A button for one of the actions the server lists in `actions`: greyed
 * out with the server's reason when it is not possible, otherwise checked
 * against its route and feature like every other control.
 */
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

/** @param {HTMLElement} container */
export async function mount(container) {
  const s = {
    selected: idFromHash(),
    listVersion: null,
    exVersion: null,
    detailVersion: null,
    detail: null,
    lineages: [],
    jobStates: null,       // id -> state, null before the first poll
    pollers: [],
  };
  session = s;

  /* ---- skeleton ---------------------------------------------------- */
  const jobBox = h("div", { class: "job-strip" });

  const addExclusion = h("button", { class: "btn", title: "Exclude a time span from every new data set" },
    "+ Add exclusion");
  ui.needs(addExclusion, "modelExclusionAdd", "write_config");
  const exProblems = ui.banner("error");
  const exSlot = h("div");
  const exList = h("div");
  const exFeedback = h("div", { class: "feedback" });

  const newDataset = h("button", { class: "btn", title: "Choose sensors and a time range to learn from" },
    "+ Build new data set");
  ui.needs(newDataset, "modelDatasetResolve", "write_config");
  const formSlot = h("div");
  const selector = h("div", { class: "lineages" });
  const detailBox = h("div");
  const dsFeedback = h("div", { class: "feedback" });
  const dsProblems = ui.banner("error");

  container.append(
    ui.title("📈 Models"),
    jobBox,
    ui.sectionHead(["Exclusions", ui.info(EXPLAIN.exclusions)], addExclusion),
    exProblems, exSlot, exList, exFeedback,
    ui.sectionHead(["Data sets", ui.info(EXPLAIN.datasets)], newDataset),
    dsProblems, formSlot, selector, dsFeedback, detailBox);

  const sayEx = (text) => ui.setText(exFeedback, text || "");
  const sayDs = (text) => ui.setText(dsFeedback, text || "");

  /* ---- jobs ---------------------------------------------------------- */
  function jobRow(job) {
    const fraction = typeof job.fraction === "number" ? job.fraction : 0;
    const bar = h("div", { class: "job-bar" }, h("div", { style: { width: `${Math.round(fraction * 100)}%` } }));
    const restart = job.restartable
      ? ui.needs(h("button", { class: "btn", title: "Queue this job again" }, "↻ Restart"),
        "modelJobRestart", "models_runtime")
      : null;
    if (restart) {
      restart.addEventListener("click", () => ui.busy(restart, async () => {
        try {
          const result = await api.post("modelJobRestart", {}, { id: job.id });
          sayDs(result.message);
        } catch (e) {
          sayDs(`Could not restart the job: ${ui.errorText(e)}`);
        }
        await pollJobs();
      }));
    }
    const dismiss = job.dismissable
      ? ui.needs(h("button", { class: "arrow", title: "Take it off the board" }, "✕"), "modelJobDismiss", null)
      : null;
    if (dismiss) {
      dismiss.addEventListener("click", () => ui.busy(dismiss, async () => {
        try {
          await api.post("modelJobDismiss", {}, { id: job.id });
        } catch (e) {
          sayDs(ui.errorText(e));
        }
        await pollJobs();
      }));
    }
    const active = job.state === "queued" || job.state === "running";
    const detail = job.state === "failed" || job.state === "interrupted"
      ? job.error || job.state
      : active ? `${job.message || job.state}` : `done ${job.finished || ""}`;
    return h("div", { class: `job ${job.state}` },
      h("span", { class: "job-label" }, job.label),
      h("span", { class: `job-state ${job.state}` }, job.state),
      active ? bar : null,
      h("span", { class: "job-detail", title: detail }, detail),
      restart, dismiss);
  }

  async function pollJobs() {
    let doc;
    try {
      doc = await api.get("modelJobs");
    } catch (e) {
      ui.replace(jobBox, h("div", { class: "job-note" }, `Jobs: ${ui.errorText(e)}`));
      return;
    }
    const rows = doc.jobs.map(jobRow);
    if (doc.note) rows.unshift(h("div", { class: "job-note" }, doc.note));
    else if (!doc.runtime) rows.unshift(h("div", { class: "job-note warn" }, api.featureReason("models_runtime")));
    if (rows.length) rows.unshift(h("div", { class: "job-board-title" }, "Jobs", ui.info(EXPLAIN.jobs)));
    ui.replace(jobBox, rows);
    jobBox.hidden = rows.length === 0;

    // A job that finished since the last poll changes what the lists show.
    const previous = s.jobStates;
    s.jobStates = Object.fromEntries(doc.jobs.map((j) => [j.id, j.state]));
    if (!previous) return;
    const changed = doc.jobs.filter((j) => previous[j.id] !== j.state);
    if (!changed.length) return;
    await loadDatasets();
    const built = changed.find((j) => j.state === "done" && (j.kind === "build" || j.kind === "rebuild")
      && (previous[j.id] === "queued" || previous[j.id] === "running"));
    if (built && built.kind === "build") await afterBuild(built.dataset);
    else await loadDetail(true);
  }

  /** A new version was built: offer to move the models of the old one. */
  async function afterBuild(id) {
    select(id);
    await loadDetail(true);
    const d = s.detail;
    if (d && d.id === id && d.parent && d.parent.models.length) openPortDialog(d);
  }

  /* ---- exclusions -------------------------------------------------- */
  function exclusionCard(ex, nodes) {
    const edit = h("button", { class: "btn", title: "Change this exclusion" }, "✎ Edit");
    ui.needs(edit, "modelExclusionUpdate", "write_config");
    edit.addEventListener("click", () => openExclusion(ex, nodes));
    const del = h("button", { class: "btn danger", title: "Delete this exclusion (data sets keep their copies)" },
      "Delete");
    ui.needs(del, "modelExclusionDelete", "write_config");
    del.addEventListener("click", armed(del, "Click again to delete", () => ui.busy(del, async () => {
      try {
        const result = await api.post("modelExclusionDelete", {}, { id: ex.id });
        sayEx(result.message);
      } catch (e) {
        sayEx(`Could not delete: ${ui.errorText(e)}`);
      }
      await loadExclusions(true);
      await loadDatasets();
    })));
    return h("div", { class: "card" },
      h("div", { class: "grow" },
        h("div", { class: "name" }, ex.span),
        h("div", { class: "summary" }, `${ex.applies_to}${ex.note ? ` · ${ex.note}` : ""}`),
        h("div", { class: "meta" }, ex.id)),
      h("div", { class: "buttons" }, edit, del));
  }

  function openExclusion(ex, nodes) {
    sayEx("");
    forms.openExclusionForm(exSlot, ex, nodes, {
      onDone: async (message) => {
        if (message) sayEx(message);
        await loadExclusions(true);
        await loadDatasets();
      },
    });
  }

  let exNodes = [];
  async function loadExclusions(force = false) {
    let doc;
    try {
      doc = await api.get("modelExclusions");
    } catch (e) {
      ui.showBanner(exProblems, `Could not load the exclusions: ${ui.errorText(e)}`);
      return;
    }
    ui.showBanner(exProblems, doc.errors.length ? ["config/models/exclusions.json:", ...doc.errors] : "");
    exNodes = doc.nodes;
    if (!force && doc.version === s.exVersion) return;
    s.exVersion = doc.version;
    ui.replace(exList, doc.exclusions.length
      ? doc.exclusions.map((ex) => exclusionCard(ex, doc.nodes))
      : h("div", { class: "empty section-note" }, "No exclusions."));
  }

  addExclusion.addEventListener("click", () => openExclusion(null, exNodes));

  /* ---- data sets: the selector -------------------------------------- */
  function select(id) {
    s.selected = id;
    rememberSelection(id);
    selector.querySelectorAll(".version-chip").forEach((chip) =>
      chip.classList.toggle("active", chip.dataset.id === id));
  }

  function versionChip(v) {
    const warn = v.flags.length > 0 || v.edited_after_build || v.invalid;
    const title = [`${v.id} · ${v.state_label}`, v.range,
      v.superseded ? "superseded by a newer version" : "",
      v.edited_after_build ? "edited after build" : "",
      v.invalid ? "the config has errors" : "",
      ...v.flags].filter(Boolean).join("\n");
    const chip = h("button", {
      class: `btn chip version-chip state-${v.state}${v.superseded ? " superseded" : ""}` +
        (v.id === s.selected ? " active" : ""),
      dataset: { id: v.id },
      title,
      onclick: async () => { select(v.id); await loadDetail(true); },
    }, `v${v.version}`, h("span", { class: "chip-state" }, ` ${v.state_label}`), warn ? " ⚠" : "");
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
    ui.showBanner(dsProblems, doc.unreadable.map((u) => `${u.id}: ${u.error}`));
    s.lineages = doc.lineages;
    const ids = doc.lineages.flatMap((l) => l.versions.map((v) => v.id));
    if (!s.selected || !ids.includes(s.selected)) {
      const first = doc.lineages.length ? doc.lineages[0].versions[0].id : null;
      if (s.selected !== first) {
        select(first);
        s.detailVersion = null;
      }
    }
    if (doc.version === s.listVersion) return;
    s.listVersion = doc.version;
    ui.replace(selector, doc.lineages.length
      ? doc.lineages.map((l) => h("div", { class: "lineage" },
        h("div", { class: "lineage-name" }, l.name, h("span", { class: "lineage-key" }, l.lineage)),
        h("div", { class: "lineage-versions" }, l.versions.map(versionChip))))
      : h("div", { class: "empty section-note" },
        "No data sets yet. “+ Build new data set” starts one; data sets can also be written by " +
        "hand as drafts in config/models/datasets/."));
  }

  /* ---- data sets: the detail ---------------------------------------- */
  function facts(pairs) {
    return h("dl", { class: "facts" }, pairs.map(([k, v]) => [h("dt", null, k), h("dd", null, v)]));
  }

  function strip(st) {
    if (!st) return null;
    const box = h("div", { class: `strip${st.built ? "" : " unbuilt"}`, title: st.built ? "" : "not built yet" },
      st.segments.map((seg) => h("div", {
        class: "strip-seg", title: seg.title,
        style: { left: `${seg.from * 100}%`, width: `${Math.max((seg.to - seg.from) * 100, 0.15)}%` },
      })),
      (st.short || []).map((seg) => h("div", {
        class: "strip-short", title: seg.title,
        style: { left: `${seg.from * 100}%`, width: `${Math.max((seg.to - seg.from) * 100, 0.15)}%` },
      })),
      st.exclusions.map((ex) => h("div", {
        class: "strip-ex", title: ex.title,
        style: { left: `${ex.from * 100}%`, width: `${Math.max((ex.to - ex.from) * 100, 0.15)}%` },
      })),
      st.split ? h("div", { class: "strip-split", title: "the test part starts here",
        style: { left: `${st.split.test_start * 100}%` } }) : null);
    return h("div", { class: "strip-box" },
      box,
      h("div", { class: "strip-axis" }, h("span", null, st.start), h("span", null, st.end)),
      h("div", { class: "strip-legend" },
        st.built ? [h("span", { class: "key seg" }), "segments ",
          (st.short || []).length ? [h("span", { class: "key short" }), "too short "] : null,
          h("span", { class: "key gap" }), "gaps "] : "not built yet — ",
        h("span", { class: "key ex" }), "exclusions",
        st.split ? [" ", h("span", { class: "key split" }), "start of the test part"] : null));
  }

  function channelTable(rows) {
    return h("table", { class: "grid compact" },
      h("thead", null, h("tr", null, ["Channel", "Role", "Fill", "Max gap", "Scaled", "Coverage", "Gaps",
        "Missing alone", "Longest gap"].map((t) => h("th", null, t)))),
      h("tbody", null, rows.map((r) => h("tr", null,
        h("td", null, r.label, r.unit ? h("span", { class: "unit" }, ` ${r.unit}`) : null),
        h("td", null, r.role), h("td", null, r.fill), h("td", null, r.max_gap), h("td", null, r.scale),
        h("td", null, r.coverage || "—"), h("td", null, r.gaps || "—"), h("td", null, r.alone || "—"),
        h("td", null, r.longest_gap || "—")))));
  }

  function badge(text, kind = "") {
    return h("span", { class: `badge ${kind}` }, text);
  }

  async function act(button, route, id, message) {
    sayDs("");
    await ui.busy(button, async () => {
      try {
        const result = await api.post(route, {}, { id });
        sayDs(result.message || message || "");
      } catch (e) {
        sayDs(ui.errorText(e));
      }
    });
    await refreshAll();
  }

  function openForm(mode, d, keep) {
    sayDs("");
    forms.openDatasetForm(formSlot, { mode, from: d ? d.id : null, keep }, {
      onDone: async (result) => {
        if (result && result.message) sayDs(result.message);
        if (result && result.id) select(result.id);
        await refreshAll();
      },
    }).then(() => formSlot.scrollIntoView({ behavior: "smooth", block: "nearest" }))
      .catch((e) => sayDs(`Could not open the form: ${ui.errorText(e)}`));
  }

  function openPortDialog(d) {
    forms.openPortDialog(formSlot, { dataset: d.id, parent: d.parent }, {
      onDone: async (message) => {
        if (message) sayDs(message);
        await refreshAll();
      },
    });
    formSlot.scrollIntoView({ behavior: "smooth", block: "nearest" });
  }

  function actionsRow(d) {
    const a = d.actions;
    const buttons = [];
    if (!d.frozen) {
      buttons.push(actionButton("▶ Build", a.build, "modelDatasetBuild", "models_runtime",
        (b) => act(b, "modelDatasetBuild", d.id), { title: "Query the data and build the segments" }));
      buttons.push(actionButton("✎ Edit draft", a.edit_draft, "modelDatasetResolve", "write_config",
        () => openForm("draft", d)));
    } else {
      buttons.push(actionButton("⟳ Refresh to now", a.refresh, "modelDatasetResolve", "write_config",
        () => openForm("refresh", d), { title: "A new version that ends now" }));
      buttons.push(actionButton("✎ Edit as new version", a.version, "modelDatasetResolve", "write_config",
        () => openForm("version", d)));
    }
    buttons.push(actionButton("⧉ New data set from template", a.template, "modelDatasetResolve", "write_config",
      () => openForm("template", d), { title: "A new data set (a new lineage) starting from this one" }));
    buttons.push(actionButton("Name / half-life", a.behaviour, "modelDatasetPatch", "write_config",
      () => forms.openBehaviourForm(formSlot, d, {
        onDone: async (message) => { if (message) sayDs(message); await refreshAll(); },
      }), { title: "Edit the fields that change nothing that is built" }));
    if (d.frozen) {
      buttons.push(actionButton("Rebuild", a.rebuild, "modelDatasetRebuild", "models_runtime",
        (b) => act(b, "modelDatasetRebuild", d.id), { title: "Build the data again from the config" }));
      const delData = actionButton("Delete data", a.delete_data, "modelDatasetDeleteData", "write_config",
        null, { danger: true, title: "Delete the built segments; keep the config and build.json" });
      if (a.delete_data.ok) delData.addEventListener("click", armed(delData, "Click again to delete the data",
        () => act(delData, "modelDatasetDeleteData", d.id)));
      buttons.push(delData);
    }
    const del = actionButton("Delete data set", a.delete, "modelDatasetDelete", "write_config", null,
      { danger: true });
    if (a.delete.ok) del.addEventListener("click", armed(del, "Click again to delete it", async () => {
      await act(del, "modelDatasetDelete", d.id);
      select(null);
      await refreshAll();
    }));
    buttons.push(del);
    return h("div", { class: "actions" }, buttons);
  }

  function editedBox(d) {
    if (!d.edited_after_build) return null;
    const revert = actionButton("Revert", d.actions.revert, "modelDatasetRevert", "write_config",
      (b) => act(b, "modelDatasetRevert", d.id), { title: "Put back the data fields as they were built" });
    const keep = actionButton("Save the edits as a new version", d.actions.save_edits,
      "modelDatasetEditsAsVersion", "write_config", async (b) => {
        sayDs("");
        await ui.busy(b, async () => {
          try {
            const result = await api.post("modelDatasetEditsAsVersion", {}, { id: d.id });
            sayDs(result.message);
            select(result.dataset.id);
          } catch (e) {
            sayDs(ui.errorText(e));
          }
        });
        await refreshAll();
      });
    return h("div", { class: "notice warn" },
      h("div", null, "⚠ Edited after build: the file's data fields differ from what was built."),
      h("div", { class: "actions" }, revert, keep));
  }

  function renderDetail(d) {
    const parts = [];
    const badges = [badge(d.state_label, `state-${d.state}`)];
    if (d.superseded) badges.push(badge("superseded", "muted"));
    if (d.edited_after_build) badges.push(badge("edited after build", "warn"));
    parts.push(h("div", { class: "detail-head" },
      h("div", { class: "grow" },
        h("div", { class: "detail-title" }, d.name, " ", badges),
        h("div", { class: "meta" }, `${d.id} · lineage ${d.lineage}, version ${d.version}`))));

    if (d.errors.length) {
      parts.push(h("div", { class: "banner error" }, ["The config has errors:", ...d.errors].join("\n")));
    }
    if (!d.attempt && d.last_job && (d.last_job.state === "failed" || d.last_job.state === "interrupted")) {
      parts.push(h("div", { class: "notice error" },
        `${d.last_job.label} ${d.last_job.state} (${d.last_job.finished || d.last_job.created}): ` +
        `${d.last_job.error || ""}`));
    }
    if (d.flags.length) {
      parts.push(h("div", { class: "notice warn" },
        d.flags.map((f) => h("div", null, `⚠ ${f.message}`)),
        h("div", { class: "meta" }, d.frozen
          ? "Edit as new version (or refresh) to apply it: the form offers it."
          : "Edit the draft to apply it: the form offers it.")));
    }
    parts.push(editedBox(d));
    parts.push(actionsRow(d));
    parts.push(strip(d.strip));
    if (d.attempt) {
      parts.push(h("div", { class: "notice error" },
        h("div", null, "The last build failed. This is what it found in the data:"),
        d.attempt.culprits.map((c) => h("div", null, `→ ${c}`)),
        facts(d.attempt.facts)));
    }
    if (d.build && d.build.warnings.length) {
      parts.push(h("div", { class: "notice warn" }, d.build.warnings.map((w) => h("div", null, `⚠ ${w}`))));
    }
    parts.push(h("div", { class: "detail-columns" },
      h("div", null, h("div", { class: "part" }, "Configuration"), facts(d.facts)),
      h("div", null, h("div", { class: "part" }, "Build"),
        d.build ? facts(d.build.facts) : h("div", { class: "empty section-note" }, "Not built yet."))));
    parts.push(h("div", { class: "part" }, "Channels", ui.info(EXPLAIN.channels)), channelTable(d.channels));
    parts.push(h("div", { class: "part" }, "Exclusions in this data set"),
      d.exclusions.length
        ? h("ul", { class: "plain" }, d.exclusions.map((ex) => h("li", null, ex.span,
          h("span", { class: "meta" }, ` · ${ex.applies_to}${ex.note ? ` · ${ex.note}` : ""}` +
            (ex.source ? ` · from ${ex.source}` : " · own")))))
        : h("div", { class: "empty section-note" }, "None."));
    parts.push(h("div", { class: "part" }, "Models on this data set"),
      d.models.length
        ? h("ul", { class: "plain" }, d.models.map((m) => h("li", null, m.name,
          h("span", { class: "meta" }, ` · ${m.model} · ${m.state}${m.active ? " · active" : ""}`))))
        : h("div", { class: "empty section-note" }, "No models on this data set."));
    if (d.parent) {
      const n = d.parent.models.length;
      const move = h("button", { class: "btn", title: "Port, retrain or leave the models of the previous version" },
        `Models on ${d.parent.id} (${n})…`);
      move.addEventListener("click", () => openPortDialog(d));
      parts.push(h("div", { class: "row", style: { marginTop: "0.8em" } },
        h("span", { class: "meta" }, `Derived from ${d.parent.id}.`), move));
    }
    ui.replace(detailBox, h("div", { class: "card block detail" }, parts));
    ui.applyAvailability(detailBox);
  }

  async function loadDetail(force = false) {
    if (!s.selected) {
      s.detail = null;
      s.detailVersion = null;
      detailBox.replaceChildren();
      return;
    }
    let d;
    try {
      d = await api.get("modelDataset", { id: s.selected });
    } catch (e) {
      if (e instanceof api.ApiError && e.status === 404) {
        select(null);
        detailBox.replaceChildren();
        return;
      }
      ui.replace(detailBox, h("div", { class: "banner error" }, `Could not load ${s.selected}: ${ui.errorText(e)}`));
      return;
    }
    if (d.id !== s.selected) return;          // the selection moved on meanwhile
    s.detail = d;
    if (!force && d.page_version === s.detailVersion) return;
    s.detailVersion = d.page_version;
    renderDetail(d);
  }

  async function refreshAll() {
    await Promise.all([loadDatasets(), pollJobs()]);
    await loadDetail(true);
  }

  newDataset.addEventListener("click", () => openForm("new", null));

  /* ---- start ----------------------------------------------------------- */
  await Promise.all([loadExclusions(), loadDatasets()]);
  await loadDetail(true);
  s.pollers.push(ui.poll(pollJobs, JOBS_MS));
  s.pollers.push(ui.poll(async () => {
    await loadExclusions();
    await loadDatasets();
    await loadDetail();
  }, LISTS_MS));
}

export function unmount() {
  if (!session) return;
  session.pollers.forEach((p) => p.stop());
  session = null;
  forms.closeAll();
}
