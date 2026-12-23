// A page against frames from the 0.9.0 sampler (local session rows, session_discovery): the rows
// show under their generated names and nothing reads as a failure. Run by
// test_session_dashboard.py with the frames in a JSON file:
//   node --test tests/test_dashboard_compat.js   (DASHBOARD_FRAMES=<path>)
// Without DASHBOARD_FRAMES the page gets two made-up frames of the same shape.
// The page is the one in this tree. Set DASHBOARD_STATIC to the static directory of an older tree
// (0.8.0, 0.9.2) to run that unchanged page instead: that is the check that a client older than the
// server still reads its frames, such as rows with the state an agent reports (agent_state, 0.10.0) or
// with alerts (0.10.0).
// The DOM stand-in is the minimal subset of test_dashboard_frontend.js that the view uses.
"use strict";

const assert = require("node:assert/strict");
const { webcrypto } = require("node:crypto");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const { test } = require("node:test");
const vm = require("node:vm");

const assets = process.env.DASHBOARD_STATIC || join(__dirname, "../wsl_resource/static");
const asset = name => readFileSync(join(assets, name), "utf8");
const html = asset("index.html");
const script = new vm.Script(asset("app.js"), { filename: "app.js" });
const flush = () => new Promise(resolve => setImmediate(resolve));
const input = process.env.DASHBOARD_FRAMES ? JSON.parse(readFileSync(process.env.DASHBOARD_FRAMES, "utf8")) : madeUp();

// One Claude Code session and one agent without a session ID, as a 0.9.0 sampler without Orca sends them.
function madeUp() {
  const row = (id, name, rest) => ({
    id, name, instance_key: "k-" + id, control_mode: "observe_only", coverage: [], reasons: [], age_seconds: 60,
    nested_agents: 0, missing: { cpu_percent_one_core: 0, memory_bytes: 0, tasks: 0 },
    metrics: { cpu_percent_one_core: 12.5, cpu_percent_machine: 1.5, memory_bytes: 300 * 1024 ** 2, tasks: 40, processes: 3 },
    ...rest
  });
  const sessions = [
    row("claude:7d41c3b0-1f2a", "claude 7d41c3b0-1f2", { agent: "claude", mapping_status: "verified", source: "agent_file",
      evidence: "claude_session_file", root_pid: 4242, terminal: "pts/3" }),
    row("tree:gemini:5000", "gemini pid 5000", { agent: "gemini", mapping_status: "unmapped", source: "process_tree",
      evidence: "process_tree", root_pid: 5000, terminal: "pts/4", reasons: ["no_session_identity"] })
  ];
  const source = (state, rows = 0) => ({ enabled: state !== "disabled", state, rows });
  const frames = [1, 2].map(sequence => {
    const timestamp_utc = new Date(1800000000000 + sequence * 2000).toISOString();
    return {
      schema: "delta-resource/dashboard-v1", sequence, interval_seconds: 2, timestamp_utc,
      sampling: { status: "ok", age_seconds: 0 }, sessions,
      session_sampling: { sequence, timestamp_utc, status: "ok", interval_seconds: 2, age_seconds: 0, warnings: [] },
      session_discovery: { status: "ok", rows: 2, labels: [], notes: [], coverage: [], roots: { seen: 2, shown: 2 },
        sources: { orca: source("absent"), claude: source("working", 1), codex: source("disabled"), process_tree: source("working", 1) } }
    };
  });
  return { frames, expect: { status: "Connected", names: sessions.map(row => row.name), absent: [], sampling: "ok" } };
}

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
  const requests = [];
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
    fetch: async (url, { method, headers }) => {
      requests.push({ url, method, headers, at: now });
      if (url.startsWith("/api/limit-tests")) return { status: 404, ok: false, json: async () => ({}) };
      return { status: 200, ok: true, json: async () => reply };
    }
  };
  for (const el of elements.values()) el.ownerDocument = context.document;
  script.runInNewContext(context);
  await flush();
  const snapshot = el => !(el instanceof Element) ? el :
    [el.tag, el.attrs, el.title, el.hidden, el.disabled, el.value, el.dataset, el.children.map(snapshot)];
  return {
    $,
    // Everything on the page, and every request so far, as text: each page has its own built-in objects.
    page: () => JSON.stringify([...elements].map(([id, el]) => [id, snapshot(el)])),
    asked: () => JSON.stringify(requests),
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

test("rows with the state an agent reports change nothing on a page that does not know it, and one line on this one", async () => {
  const knows = asset("app.js").includes("agent_state");
  const values = [...["busy", "idle", "background", "waiting", "other", "a state of a later version"].flatMap(state =>
    [["claude_session_file", 12.5], ["orca_agent_list", null]].map(([source, age_seconds]) => ({ state, source, age_seconds }))), null];
  const bare = input.frames.map(data => ({ ...data, sessions: data.sessions.map(({ agent_state, ...row }) => row) }));
  // What a reader of the page sees: every frame in the list, then each row in the inspector.
  const read = async frames => {
    const { $, next, page, asked } = await dashboard(frames[0]);
    $("sessions").click();
    const seen = [page()];
    for (const frame of frames.slice(1)) {
      await next(frame);
      seen.push(page());
    }
    const buttons = $("rows").children.map(tr => tr.cells[0].firstChild);
    for (const button of buttons) {
      button.click();
      seen.push(page());
    }
    assert.equal($("status").textContent, "Live · " + input.expect.status);
    return { seen, asked: asked(), lines: buttons.map(button => button.descendants().find(el => el.tag === "small").textContent) };
  };
  const before = await read(bare);
  for (const agent_state of values) {
    const after = await read(bare.map(data => ({ ...data, sessions: data.sessions.map(row => ({ ...row, agent_state })) })));
    assert.equal(after.asked, before.asked, "the same requests");
    if (!knows) assert.deepEqual(after.seen, before.seen);
    else after.lines.forEach((line, i) => {
      assert.ok(line.endsWith(before.lines[i]), line);
      assert.equal(line === before.lines[i], agent_state === null, line);
    });
  }
});

test("a full block of alerts changes nothing on a page that does not know it; its events read as ordinary events", async () => {
  const knows = html.includes('id="alertPanel"');
  const alert = (id, active) => ({
    id, rule: ["waiting", "finished", "job", "memory"][id % 4], scope: ["session", "session", "job", "host"][id % 4],
    scope_id: [input.frames[0].sessions[0]?.id ?? "claude:x", "claude:gone", "job-1", null][id % 4],
    started_utc: new Date(1800000000000 + id * 1000).toISOString(),
    ended_utc: active ? null : new Date(1800000060000 + id * 1000).toISOString(),
    value: 20.5, limit: id % 2 ? null : 15, repeat: id % 3 === 0, message: "Alert number " + id + "."
  });
  const lists = last => ({ active: Array.from({ length: 64 }, (_, i) => alert(last + i, true)),
    recent: Array.from({ length: 64 }, (_, i) => alert(last - 1 - i, false)) });
  const rules = [{ rule: "waiting", limit: null, unit: null, seconds: 15 }, { rule: "memory", limit: 90, unit: "percent", seconds: 60 }];
  const events = [["warning", "claude 7d41c3b0 (pts/3) is waiting for you."], ["info", "Ended: claude 7d41c3b0 (pts/3) is waiting for you."],
    ["error", "Job job-1 failed."]].map(([severity, message], i) => ({ id: "alert-" + i, kind: "alert", severity, message,
    scope_id: input.frames[0].sessions[0]?.id ?? "claude:x", timestamp_utc: new Date(1800000001000 + i).toISOString() }));
  // This tree's page leaves the events of kind alert to its own list of alerts, if the frame has one.
  const read = async (block, own = false) => {
    const frames = input.frames.map(({ alerts, ...data }, i) => ({ ...data, ...block(i), events: [...(data.events ?? []), ...events] }));
    const { $, next, page, asked } = await dashboard(frames[0]);
    const seen = [page()];
    for (const frame of [...frames.slice(1), frames.at(-1)]) {
      await next(frame);
      seen.push(page());
    }
    assert.equal($("status").textContent, "Live · " + input.expect.status);
    const shown = $("events").children.map(item => [item.className, item.children[1].firstChild.textContent]);
    const expected = events.map(e => [e.severity === "info" ? "" : e.severity, e.message]).reverse();
    if (own) assert.ok(!shown.some(([, message]) => events.some(e => e.message === message)));
    else assert.deepEqual(shown.slice(0, 3), expected);
    return { $, seen, asked: asked() };
  };
  const without = await read(() => ({}));
  const full = await read(i => ({ alerts: { status: "on", run: "run-A", rules, ...lists(70 + i) } }), knows);
  assert.equal(full.asked, without.asked, "the same requests");
  if (!knows) assert.deepEqual(full.seen, without.seen);
  else assert.equal(full.$("activeAlerts").children.length + full.$("recentAlerts").children.length, 128);
});
