/**
 * What the forms of the Data and Models tabs share (data-forms.js,
 * models-forms.js): one form per slot, paths into a draft, and errors and
 * hints shown next to the fields they name.
 */
import * as api from "../api.js";
import * as ui from "../ui.js";

const { h } = ui;

/**
 * One form per slot: opening a form in a slot closes the one there.
 * Each tab's forms module keeps its own set, so a tab closes only its own.
 *
 * @returns {{register: (slot: HTMLElement, close: Function) => Function, closeAll: Function}}
 *   register(slot, close) returns the function that closes the form (it
 *   calls `close` and empties the slot)
 */
export function formSlots() {
  /** slot -> close function of the form open in it */
  const openForms = new Map();
  return {
    register(slot, close) {
      const previous = openForms.get(slot);
      if (previous) previous();
      const wrapped = () => {
        if (openForms.get(slot) !== wrapped) return;
        openForms.delete(slot);
        close();
        slot.replaceChildren();
      };
      openForms.set(slot, wrapped);
      return wrapped;
    },
    closeAll() {
      [...openForms.values()].forEach((close) => close());
    },
  };
}

/* ------------------------------------------------------------------ *
 *  Paths into the draft ("channels.2.max_gap")                       *
 * ------------------------------------------------------------------ */
export function getPath(obj, path) {
  return path.split(".").reduce((o, key) => (o === null || o === undefined ? undefined : o[key]), obj);
}

export function setPath(obj, path, value) {
  const keys = path.split(".");
  let o = obj;
  keys.slice(0, -1).forEach((key, i) => {
    if (o[key] === null || o[key] === undefined || typeof o[key] !== "object") {
      o[key] = /^\d+$/.test(keys[i + 1]) ? [] : {};
    }
    o = o[key];
  });
  o[keys[keys.length - 1]] = value;
}

/* ------------------------------------------------------------------ *
 *  Errors and hints next to the fields they name                     *
 * ------------------------------------------------------------------ */

/**
 * Message slots by path. A message for "channels.1.max_gap" goes to the
 * slot "channels.1.max_gap" if there is one, else "channels.1" (as
 * "max_gap: ..."), else "channels", else the top of the form.
 */
export function messageBoard(top) {
  const slots = new Map();
  return {
    slot(path) {
      const el = h("div", { class: "field-msg", hidden: true });
      slots.set(path, el);
      return el;
    },
    drop(prefix) {
      for (const path of [...slots.keys()]) if (path.startsWith(prefix)) slots.delete(path);
    },
    show(errors = {}, hints = {}) {
      for (const el of slots.values()) {
        el.replaceChildren();
        el.hidden = true;
      }
      top.replaceChildren();
      top.hidden = true;
      const place = (path, text, kind) => {
        let p = path;
        while (p) {
          const el = slots.get(p);
          if (el && el.isConnected) {
            const rest = path.slice(p.length + 1);
            el.append(h("div", { class: kind }, rest ? `${rest}: ${text}` : text));
            el.hidden = false;
            return;
          }
          p = p.includes(".") ? p.slice(0, p.lastIndexOf(".")) : "";
        }
        top.append(h("div", { class: kind }, path ? `${path}: ${text}` : text));
        top.hidden = false;
      };
      Object.entries(errors || {}).forEach(([path, text]) => place(path, text, "error"));
      Object.entries(hints || {}).forEach(([path, text]) => place(path, text, "hint"));
    },
    note(text, kind = "error") {
      top.replaceChildren(h("div", { class: kind }, text));
      top.hidden = false;
    },
  };
}

/** The `errors` an API refusal carries, or one message for the top. */
export function refusal(e) {
  const errors = e instanceof api.ApiError && e.body && e.body.errors;
  return errors && Object.keys(errors).length ? errors : { "": ui.errorText(e) };
}

/** A form row: a label on the left, the fields after it. */
export function labelled(label, ...content) {
  return h("div", { class: "row" }, h("span", { class: "lbl" }, label), ...content);
}

/** A label with its (i) explanation. */
export const explained = (label, text) => [label, ui.info(text)];
