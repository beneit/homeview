/**
 * System tab: what is running, and the update button.
 *
 * The update itself is done by the system-updater service (see bootstrap.py),
 * which watches for the trigger file api/system/update writes.
 */
import * as api from "../api.js";
import * as ui from "../ui.js";

const { h } = ui;

/** @param {HTMLElement} container */
export async function mount(container) {
  const facts = h("dl", { class: "facts" });
  const errorBox = ui.banner("error");
  const message = h("div", { class: "feedback" });
  const updateButton = h("button", {
    class: "btn danger",
    title: "Pull the latest version and restart the services",
  }, "Update system");
  ui.needs(updateButton, "systemUpdate", "system");

  container.append(
    ui.title("⚙ System"),
    errorBox,
    h("div", { class: "card block" }, facts),
    h("div", { class: "row", style: { marginTop: "1em" } }, updateButton),
    message);

  async function load() {
    try {
      const info = await api.get("system");
      ui.showBanner(errorBox, "");
      // A fact the answer does not carry at all is left out (the demo has no
      // uptime or host); one it carries as null is shown as "—".
      const items = [
        ["Uptime", "uptime", info.uptime],
        ["Host", "hostname", info.hostname],
        ["Platform", "platform", info.platform],
        ["Python", "python", info.python],
        ["Version", "commit", info.commit ? `${info.commit}${info.commit_date ? ` (${info.commit_date})` : ""}` : null],
        ["Webservice started", "service_started", ui.ago(info.service_started)],
        ["Demo built", "built", info.built ? ui.ago(info.built) : null],
      ].filter(([, key]) => key in info);
      ui.replace(facts, items.map(([k, , v]) => [h("dt", null, k), h("dd", null, v || "—")]));
      if (info.update_pending) ui.setText(message, "An update has been requested and is pending.");
    } catch (e) {
      ui.showBanner(errorBox, `Could not load the system information: ${ui.errorText(e)}`);
    }
  }

  // Two clicks, because an update restarts everything.
  let armed = false;
  updateButton.addEventListener("click", (e) => {
    e.stopPropagation();
    if (!armed) {
      armed = true;
      ui.setText(updateButton, "Click again to update and restart");
      updateButton.classList.add("armed");
      return;
    }
    ui.busy(updateButton, async () => {
      try {
        const result = await api.post("systemUpdate");
        ui.setText(message, result.message);
      } catch (err) {
        ui.setText(message, `Could not trigger the update: ${ui.errorText(err)}`);
      }
      armed = false;
      ui.setText(updateButton, "Update system");
      updateButton.classList.remove("armed");
    });
  });
  container.addEventListener("click", () => {
    if (!armed) return;
    armed = false;
    ui.setText(updateButton, "Update system");
    updateButton.classList.remove("armed");
  });

  await load();
}

export function unmount() {}
