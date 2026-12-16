/**
 * The job strip at the top of the Data and Models tabs
 * (designs/model-design.md, "Three tabs").
 *
 * One queue runs every job, one at a time: builds (Data tab) and training
 * and porting (Models tab). Each tab shows only its own kind, asked for
 * with api/models/jobs?scope=data|models; when the other tab's jobs are
 * running or queued, one line says so, because a queued job here may be
 * waiting for them. The server decides what is shown and for how long
 * (views.jobs_doc); this file draws it and calls the routes.
 */
import * as api from "../api.js";
import * as ui from "../ui.js";

const { h } = ui;

/**
 * @param {HTMLElement} box  where the strip is drawn
 * @param {{scope: string, explain: string, say: (text: string) => void,
 *          onChange: (changed: Array<Object>, previous: Object) => Promise<void>}} opts
 *   say: where restart and dismiss report back; onChange: called with the
 *   jobs whose state changed since the last poll (never on the first)
 * @returns {{poll: () => Promise<void>}}
 */
export function jobStrip(box, { scope, explain, say, onChange }) {
  let states = null;          // id -> state, null before the first poll

  function row(job) {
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
          say(result.message);
        } catch (e) {
          say(`Could not restart the job: ${ui.errorText(e)}`);
        }
        await poll();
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
          say(ui.errorText(e));
        }
        await poll();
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

  async function poll() {
    let doc;
    try {
      doc = await api.get("modelJobs", { scope });
    } catch (e) {
      ui.replace(box, h("div", { class: "job-note" }, `Jobs: ${ui.errorText(e)}`));
      box.hidden = false;
      return;
    }
    const rows = doc.jobs.map(row);
    if (doc.note) rows.unshift(h("div", { class: "job-note" }, doc.note));
    else if (!doc.runtime) rows.unshift(h("div", { class: "job-note warn" }, api.featureReason("models_runtime")));
    if (doc.elsewhere) rows.push(h("div", { class: "job-note" }, doc.elsewhere.text));
    if (rows.length) rows.unshift(h("div", { class: "job-board-title" }, "Jobs", ui.info(explain)));
    ui.replace(box, rows);
    box.hidden = rows.length === 0;

    const previous = states;
    states = Object.fromEntries(doc.jobs.map((j) => [j.id, j.state]));
    if (!previous) return;
    const changed = doc.jobs.filter((j) => previous[j.id] !== j.state);
    if (changed.length) await onChange(changed, previous);
  }

  return { poll };
}
