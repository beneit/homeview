/**
 * Variables tab (designs/variables-design.md, "The Variables tab").
 *
 * A shell for now (model design, build step 7): formula variables and the
 * read-only list of model outputs arrive with build step 9. The tab is in
 * the navigation already, so the three tabs keep their order (Variables,
 * Data, Models) and nothing moves when it fills.
 */
import * as ui from "../ui.js";

const { h } = ui;

const EXPLAIN = "A variable is a derived signal: a number computed from other signals, used " +
  "like any sensor channel — in the dashboard, as a model input or target, in other variables.\n\n" +
  "Formula variables (e.g. living room − outdoor temperature) are defined here. Model outputs " +
  "(a model's forecasts) are listed here read-only; the Models tab owns them.";

/** @param {HTMLElement} container */
export async function mount(container) {
  container.append(
    ui.title("🧮 Variables"),
    ui.sectionHead(["Formula variables", ui.info(EXPLAIN)]),
    h("div", { class: "empty section-note" }, "Not built yet: formula variables come in a later step."),
    ui.sectionHead("Model outputs"),
    h("div", { class: "empty section-note" },
      "Not built yet. Trained models are in the ",
      h("a", { href: "#models" }, "Models tab"), "."));
}

export function unmount() {}
