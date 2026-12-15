/**
 * Small helpers every tab uses: building DOM, the shared card and pill
 * vocabulary, time phrases, polling, and greying out controls whose feature
 * is unavailable.
 *
 * Deliberately no framework. A tab builds its DOM once with h() and then
 * changes text and classes in place; it rebuilds only when the *structure*
 * changes (a device added, an automation edited), which is what keeps a
 * rebuild from ever landing between a click and its handler.
 */
import * as api from "./api.js";
import * as clock from "./clock.js";

/* ------------------------------------------------------------------ *
 *  DOM                                                                *
 * ------------------------------------------------------------------ */

/**
 * Create an element.
 *
 *   h("button", {class: "pill on", onclick: fn, title: "..."}, "ON")
 *   h("div", {style: {display: "none"}}, [child, child], "text")
 *
 * Attributes: `class`, `style` (object or string), `on<event>` handlers,
 * `dataset` (object), properties `value`/`checked`/`disabled`/`hidden`,
 * anything else becomes an attribute. Children may be strings, nodes,
 * arrays, or null/undefined/false (skipped).
 *
 * @param {string} tag
 * @param {Object} [attrs]
 * @param {...*} children
 * @returns {HTMLElement}
 */
export function h(tag, attrs, ...children) {
  const el = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs || {})) {
    if (value === undefined || value === null || value === false) continue;
    if (key === "class") el.className = value;
    else if (key === "style" && typeof value === "object") Object.assign(el.style, value);
    else if (key === "dataset") Object.assign(el.dataset, value);
    else if (key.startsWith("on") && typeof value === "function") {
      el.addEventListener(key.slice(2), value);
    } else if (["value", "checked", "disabled", "hidden", "selected"].includes(key)) {
      el[key] = value;
    } else el.setAttribute(key, value === true ? "" : value);
  }
  append(el, children);
  return el;
}

function append(el, children) {
  for (const child of children) {
    if (child === null || child === undefined || child === false) continue;
    if (Array.isArray(child)) append(el, child);
    else el.append(child instanceof Node ? child : String(child));
  }
}

/** Replace all children of `el`. */
export function replace(el, ...children) {
  el.replaceChildren();
  append(el, children);
  return el;
}

/** Set text only if it changed (avoids needless layout work on every poll). */
export function setText(el, text) {
  const value = text === null || text === undefined ? "" : String(text);
  if (el.textContent !== value) el.textContent = value;
}

/* ------------------------------------------------------------------ *
 *  The shared vocabulary (carried over from the Dash app)            *
 * ------------------------------------------------------------------ */

/** Page heading, as the Dash tabs had it. */
export function title(text) {
  return h("h2", { class: "tab-title" }, text);
}

/** A section heading with an optional button on the right. */
export function sectionHead(text, ...right) {
  return h("div", { class: "section-head" }, h("h4", null, text), h("div", null, right));
}

/* ------------------------------------------------------------------ *
 *  Explanations: the (i) toggletip                                    *
 * ------------------------------------------------------------------ */
let openTip = null;           // the hide() of the explanation on screen

/**
 * A small (i) next to a label that explains it. The text shows while the
 * pointer is over it or it has keyboard focus; a click or tap pins it open
 * (touch screens have no hover). Esc, a click elsewhere or scrolling closes
 * it. One is open at a time. Errors are not explanations: they stay on the
 * page, next to their field.
 *
 * @param {string} text  paragraphs separated by a blank line
 * @returns {HTMLElement}
 */
export function info(text) {
  const button = h("button", { type: "button", class: "info", "aria-label": "Explain", "aria-expanded": "false" }, "i");
  let tip = null;
  let pinned = false;

  function place() {
    const r = button.getBoundingClientRect();
    const width = Math.min(380, window.innerWidth - 16);
    tip.style.width = `${width}px`;
    tip.style.left = `${Math.min(Math.max(8, r.left + r.width / 2 - width / 2), window.innerWidth - width - 8)}px`;
    const below = r.bottom + 6;
    tip.style.top = `${below + tip.offsetHeight > window.innerHeight - 8 ? Math.max(8, r.top - tip.offsetHeight - 6) : below}px`;
  }
  function show() {
    if (tip) return;
    if (openTip) openTip();
    tip = h("div", { class: "info-tip", role: "tooltip" }, text);
    document.body.append(tip);
    place();
    button.setAttribute("aria-expanded", "true");
    openTip = hide;
  }
  function hide() {
    if (!tip) return;
    tip.remove();
    tip = null;
    pinned = false;
    button.setAttribute("aria-expanded", "false");
    if (openTip === hide) openTip = null;
  }
  button.addEventListener("mouseenter", show);
  button.addEventListener("mouseleave", () => { if (!pinned) hide(); });
  button.addEventListener("focus", show);
  button.addEventListener("blur", hide);
  button.addEventListener("click", (e) => {
    e.preventDefault();
    e.stopPropagation();
    if (pinned) hide();
    else { show(); pinned = true; }
  });
  return button;
}

document.addEventListener("keydown", (e) => { if (e.key === "Escape" && openTip) openTip(); });
document.addEventListener("click", () => { if (openTip) openTip(); });
document.addEventListener("scroll", () => { if (openTip) openTip(); }, true);

/** The small grey note under a section heading. */
export function note(text) {
  return h("div", { class: "section-note" }, text);
}

/**
 * A banner above a list. kind: "warn" (centred amber line) or "error" (red box).
 * Returns an element whose text is set with showBanner().
 */
export function banner(kind = "warn") {
  return h("div", { class: `banner ${kind}`, hidden: true });
}

/** Show `text` in a banner, or hide it when text is empty. */
export function showBanner(el, text) {
  const value = Array.isArray(text) ? text.filter(Boolean).join("\n") : text || "";
  setText(el, value);
  el.hidden = !value;
}

/**
 * Put a pill button into one of its states: "on", "off", "offline",
 * "unknown", "pending". The label follows the state unless given.
 */
export function setPill(button, state, label) {
  const labels = { on: "ON", off: "OFF", offline: "OFFLINE", unknown: "—", pending: "…" };
  button.className = `pill ${state}`;
  setText(button, label || labels[state] || state);
}

/* ------------------------------------------------------------------ *
 *  Time                                                               *
 * ------------------------------------------------------------------ */
let timezone;

/** Use the installation's timezone (from api/config) for absolute times. */
export function setTimezone(tz) {
  timezone = tz;
}

function formatInZone(date, options) {
  try {
    return new Intl.DateTimeFormat("de-DE", { ...options, timeZone: timezone }).format(date);
  } catch (e) {
    return new Intl.DateTimeFormat("de-DE", options).format(date);
  }
}

/**
 * A unix timestamp (seconds) as a short relative time, as the Dash app wrote it:
 * "40s ago", "12m ago", then "14:05", then "03.11. 14:05".
 */
export function ago(timestamp, never = "never") {
  if (!timestamp) return never;
  const delta = Math.max(0, clock.now() / 1000 - timestamp);
  if (delta < 60) return `${Math.floor(delta)}s ago`;
  if (delta < 3600) return `${Math.floor(delta / 60)}m ago`;
  const date = new Date(timestamp * 1000);
  if (delta < 86400) return formatInZone(date, { hour: "2-digit", minute: "2-digit" });
  return formatInZone(date, { day: "2-digit", month: "2-digit" }) + " " +
    formatInZone(date, { hour: "2-digit", minute: "2-digit" });
}

/** Seconds as "3s", "12 min", "2.5 h", "4 days". */
export function duration(seconds) {
  if (seconds === null || seconds === undefined) return "—";
  if (seconds < 90) return `${Math.round(seconds)}s`;
  if (seconds < 5400) return `${Math.round(seconds / 60)} min`;
  if (seconds < 172800) return `${(seconds / 3600).toFixed(1)} h`;
  return `${Math.round(seconds / 86400)} days`;
}

/* ------------------------------------------------------------------ *
 *  Polling                                                            *
 * ------------------------------------------------------------------ */

/**
 * Call `fn` now and then every `ms` milliseconds while the browser tab is
 * visible. Never overlaps: a slow answer delays the next call instead of
 * stacking requests. Coming back to a hidden tab polls at once.
 *
 * @param {() => Promise<*>} fn
 * @param {number} ms
 * @returns {{stop: Function, now: Function}} stop() ends it; now() polls immediately
 */
export function poll(fn, ms) {
  let timer = null;
  let running = false;
  let stopped = false;

  async function tick() {
    clearTimeout(timer);
    if (stopped) return;
    if (document.visibilityState === "visible" && !running) {
      running = true;
      try {
        await fn();
      } catch (e) {
        console.error(e);
      }
      running = false;
    }
    if (!stopped && ms > 0) timer = setTimeout(tick, clock.wallMs(ms));
  }
  function onVisible() {
    if (document.visibilityState === "visible") tick();
  }
  document.addEventListener("visibilitychange", onVisible);
  tick();
  return {
    stop() {
      stopped = true;
      clearTimeout(timer);
      document.removeEventListener("visibilitychange", onVisible);
    },
    now: tick,
  };
}

/* ------------------------------------------------------------------ *
 *  Availability                                                       *
 * ------------------------------------------------------------------ */

/**
 * Mark a control as depending on an API route and/or a capability. It is
 * greyed out, with the reason as its tooltip, whenever that is unavailable;
 * never hidden, so the page still shows what the app can do.
 *
 * @param {HTMLElement} el
 * @param {string|null} route  route name in api.js
 * @param {string|null} feature  capability name
 * @returns {HTMLElement} el
 */
export function needs(el, route, feature) {
  if (route) el.dataset.needsRoute = route;
  if (feature) el.dataset.needsFeature = feature;
  updateOne(el);
  return el;
}

function updateOne(el) {
  const { ok, reason } = api.usable(el.dataset.needsRoute || null, el.dataset.needsFeature || null);
  if (!("titleWhenOk" in el.dataset)) el.dataset.titleWhenOk = el.title || "";
  el.disabled = !ok || el.dataset.busy === "1";
  el.classList.toggle("unavailable", !ok);
  el.title = ok ? el.dataset.titleWhenOk : reason;
}

/** Re-check every marked control under `root` (default: the whole page). */
export function applyAvailability(root = document) {
  root.querySelectorAll("[data-needs-route], [data-needs-feature]").forEach(updateOne);
}

/** Disable a button while an action runs, without losing its availability state. */
export async function busy(button, action) {
  button.dataset.busy = "1";
  button.disabled = true;
  try {
    return await action();
  } finally {
    button.dataset.busy = "0";
    if (button.dataset.needsRoute || button.dataset.needsFeature) updateOne(button);
    else button.disabled = false;
  }
}

/** The text to show for a failed API call. */
export function errorText(error) {
  if (error instanceof api.ApiError && error.feature) return api.featureReason(error.feature);
  return (error && error.message) || String(error);
}

/* ------------------------------------------------------------------ *
 *  Inputs                                                             *
 * ------------------------------------------------------------------ */

const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);

/**
 * A <select> over options whose values may be any JSON value (true, 60, "ON").
 * The DOM only holds indices, so a boolean stays a boolean.
 *
 * @param {Array<{label: string, value: *}>} options
 * @param {*} value  current value (matched by JSON equality), or undefined
 * @param {(value: *) => void} onChange
 * @param {{placeholder?: string, class?: string}} [opts]
 */
export function select(options, value, onChange, opts = {}) {
  const el = h("select", { class: opts.class || "" });
  if (opts.placeholder !== undefined) el.append(h("option", { value: "-1" }, opts.placeholder));
  options.forEach((option, index) => el.append(h("option", { value: String(index) }, option.label)));
  const index = options.findIndex((option) => same(option.value, value));
  el.value = String(index >= 0 ? index : opts.placeholder !== undefined ? -1 : 0);
  el.addEventListener("change", () => {
    const chosen = Number(el.value);
    onChange(chosen < 0 ? null : options[chosen].value);
  });
  return el;
}

/**
 * A searchable single-choice list: type "kitchen hum" to find
 * "Kitchen · Humidity". Every typed word must appear in the label.
 *
 * @param {Array<{label: string, value: *, group?: string}>} options
 * @param {*} value
 * @param {(value: *) => void} onChange
 * @param {{placeholder?: string, filter?: Function, anchor?: Function}} [opts]
 *   filter(option): only options it accepts are listed (the chosen value
 *   keeps its label either way); anchor(): with nothing chosen yet, the
 *   value whose place the list opens at (scrolled to the top, highlighted),
 *   e.g. the one picked in the row above
 */
export function searchSelect(options, value, onChange, opts = {}) {
  let current = value;
  let highlighted = 0;
  let shown = [];
  const labelOf = (v) => {
    const hit = options.find((option) => same(option.value, v));
    return hit ? hit.label : "";
  };

  const input = h("input", {
    type: "text",
    class: "search-input",
    placeholder: opts.placeholder || "type to search…",
    value: labelOf(current),
    autocomplete: "off",
  });
  const list = h("div", { class: "search-list", hidden: true });
  const root = h("div", { class: "search-select" }, input, list);

  function render(filter) {
    const words = filter.toLowerCase().split(/\s+/).filter(Boolean);
    shown = options.filter((option) => (!opts.filter || opts.filter(option))
      && words.every((w) => option.label.toLowerCase().includes(w)));
    highlighted = Math.max(0, shown.findIndex((option) => same(option.value, current)));
    replace(list, shown.length ? shown.map((option, index) =>
      h("div", {
        class: "search-item" + (index === highlighted ? " active" : ""),
        onmousedown: (e) => { e.preventDefault(); choose(option); },
      }, option.label)) : h("div", { class: "search-empty" }, "nothing matches"));
  }
  function open() {
    render(input.value === labelOf(current) ? "" : input.value);
    list.hidden = false;
    // Nothing chosen yet: open where the anchor is, not at the top.
    const anchor = current === null || current === undefined ? opts.anchor && opts.anchor() : null;
    if (anchor === null || anchor === undefined) return;
    // The anchor itself may be filtered out (already taken): then open at
    // the first option listed after it.
    let index = shown.findIndex((option) => same(option.value, anchor));
    if (index < 0) {
      const at = options.findIndex((option) => same(option.value, anchor));
      index = at < 0 ? -1 : shown.findIndex((option) => options.indexOf(option) > at);
    }
    if (index < 0) return;
    highlighted = index;
    [...list.children].forEach((child, i) => child.classList.toggle("active", i === index));
    list.scrollTop = list.children[index].offsetTop;
  }
  function close() {
    list.hidden = true;
    input.value = labelOf(current);
  }
  function choose(option) {
    current = option.value;
    close();
    input.blur();
    onChange(current);
  }
  function move(step) {
    if (!shown.length) return;
    highlighted = (highlighted + step + shown.length) % shown.length;
    [...list.children].forEach((child, index) => child.classList.toggle("active", index === highlighted));
    list.children[highlighted].scrollIntoView({ block: "nearest" });
  }

  input.addEventListener("focus", () => { input.select(); open(); });
  input.addEventListener("input", () => { render(input.value); list.hidden = false; });
  input.addEventListener("blur", close);
  input.addEventListener("keydown", (e) => {
    if (e.key === "ArrowDown") { e.preventDefault(); move(1); }
    else if (e.key === "ArrowUp") { e.preventDefault(); move(-1); }
    else if (e.key === "Enter") { e.preventDefault(); if (shown[highlighted]) choose(shown[highlighted]); }
    else if (e.key === "Escape") { close(); input.blur(); }
  });
  return root;
}

/** Checkboxes for the days of the week; onChange gets the chosen list in Mon..Sun order. */
export function dayPicker(days, chosen, onChange) {
  const selected = new Set(chosen || []);
  return h("div", { class: "days" }, days.map((day) =>
    h("label", null,
      h("input", {
        type: "checkbox",
        checked: selected.has(day.value),
        onchange: (e) => {
          if (e.target.checked) selected.add(day.value);
          else selected.delete(day.value);
          onChange(days.map((d) => d.value).filter((d) => selected.has(d)));
        },
      }),
      " ", day.label)));
}
