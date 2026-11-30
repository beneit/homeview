/**
 * The shell: navigation, the tab container, and the things every tab shares
 * (the configuration and the capability checks).
 *
 * Navigation uses the hash (#dashboard, #sensors, ...) rather than paths,
 * because GitHub Pages cannot rewrite paths to index.html.
 *
 * Every tab is a module in js/tabs/ that exports
 *
 *     mount(container, app)   build the tab into `container` and start polling
 *     unmount()               stop polling
 *
 * where `app` is {config} -- the document from api/config.
 */
import * as api from "./api.js";
import * as ui from "./ui.js";

const TABS = [
  { id: "dashboard", label: "Dashboard" },
  { id: "sensors", label: "Sensors" },
  { id: "actuators", label: "Actuators" },
  { id: "models", label: "Models" },
  { id: "system", label: "System" },
];
const DEFAULT_TAB = "dashboard";
const CAPABILITIES_REFRESH_MS = 30000;

const nav = document.getElementById("nav");
const main = document.getElementById("main");
const status = document.getElementById("shell-status");

let app = null;
let current = null;            // {id, module}
let switching = Promise.resolve();

function buildNav() {
  ui.replace(nav, TABS.map((tab) =>
    ui.h("a", { href: `#${tab.id}`, class: "nav-item", dataset: { tab: tab.id } }, tab.label)));
}

function highlight(id) {
  nav.querySelectorAll(".nav-item").forEach((item) =>
    item.classList.toggle("active", item.dataset.tab === id));
}

function tabFromHash() {
  const id = location.hash.replace(/^#/, "").split("/")[0];
  return TABS.some((tab) => tab.id === id) ? id : DEFAULT_TAB;
}

async function show(id) {
  if (current && current.id === id) return;
  if (current && current.module.unmount) {
    try { current.module.unmount(); } catch (e) { console.error(e); }
  }
  current = null;
  highlight(id);
  const container = ui.h("div", { class: "tab" });
  main.replaceChildren(container);
  try {
    const module = await import(`./tabs/${id}.js`);
    current = { id, module };
    await module.mount(container, app);
    ui.applyAvailability(container);
  } catch (e) {
    console.error(e);
    ui.replace(container, ui.h("div", { class: "banner error" }, `This tab failed to load: ${e.message}`));
  }
}

function route() {
  const id = tabFromHash();
  // One switch at a time, so a quick double click cannot mount two tabs.
  switching = switching.then(() => show(id));
}

function showShellStatus(caps) {
  ui.showBanner(status, caps.unreachable ? "The Pi is not reachable — showing what was last loaded." : "");
}

async function start() {
  buildNav();
  await api.refreshCapabilities();
  try {
    const config = await api.get("config");
    ui.setTimezone(config.timezone);
    app = { config };
  } catch (e) {
    ui.replace(main, ui.h("div", { class: "banner error" },
      `Could not load the configuration: ${ui.errorText(e)}`));
    setTimeout(start, 10000);
    return;
  }

  api.onCapabilities((caps) => {
    ui.applyAvailability();
    showShellStatus(caps);
  });
  showShellStatus(api.currentCapabilities());
  ui.poll(() => api.refreshCapabilities(), CAPABILITIES_REFRESH_MS);

  window.addEventListener("hashchange", route);
  route();
}

start();
