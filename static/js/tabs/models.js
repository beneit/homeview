/**
 * Models tab: a placeholder, as in Dash. Built in build step 12, following
 * designs/model-design.md.
 */
import * as ui from "../ui.js";

/** @param {HTMLElement} container */
export function mount(container) {
  container.append(
    ui.title("📈 Models"),
    ui.h("p", { style: { textAlign: "center" } },
      "This section will host model training, evaluation, and live predictions."));
}

export function unmount() {}
