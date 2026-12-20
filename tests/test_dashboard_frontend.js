// Run with node --test tests/test_dashboard_frontend.js. No server, sampler or DOM dependency.
"use strict";

const assert = require("node:assert/strict");
const { webcrypto } = require("node:crypto");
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
  scrub(value) {
    this.value = String(value);
    this.listeners.input({ target: this });
  }
  choose(index) {
    this.value = this.children[index].value;
    this.listeners.change({ target: this });
  }
  change(value) {
    if (typeof value === "boolean") this.checked = value;
    else this.value = value;
    this.listeners.change({ target: this });
  }
  descendants() {
    return [this, ...this.children.flatMap(c => c instanceof Element ? c.descendants() : [])];
  }
}

async function dashboard(first, hash = "#token=" + token, stored, testApi = {}) {
  const elements = new Map();
  for (const match of html.matchAll(/<(\w+)[^>]*\sid="([^"]+)"[^>]*>/g)) {
    const el = new Element(match[1]);
    el.hidden = match[0].includes(" hidden");
    elements.set(match[2], el);
  }
  const $ = id => elements.get(id) || elements.get("scenarios").children.find(button => button.id === id);
  const storage = new Map(stored ? [["delta-resource.dashboard.token", stored]] : []);
  const requests = [];
  const limitRequests = [];
  const timers = new Map();
  let id = 0;
  let now = 0;
  let reply = first;
  let plots = 0;
  class Svg extends Element {
    setAttribute(key, value) {
      if (key === "class" && value === "plot") plots++;
      super.setAttribute(key, value);
    }
  }
  const location = { pathname: "/", hash };
  function schedule(cb, repeat) { timers.set(++id, { cb, repeat }); return id; }
  const context = {
    URLSearchParams, AbortController, location, crypto: testApi.crypto ?? webcrypto,
    window: new Element("window"),
    document: Object.assign(new Element("document"), {
      body: new Element("body"), getElementById: $,
      createElement: tag => Object.assign(new Element(tag), { ownerDocument: context.document }),
      createElementNS: (_, tag) => new Svg(tag)
    }),
    history: { replaceState: (_, __, url) => { location.replaced = url; location.hash = ""; } },
    sessionStorage: {
      getItem: key => storage.get(key), setItem: (key, value) => storage.set(key, value),
      removeItem: key => storage.delete(key)
    },
    performance: { now: () => now },
    setTimeout: cb => schedule(cb, false), clearTimeout: id => timers.delete(id),
    setInterval: cb => schedule(cb, true), clearInterval: id => timers.delete(id),
    fetch: async (url, options) => {
      if (url.startsWith("/api/limit-tests")) {
        limitRequests.push({ url, options, hash: location.hash });
        const result = await (testApi.respond?.(url, options) ?? 404);
        if (result instanceof Error) throw result;
        const status = typeof result === "number" ? result : result.http ?? 200;
        return { status, ok: status >= 200 && status < 300, json: async () => result.payload ?? result };
      }
      requests.push({ url, options, hash: location.hash });
      if (reply instanceof Error) throw reply;
      const status = typeof reply === "number" ? reply : 200;
      return { status, ok: status === 200, json: async () => reply };
    }
  };
  for (const el of elements.values()) el.ownerDocument = context.document;
  script.runInNewContext(context);
  await flush();
  return {
    $, location, requests, limitRequests, storage, plotCount: () => plots,
    visibility(hidden) {
      context.document.hidden = hidden;
      context.document.listeners.visibilitychange();
    },
    text: () => Array.from(elements.values()).map(el => el.textContent).join(" "),
    tick(ms = 1000) {
      now += ms;
      for (const { cb, repeat } of timers.values()) if (repeat) cb();
    },
    async next(data) {
      reply = data;
      const pending = [...timers].filter(([, timer]) => !timer.repeat && timer.cb.name === "poll");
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
function orcaFrame(sequence, observation, source = {}, changes = {}) {
  const first = 1 + 3 * (observation - 1);
  return frame(sequence, {
    session_sampling: {
      sequence: observation, timestamp_utc: observation ? frame(first).timestamp_utc : null,
      status: "ok", interval_seconds: 6, age_seconds: observation ? Math.max(0, sequence - first) * 2 : null,
      warnings: [], ...source
    },
    sessions: [session(10 * observation)], ...changes
  });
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
const gpuSampling = (sequence, extra = {}) => ({
  sequence, timestamp_utc: frame(sequence).timestamp_utc, interval_seconds: 2,
  status: "ok", age_seconds: 0, consecutive_failures: 0, retry_after_seconds: null, warnings: [], ...extra
});

const pendingGpu = { in_flight: true, probe_timeout_seconds: 5 };
const firstProbe = gpuSampling(0, {
  ...pendingGpu, timestamp_utc: null, age_seconds: null, status: "waiting"
});

test("a delayed GPU completion is fresh even with an older query start and another probe in progress", async () => {
  const sample = (i, source, devices = []) => orcaFrame(i, 1, {}, {
    gpu_sampling: source, host: { ...wslHost, cpu_percent_all_cores: i, gpu: { devices } }
  });
  const { $, next, plotCount, requests, limitRequests } = await dashboard(sample(1, firstProbe));
  const started = $("sampleTime").textContent;
  assert.match($("gpuSampling").textContent, /GPU · waiting · Probe in progress \(5 s budget\)/);
  assert.doesNotMatch($("gpuSampling").textContent, /age|retry|failure|cached/);
  assert.equal($("gpuTime").textContent, "");
  assert.equal($("gpuData").hidden, true);
  assert.match($("host").lastElementChild.textContent, /Waiting/);
  await next(sample(2, firstProbe));
  assert.match($("gpuNote").textContent, /Waiting for the first/);
  assert.equal(paths($("gpuUtilChart"), "usage").length, 0);
  const completed = gpuSampling(1, { ...pendingGpu, age_seconds: 4.25 });
  const fresh = sample(3, completed, [device, secondDevice]);
  await next(fresh);
  assert.equal($("gpuTime").textContent, "Query started · " + started);
  assert.notEqual($("sampleTime").textContent, started);
  assert.match($("gpuSampling").textContent, /GPU · ok · age 4 s.*Next probe in progress \(5 s budget\)/);
  assert.doesNotMatch($("gpuSampling").textContent, /cached|retry/);
  assert.match($("sessionSampling").textContent, /Orca · ok · cached/);
  assert.match($("gpuUtilChart").textContent, /GPU utilization0%/);
  assert.match($("gpuVramChart").textContent, /VRAM used0 MiB/);
  assert.match($("host").textContent, /Shared GPU 00%/);
  assert.equal($("gpuTemp").textContent, "44 °C");
  assert.equal($("gpuPowerLimit").textContent, "—");
  assert.equal(paths($("gpuUtilChart"), "axis")[0].children[1].textContent, started.slice(-8));
  const count = plotCount();
  await next(fresh);
  assert.equal(plotCount(), count, "re-reading one publication does not redraw it");
  assert.equal($("history").max, "2");
  $("gpuSelect").choose(1);
  assert.match($("gpuUtilChart").textContent, /GPU utilization86%/);
  await next(sample(4, { ...completed, age_seconds: 6.25 }, [device, secondDevice]));
  assert.match($("gpuSampling").textContent, /cached.*age 6 s.*Next probe in progress/);
  assert.match($("host").textContent, /Shared GPU 186%Cached/);
  assert.match($("gpuNote").textContent, /last completed reading.*No new GPU point/);
  assert.equal($("gpuSelect").value, "key/second");
  assert.equal($("gpuPowerLimit").textContent, "115.25 W");
  for (const id of ["gpuUtilChart", "gpuVramChart"]) {
    assert.equal(paths($(id), "chartValue")[0].firstChild.textContent, "—");
    assert.equal(paths($(id), "point").length, 0);
    const lines = paths($(id), "usage");
    assert.equal(lines.length, 1);
    assert.doesNotMatch(lines[0].attrs.d, /L/);
  }
  assert.equal(overallValues($)[0], "4%");
  assert.equal(paths($("overallCpuChart"), "usage")[0].attrs.d.split("L").length, 4);
  $("gpuHistory").scrub(2);
  const pinned = $("gpuSampling").textContent;
  assert.match(pinned, /age at read 4 s.*Next probe in progress at read/);
  assert.match($("gpuUtilChart").textContent, /GPU utilization86%/);
  assert.equal(overallValues($)[0], "3%");
  const recent = gpuSampling(2, { ...pendingGpu, timestamp_utc: frame(3).timestamp_utc, age_seconds: 4.1 });
  await next(sample(5, recent, [{ ...secondDevice, index: 0, utilization_percent: 7 }, device]));
  assert.equal($("gpuSampling").textContent, pinned);
  $("history").scrub(3);
  assert.match($("gpuSampling").textContent, /cached.*age at read 6 s/);
  assert.equal(paths($("gpuUtilChart"), "point").length, 0);
  $("gpuLatest").click();
  assert.equal($("gpuSelect").value, "key/second");
  assert.match($("gpuUtilChart").textContent, /GPU utilization7%/);
  assert.equal(paths($("gpuUtilChart"), "usage").length, 2, "no bridge over the cached frame");
  assert.equal($("gpuHistory").max, "4");
  assert.ok([...requests, ...limitRequests].every(r => !r.options.method));
});

test("a pending retry reports the last failure until a partial zero reading arrives on an overdue frame", async () => {
  const failed = gpuSampling(2, { status: "error", age_seconds: 5.1, consecutive_failures: 1,
    retry_after_seconds: 2, warnings: ["GPU query timed out."], in_flight: false, probe_timeout_seconds: 5 });
  const { $, next, tick } = await dashboard(gpuFrame(2, [device], { gpu_sampling: gpuSampling(1) }));
  await next(gpuFrame(5, [], { gpu_sampling: failed }));
  assert.match($("gpuSampling").textContent, /1 failure · retry in 2 s/);
  assert.doesNotMatch($("gpuSampling").textContent, /in progress/);
  const retry = { ...failed, ...pendingGpu, age_seconds: 8, retry_after_seconds: 0 };
  await next(gpuFrame(6, [secondDevice], { gpu_sampling: retry }));
  tick(1000);
  assert.match($("gpuSampling").textContent, /error.*age 9 s.*1 failure · Retry in progress \(5 s budget\).*timed out/);
  assert.doesNotMatch($("gpuSampling").textContent, /retry due|retry in \d/);
  assert.doesNotMatch($("host").textContent, /86%|Other GPU/);
  assert.equal($("gpuTemp").textContent, "—");
  assert.equal(paths($("gpuUtilChart"), "point").length, 0);
  const source = gpuSampling(3, { ...pendingGpu, timestamp_utc: frame(6).timestamp_utc,
    status: "partial", age_seconds: 7.5, warnings: ["Optional sensor unavailable."] });
  const overdue = gpuFrame(7, [device], {
    gpu_sampling: source, sampling: { status: "error", age_seconds: 5.5, warnings: ["Sampler overdue."] }
  });
  await next(overdue);
  assert.match($("status").textContent, /Sampler error/);
  assert.match($("gpuSampling").textContent, /GPU · partial.*stale.*age 7 s.*Next probe in progress/);
  assert.doesNotMatch($("gpuSampling").textContent, /cached|retry|failure|timed out/i);
  assert.match($("gpuUtilChart").textContent, /GPU utilization0%/);
  assert.equal(paths($("gpuUtilChart"), "usage").length, 2);
  $("overallHistory").scrub(2);
  assert.match($("gpuSampling").textContent, /age at read 8 s.*Retry in progress at read/);
  assert.equal($("gpuPower").textContent, "—");
  $("latest").click();
  assert.equal($("gpuPower").textContent, "19.50 W");
  assert.equal(paths($("gpuVramChart"), "usage").length, 2);
});

test("distinct delayed GPU results plot once each, preserving per-field gaps, source gaps and reset", async () => {
  const sample = (n, seq, start, utilization = 0) => gpuFrame(n, [{ ...device, utilization_percent: utilization }], {
    gpu_sampling: gpuSampling(seq, { timestamp_utc: frame(start).timestamp_utc, age_seconds: 2 * (n - start) })
  });
  const { $, next } = await dashboard(sample(10, 1, 8));
  await next(sample(11, 2, 9, 50));
  assert.doesNotMatch($("gpuSampling").textContent, /cached|progress|budget/);
  const segments = id => paths($(id), "usage").map(item => item.attrs.d.split("L").length);
  assert.deepEqual(segments("gpuUtilChart"), [2]);
  await next(sample(12, 3, 10, null));
  assert.equal(paths($("gpuUtilChart"), "point").length, 0);
  await next(sample(13, 4, 11));
  assert.deepEqual(segments("gpuUtilChart"), [2, 1]);
  assert.deepEqual(segments("gpuVramChart"), [4]);
  await next(sample(14, 6, 13));
  assert.deepEqual(segments("gpuVramChart"), [4, 1]);
  await next(sample(15, 6, 13));
  assert.deepEqual(segments("gpuVramChart"), [4, 1]);
  assert.equal(paths($("gpuVramChart"), "point").length, 0);
  $("freeze").click();
  await next(sample(2, 1, 1));
  assert.equal($("paused").hidden, true);
  assert.equal($("gpuHistory").max, "0");
  assert.deepEqual(segments("gpuUtilChart"), [1]);
  assert.match($("gpuUtilChart").textContent, /GPU utilization0%/);
});

test("hidden and collapsed GPU views keep a late completion and the pending state at each inspected frame", async () => {
  const { $, next, plotCount, visibility } = await dashboard(gpuFrame(1, [], { gpu_sampling: firstProbe }));
  $("gpuToggle").click();
  visibility(true);
  const before = plotCount();
  const source = gpuSampling(1, { ...pendingGpu, age_seconds: 2.2 });
  await next(gpuFrame(2, [device], { gpu_sampling: source }));
  await next(gpuFrame(3, [device], { gpu_sampling: { ...source, age_seconds: 4.2 } }));
  assert.equal(plotCount(), before);
  visibility(false);
  assert.equal(plotCount(), before + 3, "only the overall plots while GPU is collapsed");
  assert.match($("gpuSampling").textContent, /cached.*Next probe in progress/);
  assert.equal($("gpuHistory").max, "2");
  $("gpuToggle").click();
  assert.equal(paths($("gpuUtilChart"), "usage").length, 1);
  assert.equal(paths($("gpuUtilChart"), "point").length, 0);
  $("gpuHistory").scrub(1);
  assert.equal(paths($("gpuUtilChart"), "point").length, 1);
  assert.match($("gpuSampling").textContent, /age at read 2 s.*in progress at read/);
  $("simulation").click();
  await next(gpuFrame(4, [{ ...device, utilization_percent: 31 }], {
    gpu_sampling: gpuSampling(2, { timestamp_utc: frame(2).timestamp_utc, age_seconds: 4.3,
      in_flight: false, probe_timeout_seconds: 5 })
  }));
  $("live").click();
  assert.match($("gpuUtilChart").textContent, /GPU utilization0%/);
  assert.equal($("overallHistory").value, "1");
  $("gpuLatest").click();
  assert.match($("gpuUtilChart").textContent, /GPU utilization31%/);
  assert.doesNotMatch($("gpuSampling").textContent, /progress|budget|cached/);
  assert.equal(paths($("gpuUtilChart"), "usage").length, 2);
});

test("GPU cooldown keeps real attempt time and empty points while host readings advance", async () => {
  const sample = (sequence, source) => frame(sequence, {
    gpu_sampling: source, host: { ...wslHost, cpu_percent_all_cores: sequence,
      // Even a stale device accidentally included with a failed attempt cannot supply a point.
      gpu: { devices: [secondDevice] } }
  });
  const app = await dashboard(sample(1, gpuSampling(1)));
  const { $, next, tick } = app;
  assert.match($("gpuSampling").textContent, /GPU · ok.*age 0 s/);
  const failed = { status: "error", consecutive_failures: 1, retry_after_seconds: 2, warnings: ["Timeout"] };
  await next(sample(2, gpuSampling(2, failed)));
  assert.match($("gpuSampling").textContent, /1 failure · retry in 2 s.*Timeout/);
  assert.match($("gpuUtilChart").textContent, /GPU utilization—/);
  assert.equal($("gpuTemp").textContent, "—");
  const second = gpuSampling(3, { ...failed, consecutive_failures: 2, retry_after_seconds: 4 });
  await next(sample(3, second));
  const attempt = $("gpuTime").textContent;
  await next(sample(4, { ...second, age_seconds: 2, retry_after_seconds: 2 }));
  assert.equal($("gpuTime").textContent, attempt);
  assert.match($("gpuSampling").textContent, /age 2 s.*2 consecutive failures · retry in 2 s/);
  tick(1000);
  assert.match($("gpuSampling").textContent, /age 3 s.*retry in 1 s/);
  tick(1000);
  assert.match($("gpuSampling").textContent, /retry due/);
  assert.equal(overallValues($)[0], "4%");
  assert.equal(paths($("gpuUtilChart"), "usage").length, 1);
  assert.doesNotMatch(paths($("gpuUtilChart"), "usage")[0].attrs.d, /L/);
  await next(sample(5, gpuSampling(4, { timestamp_utc: frame(5).timestamp_utc, status: "partial" })));
  assert.match($("gpuSampling").textContent, /GPU · partial/);
  assert.doesNotMatch($("gpuSampling").textContent, /retry|failure/);
  assert.match($("gpuUtilChart").textContent, /GPU utilization86%/);
  assert.equal(paths($("gpuUtilChart"), "usage").length, 2);
  assert.equal(paths($("overallCpuChart"), "usage")[0].attrs.d.split("L").length, 5);
  assert.ok([...app.requests, ...app.limitRequests].every(r => !r.options.method));
});

test("retry countdown remains pinned, collapsed and hidden views stay passive, and recovery resets it", async () => {
  const failed = { status: "unavailable", consecutive_failures: 2, retry_after_seconds: 12 };
  const failedFrame = orcaFrame(4, 2, failed, {
    gpu_sampling: gpuSampling(4, { ...failed, retry_after_seconds: 4, warnings: ["<driver>"] })
  });
  const app = await dashboard(failedFrame);
  const { $, tick, visibility, next, plotCount } = app;
  assert.equal($("gpuSampling").descendants().length, 1);
  $("gpuToggle").click();
  tick(1000);
  assert.match($("gpuSampling").textContent, /retry in 3 s.*<driver>/);
  assert.match($("sessionSampling").textContent, /retry in 11 s/);
  assert.equal($("gpuSampling").hidden, false);
  $("freeze").click();
  const pinned = $("sessionSampling").textContent, gpu = $("gpuSampling").textContent;
  assert.match(pinned, /age at read 0 s.*retry in 12 s at read/);
  assert.match(gpu, /age at read 0 s.*retry in 4 s at read/);
  visibility(true);
  const before = plotCount();
  tick(13000);
  await next(orcaFrame(10, 3, { timestamp_utc: frame(10).timestamp_utc }, {
    gpu_sampling: gpuSampling(5, { timestamp_utc: frame(10).timestamp_utc }), host: { gpu: { devices: [device] } }
  }));
  assert.equal(plotCount(), before);
  visibility(false);
  assert.equal($("gpuSampling").textContent, gpu);
  assert.equal($("sessionSampling").textContent, pinned);
  $("simulation").click();
  $("live").click();
  $("latest").click();
  for (const id of ["sessionSampling", "gpuSampling"]) {
    assert.match($(id).textContent, /· ok/);
    assert.doesNotMatch($(id).textContent, /failure|retry/);
  }
  $("gpuToggle").click();
  assert.match($("gpuUtilChart").textContent, /GPU utilization0%/);
  assert.ok([...app.requests, ...app.limitRequests].every(r => !r.options.method));
});

test("a failed GPU attempt on an unchanged global sequence never relabels an inspected success", async () => {
  const app = await dashboard(gpuFrame(1, [secondDevice], { gpu_sampling: gpuSampling(1) }));
  const { $, next } = app;
  const first = $("gpuTime").textContent;
  await next(gpuFrame(1, [secondDevice], {
    gpu_sampling: gpuSampling(2, { status: "error", consecutive_failures: 1, retry_after_seconds: 2 }),
    sampling: { status: "error", age_seconds: 2 }
  }));
  assert.equal($("history").max, "0");
  assert.match($("gpuSampling").textContent, /error.*retry in 2 s/);
  assert.doesNotMatch($("host").textContent, /86%/);
  assert.equal($("gpuTemp").textContent, "—");
  assert.notEqual($("gpuTime").textContent, first);
  $("freeze").click();
  assert.match($("gpuSampling").textContent, /GPU · ok.*age at read/);
  assert.match($("host").textContent, /86%/);
  await next(gpuFrame(2, [secondDevice], { gpu_sampling: gpuSampling(3) }));
  $("latest").click();
  assert.equal(paths($("gpuUtilChart"), "usage").length, 2);
  assert.ok([...app.requests, ...app.limitRequests].every(r => !r.options.method));
});

test("a fresh GPU measurement survives an overdue base cycle once and keeps its own age", async () => {
  const gpu = gpuSampling(1, { timestamp_utc: frame(3).timestamp_utc, age_seconds: 1.25 });
  const overdue = gpuFrame(1, [device], {
    gpu_sampling: gpu, sampling: { status: "error", age_seconds: 5.25, warnings: ["Sampler overdue."] }
  });
  const { $, next, tick } = await dashboard(overdue);
  assert.match($("status").textContent, /Sampler error/);
  assert.match($("gpuSampling").textContent, /GPU · ok · age 1 s/);
  assert.match($("gpuUtilChart").textContent, /GPU utilization0%/);
  assert.match($("gpuName").textContent, /Example GPU/);
  await next(overdue);
  tick(1000);
  assert.match($("gpuSampling").textContent, /age 2 s/);
  assert.equal($("history").max, "0");
  $("freeze").click();
  assert.match($("gpuSampling").textContent, /age at read 1 s/);
  assert.match($("gpuUtilChart").textContent, /GPU utilization0%/);
  // Even if its timestamp is ahead of the next frame, this is the same attempt.
  await next(gpuFrame(2, [device], { gpu_sampling: gpu }));
  assert.match($("gpuUtilChart").textContent, /GPU utilization0%/);
  $("latest").click();
  assert.match($("gpuSampling").textContent, /cached/);
  assert.match($("gpuUtilChart").textContent, /GPU utilization—/);
  const points = paths($("gpuUtilChart"), "usage");
  assert.equal(points.length, 1);
  assert.doesNotMatch(points[0].attrs.d, /L/);
});

test("GPU display rejects repeated successful rows, breaks on skipped attempts and supports older snapshots", async () => {
  const { $, next } = await dashboard(gpuFrame(1, [device], { gpu_sampling: gpuSampling(1) }));
  await next(gpuFrame(2, [device], { gpu_sampling: gpuSampling(3) }));
  assert.equal(paths($("gpuUtilChart"), "usage").length, 2);
  await next(gpuFrame(3, [device], { gpu_sampling: gpuSampling(3) }));
  assert.match($("gpuUtilChart").textContent, /GPU utilization—/);
  assert.match($("gpuSampling").textContent, /cached/);
  await next(gpuFrame(4, [device], { gpu_sampling: gpuSampling(4, { timestamp_utc: null }) }));
  assert.match($("gpuSampling").textContent, /error/);
  assert.doesNotMatch($("host").textContent, /Shared GPU 00%/);
  await next(gpuFrame(5, [device]));
  assert.equal($("gpuSampling").hidden, true);
  assert.match($("gpuUtilChart").textContent, /GPU utilization0%/);
});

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

test("Orca history follows source attempts while host, GPU and jobs keep the shared two-second cursor", async () => {
  const sample = i => orcaFrame(i, Math.ceil(i / 3), {}, {
    jobs: [job], host: { ...wslHost, cpu_percent_all_cores: i, gpu: { devices: [device] } }
  });
  const { $, next, tick } = await dashboard(sample(1));
  const observationTime = $("overallHistory").attrs["aria-valuetext"].slice(-8);
  await next(sample(2));
  await next(sample(3));
  assert.match($("sessionSampling").textContent, /Orca · ok · cached.*age 4 s.*6 s target/);
  assert.ok($("context").textContent.includes("cached · " + observationTime));
  assert.equal(paths($("cpuChart"), "axis")[0].textContent, "First sample" + observationTime);
  assert.doesNotMatch(paths($("cpuChart"), "usage")[0].attrs.d, /L/);
  tick(2000);
  assert.match($("sessionSampling").textContent, /age 6 s/);
  await next(sample(4));
  const end = $("gpuHistory").attrs["aria-valuetext"].slice(-8);
  await next(sample(5));
  assert.equal($("history").max, "4");
  assert.equal(paths($("cpuChart"), "axis")[0].textContent, observationTime + end);
  assert.equal(paths($("cpuChart"), "usage")[0].attrs.d.split("L").length, 2);
  assert.match($("cpuChart").textContent, /20%/);
  $("overallHistory").scrub(2);
  assert.equal(paths($("cpuChart"), "cursor")[0].attrs.d, "M2 0V122");
  assert.match($("cpuChart").textContent, /10%/);
  assert.equal(overallValues($)[0], "3%");
  for (const id of ["gpuUtilChart", "overallCpuChart"]) {
    assert.equal(paths($(id), "usage")[0].attrs.d.split("L").length, 5);
    assert.equal(paths($(id), "cursor")[0].attrs.d, "M200 0V122");
  }
  const frozen = $("sessionSampling").textContent;
  assert.match(frozen, /cached.*age at read 4 s/);
  tick(2000);
  await next(sample(6));
  assert.equal($("sessionSampling").textContent, frozen);
  $("jobs").click();
  assert.equal(paths($("cpuChart"), "usage")[0].attrs.d.split("L").length, 5);
  $("sessions").click();
  $("gpuHistory").scrub(3);
  assert.equal(paths($("cpuChart"), "cursor")[0].attrs.d, "M398 0V122");
  assert.doesNotMatch($("sessionSampling").textContent, /cached/);
  $("latest").click();
  assert.equal($("history").max, "5");
  assert.match($("sessionSampling").textContent, /cached.*age 4 s/);
});

test("Orca age and warnings survive cached ticks and distinguish stale, unavailable, disabled and legacy data", async () => {
  const { $, next, tick } = await dashboard(orcaFrame(0, 0, { status: "waiting" }, {
    timestamp_utc: null, sampling: { status: "waiting", age_seconds: null }
  }));
  const note = $("sessionSampling");
  assert.equal(note.textContent, "Orca · waiting");
  await next(orcaFrame(1, 0, { status: "disabled" }));
  assert.equal(note.textContent, "Orca · disabled");
  assert.equal($("sessionCount").textContent, "0");
  const partial = { status: "partial", warnings: ["<partial>"] };
  await next(orcaFrame(2, 1, partial));
  assert.match(note.textContent, /partial.*cached.*age 2 s.*<partial>/);
  assert.equal(note.descendants().length, 1);
  tick(13000);
  await next(orcaFrame(2, 1, partial));
  assert.match(note.textContent, /stale.*age 15 s/);
  await next(orcaFrame(3, 1, partial));
  assert.match(note.textContent, /stale.*age 15 s.*<partial>/);
  await next(orcaFrame(4, 2, { status: "unavailable", warnings: ["Missing CLI."] }));
  assert.equal($("sessionCount").textContent, "0");
  assert.equal($("charts").hidden, true);
  assert.match(note.textContent, /unavailable.*Missing CLI/);
  await next(orcaFrame(7, 3, { age_seconds: null }));
  assert.match(note.textContent, /age unknown/);
  assert.equal(paths($("memoryChart"), "usage").length, 2);
  await next(orcaFrame(8, 4, { timestamp_utc: null }));
  assert.match(note.textContent, /error/);
  assert.equal($("sessionCount").textContent, "0");
  await next(frame(1, { sessions: [session(75)] }));
  await next(frame(2, { sessions: [session(0)] }));
  assert.equal(note.hidden, true);
  assert.match(paths($("cpuChart"), "usage")[0].attrs.d, /L/);
  assert.match($("cpuChart").textContent, /one core0%/);
});

test("Orca outages without a fresh global frame are visible, split trends and preserve the inspected frame", async () => {
  const { $, next } = await dashboard(orcaFrame(1, 1));
  await next(orcaFrame(2, 1));
  const failed = orcaFrame(2, 2, { status: "error", warnings: ["Source failed."] },
    { sampling: { status: "error", age_seconds: 4 } });
  await next(failed);
  assert.equal($("history").max, "1");
  assert.match($("sessionSampling").textContent, /error.*Source failed/);
  assert.equal($("sessionCount").textContent, "0");
  assert.equal($("cpuChart").textContent, "");
  $("freeze").click();
  assert.match($("sessionSampling").textContent, /ok.*cached/);
  assert.match($("cpuChart").textContent, /10%/);
  await next(failed);
  await next(orcaFrame(3, 3, {}, { timestamp_utc: frame(7).timestamp_utc }));
  assert.match($("cpuChart").textContent, /10%/);
  $("latest").click();
  assert.match($("cpuChart").textContent, /30%/);
  assert.equal(paths($("memoryChart"), "usage").length, 2);
  await next(orcaFrame(4, 4, {}, { timestamp_utc: frame(10).timestamp_utc }));
  assert.match(paths($("memoryChart"), "usage")[1].attrs.d, /L/);
  await next(orcaFrame(1, 1));
  assert.equal($("history").max, "0");
  assert.equal(paths($("memoryChart"), "usage").length, 1);
});

test("source gaps use the Orca interval and identity even when the host skips ticks", async () => {
  const { $, next } = await dashboard(orcaFrame(1, 1));
  const lines = () => paths($("memoryChart"), "usage").map(line => line.attrs.d);
  await next(orcaFrame(5, 2, { timestamp_utc: frame(5).timestamp_utc }));
  assert.match(lines()[0], /L/, "eight seconds is within three Orca intervals");
  await next(orcaFrame(10, 4));
  assert.equal(lines().length, 2, "missed Orca attempt");
  await next(orcaFrame(20, 5, { timestamp_utc: frame(20).timestamp_utc }));
  assert.equal(lines().length, 3, "long Orca outage");
  for (const [i, key] of [[6, "B"], [7, null], [8, "  "], [9, "  "]]) {
    const seq = 20 + (i - 5) * 3;
    await next(orcaFrame(seq, i, { timestamp_utc: frame(seq).timestamp_utc }, { sessions: [session(0, key)] }));
    assert.equal(lines().length, 1);
    assert.doesNotMatch(lines()[0], /L/);
  }
});

test("a duplicate global failure during a cached Orca interval survives the next cached tick", async () => {
  for (const status of ["ok", "error"]) {
    const { $, next } = await dashboard(orcaFrame(1, 1));
    await next(orcaFrame(1, 1, { age_seconds: 2 }, { sampling: { status, age_seconds: 2 } }));
    await next(orcaFrame(2, 1));
    await next(orcaFrame(3, 1));
    await next(orcaFrame(4, 2));
    const lines = paths($("cpuChart"), "usage");
    assert.equal(lines.length, status === "error" ? 2 : 1);
    assert.equal(lines[0].attrs.d.includes("L"), status === "ok");
    assert.equal($("history").max, "3");
  }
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

function processRow(pid, name, metrics = {}, other = {}) {
  return {
    id: "process:" + pid, pid, ppid: 7, uid: 1000, name, control_mode: "observe_only",
    instance_key: pid.toString(16).padStart(64, "0"),
    recognition_status: "none", recognition_source: null, agent_label: null,
    metrics: {
      cpu_percent_one_core: null, cpu_percent_machine: null, memory_bytes: 32 * MiB, tasks: 3,
      read_bytes_per_second: null, write_bytes_per_second: null, processes: 1, ...metrics
    },
    coverage: [], ...other
  };
}
function processFrame(sequence, processes, discovery = {}, extra = {}) {
  return frame(sequence, {
    processes, process_discovery: {
      mode: "process", scope: "user", status: "ok", total_seen: processes.length,
      sampled: processes.length, returned: processes.length, truncated: false, coverage: [], ...discovery
    }, ...extra
  });
}
const ordinary = processRow(407, "sync worker", { cpu_percent_one_core: 180, cpu_percent_machine: 22.5,
  memory_bytes: 12 * MiB, read_bytes_per_second: 0, write_bytes_per_second: 1.5 * MiB });
const builtin = processRow(113, "codex", { cpu_percent_one_core: 20, memory_bytes: 64 * MiB,
  read_bytes_per_second: 2048, write_bytes_per_second: 0 },
{ recognition_status: "matched", recognition_source: "builtin", agent_label: "Codex" });
const custom = processRow(88, "python3", { cpu_percent_one_core: 60, memory_bytes: 32 * MiB,
  read_bytes_per_second: 8192, write_bytes_per_second: 512 },
{ recognition_status: "matched", recognition_source: "custom", agent_label: "Notebook assistant" });
const ambiguous = processRow(2, "wrapper", { memory_bytes: null },
  { recognition_status: "ambiguous", agent_label: "Ignored", coverage: ["Several rules matched."] });
const sampleProcesses = [ambiguous, custom, ordinary, builtin];
const names = $ => $("rows").children.map(tr => tr.cells[0].firstChild.firstChild.firstChild.textContent);

test("a repeated sampler error splits RSS across a short outage but a healthy duplicate does not", async () => {
  const first = processFrame(1, [ordinary]);
  const recovered = processRow(ordinary.pid, ordinary.name, { memory_bytes: 24 * MiB });
  // Four seconds between consecutive sequences is below the three-interval time heuristic.
  const second = processFrame(2, [recovered], {}, { timestamp_utc: frame(3).timestamp_utc });
  for (const status of ["error", "ok"]) {
    const { $, tick, next } = await dashboard(first);
    tick(2000);
    await next({ ...first, sampling: { status, age_seconds: 2 } });
    assert.match($("status").textContent, status === "error" ? /Sampler error/ : /Connected/);
    assert.equal($("history").max, "0");
    assert.match($("memoryChart").textContent, /Sampled RSS12 MiB/);
    tick(2000);
    await next(second);
    assert.equal($("history").max, "1");
    assert.match($("status").textContent, /Connected/);
    assert.match($("memoryChart").textContent, /Sampled RSS24 MiB/);
    for (const id of ["cpuChart", "readChart", "writeChart"]) {
      assert.equal(paths($(id), "point").length, 0, id);
    }
    const lines = paths($("memoryChart"), "usage");
    if (status === "error") {
      assert.equal(lines.length, 2, "RSS must break even though the process identity is unchanged");
      for (const line of lines) assert.doesNotMatch(line.attrs.d, /L/);
      assert.equal(paths($("memoryChart"), "area").length, 0);
    } else {
      assert.equal(lines.length, 1);
      assert.match(lines[0].attrs.d, /L/);
    }
  }
});

test("opening on a retained error sample breaks only the first interval after it", async () => {
  const first = processFrame(1, [ordinary, builtin]);
  const { $, next } = await dashboard({ ...first, sampling: { status: "error", age_seconds: 2 } });
  $("rows").children[1].cells[0].firstChild.click();
  await next(processFrame(2, [builtin, ordinary]));
  assert.equal($("name").textContent, builtin.name);
  await next(processFrame(3, [builtin, ordinary]));
  for (const id of ["memoryChart", "cpuChart", "readChart", "writeChart"]) {
    const lines = paths($(id), "usage");
    assert.equal(lines.length, 2, id);
    assert.doesNotMatch(lines[0].attrs.d, /L/);
    assert.match(lines[1].attrs.d, /L/);
  }
});

test("one sampler outage survives pause and duplicate polls across GPU, job and session charts", async () => {
  const sample = i => gpuFrame(i, [device, secondDevice], { sessions: [session(10 * i)], jobs: [job] });
  const failed = i => ({ ...sample(i), sampling: { status: "error", age_seconds: 2 } });
  const { $, next } = await dashboard(sample(1));
  await next(sample(2));
  $("gpuSelect").choose(1);
  $("rows").children[1].cells[0].firstChild.click();
  $("freeze").click();
  const pinned = $("sampleTime").textContent;
  await next(failed(2));
  await next(failed(2));
  await next(sample(2));
  await next(sample(3));
  await next(sample(4));
  assert.equal($("sampleTime").textContent, pinned);
  assert.equal($("history").max, "1");
  assert.match(paths($("memoryChart"), "usage")[0].attrs.d, /L/);
  $("latest").click();
  assert.equal($("history").max, "3");
  assert.equal($("name").textContent, job.name);
  assert.match($("gpuUtilChart").textContent, /86%/);
  function checkSplit(id, kind = "usage") {
    const lines = paths($(id), kind);
    assert.equal(lines.length, 2, id);
    for (const line of lines) assert.equal(line.attrs.d.split("L").length, 2, id);
  }
  for (const id of ["gpuUtilChart", "gpuVramChart", "cpuChart", "memoryChart"]) checkSplit(id);
  checkSplit("cpuChart", "limit");
  $("sessions").click();
  checkSplit("cpuChart");
  checkSplit("memoryChart");
  $("history").scrub(1);
  assert.match($("cpuChart").textContent, /20%/);
  checkSplit("cpuChart");
  await next(failed(4));
  await next(sample(1));
  assert.equal($("history").max, "0");
  assert.equal($("paused").hidden, true);
  await next(sample(2));
  assert.equal(paths($("cpuChart"), "usage").length, 1);
  assert.match(paths($("cpuChart"), "usage")[0].attrs.d, /L/);
});

test("WSL Resource Monitor works without Orca and keeps individual processes read-only", async () => {
  assert.match(html, /<title>WSL Resource Monitor<\/title>/);
  assert.doesNotMatch(html, /Delta/);
  const forged = { ...ordinary, limits_source: "live_kernel", control_mode: "controlled",
    limits: { cpu_percent_one_core: 10, memory_bytes: MiB }, argv: "secret-argument", environment: "secret-value" };
  const app = await dashboard(processFrame(1, [forged]));
  const { $ } = app;
  assert.equal($("processes").attrs["aria-pressed"], "true");
  assert.equal($("all").hidden, true);
  assert.match($("processScope").textContent, /Current Linux user.*1 seen.*1 sampled.*1 returned/);
  assert.equal($("control").textContent, "Observe only");
  assert.match($("context").textContent, /PID 407.*Individual Linux process.*No agent rule/);
  assert.match($("metrics").textContent, /PID407Threads3Parent PID7User ID1000/);
  assert.match($("cpuChart").textContent, /180%22.5% of machine/);
  assert.match($("memoryChart").textContent, /Sampled RSS12 MiB/);
  assert.match($("readChart").textContent, /Storage read0 B\/s/);
  assert.match($("writeChart").textContent, /Storage write1.5 MiB\/s/);
  for (const id of ["cpuChart", "memoryChart", "readChart", "writeChart"]) {
    assert.equal(paths($(id), "limit").length, 0);
  }
  assert.doesNotMatch(app.text(), /secret-argument|secret-value/);
  assert.match($("scopeNote").textContent, /Storage I\/O rates can differ/);
  assert.match($("scopeNote").textContent, /parent waits for a child.*may include I\/O already shown in the child/);
  assert.match($("ids").textContent, /CPU, RSS and thread count describe this process/);
  assert.match($("ids").textContent, /does not sum child processes recursively/);
  assert.doesNotMatch(app.text(), /measurements exclude children/i);
  $("sessions").click();
  assert.match($("noRows").textContent, /Orca discovery is off/);
  assert.equal($("readChart").hidden, true);
  assert.equal(app.requests.length, 1, "controls do not request another probe");
});

test("numeric sorting keeps nulls last in either direction and preserves the selected identity", async () => {
  const { $ } = await dashboard(processFrame(1, sampleProcesses));
  assert.deepEqual(names($), ["sync worker", "python3", "codex", "wrapper"]);
  $("processSort").change("memory_bytes");
  assert.deepEqual(names($), ["codex", "python3", "sync worker", "wrapper"]);
  $("processSort").change("read_bytes_per_second");
  assert.deepEqual(names($), ["python3", "codex", "sync worker", "wrapper"]);
  $("processSort").change("write_bytes_per_second");
  assert.deepEqual(names($), ["sync worker", "python3", "codex", "wrapper"]);
  $("processOrder").click();
  assert.deepEqual(names($), ["codex", "python3", "sync worker", "wrapper"]);
  assert.equal($("rows").children[2].cells[0].firstChild.attrs["aria-pressed"], "true");
  assert.equal($("name").textContent, "sync worker");
  $("processSort").change("cpu_percent_one_core");
  assert.deepEqual(names($), ["codex", "python3", "sync worker", "wrapper"]);
});

test("agent filter accepts built-in and custom matches only, with exact PID and plain substring search", async () => {
  const unknown = processRow(88_001, "service", {}, { recognition_status: "unavailable", agent_label: "Ignored" });
  const { $ } = await dashboard(processFrame(1, [...sampleProcesses, unknown]));
  $("processSearch").scrub("88");
  assert.deepEqual(names($), ["python3"]);
  assert.match($("context").textContent, /Agent candidate · Notebook assistant.*Custom rule/);
  $("processSearch").scrub("  ASSISTANT  ");
  assert.deepEqual(names($), ["python3"]);
  $("processSearch").scrub("SYNC");
  assert.deepEqual(names($), ["sync worker"]);
  $("processSearch").scrub("wrapper");
  assert.match($("context").textContent, /Ambiguous/);
  assert.match($("coverage").textContent, /Several rules matched/);
  $("processSearch").scrub("");
  $("agentsOnly").change(true);
  assert.deepEqual(names($), ["python3", "codex"]);
  $("rows").children[1].cells[0].firstChild.click();
  assert.match($("context").textContent, /Built-in rule/);
  $("agentsOnly").change(false);
  assert.equal($("name").textContent, "codex", "keep the selected instance when it still matches");
  $("processSearch").scrub(".*");
  assert.deepEqual(names($), []);
  assert.match($("noRows").textContent, /No matches/);
  assert.equal($("selection").hidden, true);
});

test("a reused PID stays separate through disappearance, reordering, explicit reselection and scrubbing", async () => {
  const app = await dashboard(processFrame(1, [ordinary, builtin]));
  const { $ } = app;
  $("rows").children[1].cells[0].firstChild.click();
  const busy = { ...builtin, metrics: { ...builtin.metrics, cpu_percent_one_core: 210 } };
  await app.next(processFrame(2, [busy, ordinary]));
  assert.equal($("name").textContent, "codex");
  assert.match(paths($("cpuChart"), "usage")[0].attrs.d, /L/);
  await app.next(processFrame(3, [ordinary]));
  assert.match($("noSelection").textContent, /PID 113 absent/);
  assert.equal($("metrics").textContent, "");
  await app.next(processFrame(4, [builtin, ordinary]));
  assert.equal(paths($("cpuChart"), "usage").length, 2);
  const reused = processRow(113, "other", { cpu_percent_one_core: 42 }, { instance_key: "a".repeat(64) });
  await app.next(processFrame(5, [reused]));
  assert.match($("noSelection").textContent, /PID 113 has a different/);
  assert.equal($("cpuChart").textContent, "");
  $("rows").children[0].cells[0].firstChild.click();
  assert.equal($("name").textContent, "other");
  assert.match($("coverage").textContent, /identity changed for this PID/);
  const pathsAfter = paths($("cpuChart"), "usage");
  assert.equal(pathsAfter.length, 1);
  assert.doesNotMatch(pathsAfter[0].attrs.d, /L/);
  $("history").scrub(1);
  assert.equal($("selection").hidden, true);
  assert.match($("noSelection").textContent, /different/);
  $("rows").children[0].cells[0].firstChild.click();
  assert.equal($("name").textContent, "codex");
  $("latest").click();
  assert.equal($("selection").hidden, true);
});

test("an identity key change alone does not prove PID reuse", async () => {
  const { $, next } = await dashboard(processFrame(1, [ordinary]));
  await next(processFrame(2, [{ ...ordinary, instance_key: "b".repeat(64) }]));
  assert.match($("noSelection").textContent, /different or unverified identity/);
  $("rows").children[0].cells[0].firstChild.click();
  assert.match($("coverage").textContent, /identity changed for this PID/);
  assert.doesNotMatch($("coverage").textContent, /PID (?:was )?reused/i);
  assert.doesNotMatch(paths($("readChart"), "usage")[0].attrs.d, /L/);
});

test("baseline, reset, skipped and unkeyed readings leave holes instead of zero-valued rates", async () => {
  const unavailable = processRow(407, ordinary.name, {}, { coverage: ["No comparable counters."] });
  const app = await dashboard(processFrame(1, [unavailable]));
  const { $ } = app;
  assert.match($("readChart").textContent, /Storage read—/);
  assert.match($("cpuChart").textContent, /No readings/);
  assert.match($("coverage").textContent, /No comparable counters/);
  for (const [i, row] of [[2, ordinary], [3, unavailable], [4, ordinary], [6, ordinary]]) {
    await app.next(processFrame(i, [row]));
  }
  for (const id of ["cpuChart", "readChart", "writeChart"]) {
    const series = paths($(id), "usage");
    assert.equal(series.length, 3);
    for (const line of series) assert.doesNotMatch(line.attrs.d, /NaN|Infinity|L/);
  }
  await app.next(processFrame(7, [{ ...ordinary, instance_key: null }]));
  assert.equal($("selection").hidden, true);
  $("rows").children[0].cells[0].firstChild.click();
  assert.match($("coverage").textContent, /Unverified instance/);
  assert.equal(paths($("cpuChart"), "usage").length, 1);
});

test("process coverage, pagination and search span only the bounded snapshot", async () => {
  const rows = Array.from({ length: 520 }, (_, i) =>
    processRow(i + 1, "task-" + (i + 1), { cpu_percent_one_core: i }));
  const coverage = { scope: "all-readable", status: "partial", total_seen: 4300, sampled: 4096,
    truncated: true, returned: 512, coverage: ["Complete census unavailable."] };
  const { $ } = await dashboard(processFrame(1, rows, coverage));
  assert.match($("processScope").textContent, /All readable Linux processes.*4,300 seen.*4,096 sampled.*512 returned/);
  assert.match($("processNotice").textContent, /Partial coverage.*Truncated.*Complete census unavailable/);
  assert.equal($("processCount").textContent, "512");
  assert.match($("processResults").textContent, /1–25 of 512/);
  assert.equal(names($).length, 25);
  assert.equal(names($)[0], "task-512");
  assert.equal($("processPrev").disabled, true);
  $("processNext").click();
  assert.equal(names($)[0], "task-487");
  assert.equal($("name").textContent, "task-512");
  assert.equal($("locateProcess").hidden, false);
  $("locateProcess").click();
  assert.equal(names($)[0], "task-512");
  for (let i = 0; i < 20; i++) $("processNext").click();
  assert.equal(names($).length, 12);
  assert.equal($("processNext").disabled, true);
  $("processPrev").click();
  assert.equal(names($).length, 25);
  $("processSearch").scrub("1");
  assert.deepEqual(names($), ["task-1"]);
  $("processSearch").scrub("520");
  assert.deepEqual(names($), []);
});

test("unavailable, empty, disabled and duplicate process observations cannot imply a complete list", async () => {
  const app = await dashboard(processFrame(1, [], { status: "unavailable", sampled: null, total_seen: null }));
  const { $ } = app;
  assert.match($("processNotice").textContent, /unavailable/);
  assert.match($("processScope").textContent, /— seen.*— sampled/);
  assert.equal($("processCount").textContent, "—");
  await app.next(processFrame(2, []));
  assert.match($("noRows").textContent, /No processes returned/);
  await app.next(processFrame(3, [ordinary, ordinary]));
  assert.match($("processNotice").textContent, /Duplicate PIDs omitted/);
  assert.equal($("rows").children.length, 0);
  await app.next(processFrame(4, [], { status: "disabled", mode: "orca" },
    { sessions: [session(10)], jobs: [job] }));
  assert.equal($("processes").hidden, true);
  assert.equal($("all").hidden, false);
  assert.equal($("rows").children.length, 2);
  assert.equal($("name").textContent, "codex 1234");
  assert.match($("scopeNote").textContent, /Process discovery is off/);
});

test("process fields are plain text and injected metadata never becomes a control or metric", async () => {
  const name = "<script>alert('x')</script>";
  const label = "<a href='/stop'>Stop</a>";
  const note = "<img src=x onerror=alert(1)>";
  const unexpected = { ...builtin, name, agent_label: label, coverage: [note],
    cmdline: "private-args", cwd: "/private-cwd", environment: "private-token", exe: "private-exe",
    metrics: { ...builtin.metrics, gpu_memory_bytes: 99 * MiB, oom_kills: 5, cpu_usage_seconds: 9876543 } };
  const app = await dashboard(processFrame(1, [unexpected], { coverage: [note] }));
  const { $ } = app;
  assert.equal($("name").textContent, name);
  assert.ok($("rows").textContent.includes(label));
  assert.ok($("context").textContent.includes(label));
  assert.equal($("coverage").textContent, note);
  assert.equal($("processNotice").textContent, note);
  assert.doesNotMatch(app.text(), /private-|9,876,543|99 MiB|OOM kills/);
  for (const id of ["name", "rows", "context", "coverage", "processNotice"]) {
    assert.ok($(id).descendants().every(node => !["a", "img", "script"].includes(node.tag)));
  }
});

test("process scope and its pinned sample survive Orca, job, GPU and simulation interactions", async () => {
  const combined = (sequence, watts, read) => processFrame(sequence, [
    ordinary, { ...builtin, metrics: { ...builtin.metrics, read_bytes_per_second: read } }
  ], { mode: "auto" }, {
    sessions: [session(12)], jobs: [job], host: { gpu: { devices: [{ ...device, power_draw_watts: watts }] } }
  });
  const app = await dashboard(combined(1, 10, 7));
  const { $ } = app;
  assert.equal($("rows").children.length, 2, "no Orca or job rows added to process results");
  $("agentsOnly").change(true);
  $("sessions").click();
  assert.equal($("processTools").hidden, true);
  assert.equal($("name").textContent, "codex 1234");
  assert.equal($("readChart").textContent, "");
  $("jobs").click();
  assert.equal($("name").textContent, job.name);
  assert.equal(paths($("cpuChart"), "limit").length, 1);
  $("processes").click();
  assert.equal($("name").textContent, "codex");
  assert.equal(paths($("cpuChart"), "limit").length, 0);
  await app.next(combined(2, 12, 15));
  $("gpuHistory").scrub(0);
  assert.match($("readChart").textContent, /Storage read7 B\/s/);
  assert.equal($("gpuPower").textContent, "10.00 W");
  $("simulation").click();
  assert.equal($("workloads").hidden, true);
  assert.equal($("readChart").hidden, true);
  await app.next(combined(3, 13, 22));
  $("live").click();
  assert.equal($("name").textContent, "codex");
  assert.equal($("gpuTime").textContent, $("sampleTime").textContent);
  assert.match($("readChart").textContent, /Storage read7 B\/s/);
  $("latest").click();
  assert.match($("readChart").textContent, /Storage read22 B\/s/);
  assert.equal($("gpuPower").textContent, "13.00 W");
  assert.equal(app.requests.length, 3);
  assert.ok(app.requests.every(r => r.url === "/api/snapshot" && (r.options.method || "GET") === "GET"));
});

test("generic process history uses the same 180 slots and discards old identities on server reset", async () => {
  const sample = i => processFrame(i, [processRow(19, "worker", { read_bytes_per_second: i })]);
  const { $, next } = await dashboard(sample(1));
  $("freeze").click();
  for (let i = 2; i <= 185; i++) await next(sample(i));
  assert.match($("readChart").textContent, /Storage read1 B/);
  $("latest").click();
  assert.equal($("history").max, "179");
  assert.equal(paths($("readChart"), "usage").length, 2);
  assert.match($("readChart").textContent, /Storage read185 B/);
  $("history").scrub(1);
  assert.match($("readChart").textContent, /Storage read7 B/);
  await next(processFrame(1, [processRow(19, "new instance", {}, { instance_key: "c".repeat(64) })]));
  assert.equal($("history").max, "0");
  assert.equal($("name").textContent, "new instance");
  assert.equal(paths($("readChart"), "usage").length, 0);
  assert.doesNotMatch($("coverage").textContent, /identity changed|PID reused/i);
});

const GiB = 1024 * MiB;
const overallCharts = ["overallCpuChart", "overallRamChart", "overallSwapChart"];
const wslHost = {
  logical_cpus: 8, cpu_percent_all_cores: 25,
  memory_total_bytes: 8 * GiB, memory_available_bytes: 6 * GiB,
  swap_total_bytes: 2 * GiB, swap_free_bytes: 1536 * MiB
};
const wslFrame = (sequence, changes = {}) => frame(sequence, { host: { ...wslHost, ...changes } });
const overallValues = $ => overallCharts.map(id => paths($(id), "chartValue")[0].textContent);
const overallPaths = $ => overallCharts.map(id => paths($(id), "usage").map(p => p.attrs.d));

test("overall WSL charts use the host alone with empty, paged, filtered or selected workloads", async () => {
  assert.match(html, /aria-labelledby="overallTitle"[\s\S]*Overall WSL usage/);
  assert.match(html, /WSL kernel totals include agents and other Linux activity.*exclude Windows usage/);
  assert.match(html, /type="range"[^>]*id="overallHistory"[^>]*aria-label="Inspect overall WSL usage/);
  const { $, next, requests } = await dashboard(frame(0, {
    timestamp_utc: null, sampling: { status: "waiting", age_seconds: null }
  }));
  assert.equal($("overallPanel").hidden, false);
  assert.match($("overallNote").textContent, /Waiting/);
  assert.equal($("overallFreeze").disabled, true);
  await next(wslFrame(1));
  assert.equal($("selection").hidden, true);
  assert.equal($("overallData").hidden, false);
  assert.equal($("overallHistory").disabled, true);
  assert.deepEqual(overallValues($), ["25%", "2 GiB", "512 MiB"]);
  assert.match($("overallCpuChart").textContent, /Across all 8 logical CPUs/);
  assert.match($("overallRamChart").textContent, /of 8 GiB · 6 GiB available/);
  assert.match($("overallSwapChart").textContent, /of 2 GiB · 1.5 GiB free/);
  assert.deepEqual(overallCharts.map(id => paths($(id), "scale")[0].firstChild.textContent),
    ["100%", "8 GiB", "2 GiB"]);
  const rows = Array.from({ length: 30 }, (_, i) => processRow(i + 1, "task " + i, { cpu_percent_one_core: 150 }));
  await next(processFrame(2, rows, { mode: "auto" }, {
    host: wslHost, jobs: [job], sessions: [session(600)], aggregate: job
  }));
  const original = overallPaths($);
  for (const id of overallCharts) {
    assert.equal(paths($(id), "limit").length, 0);
    assert.match(paths($(id), "usage")[0].attrs.d, /L/);
  }
  $("processNext").click();
  $("rows").children[1].cells[0].firstChild.click();
  $("processSearch").scrub("absent");
  assert.equal($("selection").hidden, true);
  assert.deepEqual(overallPaths($), original);
  $("sessions").click();
  assert.match($("cpuChart").textContent, /600%/);
  $("jobs").click();
  assert.match($("memoryChart").textContent, /Limit 512 MiB/);
  assert.deepEqual(overallValues($), ["25%", "2 GiB", "512 MiB"]);
  assert.deepEqual(overallPaths($), original);
  assert.equal(requests.length, 3);
});

test("overall charts and cards distinguish missing or impossible values, measured zero and disabled swap", async () => {
  const { $, next } = await dashboard(frame(1));
  assert.match($("overallNote").textContent, /unavailable/);
  for (const id of overallCharts) assert.match($(id).textContent, /No readings/);
  const invalid = [
    { cpu_percent_all_cores: -1, memory_total_bytes: 0, memory_available_bytes: 0, swap_total_bytes: -1 },
    { cpu_percent_all_cores: 101, memory_available_bytes: 9 * GiB, swap_free_bytes: 3 * GiB },
    { cpu_percent_all_cores: null, memory_available_bytes: null, swap_total_bytes: 0, swap_free_bytes: null },
    { cpu_percent_all_cores: "25", memory_total_bytes: "8000000000", swap_total_bytes: null },
    { cpu_percent_all_cores: Infinity, memory_total_bytes: 5.5, swap_free_bytes: -1 }
  ];
  for (const [i, changes] of invalid.entries()) {
    await next(wslFrame(i + 2, changes));
    assert.deepEqual(overallValues($), ["—", "—", "—"]);
    assert.deepEqual(overallPaths($), [[], [], []]);
    for (const card of $("host").children.slice(0, 3)) assert.equal(paths(card, "reading")[0].firstChild.textContent, "—");
  }
  await next(wslFrame(7, {
    cpu_percent_all_cores: 0, memory_available_bytes: 8 * GiB, swap_total_bytes: 0, swap_free_bytes: 0
  }));
  assert.deepEqual(overallValues($), ["0%", "0 B", "0 B"]);
  assert.match($("overallSwapChart").textContent, /No swap configured/);
  assert.equal(paths($("overallSwapChart"), "scale").length, 0);
  assert.match(paths($("overallSwapChart"), "plot")[0].attrs["aria-label"], /zero capacity/);
  for (const id of overallCharts) assert.match(paths($(id), "point")[0].attrs.d, / 118h/);
  await next(wslFrame(8, { cpu_percent_all_cores: 100, logical_cpus: null, swap_free_bytes: 2 * GiB }));
  assert.deepEqual(overallValues($), ["100%", "2 GiB", "0 B"]);
  assert.doesNotMatch($("overallSwapChart").textContent, /No swap configured/);
  assert.match(paths($("overallSwapChart"), "plot")[0].attrs["aria-label"], /scale from 0 to 2 GiB/);
});

test("overall charts split only the changing capacity and keep one scale across inspected samples", async () => {
  const { $, next } = await dashboard(wslFrame(1));
  const smaller = { memory_total_bytes: 4 * GiB, memory_available_bytes: 3 * GiB };
  await next(wslFrame(2, smaller));
  assert.deepEqual(overallPaths($).map(lines => lines.length), [1, 2, 1]);
  const changed = { ...smaller, logical_cpus: 4, swap_total_bytes: 0, swap_free_bytes: 0 };
  await next(wslFrame(3, changed));
  await next(wslFrame(4, changed));
  assert.deepEqual(overallPaths($).map(lines => lines.length), [2, 2, 2]);
  assert.match($("overallCpuChart").textContent, /4 logical CPUs/);
  assert.match($("overallRamChart").textContent, /1 GiBof 4 GiB/);
  assert.match($("overallNote").textContent, /largest capacities/);
  assert.deepEqual(overallCharts.map(id => paths($(id), "scale")[0].firstChild.textContent),
    ["100%", "8 GiB", "2 GiB"]);
  const before = overallPaths($);
  $("overallHistory").scrub(0);
  assert.match($("overallRamChart").textContent, /2 GiBof 8 GiB/);
  assert.match($("overallCpuChart").textContent, /8 logical CPUs/);
  assert.deepEqual(overallPaths($), before);
});

test("overall history honors field gaps, duplicate errors, skipped sequences and long intervals", async () => {
  const { $, next } = await dashboard(wslFrame(1));
  await next(wslFrame(2, { memory_available_bytes: 9 * GiB }));
  await next(wslFrame(3));
  assert.deepEqual(overallPaths($).map(lines => lines.length), [1, 2, 1]);
  await next({ ...wslFrame(3), sampling: { status: "error", age_seconds: 2 } });
  assert.equal($("overallHistory").max, "2");
  await next(wslFrame(4));
  await next(wslFrame(6));
  await next({ ...wslFrame(7), timestamp_utc: frame(10).timestamp_utc });
  assert.deepEqual(overallPaths($).map(lines => lines.length), [4, 5, 4]);
  for (const lines of overallPaths($)) {
    for (const segment of lines.slice(-3)) assert.doesNotMatch(segment, /L|NaN|Infinity/);
  }
});

test("overall, GPU and workload controls share a paused cursor independently of simulation and collapse", async () => {
  const sample = i => frame(i, { host: { ...wslHost, cpu_percent_all_cores: i,
    gpu: { devices: [{ ...device, utilization_percent: 10 * i }] } }, sessions: [session(i * 20)] });
  const { $, next } = await dashboard(sample(1));
  await next(sample(2));
  function checkCursor(i) {
    const time = $("sampleTime").textContent;
    assert.equal($("overallTime").textContent, time);
    assert.equal($("gpuTime").textContent, time);
    for (const id of ["overallHistory", "gpuHistory", "history"]) {
      assert.equal($(id).value, String(i - 1));
      assert.ok(time.includes($(id).attrs["aria-valuetext"]));
    }
    assert.equal(overallValues($)[0], i + "%");
    assert.equal(paths($("gpuUtilChart"), "chartValue")[0].textContent, 10 * i + "%");
    assert.equal(paths($("cpuChart"), "chartValue")[0].textContent, 20 * i + "%");
  }
  $("overallHistory").scrub(0);
  checkCursor(1);
  $("gpuHistory").scrub(1);
  checkCursor(2);
  $("history").scrub(0);
  $("simulation").click();
  assert.equal($("overallPanel").hidden, true);
  await next(sample(3));
  $("live").click();
  assert.equal($("overallPanel").hidden, false);
  checkCursor(1);
  assert.equal($("overallFreeze").textContent, "Resume");
  $("overallFreeze").click();
  assert.equal(overallValues($)[0], "3%");
  $("overallToggle").click();
  assert.equal($("overallDetails").hidden, true);
  assert.equal($("overallToggle").attrs["aria-expanded"], "false");
  $("overallFreeze").click();
  await next(sample(4));
  $("overallToggle").click();
  assert.equal($("overallDetails").hidden, false);
  checkCursor(3);
  $("gpuLatest").click();
  assert.equal(overallValues($)[0], "4%");
});

test("overall history shares the 180-frame bound and clears old charts on server reset", async () => {
  const { $, next } = await dashboard(wslFrame(1));
  $("overallFreeze").click();
  for (let i = 2; i <= 185; i++) await next(wslFrame(i, { cpu_percent_all_cores: 40 }));
  assert.equal(overallValues($)[0], "25%");
  $("overallFreeze").click();
  assert.equal($("overallHistory").max, "179");
  assert.deepEqual(overallPaths($).map(lines => lines.length), [2, 2, 2]);
  $("overallHistory").scrub(0);
  await next(frame(0, { timestamp_utc: null, sampling: { status: "waiting", age_seconds: null } }));
  assert.equal($("overallData").hidden, true);
  assert.equal($("overallHistory").max, "0");
  assert.equal($("overallFreeze").disabled, true);
  assert.deepEqual(overallPaths($), [[], [], []]);
  await next(wslFrame(1, { cpu_percent_all_cores: 90 }));
  assert.equal(overallValues($)[0], "90%");
  assert.deepEqual(overallPaths($).map(lines => lines.length), [1, 1, 1]);
});

test("hidden Live retains errors and fresh samples, then draws once and respects the pinned inspector", async () => {
  const sample = i => processFrame(i, [processRow(407, "worker", { cpu_percent_one_core: i })], {},
    { host: { ...wslHost, cpu_percent_all_cores: i, gpu: { devices: [device] } } });
  const { $, next, visibility, plotCount, tick } = await dashboard(sample(1));
  const start = plotCount();
  const age = $("age").textContent;
  visibility(true);
  tick(4000);
  await next(sample(2));
  await next({ ...sample(2), sampling: { status: "error", age_seconds: 2 } });
  await next(sample(3));
  assert.equal(plotCount(), start);
  assert.equal($("age").textContent, age);
  assert.equal($("history").max, "0");
  visibility(false);
  assert.equal(plotCount(), start + 9);
  assert.equal($("history").max, "2");
  assert.equal(overallValues($)[0], "3%");
  assert.equal(paths($("cpuChart"), "chartValue")[0].textContent, "3%");
  for (const id of ["cpuChart", "gpuVramChart", "overallRamChart"]) {
    assert.equal(paths($(id), "usage").length, 2);
  }
  $("history").scrub(0);
  const pinned = $("sampleTime").textContent;
  const before = plotCount();
  visibility(true);
  for (let i = 4; i <= 185; i++) await next(sample(i));
  assert.equal(plotCount(), before);
  visibility(false);
  assert.equal($("sampleTime").textContent, pinned);
  assert.equal(overallValues($)[0], "1%");
  $("latest").click();
  assert.equal($("history").max, "179");
  assert.equal(paths($("cpuChart"), "chartValue")[0].textContent, "185%");
  assert.equal(paths($("cpuChart"), "usage").length, 2, "eviction gap after the pinned sample");
});

test("collapsed panels skip only their plots and expand on the current GPU and shared cursor", async () => {
  const sample = (i, devices) => frame(i, { sessions: [session(i * 10)],
    host: { ...wslHost, cpu_percent_all_cores: i, gpu: { devices } } });
  const { $, next, plotCount } = await dashboard(sample(1, [device]));
  $("overallToggle").click();
  $("gpuToggle").click();
  let before = plotCount();
  await next(sample(2, [device, secondDevice]));
  assert.equal(plotCount(), before + 2, "only the selected session");
  assert.equal($("gpuChoice").hidden, false);
  $("gpuSelect").choose(1);
  await next(sample(3, [secondDevice, device]));
  assert.equal($("gpuSelect").value, "key/second");
  assert.equal($("overallTime").textContent, "Sample · " + $("sampleTime").textContent);
  assert.equal($("gpuTime").textContent, "Sample · " + $("sampleTime").textContent);
  assert.equal($("gpuHistory").value, "2");
  $("overallHistory").scrub(1);
  assert.equal($("gpuHistory").value, "1");
  assert.match($("gpuTime").textContent, /Paused/);
  await next(sample(4, [device]));
  before = plotCount();
  $("gpuToggle").click();
  assert.equal(plotCount(), before + 2, "expand GPU alone");
  assert.equal(paths($("gpuUtilChart"), "chartValue")[0].textContent, "86%");
  assert.equal(paths($("gpuUtilChart"), "cursor")[0].attrs.d, "M200 0V122");
  $("overallToggle").click();
  assert.equal(plotCount(), before + 5, "expand overall alone");
  assert.equal(overallValues($)[0], "2%");
  assert.equal(paths($("overallCpuChart"), "cursor")[0].attrs.d, "M200 0V122");
  $("gpuToggle").click();
  $("latest").click();
  assert.equal($("gpuSelect").value, "");
  $("gpuToggle").click();
  assert.match($("gpuNote").textContent, /absent/);
  assert.equal(paths($("gpuUtilChart"), "chartValue")[0].textContent, "—");
  assert.equal(overallValues($)[0], "4%");
});

test("pinned list interactions rebuild only changed inspectors and preserve focus and the shared cursor", async () => {
  const rows = [ordinary, custom, builtin, ...Array.from({ length: 26 }, (_, i) =>
    processRow(1000 + i, "worker-" + i, { cpu_percent_one_core: 1 }))];
  const sample = i => processFrame(i, rows, { mode: "auto" }, {
    host: { ...wslHost, cpu_percent_all_cores: i, gpu: { devices: [device, secondDevice] } },
    jobs: [job], sessions: [session(i * 10)], events: [{ message: "Event " + i }]
  });
  const { $, next, plotCount } = await dashboard(sample(1));
  await next(sample(2));
  $("overallHistory").scrub(0);
  await next(sample(3));
  const protectedIds = [...overallCharts, "gpuUtilChart", "gpuVramChart", "events", "host"];
  const originals = protectedIds.map(id => $(id).firstChild);
  const time = $("sampleTime").textContent;
  function action(count, change) {
    const before = plotCount();
    change();
    assert.equal(plotCount() - before, count);
    protectedIds.forEach((id, i) => assert.equal($(id).firstChild, originals[i], id));
    assert.equal($("overallTime").textContent, time);
    assert.equal($("gpuTime").textContent, time);
    for (const id of ["overallHistory", "gpuHistory", "history"]) {
      assert.equal($(id).max, "1");
      assert.equal($(id).value, "0");
    }
  }
  const button = i => $("rows").children[i].cells[0].firstChild;
  const selected = button(1);
  const title = selected.firstChild;
  selected.focus();
  action(4, () => selected.click());
  assert.equal(selected.attrs["aria-pressed"], "true");
  assert.equal(button(0).attrs["aria-pressed"], "false");
  assert.equal(selected.firstChild, title);
  assert.equal(selected.ownerDocument.activeElement, selected);
  action(0, () => selected.click());
  const inspector = $("cpuChart").firstChild;
  const moved = button(2);
  moved.focus();
  action(0, () => $("processSort").change("memory_bytes"));
  assert.equal(button(0), moved);
  assert.equal(moved.ownerDocument.activeElement, moved, "a reinserted button regains focus");
  action(0, () => $("agentsOnly").change(true));
  assert.deepEqual(names($), ["codex", "python3"]);
  $("processSearch").focus();
  action(0, () => $("processSearch").scrub("python"));
  assert.equal($("processSearch").ownerDocument.activeElement, $("processSearch"));
  assert.equal(button(0).firstChild, title);
  assert.equal($("cpuChart").firstChild, inspector);
  action(4, () => $("processSearch").scrub("codex"));
  assert.equal($("name").textContent, "codex");
  action(0, () => $("processSearch").scrub(""));
  action(0, () => $("agentsOnly").change(false));
  action(0, () => $("processNext").click());
  assert.equal($("locateProcess").hidden, false);
  action(4, () => button(0).click());
  const pageTwo = $("name").textContent;
  assert.equal($("locateProcess").hidden, true);
  action(0, () => $("processPrev").click());
  action(0, () => $("locateProcess").click());
  assert.equal(names($)[0], pageTwo);
  action(0, () => $("processOrder").click());
  action(2, () => $("sessions").click());
  assert.match($("cpuChart").textContent, /one core10%/);
  action(2, () => $("jobs").click());
  assert.equal($("name").textContent, job.name);
  action(4, () => $("processes").click());
  assert.equal($("name").textContent, pageTwo);
  const current = $("cpuChart").firstChild;
  const before = plotCount();
  $("gpuSelect").choose(1);
  assert.equal(plotCount() - before, 2, "GPU selection affects only GPU plots and card");
  assert.equal($("cpuChart").firstChild, current);
  assert.equal($("overallCpuChart").firstChild, originals[0]);
  assert.equal($("host").firstChild, originals.at(-1));
  assert.match($("host").lastElementChild.textContent, /Other GPU/);
  assert.equal($("gpuTime").textContent, time);
});

const limitIds = ["cpu", "memory", "tasks", "timeout", "shared"];
const runId = "a".repeat(32);
function testStatus(state = "idle", selection = "cpu", changes = {}) {
  const idle = state === "idle";
  const finished = state === "finished";
  return {
    schema: "wsl-resource/limit-tests-v1", state, selection: idle ? null : selection,
    run_id: idle ? null : runId, request_id: idle ? null : "b".repeat(32),
    message: idle ? "Choose a test." : "Test job report.",
    started_at: idle ? null : "2026-12-20T12:00:00Z",
    finished_at: finished ? "2026-12-20T12:00:07Z" : null,
    summary: { passed: finished ? 1 : 0, failed: 0, inconclusive: 0, cancelled: 0, not_run: idle ? 5 : 4 },
    cleanup: { status: idle || state === "blocked" ? "not_needed" : finished ? "verified" : "pending", detail: "" },
    cases: limitIds.map((id, i) => {
      const selected = !idle && state !== "blocked" && (selection === id || selection === "all");
      return { id, label: id, detail: "", metrics: {}, elapsed_seconds: null, checks: [],
        status: !selected ? "not_run" : finished ? "passed" : selection === "all" && i ? "queued" : "running" };
    }),
    ...changes
  };
}

function delayed() {
  let resolve;
  const promise = new Promise(done => { resolve = done; });
  return { promise, resolve };
}

async function limitDashboard(initial = testStatus(), crypto = webcrypto) {
  const api = { get: initial, start: 500, cancel: 500 };
  const app = await dashboard(frame(1), undefined, undefined, {
    crypto, respond(url, options) {
      const handler = api[url === "/api/limit-tests" ? "get" : url.split("/").at(-1)];
      return typeof handler === "function" ? handler(JSON.parse(options.body)) : handler;
    }
  });
  return {
    ...app, api,
    posts: () => app.limitRequests.filter(r => r.options.method === "POST"),
    async click(id) { app.$(id).click(); await flush(); },
    async poll(data = api.get, ms = 1000) { api.get = data; app.tick(ms); await flush(); }
  };
}

test("hidden playback and an in-flight status response resume without replaying actions or mixing live data", async () => {
  const { $, api, click, poll, next, visibility, posts, limitRequests, plotCount } = await limitDashboard();
  await click("simulation");
  await click("playback");
  const pending = delayed();
  await poll(pending.promise);
  const before = plotCount();
  const count = limitRequests.length;
  const clock = Number($("timeline").value);
  const state = $("limitState").textContent;
  visibility(true);
  pending.resolve(testStatus("running"));
  await flush();
  await poll(undefined, 6000);
  await poll();
  await next(orcaFrame(2, 1));
  await next(orcaFrame(4, 2));
  await click("limitStop");
  assert.equal(plotCount(), before);
  assert.equal($("limitState").textContent, state);
  assert.equal(limitRequests.length, count);
  api.get = testStatus("finished");
  visibility(false);
  assert.equal($("limitStop").disabled, true, "deferred report is stale");
  await flush();
  assert.equal(plotCount(), before + 2);
  assert.equal(Number($("timeline").value), clock + 2);
  assert.equal($("control").textContent, "Simulation");
  assert.match($("limitState").textContent, /Passed/);
  assert.equal(limitRequests.length, count + 1);
  assert.equal(posts().length, 0);
  await click("live");
  assert.equal($("history").max, "2");
  assert.equal(paths($("cpuChart"), "chartValue")[0].textContent, "20%");
  assert.match($("sessionSampling").textContent, /Orca · ok/);
});

test("real tests never auto-start and use one authenticated read loop independent of examples and snapshots", async () => {
  const { $, click, poll, next, visibility, posts, requests, limitRequests } = await limitDashboard();
  assert.equal($("limitPanel").hidden, true);
  assert.equal(limitRequests.length, 1);
  await click("limitRun");
  await click("simulation");
  assert.equal($("limitPanel").hidden, false);
  assert.deepEqual($("limitCase").children.map(option => option.value), limitIds);
  assert.match($("limitBudget").textContent, /35% CPU.*96 MiB.*12 tasks.*12 s.*zero swap/);
  assert.match($("limitResults").textContent, /2 jobs.*each 50% CPU.*18 s/);
  assert.match(html, /Playback uses example data and runs no workloads/);
  assert.doesNotMatch(html, /Illustrative data only · No workloads run/);
  for (const id of ["sim-oom", "playback", "live", "simulation", "sim-cpu", "playback"]) await click(id);
  const n = limitRequests.length;
  await poll();
  await poll();
  assert.equal(limitRequests.length, n + 2);
  visibility(true);
  await poll();
  assert.equal(limitRequests.length, n + 2);
  visibility(false);
  await flush();
  assert.equal(limitRequests.length, n + 3);
  await next(frame(2));
  assert.equal(requests.length, 2);
  assert.equal(posts().length, 0);
  for (const { url, options, hash } of limitRequests) {
    assert.equal(url, "/api/limit-tests");
    assert.equal(hash, "");
    assert.equal(options.headers.Authorization, "Bearer " + token);
    assert.equal(options.credentials, "omit");
    assert.equal(options.redirect, "error");
    assert.equal(options.cache, "no-store");
    assert.equal(options.mode, "same-origin");
    assert.equal(options.body, undefined);
  }
  const unauthenticated = await dashboard(null, "");
  unauthenticated.$("simulation").click();
  assert.equal(unauthenticated.limitRequests.length, 0);
  assert.equal(unauthenticated.$("limitRun").disabled, true);
});

test("Run selected uses one random request and reports one outcome separately from illustrative charts", async () => {
  const { $, click, poll, api, posts, text } = await limitDashboard();
  const start = delayed();
  api.start = start.promise;
  await click("simulation");
  $("limitCase").change("memory");
  assert.match($("limitBudget").textContent, /40% CPU.*64 MiB/);
  const example = $("cpuChart").textContent;
  $("limitResults").children[1].open = true;
  await click("limitRun");
  const [{ url, options }] = posts();
  assert.equal(url, "/api/limit-tests/start");
  assert.equal(options.headers["Content-Type"], "application/json");
  assert.equal(options.headers.Authorization, "Bearer " + token);
  const body = JSON.parse(options.body);
  assert.match(body.request_id, /^[0-9a-f]{32}$/);
  assert.deepEqual(body, { case: "memory", request_id: body.request_id });
  assert.equal($("limitAll").disabled, true);
  assert.equal($("limitRun").disabled, true);
  for (const id of ["limitAll", "limitRun", "limitStop", "live"]) await click(id);
  await poll();
  assert.equal(posts().length, 1);
  assert.equal($("limitActive").hidden, false);
  api.get = testStatus("running", "memory", { request_id: body.request_id });
  start.resolve({ http: 202, payload: api.get });
  await flush();
  assert.match($("limitActive").textContent, /Memory limit.*Running/);
  await click("limitActive");
  assert.equal($("limitStop").disabled, false);
  assert.equal($("limitProgress").max, 1);
  const result = testStatus("finished", "memory", { request_id: body.request_id });
  Object.assign(result.cases[1], { elapsed_seconds: 3.2, detail: "<img src=x>",
    metrics: { cpu_seconds: 0, memory_peak_bytes: 60 * MiB },
    checks: [{ label: "Local OOM", expected: 1, observed: 1, passed: true },
      { label: "No spill", expected: false, observed: false, passed: true }] });
  await poll(result);
  assert.match($("limitState").textContent, /Memory limit · Passed/);
  assert.equal($("limitProgress").value, 1);
  assert.match($("limitCount").textContent, /1 of 1/);
  assert.equal($("limitSummary").textContent, "1 passed");
  assert.match($("limitElapsed").textContent, /7 s/);
  assert.match($("limitCleanup").textContent, /Verified/);
  const details = $("limitResults").children[1];
  assert.equal(details.open, true);
  assert.match(details.textContent, /3.2 s.*<img src=x>.*0 s.*60 MiB.*ExpectedObserved.*Local OOM11Pass.*falsefalse/);
  assert.ok(!details.descendants().some(el => el.tag === "img"));
  assert.equal($("cpuChart").textContent, example);
  assert.doesNotMatch($("events").textContent, /Local OOM/);
  assert.ok(!text().includes(token));
  assert.equal(posts().length, 1);
});

test("Run all stops only its exact run, waits for the server and keeps uncertain cleanup visible", async () => {
  const { $, click, poll, api, posts } = await limitDashboard();
  api.start = body => {
    api.get = testStatus("running", "all", { request_id: body.request_id });
    return { http: 202, payload: api.get };
  };
  await click("simulation");
  await click("limitAll");
  assert.equal(JSON.parse(posts()[0].options.body).case, "all");
  assert.equal($("limitProgress").max, 5);
  const stop = delayed();
  api.cancel = stop.promise;
  await click("limitStop");
  await click("limitStop");
  assert.equal(posts().length, 2);
  assert.equal(posts()[1].url, "/api/limit-tests/cancel");
  assert.deepEqual(JSON.parse(posts()[1].options.body), { run_id: runId });
  assert.match($("limitState").textContent, /Requesting stop/);
  assert.match($("limitCleanup").textContent, /Pending/);
  assert.equal($("limitRun").disabled, true);
  api.get = { ...api.get, state: "cancelling" };
  stop.resolve({ http: 202, payload: api.get });
  await flush();
  assert.match($("limitState").textContent, /Stopping/);
  assert.equal($("limitStop").disabled, true);
  await click("live");
  assert.match($("limitActive").textContent, /Stopping/);
  const final = testStatus("finished", "all", { cleanup: { status: "unverified", detail: "Check owned jobs." } });
  final.cases[0].status = "cancelled";
  for (const row of final.cases.slice(1)) row.status = "not_run";
  await poll(final);
  assert.match($("limitActive").textContent, /Cleanup unverified/);
  await click("simulation");
  assert.equal($("limitProgress").value, 1);
  assert.match($("limitSummary").textContent, /1 cancelled.*4 not run/);
  assert.match($("limitCleanup").textContent, /Unverified.*Check owned jobs/);
  assert.equal($("limitAll").disabled, true);
  assert.equal(posts().length, 2);
});

test("a lost start reply stays ambiguous until GET confirms it or a user explicitly retries the identical ID", async () => {
  const { $, api, posts, poll, click, text } = await limitDashboard();
  api.start = new Error("private transport error");
  await click("simulation");
  $("limitCase").change("tasks");
  await click("limitRun");
  assert.match($("limitState").textContent, /Start unconfirmed/);
  assert.equal($("limitRetry").hidden, false);
  assert.equal($("limitAll").disabled, true);
  assert.equal($("limitCleanup").hidden, true);
  await click("live");
  assert.equal($("limitActive").hidden, false);
  await poll();
  await click("simulation");
  await poll();
  assert.equal(posts().length, 1, "neither mode changes nor status polls send a retry");
  const original = JSON.parse(posts()[0].options.body);
  assert.equal(original.case, "tasks");
  api.start = body => {
    api.get = testStatus("running", "tasks", { request_id: body.request_id });
    return 500; // The server accepted this ID, but the response was lost again.
  };
  await click("limitRetry");
  assert.equal(posts().length, 2);
  assert.equal(posts()[1].options.body, posts()[0].options.body);
  assert.match($("limitState").textContent, /Task limit · Running/);
  assert.equal($("limitRetry").hidden, true);
  assert.equal($("limitStop").disabled, false);
  assert.doesNotMatch(text(), /private transport|test-token/);
  await poll({ ...api.get, state: "finished", cleanup: { status: "verified" } });
  api.start = 409;
  await click("limitRun");
  assert.notEqual(JSON.parse(posts()[2].options.body).request_id, original.request_id);
});

test("a late GET cannot overwrite a newer start or a subsequent run, and conflicting stops never retarget", async () => {
  const { $, api, click, poll, posts, limitRequests } = await limitDashboard();
  await click("simulation");
  const old = delayed();
  await poll({ payload: old.promise });
  const previous = limitRequests.at(-1);
  api.start = body => {
    api.get = testStatus("running", "cpu", { request_id: body.request_id });
    return { http: 202, payload: api.get };
  };
  await click("limitRun");
  assert.equal(previous.options.signal.aborted, true);
  const otherId = "d".repeat(32);
  api.get = testStatus("running", "timeout", { run_id: otherId });
  api.cancel = 409;
  await click("limitStop");
  assert.match($("limitState").textContent, /Wall timeout · Running/);
  assert.match($("limitIssue").textContent, /previous|refused/);
  old.resolve(testStatus());
  await flush();
  assert.match($("limitState").textContent, /Wall timeout · Running/);
  assert.equal($("limitRun").disabled, true);
  assert.equal(posts().length, 2);
  assert.deepEqual(JSON.parse(posts()[1].options.body), { run_id: runId });
  api.cancel = { http: 200, payload: testStatus("finished", "timeout", { run_id: otherId }) };
  await click("limitStop");
  assert.deepEqual(JSON.parse(posts()[2].options.body), { run_id: otherId });
  assert.equal($("limitStop").disabled, true);
});

test("lost stop replies never imply successful cleanup or trigger a new cancellation", async () => {
  const { $, api, click, poll, posts } = await limitDashboard(testStatus("running", "shared"));
  assert.equal($("limitActive").hidden, false);
  await click("limitActive");
  api.cancel = { http: 200, payload: testStatus("finished", "shared", { run_id: "d".repeat(32) }) };
  api.get = new Error("secret server output");
  await click("limitStop");
  assert.match($("limitState").textContent, /Stop unconfirmed/);
  assert.match($("limitIssue").textContent, /Cleanup is unknown/);
  assert.doesNotMatch($("limitCleanup").textContent, /Verified/);
  await poll(testStatus("running", "shared"));
  assert.equal($("limitStop").disabled, false);
  assert.match($("limitIssue").textContent, /still reports/);
  await poll(testStatus("cancelling", "shared"));
  assert.equal($("limitStop").disabled, true);
  assert.equal(posts().length, 1);
});

test("conflicts, blocked preflight, failed checks, uncertain cleanup and unknown metadata never look passed", async () => {
  const { $, api, click, poll, text, posts } = await limitDashboard();
  await click("simulation");
  api.start = { http: 409, payload: { error: "private conflict details" } };
  api.get = testStatus("running", "memory");
  await click("limitAll");
  assert.match($("limitIssue").textContent, /conflict/);
  assert.equal($("limitRun").disabled, true);
  await poll(testStatus("blocked", "memory", { message: "The shared slice is occupied." }));
  assert.match($("limitState").textContent, /Preflight blocked/);
  assert.match($("limitMessage").textContent, /slice is occupied/);
  assert.equal($("limitRun").disabled, false);
  const failed = testStatus("finished", "cpu");
  failed.cases[0].checks.push({ label: "CPU", expected: 35, observed: null, passed: false });
  await poll(failed);
  assert.match($("limitState").textContent, /Failed/);
  assert.match($("limitResults").textContent, /CPU35—Fail/);
  failed.cases[0].status = "inconclusive";
  await poll(failed);
  assert.match($("limitState").textContent, /Inconclusive/);
  await poll(testStatus("finished", "cpu", { cleanup: { status: "unverified" } }));
  assert.match($("limitState").textContent, /Cleanup unverified/);
  assert.equal($("limitRun").disabled, true);
  for (const bad of [{ schema: "other" }, { run_id: "not-an-id" }, { cases: [] },
    { cleanup: { status: "unknown" } }, { state: "unsupported" }]) {
    await poll(testStatus("running", "cpu", { ...bad, message: "private metadata" }));
    assert.match($("limitIssue").textContent, /Unrecognized/);
    assert.equal($("limitStop").disabled, true);
    assert.equal($("limitAll").disabled, true);
  }
  assert.equal(posts().length, 1);
  assert.doesNotMatch(text(), /private metadata|private conflict/);
});

test("stale status blocks actions, polling stays bounded, and an unavailable API leaves playback usable", async () => {
  const { $, poll, limitRequests, click, posts } = await limitDashboard();
  await click("simulation");
  const delayedStatus = delayed();
  await poll(delayedStatus.promise);
  const n = limitRequests.length;
  await poll(undefined, 5000);
  await click("limitRun");
  await click("limitRefresh");
  assert.equal(limitRequests.length, n);
  assert.equal(posts().length, 0);
  assert.equal($("limitAll").disabled, true);
  assert.match($("limitIssue").textContent, /stale/);
  delayedStatus.resolve(testStatus());
  await flush();
  await poll(404);
  assert.match($("limitIssue").textContent, /does not provide/);
  await poll();
  assert.equal(limitRequests.length, n + 1);
  await click("sim-tasks");
  assert.match($("name").textContent, /Task limit/);
  assert.equal($("limitRun").disabled, true);
  const unavailable = await limitDashboard(testStatus(), {});
  await unavailable.click("simulation");
  assert.equal(unavailable.$("limitRun").disabled, true);
  assert.match(unavailable.$("limitIssue").textContent, /Secure request IDs/);
});

test("denied test requests clear authentication and stop polling without exposing response diagnostics", async () => {
  for (const status of [401, 403]) {
    const { $, api, storage, click, poll, limitRequests, posts, text } = await limitDashboard();
    await click("simulation");
    api.start = { http: status, payload: { error: "private failure" } };
    await click("limitRun");
    assert.equal(storage.size, 0);
    assert.match($("limitIssue").textContent, /Access required/);
    assert.doesNotMatch(text(), /private failure|test-token/);
    const n = limitRequests.length;
    await poll();
    await click("live");
    await click("simulation");
    assert.equal(limitRequests.length, n);
    assert.equal(posts().length, 1);
    assert.equal($("limitStop").disabled, true);
  }
});

test("a mismatched start response is reconciled by GET without posting a second job", async () => {
  const { $, api, click, posts, limitRequests } = await limitDashboard();
  const confirmation = delayed();
  await click("simulation");
  api.start = body => {
    api.get = confirmation.promise;
    return { http: 202, payload: testStatus("finished", "memory", { request_id: body.request_id }) };
  };
  await click("limitRun");
  assert.match($("limitState").textContent, /Start unconfirmed/);
  assert.equal($("limitStop").disabled, true);
  assert.equal(limitRequests.at(-1).url, "/api/limit-tests");
  const original = JSON.parse(posts()[0].options.body);
  confirmation.resolve(testStatus("running", "cpu", { request_id: original.request_id }));
  await flush();
  assert.match($("limitState").textContent, /CPU throttling · Running/);
  assert.equal(posts().length, 1);
  assert.equal($("limitStop").disabled, false);
});

test("server request capacity refuses further starts and unknown check values stay inconclusive", async () => {
  const { $, api, click, poll, posts } = await limitDashboard();
  await click("simulation");
  const uncertain = testStatus("finished", "shared");
  uncertain.cases[4].checks = [{ label: "Sibling alive", expected: true, observed: null, passed: null }];
  await poll(uncertain);
  assert.match($("limitState").textContent, /Inconclusive/);
  assert.match($("limitResults").textContent, /Sibling alivetrue—Unknown/);
  api.start = 429;
  await click("limitAll");
  await poll();
  assert.match($("limitIssue").textContent, /request limit/);
  assert.equal($("limitRetry").hidden, true);
  assert.equal($("limitRun").disabled, true);
  assert.equal(posts().length, 1);
});

test("snapshot authentication loss invalidates an outstanding status read", async () => {
  const { $, click, poll, next, posts } = await limitDashboard();
  await click("simulation");
  const late = delayed();
  await poll(late.promise);
  await next(401);
  late.resolve(testStatus("running"));
  await flush();
  assert.match($("limitIssue").textContent, /Access required/);
  assert.equal($("limitStop").disabled, true);
  assert.equal($("limitAll").disabled, true);
  assert.equal(posts().length, 0);
});
