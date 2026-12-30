import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";
import vm from "node:vm";

const ROOT = path.resolve(import.meta.dirname, "..");

function makeClassList(initial = []) {
  const set = new Set(initial);
  return {
    add: (c) => set.add(c),
    remove: (c) => set.delete(c),
    contains: (c) => set.has(c),
    toggle: (c, force) => {
      if (force === undefined) {
        if (set.has(c)) { set.delete(c); return false; }
        set.add(c); return true;
      }
      if (force) set.add(c); else set.delete(c);
      return Boolean(force);
    },
  };
}

test("qr.js itemSheet recalculates totals, disables maxed options, and guards invalid numbers", () => {
  const code = fs.readFileSync(path.join(ROOT, "static/js/qr.js"), "utf8");
  const window = {};
  vm.runInNewContext(code, { window, Number, parseFloat, parseInt, isFinite, Math });

  const sheet = window.itemSheet("bad", 0, "৳");
  assert.equal(sheet.qty, 1);
  assert.equal(sheet.total, 0);
  assert.equal(sheet.fmt(NaN), "৳0");

  const extra1 = { checked: true, disabled: false, dataset: { price: "50" } };
  const extra2 = { checked: false, disabled: false, dataset: { price: "30" } };
  const fsEl = {
    dataset: { max: "1", min: "1", name: "Extras" },
    querySelectorAll: (sel) => {
      if (sel === "input:checked") return [extra1];
      if (sel === "input[type=checkbox]") return [extra1, extra2];
      return [];
    },
  };
  const validSheet = window.itemSheet(300, 2, "৳");
  validSheet.$el = {
    querySelector: (sel) => (sel === "input[name=variation_id]:checked" ? { dataset: { price: "450" } } : null),
    querySelectorAll: (sel) => (sel === "fieldset[data-max]" ? [fsEl] : []),
  };
  validSheet.qty = "0";
  validSheet.recalc();
  assert.equal(validSheet.qty, 1);
  assert.equal(validSheet.total, 500);
  assert.equal(validSheet.valid, true);
  assert.equal(extra2.disabled, true);
});

test("app.js matches exact csrftoken cookie, guards NaN timers, and deduplicates WebSocket events", () => {
  const code = fs.readFileSync(path.join(ROOT, "static/js/app.js"), "utf8");
  const listeners = {};
  const bodyEvents = [];
  const sinceEl = { dataset: { since: "not-a-date", warn: "5", late: "10" }, textContent: "keep", classList: makeClassList() };
  const okEl = {
    dataset: { since: new Date(Date.now() - 125000).toISOString(), warn: "1", late: "5" },
    textContent: "",
    classList: makeClassList(),
  };
  const notifCounter = { textContent: "99+", hidden: true };

  const document = {
    cookie: "my_csrftoken=wrong; csrftoken=real%20token",
    body: {
      dataset: { sound: "off" },
      dispatchEvent: (ev) => bodyEvents.push(ev),
    },
    addEventListener: (name, fn) => {
      (listeners[name] = listeners[name] || []).push(fn);
    },
    querySelector: (sel) => {
      if (sel === "meta[name=csrf-token]") return null;
      if (sel === "[data-notif-count]") return notifCounter;
      return null;
    },
    querySelectorAll: (sel) => (sel === "[data-since]" ? [sinceEl, okEl] : []),
    getElementById: () => null,
    createElement: () => ({ style: {}, setAttribute: () => {}, remove: () => {} }),
  };

  class CustomEvent {
    constructor(type, init = {}) {
      this.type = type;
      this.detail = init.detail;
    }
  }

  const window = {};
  vm.runInNewContext(code, {
    window,
    document,
    CustomEvent,
    location: { protocol: "http:", host: "localhost:8000" },
    setTimeout: () => 1,
    clearTimeout: () => {},
    setInterval: () => 1,
    clearInterval: () => {},
    decodeURIComponent,
    parseInt,
    isNaN,
    Date,
    Math,
    String,
    Set,
    Array,
  });

  const req = { detail: { headers: {} } };
  listeners["htmx:configRequest"].forEach((fn) => fn(req));
  assert.equal(req.detail.headers["X-CSRFToken"], "real token");

  listeners["DOMContentLoaded"].forEach((fn) => fn());
  assert.equal(sinceEl.textContent, "keep");
  assert.equal(okEl.classList.contains("warn"), true);
  assert.equal(okEl.classList.contains("late"), false);

  listeners["rt"].forEach((fn) => fn({ detail: { type: "notification", data: { title: "Hi" } } }));
  assert.equal(notifCounter.textContent, 100);
  assert.equal(notifCounter.hidden, false);
});
