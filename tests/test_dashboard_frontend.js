// Run with node --test tests/test_dashboard_frontend.js. No server, sampler or DOM dependency.
"use strict";

const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const { test } = require("node:test");
const vm = require("node:vm");

const asset = name => readFileSync(join(__dirname, "../delta_resource/static", name), "utf8");
const html = asset("index.html");
const script = new vm.Script(asset("app.js"), { filename: "app.js" });
const token = "test-token_123";
const flush = () => new Promise(resolve => setImmediate(resolve));
const MiB = 1024 ** 2;

// Implement only the DOM operations used by the view. Execute the shipped JS with
// real control listeners, a manual clock and a same-process queue of API responses.
class Element {
  constructor(tag) {
    this.tag = tag;
    this.children = [];
    this.listeners = {};
    this.attrs = {};
    this.dataset = {};
    this.classList = { toggle() {} };
  }
  setAttribute(key, value) { this.attrs[key] = String(value); }
  get cells() { return this.children; }
  get firstChild() { return this.children[0]; }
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
  remove() {
    if (this.parent) this.parent.children = this.parent.children.filter(c => c !== this);
  }
  addEventListener(name, cb) { this.listeners[name] = cb; }
  click() {
    if (this.disabled) return;
    if (this.listeners.click) this.listeners.click();
    else this.parent?.click();
  }
  scrub(value) {
    this.value = String(value);
    this.listeners.input({ target: this });
  }
  choose(index) {
    this.value = this.children[index].value;
    this.listeners.change({ target: this });
  }
  descendants() {
    return [this, ...this.children.flatMap(c => c instanceof Element ? c.descendants() : [])];
  }
}

async function dashboard(first, hash = "#token=" + token, stored) {
  const elements = new Map();
  for (const match of html.matchAll(/<(\w+)[^>]*\sid="([^"]+)"[^>]*>/g)) {
    const el = new Element(match[1]);
    el.hidden = match[0].includes(" hidden");
    elements.set(match[2], el);
  }
  const $ = id => elements.get(id) || elements.get("scenarios").children.find(button => button.id === id);
  const storage = new Map(stored ? [["delta-resource.dashboard.token", stored]] : []);
  const requests = [];
  const timers = new Map();
  let id = 0;
  let now = 0;
  let reply = first;
  const location = { pathname: "/", hash };
  function schedule(cb, repeat) { timers.set(++id, { cb, repeat }); return id; }
  const context = {
    URLSearchParams, AbortController, location,
    window: new Element("window"),
    document: {
      body: new Element("body"), getElementById: $,
      createElement: tag => new Element(tag), createElementNS: (_, tag) => new Element(tag)
    },
    history: { replaceState: (_, __, url) => { location.replaced = url; location.hash = ""; } },
    sessionStorage: {
      getItem: key => storage.get(key), setItem: (key, value) => storage.set(key, value),
      removeItem: key => storage.delete(key)
    },
    performance: { now: () => now },
    setTimeout: cb => schedule(cb, false), clearTimeout: id => timers.delete(id),
    setInterval: cb => schedule(cb, true), clearInterval: id => timers.delete(id),
    fetch: async (url, options) => {
      requests.push({ url, options, hash: location.hash });
      if (reply instanceof Error) throw reply;
      const status = typeof reply === "number" ? reply : 200;
      return { status, ok: status === 200, json: async () => reply };
    }
  };
  script.runInNewContext(context);
  await flush();
  return {
    $, location, requests, storage,
    text: () => Array.from(elements.values()).map(el => el.textContent).join(" "),
    tick(ms = 1000) {
      now += ms;
      for (const { cb, repeat } of timers.values()) if (repeat) cb();
    },
    async next(data) {
      reply = data;
      const pending = [...timers].filter(([, timer]) => !timer.repeat);
      assert.equal(pending.length, 1, "one outstanding poll");
      const [[id, { cb }]] = pending;
      timers.delete(id);
      await cb();
      await flush();
    }
  };
}

function frame(sequence, overrides = {}) {
  return {
    schema: "delta-resource/dashboard-v1", sequence, interval_seconds: 2,
    timestamp_utc: new Date(1800000000000 + sequence * 2000).toISOString(),
    sampling: { status: "ok", age_seconds: 0 },
    ...overrides
  };
}
function session(cpu, instance = "A") {
  return { id: "s1", instance_key: instance, name: "codex 1234", mapping_status: "verified",
    metrics: { cpu_percent_one_core: cpu, cpu_percent_machine: cpu / 8, memory_bytes: 64 * MiB, tasks: 15 } };
}
const job = {
  id: "j1", name: "Controlled build", status: "running", record_consistent: true,
  metrics: { cpu_percent_one_core: 125, memory_bytes: 345 * MiB, tasks: 4, throttled_periods: 18 },
  limits_source: "live_kernel", limits: { cpu_percent_one_core: 150, memory_bytes: 512 * MiB, tasks: 12 }
};
const paths = (target, kind) => target.descendants().filter(el => el.attrs.class === kind);

const device = {
  device_key: "primary", index: 0, name: "Example GPU", utilization_percent: 0,
  memory_total_bytes: 8151 * MiB, memory_used_bytes: 0, memory_utilization_percent: 0,
  temperature_celsius: 44, power_draw_watts: 19.50, power_limit_watts: null
};
const secondDevice = {
  ...device, device_key: "second", name: "Other GPU", index: 1, utilization_percent: 86,
  memory_used_bytes: 1536 * MiB, memory_utilization_percent: 12, power_limit_watts: 115.25
};
const gpuFrame = (sequence, devices, extra = {}) => frame(sequence, { host: { gpu: { devices } }, ...extra });

test("static assets are local, external to HTML and free of HTML injection sinks", () => {
  assert.match(html, /<script src="\/app.js" defer><\/script>/);
  assert.match(html, /href="\/style.css"/);
  assert.doesNotMatch(html, /\s(?:on\w+|style)=|<style|(?:src|href)="(?!#|\/(?!\/))/i);
  assert.doesNotMatch(asset("style.css"), /@import|url\(/i);
  assert.doesNotMatch(asset("app.js"), /innerHTML|outerHTML|insertAdjacentHTML|localStorage|console\.|eval\(/);
});

test("fragment is cleared before fetching, stored in the tab and never echoed", async () => {
  const hostile = "<img src=x onerror=alert(1)>";
  const app = await dashboard(frame(1, { jobs: [{ ...job, name: hostile }] }));
  assert.equal(app.location.replaced, "/");
  assert.deepEqual([...app.storage.values()], [token]);
  assert.equal(app.requests.length, 1);
  const [{ url, options, hash }] = app.requests;
  assert.equal(hash, "");
  assert.equal(url, "/api/snapshot");
  assert.equal(options.headers.Authorization, "Bearer " + token);
  assert.equal(options.mode, "same-origin");
  assert.equal(options.redirect, "error");
  assert.equal(options.method || "GET", "GET");
  assert.ok(!app.text().includes(token));
  assert.equal(app.$("name").textContent, hostile);
  assert.equal(app.$("name").descendants().length, 1);
  const restored = await dashboard(frame(2), "", token);
  assert.equal(restored.requests[0].options.headers.Authorization, "Bearer " + token);
});

test("missing token, denial, offline, invalid schema and waiting stay in live mode", async () => {
  const empty = await dashboard(null, "");
  assert.equal(empty.requests.length, 0);
  assert.match(empty.$("status").textContent, /Access required/);
  const app = await dashboard(new Error("private error"));
  assert.match(app.$("status").textContent, /Offline/);
  assert.ok(!app.text().includes("private error"));
  await app.next({ schema: "other" });
  assert.match(app.$("status").textContent, /Invalid/);
  await app.next(frame(0, { sampling: { status: "waiting", age_seconds: null }, timestamp_utc: null }));
  assert.equal(app.$("freeze").disabled, true);
  assert.match(app.$("status").textContent, /Waiting/);
  await app.next(401);
  assert.equal(app.storage.size, 0);
  assert.equal(app.$("live").attrs["aria-pressed"], "true");
  assert.match(app.$("status").textContent, /Access required/);
  assert.equal(app.$("rows").children.length, 0);
});

test("partial, stale and failed samplers do not invent readings or refresh duplicate frames", async () => {
  const data = frame(1, {
    sampling: { status: "partial", age_seconds: 1, warnings: ["Probe unavailable."] },
    host: { memory_total_bytes: 1024 * MiB, swap_total_bytes: 0, swap_free_bytes: 0 },
    jobs: [], sessions: []
  });
  const app = await dashboard(data);
  const { $ } = app;
  assert.match($("status").textContent, /Partial/);
  assert.match($("notice").textContent, /Probe unavailable/);
  assert.match($("host").children[1].textContent, /—of 1 GiB/);
  assert.match($("host").children[2].textContent, /0 B/);
  $("jobs").click();
  assert.match($("noRows").textContent, /No controlled jobs/);
  app.tick(8000);
  await app.next(data);
  assert.match($("status").textContent, /Stale/);
  assert.match($("age").textContent, /9s ago/);
  assert.equal($("history").max, "0");
  await app.next(frame(1, { sampling: { status: "error", age_seconds: 12 } }));
  assert.match($("status").textContent, /Sampler error/);
  assert.match($("age").textContent, /12s ago/);
  await app.next(frame(2));
  assert.match($("status").textContent, /Connected/);
});

test("live selection, filtering, pause, scrubbing and event scopes survive a simulation", async () => {
  const data = { sessions: [session(25)], jobs: [job] };
  const app = await dashboard(frame(1, data));
  const { $ } = app;
  assert.match($("memoryChart").textContent, /Sampled RSS/);
  assert.equal($("events").children.length, 0, "initial totals do not generate events");
  $("rows").children[1].cells[0].firstChild.click();
  assert.match($("context").textContent, /Kernel limits/);
  assert.equal(paths($("cpuChart"), "limit").length, 1);
  $("jobs").click();
  $("freeze").click();
  assert.equal($("paused").hidden, false);
  $("simulation").click();
  $("sim-cpu").click();
  $("timeline").scrub(17);
  await app.next(frame(2, { ...data, jobs: [{ ...job, metrics: { cpu_percent_one_core: 40 } }],
    events: [{ id: "1", scope_id: "j1", timestamp_utc: frame(2).timestamp_utc, message: "+8 throttled periods" }] }));
  assert.equal($("name").textContent, "CPU throttling");
  $("live").click();
  assert.equal($("rows").children.length, 1);
  assert.equal($("jobs").attrs["aria-pressed"], "true");
  assert.match($("cpuChart").textContent, /125%/);
  assert.equal($("events").children.length, 0);
  $("freeze").click();
  assert.match($("cpuChart").textContent, /40%/);
  assert.match($("events").textContent, /throttled periodsj1/);
  $("history").scrub(0);
  assert.match($("cpuChart").textContent, /125%/);
  $("latest").click();
  assert.match($("cpuChart").textContent, /40%/);
  $("simulation").click();
  assert.equal($("timeline").value, "17");
});

test("recorded, inconsistent and unverified limits stay distinct from active usage", async () => {
  const archived = { ...job, status: "failed", outcome: "failed", limits_source: "verified_receipt" };
  const app = await dashboard(frame(1, { jobs: [archived] }));
  const { $ } = app;
  assert.equal($("charts").hidden, true);
  assert.match($("context").textContent, /Historical outcome.*failed.*Verified receipt/);
  assert.match($("metrics").textContent, /Last charge345 MiB \/ 512 MiB/);
  assert.ok(!$("rows").textContent.includes("125%"));
  await app.next(frame(2, { jobs: [{ ...archived, record_consistent: false }] }));
  assert.equal($("charts").hidden, true);
  assert.doesNotMatch($("metrics").textContent, /345 MiB|512 MiB|125%/);
  assert.doesNotMatch($("context").textContent, /failed/);
  await app.next(frame(3, { jobs: [{ ...job, limits_source: "unknown" }] }));
  assert.equal(paths($("cpuChart"), "limit").length, 0);
  assert.match($("context").textContent, /No verified limits/);
});

test("scrubbing before a job appeared does not attribute another workload to its history", async () => {
  const app = await dashboard(frame(1, { sessions: [session(20)] }));
  const { $ } = app;
  await app.next(frame(2, { jobs: [job], sessions: [session(30)] }));
  $("rows").children[1].cells[0].firstChild.click();
  $("history").scrub(0);
  assert.equal($("selection").hidden, true);
  assert.match($("noSelection").textContent, /absent/);
  assert.equal($("inspect").hidden, false);
  assert.equal($("memoryChart").textContent, "");
  $("history").scrub(1);
  assert.equal($("name").textContent, job.name);
  $("sessions").click();
  assert.equal($("name").textContent, "codex 1234");
});

test("trend paths break on missing data, changed identities and skipped sequences", async () => {
  const app = await dashboard(frame(1, { sessions: [session(45)] }));
  for (const [i, cpu, instance] of [[2, null], [3, 50], [4, 51], [5, 90, "B"], [7, 81, "B"]]) {
    await app.next(frame(i, { sessions: [session(cpu, instance)] }));
    const lines = paths(app.$("cpuChart"), "usage");
    if (i === 3 || i === 7) assert.equal(lines.length, 2);
    if (i === 5) assert.equal(lines.length, 1);
    for (const path of lines) assert.doesNotMatch(path.attrs.d, /NaN|null|Infinity/);
  }
  for (let i = 8; i <= 190; i++) await app.next(frame(i));
  assert.equal(app.$("history").max, "179");
});

test("a long pause pins one sample in the same rolling window while polling continues", async () => {
  const app = await dashboard(frame(1, { sessions: [session(31)] }));
  const { $ } = app;
  await app.next(frame(2, { sessions: [session(32)] }));
  $("history").scrub(0);
  for (let i = 3; i <= 185; i++) await app.next(frame(i, { sessions: [session(i)] }));
  assert.match($("cpuChart").textContent, /31%/);
  $("history").scrub(1);
  assert.match($("paused").textContent, /left the 180-frame window/);
  assert.equal($("history").max, "0");
  assert.match($("cpuChart").textContent, /31%/);
  $("latest").click();
  assert.equal($("history").max, "179");
  assert.match($("cpuChart").textContent, /185%/);
  assert.equal(paths($("cpuChart"), "usage").length, 2, "gap after pinned sample");
});

test("all six simulations remain local, deterministic, scrub correctly and stop at their endpoints", async () => {
  const app = await dashboard(null, "");
  const { $ } = app;
  $("simulation").click();
  assert.equal($("illustration").hidden, false);
  const scenarios = { normal: /settles/, cpu: /quota/, oom: /reclaim/, tasks: /16 task/, timeout: /24 seconds/, missing: /unknown/ };
  for (const [id, expected] of Object.entries(scenarios)) {
    $("sim-" + id).click();
    assert.match($("stage").textContent, expected);
    assert.equal($("control").textContent, "Simulation");
    assert.equal(paths($("memoryChart"), "limit").length, 1);
    assert.equal(paths($("scenarioChart"), "limit").length, Number(["tasks", "timeout"].includes(id)));
    const at12 = $("metrics").textContent;
    if (id === "missing") {
      assert.match($("cpuChart").textContent, /—/);
      $("timeline").scrub(18);
      assert.equal(paths($("cpuChart"), "usage").length, 2);
    }
    $("reset").click();
    assert.equal($("timeline").value, "0");
    $("playback").click();
    app.tick();
    assert.equal($("timeline").value, "1");
    $("playback").click();
    app.tick();
    assert.equal($("timeline").value, "1");
    $("timeline").scrub(12);
    assert.equal($("metrics").textContent, at12);
    $("timeline").scrub(Number($("timeline").max) - 1);
    $("playback").click();
    app.tick();
    assert.equal($("playback").textContent, "Replay");
    if (id === "oom") assert.match($("metrics").textContent, /OOM kills1/);
    if (id === "timeout") assert.match($("context").textContent, /Timeout/);
    if (id === "tasks") assert.match($("metrics").textContent, /Task limit hits12/);
    if (id === "cpu") assert.match($("metrics").textContent, /Throttled periods120/);
  }
  assert.equal(app.requests.length, 0);
  $("live").click();
  assert.equal($("rows").children.length, 0);
  assert.equal($("events").children.length, 0);
});

test("GPU-only samples distinguish zero, missing fields, interface activity and capacity", async () => {
  const app = await dashboard(gpuFrame(1, [device]));
  const { $ } = app;
  assert.equal($("rows").children.length, 0);
  assert.equal($("gpuPanel").hidden, false);
  assert.equal($("gpuData").hidden, false);
  assert.equal($("gpuChoice").hidden, true);
  assert.match($("gpuName").textContent, /GPU 0 · Example GPU/);
  assert.match($("gpuUtilChart").textContent, /GPU utilization0%/);
  assert.match($("gpuVramChart").textContent, /VRAM used0 MiBCapacity 8,151 MiB/);
  assert.equal(paths($("gpuVramChart"), "limit").length, 0);
  assert.equal($("gpuTemp").textContent, "44 °C");
  assert.equal($("gpuPower").textContent, "19.50 W");
  assert.equal($("gpuPowerLimit").textContent, "—");
  assert.equal($("gpuBusy").textContent, "0%");
  assert.match(html, /Memory interface busy/);
  assert.match(html, /Driver power limit/);
  assert.match(html, /outside WSL/);
  await app.next(gpuFrame(2, [{ ...device, memory_utilization_percent: 83, memory_used_bytes: 256 * MiB,
    temperature_celsius: null, power_draw_watts: 0, power_limit_watts: 95.125 }]));
  assert.equal($("gpuBusy").textContent, "83%");
  assert.match($("gpuVramChart").textContent, /VRAM used256 MiB/);
  assert.equal($("gpuTemp").textContent, "—");
  assert.equal($("gpuPower").textContent, "0.00 W");
  assert.equal($("gpuPowerLimit").textContent, "95.125 W");
  assert.equal($("gpuInspect").hidden, false);
  $("gpuToggle").click();
  assert.equal($("gpuDetails").hidden, true);
  assert.equal($("gpuToggle").attrs["aria-expanded"], "false");
  $("gpuToggle").click();
  assert.equal($("gpuDetails").hidden, false);
  $("gpuHistory").scrub(0);
  assert.equal($("gpuBusy").textContent, "0%");
  assert.equal($("gpuPowerLimit").textContent, "—");
  assert.equal($("history").value, "0");
});

test("GPU selection follows stable identity through reordered indexes independently of a selected job", async () => {
  const workloads = { sessions: [session(30)], jobs: [job] };
  const app = await dashboard(gpuFrame(1, [device, secondDevice], workloads));
  const { $ } = app;
  $("rows").children[1].cells[0].firstChild.click();
  assert.equal($("gpuChoice").hidden, false);
  assert.equal($("gpuSelect").children.length, 2);
  $("gpuSelect").choose(1);
  assert.equal($("name").textContent, job.name);
  assert.equal($("gpuBusy").textContent, "12%");
  assert.match($("host").textContent, /Shared GPU 186%/);
  const ref = $("gpuSelect").value;
  await app.next(gpuFrame(2, [{ ...secondDevice, index: 0, utilization_percent: 77 }, { ...device, index: 1 }], workloads));
  assert.equal($("gpuSelect").children[0].value, ref);
  assert.equal($("gpuSelect").value, ref);
  assert.match($("gpuUtilChart").textContent, /GPU utilization77%/);
  assert.match(paths($("gpuUtilChart"), "usage")[0].attrs.d, /L/);
  assert.match($("host").textContent, /Shared GPU 077%/);
  await app.next(gpuFrame(3, [device], workloads));
  assert.match($("gpuNote").textContent, /absent/);
  assert.match($("gpuUtilChart").textContent, /GPU utilization—/);
  assert.equal($("gpuPower").textContent, "—");
  assert.equal($("gpuSelect").children[0].disabled, true);
  await app.next(gpuFrame(4, [secondDevice], workloads));
  assert.equal($("name").textContent, job.name);
  assert.equal($("gpuPowerLimit").textContent, "115.25 W");
  for (const id of ["gpuUtilChart", "gpuVramChart"]) assert.equal(paths($(id), "usage").length, 2);
});

test("unknown GPU identities, mismatched keys, null metrics and sequence gaps never bridge", async () => {
  const app = await dashboard(gpuFrame(1, []));
  const { $ } = app;
  assert.equal($("gpuData").hidden, true);
  assert.match($("gpuNote").textContent, /unknown/);
  const legacy = { index: 0, name: "Old device", utilization_percent: 12, memory_used_bytes: 10 * MiB };
  for (let i = 2; i <= 3; i++) await app.next(gpuFrame(i, [legacy]));
  assert.match($("gpuNote").textContent, /No unique device identity/);
  assert.equal($("gpuPower").textContent, "—");
  assert.match($("gpuVramChart").textContent, /10 MiBCapacity —/);
  assert.doesNotMatch(paths($("gpuUtilChart"), "usage")[0].attrs.d, /L/);
  await app.next(gpuFrame(4, [device]));
  await app.next(gpuFrame(5, [{ ...device, device_key: "replacement" }]));
  assert.equal(paths($("gpuUtilChart"), "usage").length, 1);
  assert.doesNotMatch(paths($("gpuUtilChart"), "usage")[0].attrs.d, /L/);
  await app.next(gpuFrame(6, [device]));
  await app.next(gpuFrame(7, [{ ...device, utilization_percent: null }]));
  assert.equal(paths($("gpuUtilChart"), "point").length, 0);
  await app.next(gpuFrame(8, [device]));
  assert.equal(paths($("gpuUtilChart"), "usage").length, 3);
  assert.equal(paths($("gpuVramChart"), "usage").length, 2);
  await app.next(gpuFrame(10, [device]));
  assert.equal(paths($("gpuUtilChart"), "usage").length, 4);
  await app.next(gpuFrame(11, [device, { ...device, index: 1 }]));
  assert.match($("gpuNote").textContent, /No unique device identity/);
  assert.equal(paths($("gpuUtilChart"), "usage").length, 1);
  await app.next(gpuFrame(12, [device]));
  assert.equal(paths($("gpuUtilChart"), "usage").length, 5);
  await app.next(gpuFrame(13, []));
  assert.match($("gpuNote").textContent, /No GPU readings/);
  assert.equal($("gpuTemp").textContent, "—");
  await app.next(gpuFrame(14, [device]));
  assert.equal(paths($("gpuUtilChart"), "usage").length, 6);
  for (const path of paths($("gpuUtilChart"), "usage")) assert.doesNotMatch(path.attrs.d, /NaN|Infinity/);
});

test("GPU and workload inspectors pin the same historical sample across polling and simulation", async () => {
  const { $, next } = await dashboard(gpuFrame(1, [device], { sessions: [session(10)] }));
  const atStart = $("sampleTime").textContent;
  const changing = { ...device, temperature_celsius: 55, power_draw_watts: 65.23, memory_utilization_percent: 70,
    utilization_percent: 33, memory_total_bytes: 4000 * MiB, memory_used_bytes: 184 * MiB };
  await next(gpuFrame(2, [changing], { sessions: [session(20)] }));
  $("history").scrub(0);
  assert.equal($("gpuTime").textContent, "Paused · " + atStart);
  assert.equal($("gpuHistory").value, "0");
  $("simulation").click();
  assert.equal($("gpuPanel").hidden, true);
  $("sim-oom").click();
  assert.doesNotMatch($("metrics").textContent, /GPU|VRAM|44 °C/);
  await next(gpuFrame(3, [{ ...changing, power_draw_watts: 99.01 }], { sessions: [session(30)] }));
  $("live").click();
  assert.equal($("gpuPanel").hidden, false);
  assert.equal($("gpuTime").textContent, $("sampleTime").textContent);
  assert.equal($("gpuTemp").textContent, "44 °C");
  assert.equal($("gpuPower").textContent, "19.50 W");
  assert.match($("gpuVramChart").textContent, /Capacity 8,151 MiB/);
  $("gpuHistory").scrub(1);
  assert.equal($("history").value, "1");
  assert.match($("cpuChart").textContent, /20%/);
  assert.equal($("gpuTime").textContent, $("sampleTime").textContent);
  assert.equal($("gpuPower").textContent, "65.23 W");
  assert.equal($("gpuBusy").textContent, "70%");
  assert.match($("gpuVramChart").textContent, /184 MiBCapacity 4,000 MiB/);
  $("gpuLatest").click();
  assert.equal($("gpuPower").textContent, "99.01 W");
  assert.match($("cpuChart").textContent, /30%/);
});

test("GPU names stay literal text in the selector, overview and single-device label", async () => {
  const name = "<img src=x onerror=alert(1)>";
  const hostile = { ...device, name };
  const app = await dashboard(gpuFrame(1, [hostile, secondDevice]));
  const { $ } = app;
  assert.ok($("gpuSelect").children[0].textContent.includes(name));
  assert.ok($("host").textContent.includes(name));
  await app.next(gpuFrame(2, [hostile]));
  assert.ok($("gpuName").textContent.includes(name));
  assert.equal($("gpuName").descendants().length, 1);
  assert.equal($("host").descendants().filter(node => node.tag === "img").length, 0);
});

test("an unkeyed selection only supplies its inspected sample, even after a device disappears", async () => {
  const pair = [device, secondDevice].map(d => ({ ...d, device_key: null }));
  const { $, next } = await dashboard(gpuFrame(1, pair));
  await next(gpuFrame(2, pair));
  $("gpuHistory").scrub(0);
  $("gpuSelect").choose(1);
  assert.match($("host").textContent, /VRAM 1,536 MiB \/ 8,151 MiB/);
  assert.equal($("gpuPowerLimit").textContent, "115.25 W");
  assert.equal(paths($("gpuVramChart"), "usage").length, 1);
  assert.doesNotMatch(paths($("gpuVramChart"), "usage")[0].attrs.d, /L/);
  await next(gpuFrame(3, []));
  assert.equal($("gpuPowerLimit").textContent, "115.25 W");
  $("gpuLatest").click();
  assert.equal($("gpuData").hidden, true);
  assert.equal($("gpuVramChart").textContent, "");
  assert.equal($("gpuPowerLimit").textContent, "—");
});
