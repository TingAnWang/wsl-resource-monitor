// A page against frames from the 0.9.0 sampler (local session rows, session_discovery): the rows
// show under their generated names and nothing reads as a failure. Run by
// test_session_dashboard.py with the frames in a JSON file:
//   node --test tests/test_dashboard_compat.js   (DASHBOARD_FRAMES=<path>)
// The page is the one in this tree. Set DASHBOARD_STATIC to the static directory of a 0.8.0 tree
// to run the unchanged 0.8.0 page instead: that is the check that a client older than the server
// still reads its frames (it was the page in this tree until 0.9.0 changed the page).
// The DOM stand-in is the minimal subset of test_dashboard_frontend.js that the view uses.
"use strict";

const assert = require("node:assert/strict");
const { webcrypto } = require("node:crypto");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const { test } = require("node:test");
const vm = require("node:vm");

const assets = process.env.DASHBOARD_STATIC || join(__dirname, "../delta_resource/static");
const asset = name => readFileSync(join(assets, name), "utf8");
const html = asset("index.html");
const script = new vm.Script(asset("app.js"), { filename: "app.js" });
const flush = () => new Promise(resolve => setImmediate(resolve));
const input = JSON.parse(readFileSync(process.env.DASHBOARD_FRAMES, "utf8"));

class Element {
  constructor(tag) {
    this.tag = tag;
    this.value = "";
    this.checked = false;
    this.children = [];
    this.listeners = {};
    this.attrs = {};
    this.dataset = {};
    this.classList = { toggle() {} };
  }
  setAttribute(key, value) { this.attrs[key] = String(value); }
  get className() { return this.attrs.class || ""; }
  set className(value) { this.setAttribute("class", value); }
  get cells() { return this.children; }
  get firstChild() { return this.children[0]; }
  get lastElementChild() { return this.children.at(-1); }
  set textContent(value) { this.replaceChildren(String(value)); }
  get textContent() { return this.children.map(c => c.textContent ?? c).join(""); }
  append(...items) { for (const item of items) this.insertBefore(item, null); }
  insertBefore(item, next) {
    if (item instanceof Element) {
      item.remove();
      item.parent = this;
    }
    this.children.splice(next ? this.children.indexOf(next) : this.children.length, 0, item);
  }
  replaceChildren(...items) { this.children = []; this.append(...items); }
  replaceWith(item) {
    this.parent.insertBefore(item, this);
    this.remove();
  }
  contains(item) {
    for (let node = item; node; node = node.parent) if (node === this) return true;
    return false;
  }
  focus() { this.ownerDocument.activeElement = this; }
  remove() {
    if (!this.parent) return;
    if (this.contains(this.ownerDocument?.activeElement)) this.ownerDocument.activeElement = null;
    this.parent.children = this.parent.children.filter(c => c !== this);
    this.parent = null;
  }
  addEventListener(name, cb) { this.listeners[name] = cb; }
  click() {
    if (this.disabled) return;
    if (this.listeners.click) this.listeners.click();
    else this.parent?.click();
  }
  descendants() {
    return [this, ...this.children.flatMap(c => c instanceof Element ? c.descendants() : [])];
  }
}

async function dashboard(first) {
  const elements = new Map();
  for (const match of html.matchAll(/<(\w+)[^>]*\sid="([^"]+)"[^>]*>/g)) {
    const el = new Element(match[1]);
    el.hidden = match[0].includes(" hidden");
    elements.set(match[2], el);
  }
  const $ = id => elements.get(id) || elements.get("scenarios").children.find(button => button.id === id);
  const storage = new Map();
  const timers = new Map();
  let id = 0;
  let now = 0;
  let reply = first;
  const location = { pathname: "/", hash: "#token=compat-token" };
  function schedule(cb, repeat, ms = 0) { timers.set(++id, { cb, repeat, ms, at: now }); return id; }
  const context = {
    URLSearchParams, AbortController, location, crypto: webcrypto,
    window: new Element("window"),
    document: Object.assign(new Element("document"), {
      body: new Element("body"), getElementById: $,
      createElement: tag => Object.assign(new Element(tag), { ownerDocument: context.document }),
      createElementNS: (_, tag) => new Element(tag)
    }),
    history: { replaceState: (_, __, url) => { location.replaced = url; location.hash = ""; } },
    sessionStorage: {
      getItem: key => storage.get(key), setItem: (key, value) => storage.set(key, value),
      removeItem: key => storage.delete(key)
    },
    performance: { now: () => now },
    setTimeout: (cb, ms) => schedule(cb, false, ms), clearTimeout: id => timers.delete(id),
    setInterval: cb => schedule(cb, true), clearInterval: id => timers.delete(id),
    fetch: async url => {
      if (url.startsWith("/api/limit-tests")) return { status: 404, ok: false, json: async () => ({}) };
      return { status: 200, ok: true, json: async () => reply };
    }
  };
  for (const el of elements.values()) el.ownerDocument = context.document;
  script.runInNewContext(context);
  await flush();
  return {
    $,
    async next(data) {
      reply = data;
      now += 2000;
      const pending = [...timers].filter(([, timer]) => !timer.repeat && timer.cb.name === "poll");
      assert.equal(pending.length, 1, "one outstanding poll");
      const [[timer, { cb }]] = pending;
      timers.delete(timer);
      await cb();
      await flush();
    }
  };
}

test("the page shows local session rows from a 0.9.0 sampler", async () => {
  const { frames, expect } = input;
  const { $, next } = await dashboard(frames[0]);
  for (const frame of frames.slice(1)) await next(frame);
  assert.equal($("status").textContent, "Live · " + expect.status);
  assert.equal($("sessionCount").textContent, String(expect.names.length));
  $("sessions").click();
  const rows = $("rows").children;
  assert.equal(rows.length, expect.names.length);
  const text = $("rows").textContent;
  for (const name of expect.names) assert.ok(text.includes(name), name);
  for (const forbidden of expect.absent) assert.ok(!text.includes(forbidden), forbidden);
  assert.match($("sessionSampling").textContent, new RegExp(expect.sampling));
});
