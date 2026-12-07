/**
 * Controls for a light: on/off, brightness, white (colour temperature) and
 * colour (hue, saturation). Used by the Actuators tab and by the floorplan's
 * popup (widgets/floorplan.html imports this module), so it depends on
 * nothing else in js/ and brings its own styles.
 *
 * Which controls appear comes from the device's capabilities (api/actuators,
 * api/floorplan): `brightness`, `color_temp` {min, max}, `hue` + `saturation`.
 * For a lamp of several bulbs the caller passes what all of them can do.
 *
 * A slider sends when it is released, not while it is dragged: every Tapo
 * command is an encrypted HTTP round trip plus a read-back. Moving a slider
 * of a lamp that is off switches it on. Picking a colour leaves white mode,
 * moving the white slider returns to it (designs/devices-design.md).
 *
 *   const c = createLightControls({caps, state, onSet: (cmd) => promise});
 *   parent.append(c.el);  ...  c.update(newState, newCaps);
 *
 * `state`: {on, reachable, brightness, color_mode, color_temp, hue, saturation}.
 */

/* ------------------------------------------------------------------ *
 *  Colour                                                             *
 * ------------------------------------------------------------------ */
const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));

/** Approximate sRGB of a black body (Tanner Helland's fit), [r, g, b] 0..255. */
export function cctToRgb(kelvin) {
  const t = clamp(kelvin, 1000, 40000) / 100;
  let r, g, b;
  if (t <= 66) {
    r = 255;
    g = 99.4708025861 * Math.log(t) - 161.1195681661;
    b = t <= 19 ? 0 : 138.5177312231 * Math.log(t - 10) - 305.0447927307;
  } else {
    r = 329.698727446 * Math.pow(t - 60, -0.1332047592);
    g = 288.1221695283 * Math.pow(t - 60, -0.0755148492);
    b = 255;
  }
  return [r, g, b].map((v) => Math.round(clamp(v, 0, 255)));
}

/** HSV (h 0..360, s and v 0..100) to [r, g, b] 0..255. */
export function hsvToRgb(h, s, v) {
  const sat = clamp(s, 0, 100) / 100;
  const val = clamp(v, 0, 100) / 100;
  const c = val * sat;
  const hh = (((h % 360) + 360) % 360) / 60;
  const x = c * (1 - Math.abs((hh % 2) - 1));
  const [r1, g1, b1] = hh < 1 ? [c, x, 0] : hh < 2 ? [x, c, 0] : hh < 3 ? [0, c, x]
    : hh < 4 ? [0, x, c] : hh < 5 ? [x, 0, c] : [c, 0, x];
  const m = val - c;
  return [r1, g1, b1].map((v1) => Math.round((v1 + m) * 255));
}

const css = ([r, g, b]) => `rgb(${r}, ${g}, ${b})`;

/** The colour a light shows (at full intensity), as a CSS colour; null if unknown. */
export function lightColor(light) {
  if (!light) return null;
  if (light.color_mode === "color" && light.hue != null) {
    return css(hsvToRgb(light.hue, light.saturation == null ? 100 : light.saturation, 100));
  }
  if (light.color_temp != null) return css(cctToRgb(light.color_temp));
  return css(cctToRgb(2700));
}

/* ------------------------------------------------------------------ *
 *  Styles (injected once per document)                                *
 * ------------------------------------------------------------------ */
const STYLE = `
.lc { font: 13px/1.4 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
      color: #e0e0e0; min-width: 240px; }
.lc-head { display: flex; align-items: center; gap: 10px; margin-bottom: 8px; }
.lc-swatch { width: 22px; height: 22px; border-radius: 50%; border: 2px solid #555; flex-shrink: 0;
             background: #333; transition: background 0.3s, opacity 0.3s; }
.lc-title { flex: 1; font-weight: 600; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.lc-toggle { padding: 4px 14px; border-radius: 999px; border: 1px solid #555; background: transparent;
             color: #b0b0b0; cursor: pointer; font: inherit; font-weight: 600; min-width: 58px; }
.lc-toggle.on { background: #1d6b42; border-color: #34a866; color: #eafff2; }
.lc-toggle:disabled { opacity: 0.5; cursor: not-allowed; }
.lc-row { margin: 8px 0 2px; }
.lc-label { display: flex; justify-content: space-between; font-size: 11px; color: #9a9a9a;
            text-transform: uppercase; letter-spacing: 0.04em; }
.lc-label .lc-active { color: #e0e0e0; }
.lc input[type=range] { width: 100%; margin: 4px 0; -webkit-appearance: none; appearance: none;
            height: 12px; border-radius: 6px; background: #444; outline: none; cursor: pointer; }
.lc input[type=range]::-webkit-slider-thumb { -webkit-appearance: none; width: 18px; height: 18px;
            border-radius: 50%; background: #f4f4f4; border: 2px solid #222; box-shadow: 0 0 2px #000; }
.lc input[type=range]::-moz-range-thumb { width: 14px; height: 14px; border-radius: 50%;
            background: #f4f4f4; border: 2px solid #222; }
.lc input[type=range]:disabled { opacity: 0.45; cursor: not-allowed; }
.lc-section.inactive input[type=range] { opacity: 0.55; }
.lc-note { font-size: 11px; color: #e08a5a; min-height: 1.2em; margin-top: 4px; }
`;

function injectStyle(doc) {
  if (doc.getElementById("light-controls-style")) return;
  const style = doc.createElement("style");
  style.id = "light-controls-style";
  style.textContent = STYLE;
  doc.head.appendChild(style);
}

/* ------------------------------------------------------------------ *
 *  The controls                                                       *
 * ------------------------------------------------------------------ */
export function createLightControls({ caps, state, onSet, title = "", doc = document }) {
  injectStyle(doc);
  const make = (tag, cls, text) => {
    const node = doc.createElement(tag);
    if (cls) node.className = cls;
    if (text != null) node.textContent = text;
    return node;
  };

  const root = make("div", "lc");
  const head = make("div", "lc-head");
  const swatch = make("div", "lc-swatch");
  const titleEl = make("div", "lc-title", title);
  const toggle = make("button", "lc-toggle", "…");
  toggle.type = "button";
  head.append(swatch, titleEl, toggle);
  const body = make("div");
  const note = make("div", "lc-note");
  root.append(head, body, note);

  let current = { ...(state || {}) };
  let currentCaps = caps || {};
  let pending = false;
  const dragging = new Set();      // inputs the user is holding
  const sliders = {};              // field -> {input, value, section}
  const sections = {};             // "white" | "color" -> {el, label}

  function slider(field, min, max, format) {
    const row = make("div", "lc-row");
    const label = make("div", "lc-label");
    const name = make("span", null, { brightness: "Brightness", color_temp: "White",
      hue: "Colour", saturation: "Saturation" }[field]);
    const value = make("span");
    label.append(name, value);
    const input = make("input");
    input.type = "range";
    input.min = String(min);
    input.max = String(max);
    input.step = "1";
    input.addEventListener("pointerdown", () => dragging.add(field));
    input.addEventListener("input", () => {
      dragging.add(field);
      value.textContent = format(Number(input.value));
      paint();
    });
    input.addEventListener("change", () => {
      dragging.delete(field);
      send(commandFor(field));
    });
    row.append(label, input);
    sliders[field] = { input, value, format, name };
    return row;
  }

  function build() {
    body.replaceChildren();
    for (const key of Object.keys(sliders)) delete sliders[key];
    const c = currentCaps;
    if (c.brightness) {
      body.append(slider("brightness", c.brightness.min ?? 1, c.brightness.max ?? 100, (v) => `${v} %`));
    }
    if (c.color_temp) {
      const el = make("div", "lc-section");
      el.append(slider("color_temp", c.color_temp.min, c.color_temp.max, (v) => `${v} K`));
      sections.white = { el };
      body.append(el);
      const stops = [0, 0.25, 0.5, 0.75, 1].map((f) =>
        css(cctToRgb(c.color_temp.min + f * (c.color_temp.max - c.color_temp.min))));
      sliders.color_temp.input.style.background = `linear-gradient(to right, ${stops.join(", ")})`;
    } else delete sections.white;
    if (c.hue && c.saturation) {
      const el = make("div", "lc-section");
      el.append(slider("hue", c.hue.min ?? 0, c.hue.max ?? 360, (v) => `${v}°`),
        slider("saturation", c.saturation.min ?? 0, c.saturation.max ?? 100, (v) => `${v} %`));
      sections.color = { el };
      body.append(el);
      const hues = [0, 60, 120, 180, 240, 300, 360].map((h) => css(hsvToRgb(h, 100, 100)));
      sliders.hue.input.style.background = `linear-gradient(to right, ${hues.join(", ")})`;
    } else delete sections.color;
  }

  /** What a released slider sends. */
  function commandFor(field) {
    const cmd = {};
    const v = (f) => Number(sliders[f].input.value);
    if (field === "brightness") cmd.brightness = v("brightness");
    if (field === "color_temp") cmd.color_temp = v("color_temp");
    if (field === "hue" || field === "saturation") {
      cmd.hue = v("hue");
      cmd.saturation = v("saturation");
    }
    if (!current.on) cmd.state_on = 1;
    return cmd;
  }

  async function send(cmd) {
    if (pending) return;
    pending = true;
    note.textContent = "";
    render();
    try {
      await onSet(cmd);
      // Show the request until the read-back arrives through update().
      Object.assign(current, cmd.state_on != null ? { on: Boolean(cmd.state_on) } : {}, cmd);
      if (cmd.color_temp != null) current.color_mode = "white";
      if (cmd.hue != null) current.color_mode = "color";
    } catch (e) {
      note.textContent = (e && e.message) || String(e);
    } finally {
      pending = false;
      render();
    }
  }

  toggle.addEventListener("click", () => send({ state_on: current.on ? 0 : 1 }));

  /** Colours that follow the sliders while they move. */
  function paint() {
    const val = (f, fallback) => (sliders[f] ? Number(sliders[f].input.value) : fallback);
    const mode = dragging.has("hue") || dragging.has("saturation") ? "color"
      : dragging.has("color_temp") ? "white" : current.color_mode;
    const shown = mode === "color"
      ? { color_mode: "color", hue: val("hue", current.hue), saturation: val("saturation", current.saturation) }
      : { color_mode: "white", color_temp: val("color_temp", current.color_temp) };
    swatch.style.background = current.on ? lightColor(shown) : "#333";
    swatch.style.opacity = current.on ? String(0.35 + 0.65 * val("brightness", 100) / 100) : "1";
    if (sliders.saturation) {
      const end = css(hsvToRgb(val("hue", 0), 100, 100));
      sliders.saturation.input.style.background = `linear-gradient(to right, #fff, ${end})`;
    }
    for (const [name, section] of Object.entries(sections)) {
      section.el.classList.toggle("inactive", current.on && mode !== name);
    }
  }

  function render() {
    const reachable = current.reachable !== false;
    toggle.className = "lc-toggle" + (current.on ? " on" : "");
    toggle.textContent = !reachable ? "OFFLINE" : pending ? "…" : current.on ? "ON" : "OFF";
    toggle.disabled = !reachable || pending;
    for (const [field, s] of Object.entries(sliders)) {
      s.input.disabled = !reachable || pending;
      if (dragging.has(field)) continue;
      const v = current[field];
      if (v != null) {
        s.input.value = String(Math.round(v));
        s.value.textContent = s.format(Math.round(v));
      } else {
        s.value.textContent = "—";
      }
    }
    if (!reachable) note.textContent = "unreachable (switched off at the wall?)";
    else if (note.textContent.startsWith("unreachable")) note.textContent = "";
    paint();
  }

  build();
  render();

  return {
    el: root,
    /** New state (and capabilities) from the server. */
    update(nextState, nextCaps, nextTitle) {
      if (nextCaps && JSON.stringify(nextCaps) !== JSON.stringify(currentCaps)) {
        currentCaps = nextCaps;
        build();
      }
      if (nextTitle != null) titleEl.textContent = nextTitle;
      if (!pending && nextState) current = { ...nextState };
      render();
    },
    /** Show a message under the controls (e.g. "not available in the demo"). */
    setNote(text) {
      note.textContent = text || "";
    },
    /** Grey everything out (the demo's "disabled gracefully"). */
    setDisabled(reason) {
      if (!reason) return;
      toggle.disabled = true;
      Object.values(sliders).forEach((s) => { s.input.disabled = true; });
      note.textContent = reason;
    },
  };
}

/** The controls' state from a bulb's record (api/actuators `state`, api/floorplan `light`). */
export function stateFromRecord(record, { on, reachable } = {}) {
  const r = record || {};
  return {
    on: on != null ? on : Boolean(r.state_on),
    reachable: reachable != null ? reachable : r.reachable !== 0,
    brightness: r.brightness, color_mode: r.color_mode, color_temp: r.color_temp,
    hue: r.hue, saturation: r.saturation,
  };
}
