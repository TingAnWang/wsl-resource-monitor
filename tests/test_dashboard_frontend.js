// Run with node --test tests/test_dashboard_frontend.js. No server, sampler or DOM dependency.
"use strict";

const assert = require("node:assert/strict");
const { webcrypto } = require("node:crypto");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const { test } = require("node:test");
const vm = require("node:vm");

const asset = name => readFileSync(join(__dirname, "../wsl_resource/static", name), "utf8");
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
  let focused = true;
  let focusCalls = 0;
  class Svg extends Element {
    setAttribute(key, value) {
      if (key === "class" && value === "plot") plots++;
      super.setAttribute(key, value);
    }
  }
  const location = { pathname: "/", hash };
  let latency = 0;
  function schedule(cb, repeat, ms = 0) { timers.set(++id, { cb, repeat, ms, at: now }); return id; }
  const context = {
    URLSearchParams, AbortController, location, crypto: testApi.crypto ?? webcrypto,
    isSecureContext: testApi.secure ?? true, ...(testApi.Notification && { Notification: testApi.Notification }),
    window: Object.assign(new Element("window"), { focus: () => focusCalls++ }),
    document: Object.assign(new Element("document"), { hasFocus: () => focused,
      body: new Element("body"), getElementById: $, title: html.match(/<title>(.*)<\/title>/)[1],
      createElement: tag => Object.assign(new Element(tag), { ownerDocument: context.document }),
      createElementNS: (_, tag) => new Svg(tag)
    }),
    history: { replaceState: (_, __, url) => { location.replaced = url; location.hash = ""; } },
    sessionStorage: testApi.storage ?? {
      getItem: key => storage.get(key), setItem: (key, value) => storage.set(key, value),
      removeItem: key => storage.delete(key)
    },
    performance: { now: () => now },
    setTimeout: (cb, ms) => schedule(cb, false, ms), clearTimeout: id => timers.delete(id),
    setInterval: cb => schedule(cb, true), clearInterval: id => timers.delete(id),
    fetch: async (url, options) => {
      if (url.startsWith("/api/limit-tests")) {
        limitRequests.push({ url, options, hash: location.hash });
        const result = await (testApi.respond?.(url, options) ?? 404);
        if (result instanceof Error) throw result;
        const status = typeof result === "number" ? result : result.http ?? 200;
        return { status, ok: status >= 200 && status < 300, json: async () => result.payload ?? result };
      }
      requests.push({ url, options, hash: location.hash, at: now, hidden: Boolean(context.document.hidden) });
      now += latency;
      // A function stands for a server that reads its frame on arrival. A
      // promise keeps the request in flight until it settles or is aborted.
      const value = await Promise.race([typeof reply === "function" ? reply(now, options) : reply,
        new Promise((_, fail) => options.signal.addEventListener("abort", () => fail(new Error("aborted"))))]);
      if (value instanceof Error) throw value;
      const status = typeof value === "number" ? value : 200;
      return { status, ok: status === 200, json: async () => value };
    }
  };
  const pendingPolls = () => [...timers].filter(([, timer]) => !timer.repeat && timer.cb.name === "poll");
  function outstanding() {
    const pending = pendingPolls();
    assert.equal(pending.length, 1, "one outstanding poll");
    return pending[0];
  }
  // Start the outstanding poll. Its request stays in flight while `data` is an unsettled promise.
  async function begin(data) {
    reply = data;
    const [id, { cb }] = outstanding();
    timers.delete(id);
    const done = cb();
    await flush();
    return { done };
  }
  for (const el of elements.values()) el.ownerDocument = context.document;
  script.runInNewContext(context);
  await flush();
  const snapshot = el => !(el instanceof Element) ? el :
    [el.tag, el.attrs, el.title, el.hidden, el.disabled, el.value, el.dataset, el.children.map(snapshot)];
  return {
    title: () => context.document.title,
    // Whether the window has the focus, and how often the page has asked for it.
    focused(value) { focused = value; },
    focusCalls: () => focusCalls,
    // Everything on the page and every request so far, as text: each page has its own built-in objects.
    page: () => JSON.stringify([...elements].map(([id, el]) => [id, snapshot(el)])),
    asked: () => JSON.stringify(requests),
    $, location, requests, limitRequests, storage, plotCount: () => plots,
    visibility(hidden, event = true) {
      context.document.hidden = hidden;
      if (event) context.document.listeners.visibilitychange();
    },
    text: () => Array.from(elements.values()).map(el => el.textContent).join(" "),
    tick(ms = 1000) {
      now += ms;
      for (const { cb, repeat } of timers.values()) if (repeat) cb();
    },
    // Scheduling checks: the outstanding poll's delay and due time, a clock that
    // moves without running interval timers, and a per-request response time.
    pollDelay: () => outstanding()[1].ms,
    pollAt() {
      const [, { at, ms }] = outstanding();
      return at + ms;
    },
    polls: () => pendingPolls().length,
    // Let the request in flight run into its own time limit; returns that limit.
    expire() {
      const limits = [...timers].filter(([, timer]) => !timer.repeat && timer.cb.name !== "poll");
      assert.equal(limits.length, 1, "one time limit");
      const [[id, { cb, at, ms }]] = limits;
      timers.delete(id);
      now = Math.max(now, at + ms);
      cb();
      return ms;
    },
    advance(ms) { now += ms; },
    now: () => now,
    latency(ms) { latency = ms; },
    begin,
    async next(data) {
      await (await begin(data)).done;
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

const noCode = /came without a usable access code.*removes the code from the address bar.*starts with "Open", including the part after #/;
const refusedCode = /refused the access code.*earlier start of the dashboard, or part of it is missing.*Every start prints a new link.*starts with "Open"/;

test("the access page tells an address without a code from a refused code", async () => {
  // A plain address, an empty code and a damaged one: nothing is sent and nothing is kept.
  for (const hash of ["", "#token=", "#token=cut%20off"]) {
    const app = await dashboard(frame(1), hash);
    assert.equal(app.requests.length, 0);
    assert.equal(app.storage.size, 0);
    assert.equal(app.$("status").textContent, "Live · Access required");
    assert.equal(app.$("notice").hidden, false);
    assert.match(app.$("notice").textContent, noCode);
    assert.doesNotMatch(app.$("notice").textContent, /refused/);
    app.$("simulation").click();
    assert.match(app.$("limitIssue").textContent, noCode);
  }
  // A code from the link, or one this tab kept from an earlier start, that the server refuses.
  for (const [hash, stored] of [["#token=" + token], ["", token]]) {
    for (const status of [401, 403]) {
      const app = await dashboard(status, hash, stored);
      assert.equal(app.requests.length, 1);
      assert.equal(app.storage.size, 0);
      assert.equal(app.$("status").textContent, "Live · Access required");
      assert.match(app.$("notice").textContent, refusedCode);
      assert.doesNotMatch(app.$("notice").textContent, /without a usable/);
      app.$("simulation").click();
      assert.match(app.$("limitIssue").textContent, refusedCode);
      assert.ok(!app.text().includes(token));
    }
  }
  // Blocked tab storage is neither case, in both views.
  const blocked = { getItem() { throw new Error("blocked"); } };
  const app = await dashboard(frame(1), "", undefined, { storage: blocked });
  assert.match(app.$("notice").textContent, /Allow tab session storage/);
  app.$("simulation").click();
  assert.match(app.$("limitIssue").textContent, /Storage blocked. Allow tab session storage/);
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

test("an unchanged event list keeps its entries and a new event adds exactly one", async () => {
  const event = (id, message, severity = "info") => ({
    id: String(id), scope_id: "j1", timestamp_utc: frame(id).timestamp_utc, kind: "status", message, severity
  });
  const first = [event(1, "running → stopping"), event(2, "+2 throttled CPU periods", "warning")];
  const { $, next } = await dashboard(frame(1, { jobs: [job], events: first }));
  const before = $("events").children.slice();
  assert.equal(before.length, 2);
  const list = $("events");
  let rebuilt = 0;
  list.replaceChildren = function (...items) {
    rebuilt++;
    return Element.prototype.replaceChildren.apply(this, items);
  };
  await next(frame(2, { jobs: [job], events: first.map(e => ({ ...e })) }));
  assert.deepEqual($("events").children, before, "the same events reuse every entry");
  assert.equal(rebuilt, 0, "an unchanged list is not touched");
  await next(frame(3, { jobs: [job], events: [...first, event(3, "stopping → stopped")] }));
  const after = $("events").children;
  assert.equal(after.length, 3);
  assert.ok(!before.includes(after[0]), "the newest event is one new entry at the top");
  assert.match(after[0].textContent, /stopping → stopped/);
  assert.equal(after[1], before[0]);
  assert.equal(after[2], before[1]);
  // A changed message under the same ID is a different entry, never a stale one.
  await next(frame(4, { jobs: [job], events: [first[0], { ...first[1], message: "+3 throttled CPU periods" }] }));
  assert.match($("events").children[0].textContent, /\+3 throttled/);
  assert.equal($("events").children[1], before[1]);
});

test("rounded chart paths keep gaps and points, and shared identities never join a changed instance", async () => {
  const row = (cpu, instance) => processRow(113, "codex", { cpu_percent_one_core: cpu }, { instance_key: instance });
  const a = "a".repeat(64), b = "b".repeat(64);
  const app = await dashboard(processFrame(1, [row(10.123456, a)]));
  const { $, next } = app;
  $("rows").children[0].cells[0].firstChild.click();
  await next(processFrame(2, [row(33.333333, a)]));
  await next(processFrame(3, [row(66.666666, a)]));
  const usage = paths($("cpuChart"), "usage");
  assert.equal(usage.length, 1);
  for (const number of usage[0].attrs.d.match(/-?\d+(?:\.\d+)?/g)) {
    assert.ok(!/\.\d{2,}$/.test(number) || number === "0.01", "coordinate " + number + " has at most one decimal");
  }
  // The same PID with another instance key, then the first key again: three
  // separate identities in the history, and the latest trend has one point.
  await next(processFrame(4, [row(5, b)]));
  assert.match($("noSelection").textContent, /different or unverified identity/);
  await next(processFrame(5, [row(7, a)]));
  $("rows").children[0].cells[0].firstChild.click();
  const latest = paths($("cpuChart"), "usage");
  assert.equal(latest.length, 2, "frames 1–3 and frame 5 stay separate around the other instance");
  assert.match(latest[0].attrs.d, /L/);
  assert.match(latest[1].attrs.d, /h0\.01$/);
});

// A frame read `age` seconds after its tick started; the tick took `tick` s.
const paced = (sequence, { age = 0, tick = 0.04, stamp, interval = 2, status = "ok" } = {}) => ({
  schema: "delta-resource/dashboard-v1", sequence, interval_seconds: interval,
  timestamp_utc: new Date(stamp ?? Date.UTC(2001, 0, 1) + sequence * 2000).toISOString(),
  sampling: { status, age_seconds: age, warnings: [] },
  monitor: { tick_seconds: tick, cpu_seconds: 1, children_cpu_seconds: 0, rss_bytes: 40 * MiB }
});
// A sampler whose tick k starts at (k - 1) * period on its monotonic clock and
// publishes `lag` ms later. Its wall clock starts in 2001; this page's clock at 0.
function sampler({ period = 2000, lag = 40, interval = 2, offset = 0, ticks = true } = {}) {
  const seen = [];
  const read = now => {
    const t = now + offset;
    const k = Math.max(1, Math.floor((t - lag) / period) + 1);
    seen.push(k);
    const frame = paced(k, { age: Math.max(0, t - (k - 1) * period) / 1000, tick: lag / 1000, interval,
      stamp: Date.UTC(2001, 0, 1) + (k - 1) * period });
    if (!ticks) delete frame.monitor;
    return frame;
  };
  const steps = () => seen.slice(1).map((k, i) => k - seen[i]);
  return { read, seen, duplicates: () => steps().filter(s => s === 0).length,
    skipped: () => steps().reduce((sum, s) => sum + Math.max(0, s - 1), 0) };
}
async function follow(app, server, polls) {
  const starts = [];
  for (let i = 0; i < polls; i++) {
    app.advance(app.pollDelay());
    starts.push(app.now());
    await app.next(server.read);
  }
  return starts;
}

test("polls aim just after the next publication from ages and durations, never from wall clocks", async () => {
  // Server timestamps are in 2001; this page's clock starts at zero.
  const app = await dashboard(paced(1, { age: 0.1, tick: 0.04 }));
  // Tick start -100 ms + 2000 ms period + 40 ms tick + 50 ms margin.
  assert.equal(app.pollDelay(), 1990);
  app.advance(1990);
  await app.next(paced(2, { age: 0.08, tick: 0.06 }));
  // Tick start 1910 ms, next tick after max(interval, 60 ms tick), longest tick 60 ms.
  assert.equal(app.pollDelay(), 1910 + 2000 + 60 + 50 - 1990);
  // The same timestamps a century later change nothing.
  const shifted = await dashboard(paced(1, { age: 0.1, tick: 0.04, stamp: Date.UTC(2101, 0, 1) }));
  assert.equal(shifted.pollDelay(), 1990);
  // A 2.3 s tick after a 40 ms one: the next tick starts 2.3 s after this one
  // (timestamps alone say 2 s), and the offset stops 50 ms before interval +
  // shortest tick, the earliest the publication after the next one can come.
  const overrun = await dashboard(paced(1, { age: 0.1, tick: 0.04 }));
  overrun.advance(1990);
  await overrun.next(paced(2, { age: 2.35, tick: 2.3 }));
  assert.equal(overrun.pollDelay(), -2350 + 2300 + Math.min(2300 + 50, 2000 + 40 - 50));
  // Without tick durations: the period from server timestamp differences and
  // the lag from the smallest age of a fresh frame.
  const bare = (sequence, age, stamp) => {
    const data = paced(sequence, { age, stamp: Date.UTC(2101, 0, 1) + stamp });
    delete data.monitor;
    return data;
  };
  const old = await dashboard(bare(1, 0.1, 0));
  assert.equal(old.pollDelay(), -100 + 2000 + 100 + 50);
  old.advance(2050);
  await old.next(bare(2, 0.05, 2300));
  assert.equal(old.pollDelay(), 2000 + 2300 + 50 + 50 - 2050);
});

test("phase-aligned polls keep every sequence at slow responses and an overrunning sampler", async () => {
  for (const [options, latency] of [
    [{ offset: 1234 }, 20], [{ offset: 1234 }, 250], [{ offset: 1234 }, 1900], [{ offset: 700, lag: 300 }, 100],
    [{ offset: 1234, period: 2300, lag: 2300 }, 20], [{ offset: 500, period: 3000, lag: 3000 }, 100],
    [{ offset: 1234, ticks: false, lag: 300 }, 100], [{ offset: 900, ticks: false, period: 2300, lag: 0 }, 20],
    [{ offset: 100, period: 250, lag: 60, interval: 0.25 }, 5]
  ]) {
    const server = sampler(options);
    const app = await dashboard(server.read(0));
    app.latency(latency);
    await follow(app, server, 60);
    const label = JSON.stringify({ ...options, latency });
    assert.equal(server.skipped(), 0, "no skipped sequence " + label);
    assert.ok(server.duplicates() <= 2, "at most two early polls while learning " + label);
    assert.equal(paths(app.$("overallCpuChart"), "usage").length, 0, "no host readings in these frames");
  }
});

test("a late publication backs off from 250 ms, then aims later; errors and offline use the interval", async () => {
  const app = await dashboard(paced(1, { age: 0.1, tick: 0.04 }));
  app.advance(app.pollDelay());
  // The tick ran long: the same frame twice, then the new one.
  await app.next(paced(1, { age: 2.0, tick: 0.04 }));
  assert.equal(app.pollDelay(), 250);
  app.advance(250);
  await app.next(paced(1, { age: 2.25, tick: 0.04 }));
  assert.equal(app.pollDelay(), 500);
  app.advance(500);
  await app.next(paced(2, { age: 0.75, tick: 0.7 }));
  // Aim 100 ms later than before from now on, after the 700 ms tick.
  const now = app.now();
  assert.equal(app.pollDelay(), now - 750 + 2000 + 700 + 50 + 100 - now);
  for (const reply of [paced(2, { age: 6, status: "error" }), new Error("refused"), 503]) {
    app.advance(app.pollDelay());
    await app.next(reply);
    assert.equal(app.pollDelay(), 2000, "no phase without a usable frame: " + String(reply?.sampling?.status ?? reply));
  }
  // At a 10 s interval a failure waits the interval, not the old 5 s cap.
  const slow = await dashboard(paced(1, { age: 0.1, interval: 10 }));
  slow.advance(slow.pollDelay());
  await slow.next(503);
  assert.equal(slow.pollDelay(), 10000);
  app.advance(2000);
  await app.next(paced(5, { age: 0.2, tick: 0.04 }));
  // Longest recent tick 700 ms; the extra margin fades by 2 ms per on-time frame.
  assert.equal(app.pollDelay(), 2000 - 200 + 700 + 50 + 98, "aligned again");
  // A restarted server reports waiting at sequence 0: everything learned is dropped.
  app.advance(app.pollDelay());
  await app.next({ ...paced(0), sampling: { status: "waiting", age_seconds: null, warnings: [] } });
  assert.equal(app.pollDelay(), 2000);
  app.advance(2000);
  await app.next(paced(1, { age: 0.1, tick: 0.04 }));
  assert.equal(app.pollDelay(), 1990);
});

test("the floor and token bucket bound polling whatever the server reports", async () => {
  // A new sequence on every request, a 1 ms interval and no age: never a tight loop.
  let sequence = 1;
  const eager = now => paced(sequence++, { age: 0, tick: 0, interval: 0.001, stamp: Date.UTC(2001, 0, 1) + now });
  const app = await dashboard(eager(0));
  const starts = await follow(app, { read: eager }, 80);
  for (let i = 1; i < starts.length; i++) assert.ok(starts[i] - starts[i - 1] >= 250, "250 ms between starts");
  // A frame that never changes while the server still says ok, and one with an
  // absurd age, stay within four plus 1.25 requests per interval.
  // A new sequence on every request whose age puts each aim in the past is
  // held back only by the floor and the bucket: the backoff never starts.
  let overdue = 1;
  const late = () => paced(overdue++, { age: 1e6 });
  for (const stuck of [() => paced(1, { age: 0.1 }), () => paced(1, { age: 1e6 }), late]) {
    const still = await dashboard(stuck());
    const times = await follow(still, { read: stuck }, 40);
    const elapsed = times.at(-1) - times[0];
    assert.ok(times.length <= 4 + 1 + 1.25 * elapsed / 2000, times.length + " polls in " + elapsed + " ms");
    assert.ok(Math.min(...times.slice(1).map((t, i) => t - times[i])) >= 250);
  }
  // The bucket holds four requests: after the first poll, three more follow
  // at the 250 ms floor, then the refill of 1.25 per interval sets the pace.
  let burst = 1;
  const rushing = () => paced(burst++, { age: 1e6 });
  const rush = await dashboard(rushing());
  const rushStarts = [0, ...await follow(rush, { read: rushing }, 8)];
  const rushGaps = rushStarts.slice(1).map((t, i) => t - rushStarts[i]);
  // Tokens 4, 3.16, 2.31, 1.47 before the polls at 0 to 750 ms; the fifth waits
  // for the remaining 0.53 token (850 ms), then one token per 1.6 s.
  assert.deepEqual(rushGaps, [250, 250, 250, 850, 1600, 1600, 1600, 1600]);
  // One slow response keeps the phase. Responses slower than the period
  // cannot keep every sequence, but they never duplicate or loop.
  const server = sampler({ offset: 300 });
  const slow = await dashboard(server.read(0));
  await follow(slow, server, 5);
  slow.latency(1500);
  await follow(slow, server, 1);
  slow.latency(20);
  await follow(slow, server, 10);
  assert.equal(server.skipped(), 0);
  slow.latency(2500);
  const begin = slow.now();
  const slowStarts = await follow(slow, server, 20);
  assert.equal(server.duplicates(), 0);
  assert.ok(slowStarts.length <= 4 + 1 + 1.25 * (slow.now() - begin) / 2000);
});

test("a tab shown again polls at once, a server restart forgets the learned period", async () => {
  const server = sampler({ offset: 900, period: 2600, lag: 100, ticks: false });
  const app = await dashboard(server.read(0));
  await follow(app, server, 6);
  assert.ok(app.pollDelay() > 2500, "the 2.6 s period was learned");
  app.visibility(true);
  app.advance(400);
  app.visibility(false);
  assert.equal(app.pollDelay(), 0, "visible again: at once");
  app.visibility(true);
  app.visibility(false);
  assert.equal(app.pollDelay(), 0, "still a single outstanding poll");
  // Shown while a request is in flight: its reply schedules the only poll.
  app.visibility(true);
  await app.next(now => {
    app.visibility(false);
    return server.read(now);
  });
  assert.ok(app.pollDelay() >= 250, "one poll, after the reply");
  app.advance(app.pollDelay());
  await app.next(server.read);
  // A restarted server: lower sequence, new timestamps; back to the interval
  // and the initial 250 ms lag bound, lowered by this frame's 100 ms age.
  app.advance(app.pollDelay());
  const restarted = paced(1, { age: 0.1, stamp: Date.UTC(2030, 0, 1) });
  delete restarted.monitor;
  await app.next(restarted);
  assert.equal(app.pollDelay(), -100 + 2000 + 100 + 50);
  app.advance(100);
  app.visibility(true);
  app.visibility(false);
  assert.equal(app.pollDelay(), 150, "never sooner than 250 ms after the previous start");
});

test("a long tick before a short one never locks polling onto every other sequence", async () => {
  // Ticks alternate 100 ms and 1.9 s at a 2 s interval: two publications 200 ms
  // apart, then none for 3.8 s. Reading each tick 1.95 s after it starts misses
  // nothing. A page that never receives a long-tick frame learns only from late
  // replies, so its extra margin must be able to grow that far.
  const length = k => (k % 2 ? 100 : 1900);
  const begin = [null, -1234];
  const start = k => {
    while (begin.length <= k) begin.push(Math.max(begin.at(-1) + 2000, begin.at(-1) + length(begin.length - 1) + 3));
    return begin[k];
  };
  const seen = [];
  const read = now => {
    let k = 1;
    while (start(k + 1) + length(k + 1) + 3 <= now) k++;
    seen.push(k);
    return paced(k, { age: (now - start(k)) / 1000, tick: length(k) / 1000, stamp: Date.UTC(2001, 0, 1) + start(k) });
  };
  const app = await dashboard(read(0));
  app.latency(10);
  await follow(app, { read }, 150);
  const last = seen.slice(-61);
  const skipped = last.slice(1).reduce((sum, k, i) => sum + Math.max(0, k - last[i] - 1), 0);
  assert.ok(skipped <= 1, skipped + " sequences skipped in the last 60 polls");
});

test("retries after late publications never run the bucket dry into skipped sequences", async () => {
  // A sampler that publishes exactly once per interval: ticks of 300 ms ± 15%,
  // every third tick 450 ms longer, and a 600 ms spike on about one tick in
  // twenty (a fixed pseudo-random pattern). Each spike costs a retry. At one
  // token per interval no token came back, so once the bucket ran dry a retry
  // waited a whole interval and read the next sequence: 6 skipped here.
  let seed = 7;
  const random = () => (seed = (seed * 1664525 + 1013904223) >>> 0) / 2 ** 32;
  const lengths = Array.from({ length: 400 }, (_, k) =>
    Math.round(300 * (0.85 + 0.3 * random()) + (k % 3 ? 0 : 450) + (random() < 0.05 ? 600 : 0)));
  const length = k => lengths[k];
  const start = k => -1234 + (k - 1) * 2000;
  const seen = [];
  const read = now => {
    let k = 1;
    while (start(k + 1) + length(k + 1) + 3 <= now) k++;
    seen.push(k);
    return paced(k, { age: (now - start(k)) / 1000, tick: length(k) / 1000, stamp: Date.UTC(2001, 0, 1) + start(k) });
  };
  const app = await dashboard(read(0));
  app.latency(10);
  const starts = await follow(app, { read }, 300);
  const steps = seen.slice(1).map((k, i) => k - seen[i]);
  assert.equal(steps.reduce((sum, s) => sum + Math.max(0, s - 1), 0), 0, "no sequence skipped");
  assert.ok(steps.filter(s => s === 0).length >= 5, "late publications were retried");
  const elapsed = starts.at(-1) - starts[0];
  assert.ok(starts.length <= 4 + 1 + 1.25 * elapsed / 2000, starts.length + " polls in " + elapsed + " ms");
});

test("a long interval never overflows the browser's timer delay into a tight loop", async () => {
  // Browsers run a timer at once when its delay is above 2^31 - 1 ms or not
  // finite. The CLI accepts intervals up to a year; 2^32 ms wraps to zero.
  for (const interval of [2 ** 32 / 1000, 31536000, 1e300]) {
    const app = await dashboard(paced(1, { age: 0.1, interval }));
    const delays = [app.pollDelay()];
    for (const reply of [paced(1, { age: 0.2, interval }), 503, paced(2, { age: 0.1, interval }), "shown",
      paced(3, { age: 0.1, interval }), "shown"]) {
      if (reply === "shown") {
        app.visibility(true);
        app.visibility(false);
      } else {
        app.advance(Math.min(delays.at(-1), 1000));
        await app.next(reply);
      }
      delays.push(app.pollDelay());
    }
    for (const delay of delays) {
      assert.ok(Number.isFinite(delay) && delay >= 0 && delay <= 2 ** 31 - 1, interval + " s: " + delay);
    }
  }
});

// The server of 0.9.2 with idle sampling: a tick per interval while a viewer asked in the last
// `after` ms, else one per idle interval. A viewer that finds an older frame gets a new one; a
// peek (the header Dashboard-Peek: 1) gets the frame there is and changes nothing.
function idleServer({ interval = 2000, idle = 40000, after = 10000, tick = 40, begin = -1234, cpu = 25 } = {}) {
  const starts = [begin];
  let viewed = 0;
  const waits = () => starts.at(-1) + tick - viewed > after;
  const due = () => starts.at(-1) + (waits() ? idle : interval);
  const frameAt = (k, now) => {
    const data = paced(k + 1, { age: Math.max(0, now - starts[k]) / 1000, tick: tick / 1000, interval: interval / 1000,
      stamp: Date.UTC(2001, 0, 1) + starts[k] });
    Object.assign(data.sampling, { span_seconds: k ? (starts[k] - starts[k - 1]) / 1000 : null,
      idle_interval_seconds: idle / 1000, idle_after_seconds: after / 1000, idle: waits() });
    return { ...data, host: { ...wslHost, cpu_percent_all_cores: cpu } };
  };
  const run = now => { while (due() <= now) starts.push(due()); };
  return {
    starts, run,
    reply(now, options) {
      run(now);
      if (options?.headers["Dashboard-Peek"] === undefined) {
        const late = now - starts.at(-1) >= interval;
        viewed = now;
        if (late) {
          starts.push(now);
          return frameAt(starts.length - 1, now + tick);
        }
      }
      return frameAt(starts.findLastIndex(start => start + tick <= now), now);
    }
  };
}
// Run every poll that is due up to `end` on the page's clock.
async function runUntil(app, reply, end) {
  while (app.pollAt() <= end) {
    app.advance(Math.max(0, app.pollAt() - app.now()));
    await app.next(reply);
  }
  app.advance(end - app.now());
}
const peeked = request => {
  const { Authorization, ...rest } = request.options.headers;
  assert.equal(Authorization, "Bearer " + token);
  if (!Object.keys(rest).length) return false;
  assert.deepEqual(rest, { "Dashboard-Peek": "1" });
  return true;
};
const connected = app => assert.equal(app.$("status").textContent, "Live · Connected");
// A frame of a server with idle sampling, `age` seconds old when read.
const idlePaced = (sequence, options, idle = 40) => {
  const data = paced(sequence, options);
  data.sampling.idle_interval_seconds = idle;
  return data;
};

test("a hidden tab peeks once per idle interval, a visible one never does, and the hidden time shows as dots", async () => {
  const dots = app => overallPaths(app.$)[0].map(d => /h0\.01$/.test(d) ? "dot" : "line");
  for (const [away, expected] of [[30, []], [600, Array(15).fill("dot")]]) {
    const server = idleServer();
    const app = await dashboard(server.reply(0));
    app.latency(5);
    await runUntil(app, server.reply, 20000);
    const last = app.requests.at(-1).at;
    const seen = app.requests.length;
    app.visibility(true);
    const back = 20000 + away * 1000;
    await runUntil(app, server.reply, back);
    const hidden = app.requests.slice(seen);
    assert.equal(hidden.length, expected.length);
    hidden.forEach((request, i) => assert.equal(request.at, last + (i + 1) * 40000, "one idle interval apart"));
    server.run(back);
    const ticks = server.starts.length;
    app.visibility(false);
    assert.equal(app.pollAt(), back, "shown again: at once");
    connected(app);
    await app.next(server.reply);
    assert.equal(app.requests.at(-1).at, back);
    assert.equal(server.starts.length, ticks + 1, "the return woke the sampler");
    await runUntil(app, server.reply, back + 20000);
    assert.equal(app.requests.filter(request => !request.hidden && request.at > back).length, 9, "2 s apart again");
    for (const request of app.requests) assert.equal(peeked(request), request.hidden);
    assert.deepEqual(dots(app), ["line", ...expected, "line"]);
    connected(app);
  }
  // A night: the 180 slots hold the last two hours, and six minutes of live samples replace them.
  const server = idleServer();
  const app = await dashboard(server.reply(0));
  await runUntil(app, server.reply, 20000);
  app.visibility(true);
  const morning = 20000 + 8 * 3600 * 1000;
  await runUntil(app, server.reply, morning);
  assert.equal(app.requests.filter(peeked).length, 720);
  assert.ok(server.starts.length < 8 * 90 + 20, server.starts.length + " samples");
  app.visibility(false);
  connected(app);
  await runUntil(app, server.reply, morning + 3000);
  assert.deepEqual(dots(app), [...Array(178).fill("dot"), "line"]);
  await runUntil(app, server.reply, morning + 361000);
  assert.deepEqual(dots(app), ["line"]);
});

test("a poll armed while the tab was visible never asks as a viewer once it is hidden", async () => {
  const app = await dashboard(idlePaced(1, { age: 0.1 }));
  assert.equal(app.pollDelay(), 1990);
  app.advance(500);
  app.visibility(true);
  assert.equal(app.pollAt(), 40000, "one idle interval after the last request");
  // Hiding again and again neither starves the peek nor adds a second one.
  app.advance(30000);
  app.visibility(true);
  assert.equal(app.pollAt(), 40000);
  // A timer that runs before the visibility event has arrived is a peek as well.
  const early = await dashboard(idlePaced(1, { age: 0.1 }));
  early.visibility(true, false);
  early.advance(1990);
  await early.next(idlePaced(2, { age: 0.1 }));
  assert.deepEqual(early.requests.map(peeked), [false, true]);
  assert.equal(early.pollDelay(), 40000);
  early.visibility(false, false);
  early.advance(40000);
  await early.next(idlePaced(3, { age: 0.1 }));
  assert.equal(peeked(early.requests.at(-1)), false, "visible at the moment of asking: a viewer");
});

test("a tab shown again is not Stale before a viewer's reply is in; then an old frame is, and a failure is Offline", async () => {
  const sources = (sequence, age) => ({
    session_sampling: { sequence, timestamp_utc: paced(sequence).timestamp_utc, status: "ok", interval_seconds: 6,
      age_seconds: age, warnings: [] },
    gpu_sampling: gpuSampling(sequence, { timestamp_utc: paced(sequence).timestamp_utc, age_seconds: age })
  });
  const sample = (sequence, age) => ({ ...idlePaced(sequence, { age }), ...sources(sequence, age) });
  const lines = app => ["status", "sessionSampling", "gpuSampling", "notice"].map(id => app.$(id).textContent).join(" | ");
  const calm = app => {
    connected(app);
    assert.equal(app.$("notice").hidden, true);
    assert.doesNotMatch(app.$("sessionSampling").textContent + app.$("gpuSampling").textContent, /stale/);
    for (const id of ["sessionSampling", "gpuSampling"]) assert.equal(app.$(id).dataset.warning, "false");
  };
  const returned = async () => {
    const app = await dashboard(sample(1, 0.1));
    app.advance(1000);
    app.visibility(true);
    app.advance(app.pollAt() - app.now());
    await app.next(sample(7, 28));
    app.advance(11000);
    app.visibility(false);
    calm(app);
    assert.equal(app.$("age").textContent, "Last sample 39s ago", "the true age");
    assert.match(app.$("gpuSampling").textContent, /age 39 s/);
    return app;
  };
  // The server may let the first viewer wait two seconds for a sample.
  const app = await returned();
  const reply = delayed();
  const request = await app.begin(reply.promise);
  for (let i = 0; i < 2; i++) {
    app.tick(1000);
    calm(app);
  }
  assert.equal(app.$("age").textContent, "Last sample 41s ago");
  reply.resolve(sample(8, 0.1));
  await request.done;
  calm(app);
  assert.equal(app.$("age").textContent, "Last sample 0s ago");
  // From here the rules of a visible page hold again.
  app.tick(6000);
  assert.match(lines(app), /Live · Stale.*GPU · ok · stale.*stopped providing fresh readings/);
  // The first viewer reply still carries an old frame: the known one, or a newer one.
  for (const sequence of [7, 8]) {
    const old = await returned();
    await old.next(sample(sequence, 41));
    assert.match(lines(old), /Live · Stale.*GPU · ok.*stale/);
  }
  for (const failure of [new Error("refused"), 503]) {
    const gone = await returned();
    await gone.next(failure);
    assert.equal(gone.$("status").textContent, "Live · Offline");
    assert.equal(gone.pollDelay(), 2000);
    await gone.next(sample(9, 0.1));
    calm(gone);
  }
  // A paused reading keeps the word it had: its age was fixed when it was read.
  const paused = await dashboard({ ...sample(1, 0.1), gpu_sampling: gpuSampling(1, { age_seconds: 9 }) });
  paused.$("freeze").click();
  const before = paused.$("gpuSampling").textContent;
  assert.match(before, /stale.*age at read 9 s/);
  paused.visibility(true);
  paused.advance(20000);
  paused.visibility(false);
  assert.equal(paused.$("gpuSampling").textContent, before);
});

test("peeks teach the pacing nothing and the return starts it afresh", async () => {
  const first = idlePaced(40, { age: 0.1, tick: 0.3 });
  const fresh = (await dashboard(first)).pollDelay();
  assert.equal(fresh, 2000 - 100 + 300 + 50);
  // Before hiding, a slow tick and a late publication are learned.
  const learned = async () => {
    const app = await dashboard(idlePaced(1, { age: 0.1 }));
    app.advance(app.pollDelay());
    await app.next(idlePaced(1, { age: 2 }));
    app.advance(app.pollDelay());
    await app.next(idlePaced(2, { age: 1.8, tick: 1.7 }));
    app.visibility(true);
    return app;
  };
  const app = await learned();
  // Repeated and old frames of an idle sampler.
  for (const [sequence, age] of [[9, 30], [9, 35], [10, 5]]) {
    app.advance(app.pollAt() - app.now());
    await app.next(idlePaced(sequence, { age, tick: 1.9 }));
    assert.equal(app.pollDelay(), 40000);
  }
  app.advance(3000);
  app.visibility(false);
  await app.next(first);
  assert.equal(app.pollDelay(), fresh);
  // The same when the reply of a peek arrives only after the return.
  const late = await learned();
  late.advance(late.pollAt() - late.now());
  await late.next(() => {
    late.visibility(false);
    return idlePaced(9, { age: 30, tick: 1.9 });
  });
  assert.deepEqual(late.requests.slice(-1).map(peeked), [true]);
  assert.equal(late.pollDelay(), 250, "at once, 250 ms after the peek's start");
  late.advance(250);
  await late.next(first);
  assert.equal(peeked(late.requests.at(-1)), false);
  assert.equal(late.pollDelay(), fresh);
});

test("while hidden a failure waits the idle interval, a refused code ends polling, and the return asks at once", async () => {
  for (const failure of [new Error("refused"), 503, 400, { schema: "other" }]) {
    const app = await dashboard(idlePaced(1, { age: 0.1 }));
    app.visibility(true);
    for (let i = 1; i <= 3; i++) {
      app.advance(app.pollAt() - app.now());
      await app.next(failure);
      assert.equal(app.pollAt(), (i + 1) * 40000);
      assert.equal(app.requests.at(-1).at, i * 40000);
    }
    assert.deepEqual(app.requests.map(peeked), [false, true, true, true]);
    app.advance(1000);
    app.visibility(false);
    assert.equal(app.pollDelay(), 0);
    await app.next(idlePaced(2, { age: 0.1 }));
    assert.equal(peeked(app.requests.at(-1)), false);
    connected(app);
    assert.equal(app.pollDelay(), 1990);
  }
  const denied = await dashboard(idlePaced(1, { age: 0.1 }));
  denied.visibility(true);
  await denied.next(401);
  assert.equal(denied.polls(), 0);
  denied.visibility(false);
  denied.visibility(true);
  denied.visibility(false);
  assert.equal(denied.polls(), 0);
  assert.equal(denied.requests.length, 2);
  assert.equal(denied.$("status").textContent, "Live · Access required");
  assert.equal(denied.storage.size, 0);
});

test("a request that hangs is given up after six seconds, also a peek in a tab that stays hidden", async () => {
  const app = await dashboard(idlePaced(1, { age: 0.1 }));
  app.visibility(true);
  for (let i = 1; i <= 2; i++) {
    app.advance(app.pollAt() - app.now());
    const { done } = await app.begin(new Promise(() => {}));
    assert.equal(app.polls(), 0);
    assert.equal(app.expire(), 6000);
    await done;
    assert.equal(app.pollAt(), (i + 1) * 40000);
  }
  assert.deepEqual(app.requests.map(peeked), [false, true, true]);
  app.visibility(false);
  assert.equal(app.$("status").textContent, "Live · Offline", "what the last peek found, until a viewer's reply is in");
  assert.equal(app.pollDelay(), 0);
  const { done } = await app.begin(new Promise(() => {}));
  assert.equal(peeked(app.requests.at(-1)), false);
  assert.equal(app.expire(), 6000);
  await done;
  assert.equal(app.$("status").textContent, "Live · Offline");
  assert.equal(app.pollDelay(), 2000);
  app.advance(2000);
  await app.next(idlePaced(2, { age: 0.1 }));
  connected(app);
});

test("after a refused code no viewer reply will come, so the source lines of a page shown again say stale", async () => {
  const sample = age => {
    const source = { timestamp_utc: paced(1).timestamp_utc, age_seconds: age };
    return { ...idlePaced(1, { age }), gpu_sampling: gpuSampling(1, source),
      session_sampling: { ...source, sequence: 1, status: "ok", interval_seconds: 6, warnings: [] } };
  };
  const old = app => {
    assert.equal(app.$("status").textContent, "Live · Access required");
    for (const id of ["sessionSampling", "gpuSampling"]) {
      assert.match(app.$(id).textContent, /ok · stale .*age 60 s/);
      assert.equal(app.$(id).dataset.warning, "true");
    }
  };
  // The dashboard was started again: the code is refused while the tab is hidden.
  const hidden = await dashboard(sample(0));
  hidden.visibility(true);
  hidden.advance(40000);
  await hidden.next(401);
  hidden.advance(20000);
  hidden.visibility(false);
  old(hidden);
  // It was refused before, and the tab is hidden and shown afterwards.
  const before = await dashboard(sample(0));
  before.advance(2000);
  await before.next(401);
  before.visibility(true);
  before.advance(58000);
  before.visibility(false);
  old(before);
  // The limit-test panel is the first to be refused, at the moment of the return.
  let refused = false;
  const panel = await dashboard(sample(0), undefined, undefined, { respond: () => refused ? 401 : testStatus() });
  panel.visibility(true);
  refused = true;
  panel.advance(39000);
  panel.visibility(false);
  await flush();
  assert.equal(panel.$("status").textContent, "Live · Access required");
  panel.advance(21000);
  panel.tick(0);
  old(panel);
});

test("fast hiding and showing leaves one polling chain in the right mode, also with a request in flight", async () => {
  const start = async () => {
    const app = await dashboard(idlePaced(1, { age: 0.1 }));
    app.advance(1000);
    return app;
  };
  const viewer = async app => {
    app.advance(app.pollAt() - app.now());
    await app.next(idlePaced(20, { age: 0.1 }));
    assert.equal(peeked(app.requests.at(-1)), false);
    assert.equal(app.pollDelay(), 1990);
    connected(app);
  };
  const peek = async app => {
    app.advance(app.pollAt() - app.now());
    await app.next(idlePaced(20, { age: 30 }));
    assert.equal(peeked(app.requests.at(-1)), true);
    assert.equal(app.pollDelay(), 40000);
  };
  // No request in flight.
  const quick = await start();
  for (let i = 0; i < 3; i++) {
    quick.visibility(true);
    assert.equal(quick.pollAt(), 40000);
    quick.advance(200);
    quick.visibility(false);
    assert.equal(quick.pollDelay(), 0);
  }
  assert.equal(quick.requests.length, 1);
  await viewer(quick);
  // A peek in flight when the tab is shown is given up, even one that would never end.
  for (const again of [false, true]) {
    const app = await start();
    app.visibility(true);
    app.advance(app.pollAt() - app.now());
    const { done } = await app.begin(new Promise(() => {}));
    app.advance(300);
    app.visibility(false);
    assert.equal(app.requests.at(-1).options.signal.aborted, true);
    if (again) app.visibility(true);
    await done;
    assert.equal(app.requests.length, 2);
    assert.equal(app.pollAt(), again ? 80000 : 40300);
    if (again) {
      await peek(app);
    } else {
      connected(app);
      await viewer(app);
    }
  }
  // Shown, hidden and shown again before the given-up peek has ended.
  const twice = await start();
  twice.visibility(true);
  const stuck = await twice.begin(new Promise(() => {}));
  for (const hidden of [false, true, false]) twice.visibility(hidden);
  await stuck.done;
  assert.equal(twice.pollDelay(), 250);
  await viewer(twice);
  // The peek's answer was already there, good or bad: it changes no word before the viewer's reply.
  for (const answer of [idlePaced(9, { age: 30 }), 503, 400]) {
    const app = await start();
    app.visibility(true);
    app.advance(app.pollAt() - app.now());
    await app.next(() => {
      app.visibility(false);
      return answer;
    });
    connected(app);
    assert.equal(app.pollDelay(), 250);
    await viewer(app);
  }
  // A viewer's request in flight when the tab is hidden, and shown again or not.
  for (const shown of [false, true]) {
    const app = await start();
    app.advance(app.pollAt() - app.now());
    const reply = delayed();
    const { done } = await app.begin(reply.promise);
    app.visibility(true);
    if (shown) app.visibility(false);
    assert.equal(app.polls(), 0);
    reply.resolve(idlePaced(2, { age: 0.1 }));
    await done;
    assert.equal(app.requests.at(-1).options.signal.aborted, false);
    assert.deepEqual(app.requests.map(peeked), [false, false]);
    assert.equal(app.pollDelay(), shown ? 1990 : 40000);
    if (shown) {
      app.tick(6000);
      assert.equal(app.$("status").textContent, "Live · Stale", "its reply ended the quiet time");
    } else {
      app.advance(39000);
      app.visibility(false);
      connected(app);
      assert.equal(app.pollDelay(), 0);
      await viewer(app);
    }
  }
});

test("a tab opened in the background peeks from the first frame on; a frame without the interval ends that", async () => {
  const app = await dashboard(new Error("not yet"));
  app.visibility(true);
  assert.equal(app.pollDelay(), 2000, "no idle interval known: as before");
  app.advance(2000);
  await app.next(idlePaced(1, { age: 0.1 }));
  assert.equal(app.pollDelay(), 40000);
  app.advance(30000);
  app.visibility(false);
  connected(app);
  assert.equal(app.pollDelay(), 0);
  app.visibility(true);
  app.advance(app.pollAt() - app.now());
  await app.next(paced(2, { age: 0.1 }));
  assert.deepEqual(app.requests.map(peeked), [false, false, true]);
  assert.equal(app.pollDelay(), 250, "a viewer again, at once");
  app.advance(250);
  await app.next(paced(3, { age: 0.1 }));
  assert.equal(peeked(app.requests.at(-1)), false);
  assert.equal(app.pollDelay(), 1990);
  app.advance(6000);
  app.visibility(false);
  assert.equal(app.$("status").textContent, "Live · Stale", "the rule of a page without idle sampling");
  // Only a positive number is an interval. A long one stays within the timer's range, and one
  // below the sampling interval does not make a hidden tab ask more often than that.
  for (const value of [null, 0, -40, "40", true, {}, NaN]) {
    const none = await dashboard(idlePaced(1, { age: 0.1 }, value));
    none.visibility(true);
    assert.equal(none.pollDelay(), 1990, String(value));
    none.advance(1990);
    await none.next(idlePaced(2, { age: 0.1 }, value));
    assert.equal(peeked(none.requests.at(-1)), false);
  }
  for (const [value, delay] of [[1e300, 2 ** 31 - 1], [31536000, 2 ** 31 - 1], [0.001, 2000], [2, 2000]]) {
    const odd = await dashboard(idlePaced(1, { age: 0.1 }, value));
    odd.visibility(true);
    assert.equal(odd.pollDelay(), delay);
  }
});

// One session with a server that names no idle interval: hidden for a while, late publications,
// failures, throttled timers, fast changes. Returns when each request went out, and what the
// header said along the way.
async function olderServerSession(keys) {
  const server = sampler({ offset: 900 });
  const plus = data => ({ ...data, sampling: { ...data.sampling, ...keys } });
  const read = now => plus(server.read(now));
  const app = await dashboard(read(0));
  app.latency(15);
  const words = [];
  const look = () => {
    app.tick(0);
    words.push(app.$("status").textContent.slice("Live · ".length));
  };
  const polls = async (...replies) => {
    for (const reply of replies) {
      app.advance(Math.max(0, app.pollAt() - app.now()));
      await app.next(reply);
    }
  };
  await polls(read, read, read);
  look();
  app.visibility(true);
  await polls(read, read, read, 503, read, new Error("refused"), 400, read);
  const repeated = plus(paced(server.seen.at(-1), { age: 2.1 }));
  await polls(repeated, repeated, read, plus(paced(server.seen.at(-1), { age: 6, status: "error" })), read);
  app.advance(400);
  app.visibility(false);
  look();
  await polls(read, read);
  for (let i = 0; i < 3; i++) {
    app.visibility(true);
    app.advance(100);
    app.visibility(false);
    await polls(read);
  }
  look();
  await polls(read, read, read);
  // A browser that holds the timers of a hidden tab back.
  app.visibility(true);
  app.advance(9000);
  await app.next(read);
  app.advance(9000);
  app.visibility(false);
  look();
  await polls(read);
  look();
  for (const during of [[true], [false], [true, false], [false, true, false]]) {
    app.visibility(!during[0]);
    await polls(now => {
      during.forEach(hidden => app.visibility(hidden));
      return read(now);
    });
    await polls(read);
    look();
  }
  app.visibility(true);
  await polls(read, 401);
  app.visibility(false);
  look();
  assert.equal(app.polls(), 0);
  for (const { url, options } of app.requests) {
    assert.equal(url, "/api/snapshot");
    const { headers, signal, ...rest } = options;
    assert.deepEqual({ ...headers }, { Authorization: "Bearer " + token });
    assert.deepEqual(rest, { mode: "same-origin", redirect: "error", cache: "no-store", credentials: "omit" });
  }
  return { times: app.requests.map(request => request.at), words };
}

test("without idle sampling the page sends the requests of the 0.9.1 page and keeps its Stale rule", async () => {
  // Recorded from the page of tag v0.9.1 with this function (delta_resource/static/app.js at 4c443d4).
  const recorded = {
    times: [0, 1190, 3190, 5190, 7190, 9190, 11190, 13190, 15205, 17190, 19205, 21220, 23190, 23455, 23970, 25290,
      27305, 27720, 29190, 29440, 29690, 31190, 34390, 35990, 37590, 46605, 55620, 55870, 57190, 59190, 61190,
      61440, 63190, 65190, 67190, 69190, 71190],
    words: ["Connected", "Connected", "Connected", "Stale", "Connected", "Connected", "Connected", "Connected",
      "Connected", "Access required"]
  };
  for (const keys of [{}, { idle_interval_seconds: null, idle_after_seconds: null, idle: false, span_seconds: 2 }]) {
    assert.deepEqual(await olderServerSession(keys), recorded);
  }
});

const sums = (count, cpu, memory, tasks, missing = {}) => ({
  count, cpu_percent_one_core: cpu, memory_bytes: memory, tasks,
  missing: { cpu_percent_one_core: 0, memory_bytes: 0, tasks: 0, ...missing }
});

test("unlisted processes show their count and sums; lower bounds, null sums and null objects never read as zero", async () => {
  const busy = (sequence, discovery) => processFrame(sequence, sampleProcesses,
    { truncated: true, total_seen: 700, sampled: 700, returned: 4, ...discovery });
  const app = await dashboard(busy(1, {
    totals: sums(700, 230.5, 12 * 1024 * MiB, 1204, { cpu_percent_one_core: 12 }),
    omitted: sums(696, 12.5, 1.5 * 1024 * MiB, 340, { cpu_percent_one_core: 40 })
  }));
  const { $, next } = app;
  const notice = () => $("processNotice").textContent;
  assert.match(notice(), /Truncated list\. 696 processes not listed: CPU at least 12\.5% \/ core \(40 not measured\) · RSS 1\.5 GiB · Threads 340\./);
  assert.doesNotMatch(notice(), /Some processes are missing/);
  assert.match($("processScope").textContent,
    /returned.*All sampled · CPU at least 230\.5% \/ core \(12 not measured\) · RSS 12 GiB · Threads 1,204$/);
  // No counted process has a CPU rate yet, three have no RSS reading, and an unknown missing count.
  await next(busy(2, {
    totals: { ...sums(700, null, 12 * 1024 * MiB, 1204, { cpu_percent_one_core: 700 }) },
    omitted: { ...sums(1, null, 8 * MiB, 2, { cpu_percent_one_core: 1, memory_bytes: 3, tasks: null }) }
  }));
  assert.match(notice(), /1 process not listed: CPU unavailable · RSS at least 8 MiB \(3 not measured\) · Threads at least 2\./);
  assert.match($("processScope").textContent, /All sampled · CPU unavailable · RSS 12 GiB · Threads 1,204$/);
  // Failed sums: both objects null.
  await next(busy(3, { totals: null, omitted: null }));
  assert.match(notice(), /Truncated list\. Some processes are missing\. Totals for unlisted processes unavailable\./);
  assert.match($("processScope").textContent, /All sampled · totals unavailable$/);
  // A malformed object is unavailable too, and nothing omitted adds no sentence.
  await next(busy(4, { totals: { count: "700" }, omitted: sums(0, 0, 0, 0), truncated: false, returned: 700 }));
  assert.match($("processScope").textContent, /All sampled · totals unavailable$/);
  assert.doesNotMatch(notice(), /not listed|unavailable/);
  for (const text of [notice(), $("processScope").textContent]) assert.doesNotMatch(text, /CPU (at least )?0%/);
  // An older server sends neither field; an unavailable census shows no sums.
  await next(busy(5, {}));
  assert.match(notice(), /Truncated list\. Some processes are missing\./);
  assert.doesNotMatch($("processScope").textContent + notice(), /All sampled|not listed|Totals/);
  await next(processFrame(6, [], { status: "unavailable", totals: null, omitted: null }));
  assert.doesNotMatch($("processScope").textContent + notice(), /All sampled|not listed|Totals/);
});

test("expected process gaps are quiet notes once the server classifies its census; failures stay warnings", async () => {
  // A 0.9.0 census: the table stops at its row cap, the totals cover every sampled process,
  // three processes have readings the kernel withholds. Rule 13: counts and notes, no warning.
  const capped = (sequence, discovery = {}, extra = {}) => processFrame(sequence, sampleProcesses, {
    truncated: true, total_seen: 700, sampled: 700, returned: 4,
    totals: sums(700, 230.5, 12 * 1024 * MiB, 1204, { cpu_percent_one_core: 12 }),
    omitted: sums(696, 12.5, 1.5 * 1024 * MiB, 340, { cpu_percent_one_core: 40 }),
    notes: ["Showing 4 of 700 sampled processes; the totals cover all of them.",
      "3 listed processes have readings that the kernel does not let this user read."],
    expected_gaps: { not_returned: 696, exited_during_scan: false, readings_withheld: 3, rate_pending: 0 },
    ...discovery
  }, extra);
  const { $, next } = await dashboard(capped(1));
  assert.equal($("status").textContent, "Live · Connected");
  assert.equal($("processNotice").hidden, true);
  assert.equal($("processNotes").hidden, false);
  assert.equal($("processNotes").textContent, "Showing 4 of 700 sampled processes; the totals cover all of them. " +
    "3 listed processes have readings that the kernel does not let this user read. " +
    "696 processes not listed: CPU at least 12.5% / core (40 not measured) · RSS 1.5 GiB · Threads 340.");
  // A selected process's own notes describe its readings: neutral, never the warning box.
  $("processSearch").scrub("wrapper");
  assert.equal($("explain").textContent, "Several rules matched.");
  assert.equal($("coverage").textContent, "");
  // A real failure is still a warning, beside the quiet notes.
  await next(capped(2, { status: "partial", coverage: ["Process discovery reached its bounded sampling limit."] },
    { sampling: { status: "partial", age_seconds: 0, warnings: ["Generic process observations are incomplete."] } }));
  assert.match($("status").textContent, /Partial/);
  assert.equal($("processNotice").textContent, "Partial coverage. Process discovery reached its bounded sampling limit.");
  assert.match($("processNotes").textContent, /^Showing 4 of 700.*696 processes not listed/);
  // A census the server did not classify (a snapshot without issue codes, or a server before
  // 0.9.0) keeps the earlier warning for the truncated table.
  await next(capped(3, { expected_gaps: null, notes: [] }));
  assert.match($("processNotice").textContent, /^Truncated list\. 696 processes not listed: CPU at least 12\.5%/);
  assert.equal($("processNotes").hidden, true);
  await next(capped(4, { expected_gaps: undefined, notes: undefined }));
  assert.match($("processNotice").textContent, /^Truncated list\. 696 processes not listed/);
  assert.equal($("processNotes").hidden, true);
});

test("agents waiting for confirmation are recognised by reason code, by the sentence only without codes", async () => {
  const row = (id, reasons, coverage) => ({ id, instance_key: null, name: "claude " + id, mapping_status: "unavailable",
    metrics: { cpu_percent_one_core: null, memory_bytes: null }, coverage, ...(reasons && { reasons }) });
  const sentence = "Waiting for current Orca metadata.";
  const app = await dashboard(orcaFrame(1, 1, {}, { sessions: [
    // The code, its sentence cut by the server's six-note limit.
    row("s1", ["cpu_baseline", "metadata_stale"], ["A.", "B.", "C.", "D.", "E.", "F."]),
    // Codes present without metadata_stale: a sentence alone does not count.
    row("s2", ["cpu_baseline"], [sentence]),
    // No codes at all (an older server): the sentence is the fallback.
    row("s3", null, [sentence])
  ] }));
  app.$("sessions").click();
  const shown = id => app.$("rows").children.find(tr => tr.textContent.includes("claude " + id)).textContent;
  assert.match(shown("s1"), /waiting for confirmation/);
  assert.doesNotMatch(shown("s2"), /waiting for confirmation/);
  assert.match(shown("s3"), /waiting for confirmation/);
});

test("GPU mode, Orca metadata age and its warning, and agents waiting for confirmation", async () => {
  const meta = (age, extra = {}) => ({ metadata_status: "ok", metadata_sequence: 3, metadata_age_seconds: age,
    metadata_interval_seconds: 30, ...extra });
  const waiting = { id: "s2", instance_key: null, name: "claude 5678", mapping_status: "unavailable",
    metrics: { cpu_percent_one_core: null, memory_bytes: null }, coverage: ["Waiting for current Orca metadata."] };
  const app = await dashboard(orcaFrame(1, 1, meta(14), {
    gpu_sampling: gpuSampling(1, { mode: "stream" }), sessions: [session(10), waiting]
  }));
  const { $, next, tick } = app;
  assert.match($("gpuSampling").textContent, /GPU · ok · age 0 s · 2 s target · stream mode/);
  assert.match($("gpuSampling").title, /long-running nvidia-smi/);
  // A stream reading's time is its arrival, so the label does not call it a query start.
  assert.match($("gpuTime").textContent, /^Received · /);
  assert.match($("sessionSampling").textContent, /Orca · ok · .* · 6 s target · metadata 14 s old/);
  assert.equal($("sessionSampling").dataset.warning, "false");
  tick(1000);
  assert.match($("sessionSampling").textContent, /metadata 15 s old/);
  // A new agent is withheld until confirmed: normal, not an error.
  $("sessions").click();
  assert.match($("rows").textContent, /claude 5678Orca · Observe only · waiting for confirmation/);
  assert.doesNotMatch($("rows").textContent, /unavailable/);
  $("rows").children.find(tr => /claude/.test(tr.textContent)).cells[0].firstChild.click();
  assert.match($("context").textContent, /Mapping · waiting for confirmation/);
  assert.match($("coverage").textContent, /Waiting for Orca to confirm this new or replaced agent, normally about 10 s/);
  // A one-shot GPU and metadata past twice its interval, with the server's warning.
  await next(orcaFrame(2, 1, meta(61, { metadata_status: "error" }), {
    gpu_sampling: gpuSampling(2, { mode: "oneshot" }), sessions: [session(10)]
  }));
  assert.match($("gpuSampling").textContent, /one-shot mode/);
  assert.match($("gpuSampling").title, /stream is retried/);
  assert.match($("gpuTime").textContent, /^Query started · /);
  await next(orcaFrame(3, 1, { ...meta(63, { metadata_status: "error" }),
    warnings: ["Orca session identities may be out of date."] }, { gpu_sampling: gpuSampling(3, { mode: "bogus" }) }));
  const orca = $("sessionSampling").textContent;
  assert.match(orca, /metadata 63 s old · last metadata refresh failed · Orca session identities may be out of date\./);
  assert.equal($("sessionSampling").dataset.warning, "true");
  assert.doesNotMatch($("gpuSampling").textContent, /mode/);
  $("freeze").click();
  tick(5000);
  assert.match($("sessionSampling").textContent, /metadata 63 s old at read/);
  // A newly adopted refresh; the amber colour follows the age as it grows between polls.
  $("latest").click();
  await next(orcaFrame(4, 2, meta(59, { metadata_sequence: 4 }), { gpu_sampling: gpuSampling(4) }));
  assert.equal($("sessionSampling").dataset.warning, "false");
  tick(2000);
  assert.match($("sessionSampling").textContent, /metadata 61 s old/);
  assert.equal($("sessionSampling").dataset.warning, "true");
  // Before the first refresh, and in process-only mode.
  await next(orcaFrame(5, 2, meta(null, { metadata_status: "waiting", metadata_sequence: 0 })));
  assert.match($("sessionSampling").textContent, /metadata pending/);
  await next(orcaFrame(6, 2, meta(null, { metadata_status: "disabled" })));
  assert.doesNotMatch($("sessionSampling").textContent, /metadata/);
});

test("the monitor's own CPU and memory appear beside the sampling status, unavailable when unknown", async () => {
  const own = (sequence, cpu, children, rss = 40 * MiB, stamp) => ({
    ...paced(sequence, { stamp }), monitor: { tick_seconds: 0.04, cpu_seconds: cpu, children_cpu_seconds: children, rss_bytes: rss }
  });
  const app = await dashboard(own(1, 1, 0.2));
  const { $ } = app;
  // Frames 2 s apart on this page's clock, each read as soon as it is out.
  const next = data => {
    app.advance(2000);
    return app.next(data);
  };
  assert.equal($("cost").hidden, false);
  assert.equal($("cost").textContent, "Monitor · CPU — · RSS 40 MiB", "one frame has no rate yet");
  await next(own(2, 1.02, 0.21));
  assert.equal($("cost").textContent, "Monitor · CPU 1.5% / core · RSS 40 MiB");
  // Up to the last 30 s: 16 frames 2 s apart, 10 ms of CPU each.
  for (let i = 3; i <= 18; i++) await next(own(i, 1.02 + (i - 2) * 0.01, 0.21));
  assert.equal($("cost").textContent, "Monitor · CPU 0.5% / core · RSS 40 MiB");
  // The server's wall clock steps back 30 s: the time between frames comes
  // from ages on this page's clock, so the rate stays 0.5%.
  for (let i = 19; i <= 22; i++) {
    await next(own(i, 1.02 + (i - 2) * 0.01, 0.21, 40 * MiB, Date.UTC(2001, 0, 1) + i * 2000 - 30000));
    assert.equal($("cost").textContent, "Monitor · CPU 0.5% / core · RSS 40 MiB", "after a clock step, frame " + i);
  }
  await next(own(23, 2, null, null));
  assert.equal($("cost").textContent, "Monitor · CPU — · RSS —");
  await next(own(24, 0.5, 0.1));
  assert.equal($("cost").textContent, "Monitor · CPU — · RSS 40 MiB", "a lower counter is no rate");
  await next({ ...paced(25), monitor: null });
  assert.equal($("cost").textContent, "Monitor · cost unavailable");
  const older = await dashboard(frame(1));
  assert.equal(older.$("cost").hidden, true);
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

// Session rows of a 0.9.0 server (dashboard._sessions, dashboard._local_row) and its
// session_discovery block. Every value is synthetic.
const sessionMetrics = (cpu = 12.5, memory = 300 * MiB) => ({
  cpu_percent_one_core: cpu, cpu_percent_machine: cpu / 8, memory_bytes: memory, memory_peak_bytes: null,
  swap_bytes: null, tasks: 40, processes: 3, cpu_usage_seconds: null, throttled_periods: null,
  throttled_seconds: null, oom_kills: null, pids_limit_hits: null
});
function localRow(id, extra = {}) {
  return {
    id, instance_key: "k-" + id, agent: "claude", name: "claude " + id.split(":")[1].slice(0, 12),
    mapping_status: "verified", control_mode: "observe_only", metrics: sessionMetrics(), coverage: [], reasons: [],
    source: "agent_file", evidence: "claude_session_file", root_pid: 4242, terminal: "pts/3", age_seconds: 7384.2,
    nested_agents: 0, missing: { cpu_percent_one_core: 0, memory_bytes: 0, tasks: 0 }, ...extra
  };
}
const claudeRow = (extra = {}) => localRow("claude:7d41c3b0-1f2a-4c3b-9d8e-0123456789ab", extra);
const treeRow = (pid, agent = "gemini", extra = {}) => localRow("tree:" + agent + ":" + String(pid).padStart(32, "0"), {
  agent, name: agent + " pid " + pid, mapping_status: "unmapped", source: "process_tree", evidence: "process_tree",
  root_pid: pid, terminal: "pts/4", reasons: ["no_session_identity"],
  coverage: ["No session identity; showing the process tree."], ...extra
});
const multipleRow = (extra = {}) => localRow("tree:codex:" + "5".repeat(32), {
  agent: "codex", name: "codex pid 5100", mapping_status: "ambiguous", evidence: "codex_rollout_descriptor",
  root_pid: 5100, terminal: "pts/5", sessions_count: 3, reasons: ["multiple_sessions"],
  coverage: ["This process serves several sessions; their use cannot be separated."], ...extra
});
const orcaRow = (extra = {}) => ({
  id: "orca:e1112d29-0a3b-4c5d", instance_key: "orca-key", agent: "claude", name: "claude e1112d29-0a3",
  mapping_status: "verified", control_mode: "observe_only", metrics: sessionMetrics(20, 500 * MiB), coverage: [],
  reasons: [], source: "orca", evidence: "orca_pane_and_procfs", root_pid: 900, ...extra
});
const sourceStates = (states = {}) => Object.fromEntries(Object.entries({
  orca: ["disabled", 0], claude: ["working", 1], codex: ["disabled", 0], process_tree: ["working", 0], ...states
}).map(([name, [state, rows]]) => [name, { enabled: state !== "disabled", state, rows }]));
const noRoots = { seen: 0, shown: 0, orca: 0, settling: 0, held: 0, hidden: 0, truncated: 0, invalid: 0, nested: 0, excluded: 0 };
function sessionsFrame(sequence, sessions, discovery = {}, extra = {}) {
  return frame(sequence, {
    session_sampling: {
      sequence, timestamp_utc: frame(sequence).timestamp_utc, status: "ok", interval_seconds: 2, age_seconds: 0,
      warnings: [], consecutive_failures: 0, retry_after_seconds: null, metadata_status: "disabled",
      metadata_sequence: 0, metadata_age_seconds: null, metadata_interval_seconds: 30
    },
    session_discovery: {
      status: "ok", sources: sourceStates(), rows: sessions.length,
      roots: { ...noRoots, seen: sessions.length, shown: sessions.length }, labels: [], notes: [], coverage: [],
      ...discovery
    },
    sessions, ...extra
  });
}
const rowText = ($, name) => $("rows").children.find(tr => tr.textContent.includes(name))?.textContent;
const selectRow = ($, name) => $("rows").children.find(tr => tr.textContent.includes(name)).cells[0].firstChild.click();

test("session rows name their source, state and terminal; a tree-only row is an ordinary measured row", async () => {
  const { $ } = await dashboard(sessionsFrame(1, [orcaRow(), claudeRow(), multipleRow(), treeRow(5000)]));
  $("sessions").click();
  assert.equal($("rows").children.length, 4);
  assert.equal(rowText($, "claude e1112d29"), "claude e1112d29-0a3Orca · verified20%500 MiB");
  assert.equal(rowText($, "claude 7d41c3b0"), "claude 7d41c3b0-1f2Agent record · verified · pts/312.5%300 MiB");
  assert.equal(rowText($, "codex pid 5100"), "codex pid 5100Agent record · ambiguous, 3 sessions · pts/512.5%300 MiB");
  // By design: no session ID, its own measurements, no warning word anywhere in the row.
  assert.equal(rowText($, "gemini pid 5000"), "gemini pid 5000Process tree only · no session ID · pts/412.5%300 MiB");
  assert.doesNotMatch($("rows").textContent, /unmapped|Observe only|Orca · (?!verified)/);
  selectRow($, "gemini pid 5000");
  assert.equal($("charts").hidden, false, "a tree-only row has charts: its sums are kernel facts");
  assert.match($("cpuChart").textContent, /12\.5%/);
  assert.match($("memoryChart").textContent, /300 MiB/);
  assert.equal($("rows").children.find(tr => tr.textContent.includes("gemini")).cells[0].firstChild.title,
    "tree:gemini:" + "0".repeat(28) + "5000");
});

test("labels are the readable name, set as text: markup stays literal and a long label is whole on hover", async () => {
  const markup = "<img src=x onerror=alert(1)>";
  const long = "a-very-long-session-name-that-the-list-cannot-show-in-one-line-x";
  const { $, next } = await dashboard(sessionsFrame(1, [
    claudeRow({ labels: { name: markup, directory: "<b>dir</b>" } }),
    treeRow(5000, "gemini", { labels: { directory: long } }),
    treeRow(5001, "gemini", { labels: { directory: long } })
  ], { labels: ["directory", "name"] }));
  $("sessions").click();
  const rows = $("rows").children;
  const strong = tr => tr.cells[0].firstChild.descendants().find(el => el.tag === "strong").textContent;
  assert.equal(strong(rows[0]), markup);
  assert.equal(rows[0].cells[0].firstChild.descendants().find(el => el.tag === "small").textContent,
    "claude in <b>dir</b> · Agent record · verified · pts/3 · PID 4242");
  assert.ok(rows[0].descendants().some(el => el.tag === "bdi" && el.textContent === "<b>dir</b>"));
  assert.ok($("rows").descendants().every(el => !["img", "b", "script", "a"].includes(el.tag)));
  // The session name first; the directory beside it; the whole label in the name's tooltip and the inspector.
  assert.equal(rows[0].cells[0].firstChild.descendants().find(el => el.tag === "strong").title, markup);
  assert.equal($("name").textContent, markup);
  assert.equal($("name").descendants().length, 1);
  // Two rows with the same label differ by root PID; the whole label is in the tooltip.
  assert.equal(strong(rows[1]), long);
  assert.match(rows[1].textContent, /gemini · Process tree only · no session ID · pts\/4 · PID 5000/);
  assert.match(rows[2].textContent, /PID 5001/);
  assert.equal(rows[1].cells[0].firstChild.descendants().find(el => el.tag === "strong").title, long);
  // Without labels the generated name stays, with no agent prefix and no PID beyond its own.
  await next(sessionsFrame(2, [claudeRow(), treeRow(5000)]));
  assert.equal(rowText($, "claude 7d41c3b0"), "claude 7d41c3b0-1f2Agent record · verified · pts/312.5%300 MiB");
});

test("local sums with members that lack a value are lower bounds; Orca rows and full sums are not", async () => {
  const { $, next } = await dashboard(sessionsFrame(1, [
    claudeRow({ missing: { cpu_percent_one_core: 2, memory_bytes: 1, tasks: 1 }, reasons: ["partial_baseline", "missing_counters"] }),
    treeRow(5000, "gemini", { missing: null, reasons: ["no_session_identity", "partial_baseline"] }),
    orcaRow({ reasons: ["partial_baseline"] })
  ]));
  $("sessions").click();
  assert.match(rowText($, "claude 7d41c3b0"), /≥ 12\.5%≥ 300 MiB$/);
  assert.match(rowText($, "gemini pid 5000"), /≥ 12\.5%300 MiB$/, "partial_baseline without counts: CPU only");
  assert.match(rowText($, "claude e1112d29"), /verified20%500 MiB$/, "on an Orca row the code means no rate, not a bound");
  await next(sessionsFrame(2, [claudeRow({ metrics: sessionMetrics(null, null), missing: { cpu_percent_one_core: 3,
    memory_bytes: 3, tasks: 3 } })]));
  assert.match(rowText($, "claude 7d41c3b0"), /pts\/3——$/, "an unknown sum is a dash, never a bound");
});

test("frames from an older server and unknown values from a newer one keep every row readable", async () => {
  // 0.8.0: no source, evidence, terminal or labels; every row is an Orca row.
  const legacy = { ...session(10), reasons: [] };
  const { $, next } = await dashboard(orcaFrame(1, 1, {}, { sessions: [legacy] }));
  assert.equal(rowText($, "codex 1234"), "codex 1234Orca · Observe only · verified10%64 MiB");
  // A newer server: unknown source, evidence, state and malformed fields.
  await next(sessionsFrame(2, [
    localRow("lock:1", { name: "agy 1", agent: "agy", source: "agy_lock_file", evidence: "agy_lock", mapping_status: "pending",
      terminal: 7, root_pid: "4242", labels: "not-an-object", missing: [], nested_agents: -1, reasons: ["future_code", 3] }),
    localRow("tree:x:" + "1".repeat(32), { name: "custom pid 77", source: null, evidence: null, mapping_status: "unmapped",
      labels: { name: 42, directory: "" }, reasons: null })
  ]));
  $("sessions").click();
  assert.equal(rowText($, "agy 1"), "agy 1Other source · pending12.5%300 MiB");
  assert.equal(rowText($, "custom pid 77"), "custom pid 77Other source · unmapped · pts/312.5%300 MiB");
});

const paragraphTexts = el => el.children.map(p => p.textContent);
const reasonSentence = code => ({
  no_session_identity: "No session ID: the monitor reads session records only from Claude Code and, when switched on, " +
    "Codex, and has none for this process. The readings do not depend on it.",
  agent_file_unreadable: "The agent's session record could not be read safely, so the row shows the process tree. " +
    "Check that the agent's configuration directory belongs to you and is not writable by others."
})[code];
const trustSentence = /^A session record is the agent's own statement: the checks guard against accidents, such as a reused PID or a record left by a crashed process, not against a program of your user that wants to mislead\.$/;

test("the inspector says what was checked for each source and evidence, with the trust statement for agent records", async () => {
  const codex = localRow("codex:019a2b3c-4d5e", { agent: "codex", name: "codex 019a2b3c-4d5", evidence: "codex_rollout_descriptor",
    terminal: null, nested_agents: 2 });
  const terminalOnly = orcaRow({ id: "terminal:term_abc", name: "codex abc", evidence: "orca_terminal_and_procfs", root_pid: 901 });
  const listed = orcaRow({ id: "orca:gone", name: "claude gone", mapping_status: "unavailable", evidence: "orca_metadata",
    root_pid: null, metrics: sessionMetrics(null, null), reasons: ["no_local_root"], coverage: ["No matching local process."] });
  const { $ } = await dashboard(sessionsFrame(1, [claudeRow(), codex, multipleRow(), treeRow(5000), orcaRow(), terminalOnly, listed]));
  $("sessions").click();
  const shown = name => {
    selectRow($, name);
    return { explain: paragraphTexts($("explain")), warning: $("coverage").textContent };
  };
  let view = shown("claude 7d41c3b0");
  assert.equal(view.explain[0], "The session ID comes from Claude Code's own session record and was cross-checked " +
    "against this exact process: the same PID, start time and PID namespace.");
  assert.match(view.explain[1], trustSentence);
  assert.equal(view.explain.length, 2);
  assert.equal(view.warning, "");
  assert.equal($("context").textContent.split("  /  ").slice(0, 3).join(" | "),
    "Mapping · verified | Source · Claude Code session record | Running 2 h 3 min");
  assert.equal($("metrics").textContent, "Threads40Processes3Root PID4242Terminalpts/3");
  assert.equal($("ids").textContent, "Session claude:7d41c3b0-1f2a-4c3b-9d8e-0123456789ab");
  view = shown("codex 019a2b3c");
  assert.match(view.explain[0], /^The session ID comes from the conversation file this Codex process keeps open and was cross-checked/);
  assert.match(view.explain[1], trustSentence);
  assert.equal(view.explain[2], "Includes 2 other agent processes started inside it.");
  assert.equal($("metrics").textContent, "Threads40Processes3Root PID4242", "no terminal, no terminal cell");
  view = shown("codex pid 5100");
  assert.deepEqual(view.explain, [
    "The agent's own record was read, but it does not give this process exactly one session of its own, so the row has no session ID.",
    view.explain[1],
    "This process serves 3 sessions at once, so their use cannot be told apart: the readings cover all of them and the row has no session ID."]);
  assert.match(view.explain[1], trustSentence);
  assert.equal(view.warning, "", "several sessions in one process is not a failure");
  assert.match($("context").textContent, /Mapping · ambiguous, 3 sessions  \/  Source · Codex conversation file/);
  assert.match($("ids").textContent, /^Row tree:codex:/);
  view = shown("gemini pid 5000");
  assert.deepEqual(view.explain, [
    "Only the process tree is known: this agent process and everything it started, as the kernel lists them. The row has no session ID.",
    "No session ID: the monitor reads session records only from Claude Code and, when switched on, Codex, and has none for this process. The readings do not depend on it."]);
  assert.equal(view.warning, "", "a tree-only row is not a warning");
  assert.match($("context").textContent, /^Mapping · no session ID  \/  Source · Process tree only  \/  Running 2 h 3 min/);
  view = shown("claude e1112d29");
  assert.deepEqual(view.explain, ["Orca's mapping was verified: the agent in this Orca terminal pane is this exact process tree, " +
    "checked in the kernel's process table."]);
  assert.equal($("metrics").textContent, "Threads40Processes3Root PID900");
  assert.doesNotMatch($("context").textContent, /Running/, "Orca rows carry no age");
  view = shown("codex abc");
  assert.deepEqual(view.explain, ["Orca's terminal was verified against this exact process tree. Orca gave no session ID, " +
    "so the row is named after its terminal."]);
  view = shown("claude gone");
  assert.deepEqual(view.explain, [
    "Orca lists this session, but no process on this machine is verified for it in this observation, so it has no readings.",
    "Orca lists this session, but no matching agent process runs on this machine. It may have ended or run elsewhere."]);
  assert.equal(view.warning, "");
});

// Every code dashboard._REASONS can send (tests/test_dashboard_frontend.py checks this list against
// the server), and the ones that are failures of the monitor under contract rule 13.
const serverReasons = ["cpu_baseline", "membership_changed", "member_changed", "cpu_reset", "cpu_count_unavailable",
  "instance_changed", "partial_baseline", "missing_counters", "nested_overlap", "member_limit", "metadata_incomplete",
  "census_incomplete", "no_local_root", "identity_conflict", "unreadable_identity", "terminal_inactive",
  "pid_namespace_mismatch", "metadata_stale", "no_session_identity", "agent_file_settling", "agent_file_stale",
  "agent_file_unreadable", "agent_file_unsupported", "multiple_sessions"];
const failureCodes = new Set(["agent_file_unreadable", "agent_file_unsupported", "identity_conflict", "census_incomplete",
  "member_limit", "missing_counters", "metadata_incomplete", "unreadable_identity", "cpu_reset", "cpu_count_unavailable"]);

test("every reason code has its own sentence; failures are warnings and every other code a neutral note", async () => {
  const rows = serverReasons.flatMap(code => [
    treeRow(6000 + serverReasons.indexOf(code), "gemini", { name: "local " + code, reasons: [code],
      coverage: ["Server sentence for " + code + "."] }),
    orcaRow({ id: "orca:" + code, name: "orca " + code, reasons: [code], coverage: ["Server sentence for " + code + "."] })
  ]);
  const { $ } = await dashboard(sessionsFrame(1, rows));
  $("sessions").click();
  const seen = new Map();
  for (const code of serverReasons) {
    for (const kind of ["local", "orca"]) {
      selectRow($, kind + " " + code);
      const explain = paragraphTexts($("explain"));
      const warning = $("coverage").textContent;
      const text = failureCodes.has(code) ? warning : explain.at(-1);
      assert.ok(text && !/this page does not know|Server sentence/.test(text), kind + " " + code + ": " + text);
      assert.match(text, /^[A-Z].*\.$/, "one plain sentence or two: " + text);
      if (failureCodes.has(code)) assert.equal(explain.length, 1, "only the evidence sentence is neutral: " + code);
      else assert.equal(warning, "", "an expected gap is never a warning: " + code);
      seen.set(kind + " " + code, text);
    }
  }
  // Distinct sentences: a code's local and Orca meanings differ only where the server's do.
  const local = new Set(["partial_baseline", "missing_counters", "pid_namespace_mismatch", "identity_conflict",
    "nested_overlap", "member_changed"]);
  for (const code of serverReasons) {
    assert.equal(seen.get("local " + code) !== seen.get("orca " + code), local.has(code), code);
  }
  assert.equal(new Set([...seen.values()]).size, serverReasons.length + local.size);
  // Each says what it means and, where there is one, what to do.
  assert.match(seen.get("local agent_file_unreadable"), /Check that the agent's configuration directory belongs to you/);
  assert.match(seen.get("local agent_file_unsupported"), /A monitor update may add support\.$/);
  assert.match(seen.get("orca metadata_incomplete"), /Check that Orca is running\.$/);
  assert.match(seen.get("local identity_conflict"), /^Another agent process claims the same session ID/);
  assert.match(seen.get("orca metadata_stale"), /^Waiting for Orca to confirm this new or replaced agent/);
  assert.match(seen.get("local multiple_sessions"), /serves several sessions at once/, "no count: no number");
  assert.match(seen.get("local partial_baseline"), /^Some processes in this tree have no CPU rate yet, so the CPU shown is a lower bound\.$/);
});

test("counts, lower bounds and unknown codes read correctly in the inspector", async () => {
  const bounded = claudeRow({ reasons: ["partial_baseline", "missing_counters"],
    missing: { cpu_percent_one_core: 1, memory_bytes: 2, tasks: 2 } });
  const future = localRow("future:1", { name: "agy 1", agent: "agy", source: "agy_lock_file", evidence: "agy_lock",
    reasons: ["future_code", "no_session_identity"] });
  const newEvidence = claudeRow({ id: "claude:other", name: "claude other", evidence: "claude_lock_v2" });
  const { $ } = await dashboard(sessionsFrame(1, [bounded, future, newEvidence, treeRow(5000, "gemini", { reasons: [], coverage: [] })]));
  $("sessions").click();
  selectRow($, "claude 7d41c3b0");
  assert.equal(paragraphTexts($("explain"))[2], "1 process in this tree has no CPU rate yet, so the CPU shown is a lower bound.");
  assert.equal($("coverage").textContent,
    "Some processes in this tree had no readable memory or thread counters, so those sums are lower bounds.");
  assert.match($("cpuChart").textContent, /Lower bound · 1\.6% of machine/);
  assert.match($("memoryChart").textContent, /Lower bound · Shared pages may overlap/);
  assert.match($("metrics").textContent, /^Threads≥ 40Processes3/);
  selectRow($, "agy 1");
  assert.deepEqual(paragraphTexts($("explain")).slice(0, 2), [
    "This row comes from a source this page does not know (“agy lock file”); a newer monitor may explain it.",
    "The monitor reported “future code”, which this page does not know; a newer monitor may explain it."]);
  assert.equal($("coverage").textContent, "", "an unknown code is neutral");
  assert.match($("context").textContent, /Source · Unknown “agy lock file”/);
  selectRow($, "claude other");
  assert.equal(paragraphTexts($("explain"))[0],
    "This page does not know how the session was checked (“claude lock v2”); a newer monitor may explain it.");
  // A tree row without codes: the evidence sentence alone.
  selectRow($, "gemini pid 5000");
  assert.equal(paragraphTexts($("explain")).length, 1);
});

test("rows of an older server keep their sentences as before, also when they carry codes", async () => {
  const waiting = { id: "s2", instance_key: null, name: "claude 5678", mapping_status: "unavailable",
    metrics: { cpu_percent_one_core: null, memory_bytes: null }, coverage: ["Waiting for current Orca metadata.", "Odd note."] };
  const coded = { ...session(10), id: "s3", name: "codex 0.8", reasons: ["cpu_baseline", "nested_overlap"],
    coverage: ["Waiting for a second CPU sample.", "Nested process trees overlap."] };
  const { $ } = await dashboard(orcaFrame(1, 1, {}, { sessions: [waiting, coded] }));
  $("sessions").click();
  selectRow($, "claude 5678");
  assert.equal($("explain").children.length, 0);
  assert.equal($("coverage").textContent, "Waiting for Orca to confirm this new or replaced agent, normally about 10 s after it starts. · Odd note.");
  assert.equal($("context").textContent.split("  /  ").slice(0, 2).join(" | "), "Mapping · waiting for confirmation | Sampled process tree");
  // 0.8.0 servers send codes too; without a source the page shows the server's sentences, as the 0.8.0 page did.
  selectRow($, "codex 0.8");
  assert.equal($("explain").children.length, 0);
  assert.equal($("coverage").textContent, "Waiting for a second CPU sample. · Nested process trees overlap.");
});

test("the source summary names each source and state in plain words; notes are quiet, failures warnings", async () => {
  const nested = "1 agent processes run inside another agent's process tree and count in its row.";
  const healthy = sessionsFrame(1, [claudeRow(), treeRow(5000)], {
    sources: sourceStates({ orca: ["absent", 0], claude: ["working", 1], process_tree: ["working", 1] }),
    notes: ["Orca is not installed.", nested]
  });
  const { $, next } = await dashboard(healthy);
  assert.match(html, /<button id="sessions"[^>]*>Sessions <span id="sessionCount">/);
  assert.doesNotMatch(html, /Orca sessions|>Orca </);
  assert.equal($("sessionCount").textContent, "2");
  // Rule 13: Orca absent, a tree-only row and a nested agent leave every status healthy.
  assert.equal($("status").textContent, "Live · Connected");
  assert.equal($("notice").hidden, true);
  assert.match($("sessionSampling").textContent, /^Sessions · ok · /);
  assert.equal($("sessionSampling").dataset.warning, "false");
  const summary = $("sessionSources");
  assert.equal(summary.hidden, false);
  assert.equal(summary.children[0].textContent,
    "Orca: not installed, which is fine · Claude Code records: 1 session · Process tree: 1 agent · Off: Codex files");
  assert.equal(summary.children[1].className, "quiet");
  assert.equal(summary.children[1].textContent, nested, "the summary already says Orca is not installed");
  assert.equal(summary.children.length, 2);
  assert.ok(summary.descendants().every(el => el.className !== "failing"));
  assert.match($("context").textContent, /Sessions \d\d:\d\d:\d\d$/);
  assert.equal($("eventNote").textContent, "Sessions and jobs · Local time");
  $("jobs").click();
  assert.equal(summary.hidden, true);
  $("sessions").click();
  assert.equal(summary.hidden, false);
  // The processes view has its own notes; the session summary belongs to the session list.
  await next(processFrame(2, [ordinary], {}, { session_sampling: healthy.session_sampling,
    session_discovery: healthy.session_discovery, sessions: healthy.sessions }));
  $("processes").click();
  assert.equal($("processes").attrs["aria-pressed"], "true");
  assert.equal(summary.hidden, true);
  $("sessions").click();
  assert.equal(summary.hidden, false);
  // A failing source: its state is a warning; failures already in the status line are not repeated.
  const conflict = "Two agent processes claim the same session.";
  const failing = sessionsFrame(3, [claudeRow()], {
    status: "partial", sources: sourceStates({ orca: ["failing", 0], claude: ["idle", 0], codex: ["waiting", 0] }),
    coverage: ["Orca session probe failed.", conflict]
  }, { sampling: { status: "partial", age_seconds: 0, warnings: ["Orca session probe failed.", conflict] } });
  failing.session_sampling = { ...failing.session_sampling, status: "partial", warnings: ["Orca session probe failed."] };
  await next(failing);
  assert.equal($("status").textContent, "Live · Partial");
  assert.equal($("sessionSampling").dataset.warning, "true");
  assert.match($("sessionSampling").textContent, /Sessions · partial .*Orca session probe failed\./);
  assert.equal(summary.children[0].textContent, "Orca: failing · Claude Code records: on, none to check · " +
    "Codex files: starting · Process tree: on");
  assert.deepEqual(summary.descendants().filter(el => el.className === "failing").map(el => el.textContent),
    ["Orca: failing", conflict]);
  assert.equal(summary.children.at(-1).tag, "p");
});

test("the status line says Orca only for an Orca-only list, and Orca metadata is named in a merged one", async () => {
  const meta = { metadata_status: "ok", metadata_sequence: 2, metadata_age_seconds: 14, metadata_interval_seconds: 30 };
  const orcaOnly = sessionsFrame(1, [orcaRow()], {
    sources: sourceStates({ orca: ["working", 1], claude: ["disabled", 0], process_tree: ["disabled", 0] }), roots: null
  });
  orcaOnly.session_sampling = { ...orcaOnly.session_sampling, ...meta, interval_seconds: 6 };
  const { $, next } = await dashboard(orcaOnly);
  assert.match($("sessionSampling").textContent, /^Orca · ok · .* · 6 s target · metadata 14 s old$/);
  assert.equal($("sessionSources").children[0].textContent, "Orca: 1 session · Off: Claude Code records, Codex files, Process tree");
  const merged = sessionsFrame(2, [orcaRow(), claudeRow()], {
    sources: sourceStates({ orca: ["working", 1], claude: ["working", 1] }) });
  merged.session_sampling = { ...merged.session_sampling, ...meta, metadata_status: "error" };
  await next(merged);
  assert.match($("sessionSampling").textContent, /^Sessions · ok · .* · 2 s target · Orca metadata \d+ s old · last Orca metadata refresh failed$/);
  // Orca on its own and not installed is the only source, so it is not called fine.
  const absent = sessionsFrame(3, [], { status: "unavailable", roots: null,
    sources: sourceStates({ orca: ["absent", 0], claude: ["disabled", 0], process_tree: ["disabled", 0] }) });
  absent.session_sampling = { ...absent.session_sampling, status: "unavailable", consecutive_failures: 1,
    retry_after_seconds: 6, warnings: ["Optional Orca CLI is unavailable."] };
  await next(absent);
  $("sessions").click();
  assert.match($("sessionSampling").textContent, /^Orca · unavailable/);
  assert.equal($("sessionSampling").dataset.warning, "false", "an optional Orca that is not installed is no failure");
  assert.match($("sessionSources").children[0].textContent, /^Orca: not installed · Off: /);
  assert.equal($("noRows").textContent, "Orca is not installed and the other session sources are off, so no sessions are listed.");
  // A configured Orca that fails is a failure.
  const failing = sessionsFrame(4, [], { status: "unavailable", roots: null, coverage: ["Orca session probe failed."],
    sources: sourceStates({ orca: ["failing", 0], claude: ["disabled", 0], process_tree: ["disabled", 0] }) });
  failing.session_sampling = { ...failing.session_sampling, status: "unavailable", consecutive_failures: 1,
    retry_after_seconds: 6, warnings: ["Orca session probe failed."] };
  await next(failing);
  assert.equal($("sessionSampling").dataset.warning, "true");
  assert.equal($("noRows").textContent, "No current session readings. The status line above says why.");
  assert.equal($("sessionSources").children.length, 1, "the failure is already in the status line");
});

test("an empty session list says why: no agent, sources off, agents starting or held, hidden tree rows", async () => {
  const empty = (sequence, discovery) => sessionsFrame(sequence, [], discovery);
  const { $, next } = await dashboard(empty(1, {}));
  $("sessions").click();
  assert.equal($("noRows").textContent, "No agent is running. Agents appear here about 3 seconds after they start.");
  await next(empty(2, { roots: { ...noRoots, seen: 3, settling: 1, held: 2 },
    notes: ["1 new agent processes are settling; a row appears once they are 3 seconds old.",
      "2 new agent processes are held while Orca may still report them."] }));
  assert.equal($("noRows").textContent, "No sessions to show yet; the note above says why.");
  assert.equal($("sessionSources").children[1].className, "quiet", "a count, not an alarm");
  assert.equal($("sessionSampling").dataset.warning, "false");
  await next(empty(3, { roots: { ...noRoots, seen: 2, settling: 2 } }));
  assert.match($("noRows").textContent, /^2 agents are starting; their rows appear once each has run for 3 seconds\.$/);
  await next(empty(4, { roots: { ...noRoots, seen: 1, hidden: 1 },
    sources: sourceStates({ claude: ["working", 0], process_tree: ["disabled", 0] }) }));
  assert.equal($("noRows").textContent, "1 agent has no session ID and is not listed while the process-tree source is off.");
  await next(empty(5, { sources: sourceStates({ claude: ["disabled", 0], process_tree: ["disabled", 0] }) }));
  assert.equal($("noRows").textContent, "Every session source is off.");
  await next(empty(6, { sources: sourceStates({ orca: ["working", 0], claude: ["disabled", 0], process_tree: ["disabled", 0] }) }));
  assert.equal($("noRows").textContent, "No Orca sessions in this sample. Check the CLI connection if you expected one.");
  // A newer server's source and state read neutrally.
  await next(empty(7, { sources: { ...sourceStates(), gemini_files: { enabled: true, state: "sleeping", rows: 0 } } }));
  assert.equal($("sessionSources").children[0].textContent,
    "Claude Code records: 1 session · Process tree: on · gemini files: state unknown · Off: Orca, Codex files");
  assert.ok($("sessionSources").descendants().every(el => el.className !== "failing"));
  // A block without a sources object reads like an older server's frame: no summary.
  await next(empty(8, { sources: "none", roots: 7, notes: "x", coverage: null }));
  assert.equal($("sessionSources").hidden, true);
  assert.equal($("noRows").textContent, "No Orca sessions in this sample. Check the CLI connection if you expected one.");
  await next(orcaFrame(9, 3, {}, { sessions: [] }));
  assert.equal($("sessionSources").hidden, true);
  assert.equal($("noRows").textContent, "No Orca sessions in this sample. Check the CLI connection if you expected one.");
});

test("a fresh frame updates readings but rebuilds a row's name and caption only when they change", async () => {
  const labelled = labels => claudeRow({ labels });
  const { $, next } = await dashboard(sessionsFrame(1, [labelled({ name: "parser work" }), treeRow(5000)]));
  $("sessions").click();
  const strong = name => $("rows").descendants().find(el => el.tag === "strong" && el.textContent === name);
  const before = strong("parser work");
  const tree = strong("gemini pid 5000");
  await next(sessionsFrame(2, [labelled({ name: "parser work" }), treeRow(5000, "gemini", { metrics: sessionMetrics(31.5, 400 * MiB) })]));
  assert.equal(strong("parser work"), before);
  assert.equal(strong("gemini pid 5000"), tree);
  assert.match(rowText($, "gemini pid 5000"), /31\.5%400 MiB$/);
  await next(sessionsFrame(3, [labelled({ name: "parser work", directory: "delta" }), treeRow(5000, "gemini", { terminal: "pts/9" })]));
  assert.notEqual(strong("parser work"), before);
  assert.match(rowText($, "parser work"), /^parser workclaude in delta · Agent record · verified · pts\/3 · PID 4242/);
  assert.notEqual(strong("gemini pid 5000"), tree);
  assert.match(rowText($, "gemini pid 5000"), /· pts\/9/);
});

test("codes, sources and evidence named like built-in object properties read as unknown values", async () => {
  // Every lookup by a value from the frame must miss for names that every object inherits.
  const inherited = ["valueOf", "constructor", "toString", "hasOwnProperty", "__proto__"];
  const { $, next } = await dashboard(sessionsFrame(1, [
    treeRow(5000, "gemini", { reasons: inherited }),
    claudeRow({ evidence: "toString" }),
    treeRow(5001, "gemini", { source: "constructor", evidence: "valueOf" })
  ]));
  $("sessions").click();
  assert.equal($("status").textContent, "Live · Connected", "a code never stops the page");
  selectRow($, "gemini pid 5000");
  assert.deepEqual(paragraphTexts($("explain")).slice(1), inherited.map(code =>
    "The monitor reported “" + code.replaceAll("_", " ") + "”, which this page does not know; a newer monitor may explain it."));
  selectRow($, "claude 7d41c3b0");
  assert.equal(paragraphTexts($("explain"))[0],
    "This page does not know how the session was checked (“toString”); a newer monitor may explain it.");
  assert.equal(rowText($, "gemini pid 5001"), "gemini pid 5001Other source · unmapped · pts/412.5%300 MiB");
  await next(sessionsFrame(2, [treeRow(5000, "gemini", { reasons: inherited })]));
  assert.equal($("status").textContent, "Live · Connected");
  assert.doesNotMatch($("rows").textContent + $("explain").textContent, /native code|\[object/);
});

test("the empty list states the settle and hold durations the server applies, 3 and 30 seconds without them", async () => {
  const empty = (sequence, discovery) => sessionsFrame(sequence, [], discovery);
  const { $, next } = await dashboard(empty(1, { settle_seconds: 5, hold_seconds: 45 }));
  $("sessions").click();
  assert.equal($("noRows").textContent, "No agent is running. Agents appear here about 5 seconds after they start.");
  // Counts without the server's notes: the page states them, with the server's durations.
  await next(empty(2, { settle_seconds: 1, hold_seconds: 12.5, roots: { ...noRoots, seen: 3, settling: 1, held: 2 } }));
  assert.equal($("noRows").textContent, "1 agent is starting; its row appears once it has run for 1 second. " +
    "2 new agents are waiting for Orca to report them, for at most 12.5 seconds.");
  // Absent or unusable values fall back to the contract's 3 and 30 seconds.
  for (const [i, value] of [undefined, null, "5", -1, Infinity, [5]].entries()) {
    await next(empty(3 + i, { settle_seconds: value, hold_seconds: value, roots: { ...noRoots, seen: 2, settling: 1, held: 1 } }));
    assert.equal($("noRows").textContent, "1 agent is starting; its row appears once it has run for 3 seconds. " +
      "1 new agent is waiting for Orca to report it, for at most 30 seconds.", String(value));
  }
});

test("a reason code this page does not know is a warning exactly when the server lists it among its failure codes", async () => {
  const unknown = "The monitor reported “future failure”, which this page does not know; a newer monitor may explain it.";
  const other = "The monitor reported “future note”, which this page does not know; a newer monitor may explain it.";
  const rows = [treeRow(5000, "gemini", { reasons: ["future_failure", "future_note", "no_session_identity", "agent_file_unreadable"] })];
  const listed = ["agent_file_unreadable", "future_failure", "no_session_identity"];
  const { $, next } = await dashboard(sessionsFrame(1, rows, { failure_codes: listed }));
  $("sessions").click();
  selectRow($, "gemini pid 5000");
  const explain = () => paragraphTexts($("explain")).slice(1);
  assert.deepEqual(explain(), [other, reasonSentence("no_session_identity")],
    "a code the page knows keeps the page's class, a code nobody lists stays neutral");
  assert.equal($("coverage").textContent, unknown + " · " + reasonSentence("agent_file_unreadable"));
  // Without the list, or with one this page cannot read, the page's own table decides: unknown is neutral.
  for (const [i, value] of [undefined, null, "future_failure", [7], { future_failure: true }].entries()) {
    await next(sessionsFrame(2 + i, rows, { failure_codes: value }));
    assert.deepEqual(explain(), [unknown, other, reasonSentence("no_session_identity")], JSON.stringify(value));
    assert.equal($("coverage").textContent, reasonSentence("agent_file_unreadable"));
  }
  // The inspected sample's list applies, also while paused on an earlier sample.
  await next(sessionsFrame(10, rows, { failure_codes: ["future_failure"] }));
  assert.match($("coverage").textContent, /future failure/);
  $("freeze").click();
  $("history").scrub(Number($("history").value) - 1);
  assert.doesNotMatch($("coverage").textContent, /future failure/);
});

test("the server's notes state the settling, held and hidden counts; the empty list does not repeat them", async () => {
  const settling = "1 new agent process is settling; a row appears once it is 3 seconds old.";
  const held = "2 new agent processes are held while Orca may still report them.";
  const hidden = "1 agent process has no session identity and the process-tree source is off.";
  const empty = (sequence, discovery) => sessionsFrame(sequence, [], discovery);
  const { $, next, text } = await dashboard(empty(1, { roots: { ...noRoots, seen: 3, settling: 1, held: 2 },
    notes: [settling, held] }));
  $("sessions").click();
  assert.equal($("noRows").textContent, "No sessions to show yet; the note above says why.");
  assert.equal($("sessionSources").children[1].textContent, settling + " " + held);
  const once = sentence => assert.equal(text().split(sentence).length - 1, 1, sentence);
  once(settling);
  once(held);
  assert.doesNotMatch(text(), /agents? (?:is|are) starting|waiting for Orca to report/);
  await next(empty(2, { roots: { ...noRoots, seen: 1, hidden: 1 }, notes: [hidden],
    sources: sourceStates({ claude: ["working", 0], process_tree: ["disabled", 0] }) }));
  assert.equal($("noRows").textContent, "No sessions to show; the note above says why.");
  once(hidden);
  assert.doesNotMatch(text(), /not listed while/);
  // With rows the notes alone state the counts, as before.
  await next(sessionsFrame(3, [claudeRow()], { roots: { ...noRoots, seen: 2, shown: 1, settling: 1 }, notes: [settling] }));
  once(settling);
});

test("the selection stays on an agent whose row changes source, never on a reused PID or the first row", async () => {
  // Frames are 2 s apart; a root's age grows with them. The row's key changes with its source.
  const other = (age = 50) => treeRow(7000, "codex", { age_seconds: age });
  const selected = $ => $("rows").children.filter(tr => tr.className === "selected").map(tr => tr.textContent);
  const { $, next } = await dashboard(sessionsFrame(1, [other(), treeRow(4242, "claude", { reasons: ["agent_file_settling"], age_seconds: 4 })]));
  $("sessions").click();
  selectRow($, "claude pid 4242");
  // The agent writes its record: the same process now has a session ID.
  await next(sessionsFrame(2, [other(52), claudeRow({ root_pid: 4242, age_seconds: 6 })]));
  assert.equal($("name").textContent, "claude 7d41c3b0-1f2");
  assert.deepEqual(selected($), [rowText($, "claude 7d41c3b0")]);
  assert.match($("context").textContent, /Source · Claude Code session record/);
  // Orca now reports it (Orca rows carry no age).
  await next(sessionsFrame(3, [other(54), orcaRow({ root_pid: 4242 })]));
  assert.equal($("name").textContent, "claude e1112d29-0a3");
  // Back to a local row of the same process.
  await next(sessionsFrame(4, [other(56), treeRow(4242, "claude", { age_seconds: 10 })]));
  assert.equal($("name").textContent, "claude pid 4242");
  // The process ends and a new agent reuses its PID: a different process, so the selection is not carried over.
  await next(sessionsFrame(5, [other(58), treeRow(4242, "claude", { id: "tree:claude:" + "9".repeat(32), age_seconds: 3.2 })]));
  assert.equal($("name").textContent, "codex pid 7000", "a reused PID is another process");
  // Two new rows with one root PID cannot be told apart: no guess.
  selectRow($, "claude pid 4242");
  await next(sessionsFrame(6, [other(60), claudeRow({ root_pid: 4242, age_seconds: 5.2 }),
    treeRow(4242, "claude", { id: "tree:claude:" + "8".repeat(32), name: "claude pid 4242 b", age_seconds: 5.2 })]));
  assert.equal($("name").textContent, "codex pid 7000");
  // A local row whose age is unknown could be a process started since the last sample.
  selectRow($, "claude 7d41c3b0");
  await next(sessionsFrame(7, [other(62), treeRow(4242, "claude", { age_seconds: null })]));
  assert.equal($("name").textContent, "codex pid 7000");
  // A paused view keeps the absent selection, as before.
  await next(sessionsFrame(8, [other(64), claudeRow({ root_pid: 4242, age_seconds: 9 })]));
  selectRow($, "claude 7d41c3b0");
  $("freeze").click();
  $("history").scrub(Number($("history").value) - 1);
  assert.equal($("noSelection").hidden, false);
});

test("frames of a server before 0.9.0 look as the 0.8.0 page showed them, apart from the list's name", async () => {
  // Rows without source or evidence, no session_discovery, a process census without expected_gaps.
  // The expected texts are those of the 0.8.0 page (3d3ddfa) for the same frames.
  const coded = { ...session(10), reasons: ["cpu_baseline"], coverage: ["Waiting for a second CPU sample."] };
  const waiting = { id: "s2", instance_key: null, name: "claude 5678", mapping_status: "unavailable", reasons: ["metadata_stale"],
    metrics: { cpu_percent_one_core: null, memory_bytes: null }, coverage: ["Waiting for current Orca metadata."] };
  const legacy = processFrame(1, [{ ...ordinary, coverage: ["Some process identity or counter readings were unavailable."] }],
    {}, orcaFrame(1, 1, {}, { sessions: [coded, waiting] }));
  const { $ } = await dashboard(legacy);
  $("sessions").click();
  assert.equal($("rows").textContent,
    "codex 1234Orca · Observe only · verified10%64 MiBclaude 5678Orca · Observe only · waiting for confirmation——");
  assert.deepEqual($("rows").children.map(tr => tr.cells[0].firstChild.title), ["s1", "s2"]);
  assert.equal($("sessionSources").hidden, true);
  assert.equal($("context").textContent.split("  /  ").slice(0, 2).join(" | "), "Mapping · verified | Sampled process tree");
  assert.equal($("metrics").textContent, "Threads15Processes—");
  assert.equal($("explain").children.length, 0);
  assert.equal($("coverage").textContent, "Waiting for a second CPU sample.");
  selectRow($, "claude 5678");
  assert.equal($("explain").children.length, 0);
  assert.equal($("coverage").textContent, "Waiting for Orca to confirm this new or replaced agent, normally about 10 s after it starts.");
  assert.equal($("ids").textContent, "Session s2");
  assert.equal($("eventNote").textContent, "Orca and jobs · Local time");
  $("processes").click();
  $("rows").children[0].cells[0].firstChild.click();
  assert.equal($("explain").children.length, 0);
  assert.equal($("coverage").textContent, "Some process identity or counter readings were unavailable.");
});

test("frame text with control or format characters cannot reorder the page's words, and a blank label is no name", async () => {
  // The server sends printable labels and fixed values; the page applies the same rule itself.
  const rlo = "\u202E";
  const { $ } = await dashboard(sessionsFrame(1, [
    treeRow(5000, "gemini", { labels: { name: "   ", directory: "\u200B" } }),
    treeRow(5001, "gemini", { labels: { name: "bell\u0007", directory: "tab\there" } }),
    treeRow(5002, "gemini", { labels: { name: rlo + "deifirev", directory: "Ünïcode ✓ 日本 dir" }, agent: rlo + "inimeg" }),
    treeRow(5003, "gemini", { terminal: rlo + "pts/7", source: rlo + "new_source", reasons: [rlo + "future_code", "a\u0000b"] })
  ], {
    sources: { ...sourceStates(), [rlo + "evil_source"]: { enabled: true, state: "sleeping", rows: 0 } },
    notes: [rlo + "First note.", "Second note."]
  }));
  $("sessions").click();
  const rows = $("rows").children;
  const strong = tr => tr.cells[0].firstChild.descendants().find(el => el.tag === "strong").textContent;
  assert.deepEqual(rows.map(strong), ["gemini pid 5000", "gemini pid 5001", "Ünïcode ✓ 日本 dir", "gemini pid 5003"]);
  assert.equal(rows[0].textContent, "gemini pid 5000Process tree only · no session ID · pts/412.5%300 MiB");
  assert.match(rows[2].textContent, /^Ünïcode ✓ 日本 diragent · Process tree only/, "an unreadable agent name is left out");
  selectRow($, "gemini pid 5000");
  assert.equal($("name").textContent, "gemini pid 5000", "no blank heading");
  selectRow($, "gemini pid 5003");
  assert.equal(rows[3].textContent, "gemini pid 5003Other source · unmapped12.5%300 MiB");
  assert.equal($("metrics").textContent, "Threads40Processes3Root PID5003", "no terminal cell");
  assert.match($("context").textContent, /Source · Unknown “new source”  \/  Running/);
  assert.deepEqual(paragraphTexts($("explain")), [
    "This row comes from a source this page does not know (“new source”); a newer monitor may explain it.",
    "The monitor reported “future code”, which this page does not know; a newer monitor may explain it.",
    "The monitor reported “ab”, which this page does not know; a newer monitor may explain it."]);
  assert.match($("sessionSources").children[0].textContent, / · evil source: state unknown · Off: /);
  assert.equal($("sessionSources").children[1].textContent, "First note. Second note.");
  const shown = ["rows", "name", "context", "metrics", "explain", "sessionSources"].map(id => $(id).textContent).join("") +
    rows.map(tr => tr.cells[0].firstChild.title.replaceAll("\n", " ")).join("");
  assert.doesNotMatch(shown, /[\p{Cc}\p{Cf}]/u);
});

test("a session row's description is its ID, as before; a label's full text is the name's own tooltip", async () => {
  // The button's text is its accessible name. Its title becomes the description, which a screen
  // reader reads after the name: repeating the name and caption there reads every row twice.
  const long = "a-very-long-session-name-that-the-list-cannot-show-in-one-line-x";
  const { $ } = await dashboard(sessionsFrame(1, [claudeRow({ labels: { name: long, directory: "delta" } }), treeRow(5000)]));
  $("sessions").click();
  const [labelled, plain] = $("rows").children.map(tr => tr.cells[0].firstChild);
  const strong = button => button.descendants().find(el => el.tag === "strong");
  assert.equal(labelled.title, "claude:7d41c3b0-1f2a-4c3b-9d8e-0123456789ab");
  assert.equal(plain.title, "tree:gemini:" + "0".repeat(28) + "5000");
  assert.equal(strong(labelled).title, long, "the whole label on hover, where the list cuts it");
  assert.equal(strong(plain).title, undefined, "a generated name needs no tooltip of its own");
});

test("Codex enabled without a Codex directory reads as a normal state, not as something missing", async () => {
  // sources.codex.state "absent" (sessions contract, section 12, decision 6) means what it means for Orca.
  const { $ } = await dashboard(sessionsFrame(1, [claudeRow()], {
    sources: sourceStates({ orca: ["absent", 0], claude: ["working", 1], codex: ["absent", 0] }) }));
  $("sessions").click();
  assert.equal($("sessionSources").children[0].textContent, "Orca: not installed, which is fine · Claude Code records: " +
    "1 session · Codex files: none on this machine · Process tree: on");
  assert.ok($("sessionSources").descendants().every(el => el.className !== "failing"));
  assert.equal($("sessionSampling").dataset.warning, "false");
});

test("a sources block without one readable source reads like a frame without session_discovery", async () => {
  // Saying "Every session source is off." would be a claim the frame does not make.
  const { $, next } = await dashboard(sessionsFrame(1, [], { sources: {} }));
  $("sessions").click();
  for (const [i, sources] of [{}, [], { orca: null, claude: "on", codex: 3 }, undefined, null].entries()) {
    await next(sessionsFrame(2 + i, [], { sources }));
    assert.equal($("status").textContent, "Live · Connected", "the frame was read: " + JSON.stringify(sources));
    assert.equal($("sessionSources").hidden, true, JSON.stringify(sources));
    assert.equal($("noRows").textContent, "No Orca sessions in this sample. Check the CLI connection if you expected one.");
    assert.match($("sessionSampling").textContent, /^Orca · ok/);
  }
});

test("values out of range or of the wrong type are left out or cut, never shown raw", async () => {
  const unknownKeys = Object.fromEntries(["k".repeat(60), ...Array.from({ length: 9 }, (_, i) => "extra_" + i)]
    .map(key => [key, { enabled: true, state: "working", rows: 0 }]));
  const { $ } = await dashboard(sessionsFrame(1, [
    claudeRow({ labels: { name: "n".repeat(300) }, agent: "a".repeat(40), terminal: "t".repeat(40) }),
    treeRow(5001, "gemini", { labels: { name: "no\u00A0break", directory: "line\u2028separator" } }),
    treeRow(5002, "gemini", { root_pid: 0, nested_agents: "2", terminal: null }),
    multipleRow({ sessions_count: "3" }),
    treeRow(5003, "gemini", { source: "agent_file", evidence: "claude_session_file", mapping_status: { x: 1 } }),
    localRow("claude:" + "e".repeat(36), { name: "claude eeee", root_pid: 4300, evidence: null }),
    treeRow(5004, "gemini", { reasons: [42, null, "", "cpu_baseline", "z".repeat(100)] }),
    treeRow(5005, "gemini", { reasons: Array.from({ length: 40 }, (_, i) => "code_" + i) })
  ], { sources: { ...sourceStates(), ...unknownKeys } }));
  $("sessions").click();
  const names = $("rows").children.map(tr => tr.cells[0].firstChild.descendants().find(el => el.tag === "strong").textContent);
  assert.deepEqual(names, ["n".repeat(128), "gemini pid 5001", "gemini pid 5002", "codex pid 5100", "gemini pid 5003",
    "claude eeee", "gemini pid 5004", "gemini pid 5005"], "a label is cut at 128 characters; one with other whitespace is no name");
  assert.equal(rowText($, "n".repeat(128)), "n".repeat(128) + "a".repeat(32) + " · Agent record · verified · " + "t".repeat(32) +
    " · PID 424212.5%300 MiB");
  assert.equal(rowText($, "codex pid 5100"), "codex pid 5100Agent record · ambiguous · pts/512.5%300 MiB");
  assert.equal(rowText($, "gemini pid 5003"), "gemini pid 5003Agent record · unknown · pts/412.5%300 MiB");
  selectRow($, "gemini pid 5002");
  assert.equal($("metrics").textContent, "Threads40Processes3", "no root PID 0, no terminal");
  assert.doesNotMatch($("explain").textContent, /Includes/);
  selectRow($, "claude eeee");
  assert.equal(paragraphTexts($("explain"))[0],
    "This page does not know how the session was checked (“none”); a newer monitor may explain it.");
  selectRow($, "gemini pid 5004");
  assert.deepEqual(paragraphTexts($("explain")).slice(1), ["CPU needs a second sample of this tree. It appears with the next observation.",
    "The monitor reported “" + "z".repeat(48) + "”, which this page does not know; a newer monitor may explain it."]);
  selectRow($, "gemini pid 5005");
  assert.equal($("explain").children.length, 1 + 32, "the evidence sentence and at most 32 codes");
  const line = $("sessionSources").children[0].textContent;
  assert.ok(line.includes(" · " + "k".repeat(40) + ": on · "), line);
  assert.equal(line.match(/extra \d: on/g).length, 7, "at most 8 sources this page does not know, the long one first");
});

test("a row's sentences follow its codes also when their number stays the same", async () => {
  const { $, next } = await dashboard(sessionsFrame(1, [treeRow(5000, "gemini", { reasons: ["no_session_identity", "cpu_baseline"] })]));
  $("sessions").click();
  assert.equal(paragraphTexts($("explain"))[2], "CPU needs a second sample of this tree. It appears with the next observation.");
  await next(sessionsFrame(2, [treeRow(5000, "gemini", { reasons: ["no_session_identity", "membership_changed"] })]));
  assert.equal(paragraphTexts($("explain"))[2], "Processes started or ended between the last two samples, so this " +
    "interval has no comparable CPU rate. The next steady interval has one.");
});

test("a local row with some readings missing is measured: its charts show what is known", async () => {
  const metrics = { ...sessionMetrics(null, 300 * MiB), tasks: null, processes: null };
  const { $ } = await dashboard(sessionsFrame(1, [treeRow(5000, "gemini", { metrics, reasons: ["no_session_identity", "cpu_baseline"] })]));
  $("sessions").click();
  assert.equal(rowText($, "gemini pid 5000"), "gemini pid 5000Process tree only · no session ID · pts/4—300 MiB");
  assert.equal($("charts").hidden, false);
  assert.match($("memoryChart").textContent, /300 MiB/);
});

test("a row of a 0.9.0 server without a list of codes keeps the server's sentence as a warning", async () => {
  const { $, next } = await dashboard(sessionsFrame(1, [claudeRow({ coverage: ["Some counters were unreadable."] })]));
  $("sessions").click();
  assert.equal($("coverage").textContent, "Some counters were unreadable.");
  assert.match(paragraphTexts($("explain"))[0], /^The session ID comes from Claude Code's own session record/);
  // reasons that are not a list: no sentences by code, no failed render.
  await next(sessionsFrame(2, [treeRow(5001, "gemini", { reasons: "no_session_identity", coverage: ["Server sentence."] })]));
  assert.equal($("status").textContent, "Live · Connected");
  assert.equal($("coverage").textContent, "Server sentence.");
});

test("a local row's running time reads in seconds, minutes, hours, then days", async () => {
  const { $, next } = await dashboard(sessionsFrame(1, [claudeRow({ age_seconds: 42.9 })]));
  $("sessions").click();
  const running = () => $("context").textContent.match(/Running ([^/]+?)  \//)[1];
  assert.equal(running(), "42 s");
  await next(sessionsFrame(2, [claudeRow({ age_seconds: 30 * 3600 + 59 })]));
  assert.equal(running(), "30 h 0 min");
  await next(sessionsFrame(3, [claudeRow({ age_seconds: 50 * 3600 + 5 * 60 })]));
  assert.equal(running(), "2 d 2 h");
});

test("an Orca row is no local row: no running time, and readings only when verified, as before", async () => {
  const { $ } = await dashboard(sessionsFrame(1, [orcaRow({ mapping_status: "unmapped", age_seconds: 100, reasons: ["no_local_root"] })],
    { sources: sourceStates({ orca: ["working", 1], claude: ["disabled", 0], process_tree: ["disabled", 0] }) }));
  $("sessions").click();
  assert.equal(rowText($, "claude e1112d29"), "claude e1112d29-0a3Orca · unmapped——");
  assert.doesNotMatch($("context").textContent, /Running/);
  assert.equal($("charts").hidden, true);
});

test("a source is on only when enabled and not disabled; Claude without records is a normal state", async () => {
  const sources = { ...sourceStates({ claude: ["working", 1] }), codex: { enabled: true, state: "disabled", rows: 0 },
    process_tree: { state: "working", rows: 2 } };
  const { $, next } = await dashboard(sessionsFrame(1, [claudeRow()], { sources }));
  $("sessions").click();
  assert.equal($("sessionSources").children[0].textContent, "Claude Code records: 1 session · Off: Orca, Codex files, Process tree");
  await next(sessionsFrame(2, [], { sources: sourceStates({ claude: ["absent", 0] }) }));
  assert.equal($("sessionSources").children[0].textContent,
    "Claude Code records: no records on this machine · Process tree: on · Off: Orca, Codex files");
});

test("without Orca but with a local source, a failure is still a warning and an empty list has no agent", async () => {
  const frame1 = sessionsFrame(1, [], { status: "partial", coverage: ["The process census was incomplete."],
    sources: sourceStates({ orca: ["absent", 0], claude: ["working", 0] }) });
  frame1.session_sampling = { ...frame1.session_sampling, status: "partial", warnings: ["The process census was incomplete."] };
  const { $ } = await dashboard(frame1);
  $("sessions").click();
  assert.equal($("sessionSampling").dataset.warning, "true");
  assert.equal($("noRows").textContent, "No agent is running. Agents appear here about 3 seconds after they start.");
});

test("a CPU sum is a lower bound by the partial_baseline code only when the row has no counts of missing values", async () => {
  const codes = ["no_session_identity", "partial_baseline"];
  const { $ } = await dashboard(sessionsFrame(1, [treeRow(5000, "gemini", { reasons: codes }),
    treeRow(5001, "gemini", { reasons: codes, missing: null })]));
  $("sessions").click();
  assert.match(rowText($, "gemini pid 5000"), /pts\/412\.5%/);
  assert.match(rowText($, "gemini pid 5001"), /pts\/4≥ 12\.5%/);
});

test("the selection does not follow an Orca row's PID to a process that started after the previous sample", async () => {
  const { $, next } = await dashboard(sessionsFrame(1, [claudeRow(), orcaRow({ root_pid: 777 })]));
  $("sessions").click();
  selectRow($, "claude e1112d29");
  await next(sessionsFrame(2, [claudeRow(), treeRow(777, "claude", { age_seconds: 0.5 })]));
  assert.equal($("name").textContent, "claude 7d41c3b0-1f2", "a reused PID is another agent");
});

// The state an agent reports about itself (agent_state on a session row, from 0.10.0).
const reported = (state, age_seconds = null, source = "claude_session_file") => ({ agent_state: { state, source, age_seconds } });
const rowLine = ($, name) => $("rows").children.find(tr => tr.textContent.includes(name))
  .cells[0].firstChild.descendants().find(el => el.tag === "small");
const claudeLine = "Agent record · verified · pts/3";
const odd = "<img src=x onerror=alert(1)>";
// Text, titles and attributes of the list and the inspector: nowhere a word of the frame's own, and no element made from one.
const clean = app => {
  const shown = [app.$("rows"), app.$("explain"), app.$("context"), app.$("metrics")].flatMap(el => el.descendants());
  assert.ok(shown.every(el => el.tag !== "img" && ![el.title, ...Object.values(el.attrs)].join(" ").includes("onerror")));
  assert.ok(!app.text().includes("onerror"));
};

test("a session row's second line starts with the state its agent reports: a mark, the word and the age", async () => {
  const cases = [
    ["busy", 720, "● Busy 12 min"], ["busy", null, "● Busy"], ["idle", 180.9, "○ Idle 3 min"], ["idle", null, "○ Idle"],
    ["background", 40, "◐ Background commands 40 s"], ["background", null, "◐ Background commands"],
    ["waiting", 40.2, "◆ Waiting for you 40 s"], ["waiting", 0, "◆ Waiting for you 0 s"], ["waiting", null, "◆ Waiting for you"],
    ["busy", 7384, "● Busy 2 h 3 min"], ["idle", 200000, "○ Idle 2 d 7 h"],
    ["other", 300, "State not known to this page"], ["other", null, "State not known to this page"]
  ];
  for (const [state, age, words] of cases) {
    const { $ } = await dashboard(sessionsFrame(1, [claudeRow(reported(state, age))]));
    $("sessions").click();
    const line = rowLine($, "claude 7d41c3b0");
    assert.equal(line.textContent, words + " · " + claudeLine);
    // The mark is for the eye; the word is text for everybody.
    const [label] = line.children;
    assert.equal(label.className, "state " + state);
    const marks = label.descendants().filter(el => el.attrs["aria-hidden"] === "true");
    assert.deepEqual(marks.map(el => el.textContent), state === "other" ? [] : [words[0]]);
    assert.equal(label.lastElementChild.textContent, state === "other" ? words : words.slice(2));
    assert.equal(label.lastElementChild.attrs["aria-hidden"], undefined);
  }
  // Orca gives no age. Labels keep their place after the state. The row's description stays its ID.
  const { $ } = await dashboard(sessionsFrame(1, [orcaRow(reported("busy", null, "orca_agent_list")),
    claudeRow({ ...reported("idle", 60), labels: { directory: "work" } })]));
  $("sessions").click();
  assert.equal(rowLine($, "claude e1112d29").textContent, "● Busy · Orca · verified");
  assert.equal(rowLine($, "work").textContent, "○ Idle 1 min · claude · " + claudeLine + " · PID 4242");
  assert.equal($("rows").children[1].cells[0].firstChild.title, claudeRow().id);
});

test("a row without a reported state, or from a server that sends none, keeps the line it had", async () => {
  const shape = el => el.descendants().map(item => [item.tag, item.attrs, item.title, item.textContent]);
  const lines = [];
  for (const extra of [{}, { agent_state: null }, { agent_state: undefined }, { agent_state: "busy" }, { agent_state: 7 },
    { agent_state: ["busy"] }]) {
    const { $ } = await dashboard(sessionsFrame(1, [claudeRow(extra), orcaRow(extra), treeRow(5000, "gemini", extra)]));
    $("sessions").click();
    assert.equal(rowLine($, "claude 7d41c3b0").textContent, claudeLine);
    lines.push(shape($("rows")));
  }
  for (const line of lines) assert.deepEqual(line, lines[0]);
});

test("values of a reported state that the page does not know read as another state or as no age, never as text", async () => {
  const line = async agent_state => {
    const app = await dashboard(sessionsFrame(1, [claudeRow({ agent_state })]));
    app.$("sessions").click();
    clean(app);
    return rowLine(app.$, "claude 7d41c3b0").textContent;
  };
  const source = "claude_session_file";
  const unknown = "State not known to this page · " + claudeLine;
  for (const state of ["shell", "Busy", "", odd, "constructor", "__proto__", ["busy"], { busy: 1 }, 1, true, null, undefined]) {
    assert.equal(await line({ state, source, age_seconds: 60 }), unknown);
  }
  assert.equal(await line({}), unknown);
  for (const age_seconds of [-1, NaN, Infinity, "60", odd, [60], true, null, undefined]) {
    assert.equal(await line({ state: "busy", source, age_seconds }), "● Busy · " + claudeLine);
  }
  for (const other of ["codex_hook", odd, "constructor", ["orca_agent_list"], 3, null, undefined]) {
    assert.equal(await line({ state: "busy", source: other, age_seconds: 60 }), "● Busy 1 min · " + claudeLine);
  }
});

test("a state that ages changes its words in place; another state changes the line; the button keeps the focus", async () => {
  const label = { labels: { name: "refactor" } };
  const sample = (n, state) => sessionsFrame(n, [claudeRow({ ...label, ...state })]);
  const { $, next } = await dashboard(sample(1, reported("busy", 10)));
  $("sessions").click();
  const button = $("rows").children[0].cells[0].firstChild;
  button.focus();
  const name = button.descendants().find(el => el.tag === "strong");
  const words = rowLine($, "refactor").children[0].lastElementChild;
  const rest = " · claude · " + claudeLine + " · PID 4242";
  await next(sample(2, reported("busy", 12)));
  assert.equal(rowLine($, "refactor").textContent, "● Busy 12 s" + rest);
  assert.equal(button.descendants().find(el => el.tag === "strong"), name, "the name is not rebuilt for an age");
  assert.equal(rowLine($, "refactor").children[0].lastElementChild, words);
  const steps = [[reported("waiting", 2), "◆ Waiting for you 2 s"], [reported("idle", 0), "○ Idle 0 s"],
    [reported("background"), "◐ Background commands"], [reported("other", 4), "State not known to this page"]];
  let sequence = 2;
  for (const [state, text] of steps) {
    await next(sample(++sequence, state));
    assert.equal(rowLine($, "refactor").textContent, text + rest);
  }
  await next(sample(++sequence, { agent_state: null }));
  assert.equal(rowLine($, "refactor").textContent, rest.slice(3));
  await next(sample(++sequence, reported("busy", 1)));
  assert.equal(rowLine($, "refactor").textContent, "● Busy 1 s" + rest);
  assert.equal($("rows").children[0].cells[0].firstChild, button);
  assert.equal(button.ownerDocument.activeElement, button);
  // An earlier sample shows the state it had.
  $("history").scrub(2);
  assert.equal(rowLine($, "refactor").textContent, "◆ Waiting for you 2 s" + rest);
});

test("reported states change no request, visible or hidden, and store nothing", async () => {
  const run = async state => {
    const server = idleServer();
    const reply = (now, options) => {
      const data = server.reply(now, options);
      return { ...sessionsFrame(data.sequence, [claudeRow(state(data.sequence))]), ...data };
    };
    const app = await dashboard(reply(0));
    await runUntil(app, reply, 20000);
    app.visibility(true);
    await runUntil(app, reply, 200000);
    app.visibility(false);
    await runUntil(app, reply, 220000);
    app.$("sessions").click();
    // As text: every page has its own built-in objects.
    return { requests: JSON.stringify(app.requests), peeks: app.requests.filter(peeked).length, delay: app.pollDelay(),
      stored: [...app.storage], line: rowLine(app.$, "claude 7d41c3b0").textContent };
  };
  const states = ["busy", "waiting", "idle", "background", "other"];
  const without = await run(() => ({}));
  const changing = await run(n => reported(states[n % 5], n));
  assert.equal(without.line, claudeLine);
  assert.notEqual(changing.line, claudeLine);
  assert.equal(without.peeks, 4);
  assert.deepEqual({ ...changing, line: "" }, { ...without, line: "" });
  assert.deepEqual(without.stored.map(([, value]) => value), [token]);
  assert.doesNotMatch(asset("app.js"), /localStorage/);
});

test("a state's colours are never those of a warning or an error", () => {
  const css = asset("style.css");
  const rules = [...css.matchAll(/^(\.state[^{]*) \{([^}]*)\}$/gm)].map(([, selector, body]) => [selector, body.trim()]);
  assert.deepEqual(rules, [[".state", "color: var(--muted);"], [".state.busy", "color: var(--teal);"],
    [".state.waiting", "color: var(--indigo); font-weight: 700;"]]);
});

const byClaude = " Reported by Claude Code in its session record. The monitor cannot check this.";
const stateLine = $ => paragraphTexts($("explain")).filter(text => text.startsWith("State: "));

test("the inspector says what state an agent reports, who says so, and that the monitor cannot check it", async () => {
  const cases = [
    [reported("busy", 720), "State: Busy for 12 min." + byClaude + " Busy includes background agents of the session."],
    [reported("busy"), "State: Busy." + byClaude + " Busy includes background agents of the session."],
    [reported("idle", 180), "State: Idle for 3 min." + byClaude], [reported("idle"), "State: Idle." + byClaude],
    [reported("background", 40), "State: Background commands for 40 s." + byClaude +
      " The agent's turn has ended; commands it started are still running."],
    [reported("background"), "State: Background commands." + byClaude +
      " The agent's turn has ended; commands it started are still running."],
    [reported("waiting", 40), "State: Waiting for you for 40 s." + byClaude],
    [reported("waiting"), "State: Waiting for you." + byClaude],
    [reported("other", 300), "State: not known to this page, unchanged for 5 min." + byClaude],
    [reported("other"), "State: not known to this page." + byClaude],
    [{ agent_state: null }, "State: the monitor has no reported state for this session."]
  ];
  const plain = await dashboard(sessionsFrame(1, [claudeRow()]));
  plain.$("sessions").click();
  const before = paragraphTexts(plain.$("explain"));
  assert.deepEqual(stateLine(plain.$), [], "an older server says nothing about states");
  for (const [state, sentence] of cases) {
    const { $ } = await dashboard(sessionsFrame(1, [claudeRow(state)]));
    $("sessions").click();
    // One line before the sentences there were, and no warning.
    assert.deepEqual(paragraphTexts($("explain")), [sentence, ...before]);
    assert.equal($("coverage").textContent, "");
  }
  // A list with states and without them: each row says its own.
  const { $ } = await dashboard(sessionsFrame(1, [orcaRow(reported("busy", null, "orca_agent_list")),
    treeRow(5000, "gemini", { agent_state: null }), claudeRow(reported("idle", 60))]));
  $("sessions").click();
  selectRow($, "claude e1112d29");
  assert.deepEqual(stateLine($), ["State: Busy. Reported by Orca. The monitor cannot check this."],
    "what busy includes is known of Claude Code's record only");
  selectRow($, "gemini pid 5000");
  assert.deepEqual(stateLine($), ["State: the monitor has no reported state for this session."]);
  selectRow($, "claude 7d41c3b0");
  assert.deepEqual(stateLine($), ["State: Idle for 1 min." + byClaude]);
  // Individual processes and jobs have no such line.
  const other = await dashboard(sessionsFrame(1, [], {}, { jobs: [{ ...job, ...reported("busy", 5) }] }));
  assert.equal(other.$("name").textContent, job.name);
  assert.deepEqual(stateLine(other.$), []);
  assert.doesNotMatch(other.$("rows").textContent, /Busy/);
});

test("the inspector names no state, source or age it does not know, and shows no text of the frame's own", async () => {
  const line = async agent_state => {
    const app = await dashboard(sessionsFrame(1, [claudeRow({ agent_state })]));
    app.$("sessions").click();
    clean(app);
    const [text, ...more] = stateLine(app.$);
    assert.deepEqual(more, []);
    return text;
  };
  const source = "claude_session_file";
  for (const state of ["shell", odd, "constructor", ["idle"], null, undefined]) {
    assert.equal(await line({ state, source, age_seconds: 60 }), "State: not known to this page, unchanged for 1 min." + byClaude);
  }
  for (const other of ["codex_hook", odd, "constructor", ["orca_agent_list"], null, undefined]) {
    assert.equal(await line({ state: "idle", source: other, age_seconds: 60 }), "State: Idle for 1 min. The monitor cannot check this.");
  }
  for (const age_seconds of [-1, NaN, Infinity, "60", odd, null, undefined]) {
    assert.equal(await line({ state: "idle", source, age_seconds }), "State: Idle." + byClaude);
  }
  assert.equal(await line({ state: odd, source: odd, age_seconds: odd }), "State: not known to this page. The monitor cannot check this.");
  assert.equal(await line("busy"), "State: the monitor has no reported state for this session.");
});

// That busy includes background agents was seen in Claude Code's record only.
test("busy from Orca does not say that it includes background agents", async () => {
  for (const [age, lasting] of [[null, ""], [60, " for 1 min"]]) {
    const { $ } = await dashboard(sessionsFrame(1, [orcaRow(reported("busy", age, "orca_agent_list"))]));
    $("sessions").click();
    assert.deepEqual(stateLine($), ["State: Busy" + lasting + ". Reported by Orca. The monitor cannot check this."]);
  }
});

test("busy from a source this page does not know does not say that it includes background agents", async () => {
  for (const source of ["codex_hook", "", odd, ["claude_session_file"], null]) {
    const { $ } = await dashboard(sessionsFrame(1, [claudeRow(reported("busy", 60, source))]));
    $("sessions").click();
    assert.deepEqual(stateLine($), ["State: Busy for 1 min. The monitor cannot check this."]);
  }
  // What background commands mean does not depend on who says it.
  const { $ } = await dashboard(sessionsFrame(1, [claudeRow(reported("background", 60, "codex_hook"))]));
  $("sessions").click();
  assert.deepEqual(stateLine($), ["State: Background commands for 1 min. The monitor cannot check this. " +
    "The agent's turn has ended; commands it started are still running."]);
});

test("the inspector follows a state from frame to frame, and shows an earlier sample's own state", async () => {
  const sample = (n, state) => sessionsFrame(n, [claudeRow(state)]);
  const { $, next } = await dashboard(sample(1, reported("busy", 58)));
  $("sessions").click();
  await next(sample(2, reported("busy", 60)));
  assert.match(stateLine($)[0], /^State: Busy for 1 min\. .*Busy includes background agents/);
  await next(sample(3, reported("waiting", 1)));
  assert.deepEqual(stateLine($), ["State: Waiting for you for 1 s." + byClaude]);
  // The same state and age from another source.
  await next(sample(4, reported("waiting", 1, "orca_agent_list")));
  assert.deepEqual(stateLine($), ["State: Waiting for you for 1 s. Reported by Orca. The monitor cannot check this."]);
  await next(sample(5, { agent_state: null }));
  assert.deepEqual(stateLine($), ["State: the monitor has no reported state for this session."]);
  await next(sample(6, {}));
  assert.deepEqual(stateLine($), []);
  $("history").scrub(0);
  assert.match(stateLine($)[0], /^State: Busy for 58 s\./);
});

test("the document explains every mark and word of a reported state, and that the monitor cannot check it", async () => {
  const guide = readFileSync(join(__dirname, "../docs/DASHBOARD.md"), "utf8");
  const section = guide.split("### Read the session list")[1].split("\n## ")[0];
  for (const state of ["busy", "idle", "background", "waiting", "other"]) {
    const { $ } = await dashboard(sessionsFrame(1, [claudeRow(reported(state))]));
    $("sessions").click();
    const words = rowLine($, "claude 7d41c3b0").children[0].textContent;
    assert.ok(section.includes("\n| **" + words + "** | "), words);
  }
  const { $ } = await dashboard(sessionsFrame(1, [claudeRow({ agent_state: null })]));
  $("sessions").click();
  assert.ok(section.includes("**" + stateLine($)[0].slice(0, -1) + "**"));
  assert.match(section, /The monitor passes it on and cannot check it/);
  assert.match(section, /For Claude Code, busy includes background agents of the session/);
  assert.match(section, /Outside Orca, agents other than Claude Code report no state\./);
});

// Alerts (the frame's key alerts, from 0.10.0). `at` counts seconds from the time of frame 0.
const alertTime = at => new Date(1800000000000 + at * 1000).toISOString();
const waitingText = "claude 7d41c3b0 (pts/3) is waiting for you.";
const anAlert = (id, at = 0, changes = {}) => ({
  id, rule: "waiting", scope: "session", scope_id: claudeRow().id, started_utc: alertTime(at), ended_utc: null,
  value: 20, limit: 15, repeat: false, message: waitingText, ...changes
});
const memoryAlert = (id, at = 0, changes = {}) => anAlert(id, at, { rule: "memory", scope: "host", scope_id: null, value: 93,
  limit: 90, message: "Memory in use has been at or above 90% for 60 s.", ...changes });
const alertsBlock = (active = [], recent = [], changes = {}) => ({ alerts: { status: "on", run: "run-A",
  rules: [{ rule: "waiting", limit: null, unit: null, seconds: 15 }], active, recent, ...changes } });
const appTitle = "WSL Resource Monitor";
// The page's times are local: the clock part of an ISO time in this process's zone.
const clock = at => new Date(alertTime(at)).toTimeString().slice(0, 8);
const alertLines = ($, id) => $(id).children.map(item => item.children.map(el => el.textContent));

test("alerts are listed with their sentence and times, and the tab's title counts the active ones, also in a hidden tab", async () => {
  const finished = anAlert(2, 10, { rule: "finished", ended_utc: alertTime(10), message: "claude 7d41c3b0 (pts/3) has finished." });
  const ended = memoryAlert(1, 5, { ended_utc: alertTime(125) });
  const long = memoryAlert(3, 5, { ended_utc: alertTime(5 + 3 * 86400) });
  const app = await dashboard(sessionsFrame(1, [claudeRow()], {}, alertsBlock()));
  const { $ } = app;
  assert.equal($("alertPanel").hidden, false);
  assert.equal($("noAlerts").hidden, false);
  assert.equal(app.title(), appTitle);
  // A repeat is listed and counted like the others.
  await app.next(sessionsFrame(2, [claudeRow()], {},
    alertsBlock([memoryAlert(4, 1), anAlert(5, 12, { repeat: true })], [finished, ended, long])));
  assert.equal(app.title(), "(2) " + appTitle);
  assert.equal($("noAlerts").hidden, true);
  const [[memorySince, memoryText], [since, text]] = alertLines($, "activeAlerts");
  assert.match(memorySince, new RegExp("^Since \\w{3} \\d+ · " + clock(1) + "$"));
  assert.equal(memoryText, memoryAlert(4).message);
  assert.match(since, new RegExp("^Since \\w{3} \\d+ · " + clock(12) + "$"));
  assert.equal(text, waitingText);
  assert.ok($("activeAlerts").children.every(item => item.className === "active"));
  const recent = alertLines($, "recentAlerts");
  assert.deepEqual(recent.map(([, message]) => message), [finished.message, ended.message, long.message]);
  assert.match(recent[0][0], new RegExp("^\\w{3} \\d+ · " + clock(10) + "$"), "one time for an event");
  assert.match(recent[1][0], new RegExp("^\\w{3} \\d+ · " + clock(5) + " to " + clock(125) + "$"));
  assert.match(recent[2][0], new RegExp("^\\w{3} \\d+ · " + clock(5) + " to \\w{3} \\d+ · " + clock(5) + "$"));
  // Hidden: the title follows every reply; the list is drawn when the tab is shown again.
  app.visibility(true);
  await app.next(sessionsFrame(3, [claudeRow()], {}, alertsBlock([memoryAlert(4, 1)], [finished, ended, long])));
  assert.equal(app.title(), "(1) " + appTitle);
  assert.equal($("activeAlerts").children.length, 2);
  await app.next(sessionsFrame(4, [claudeRow()], {}, alertsBlock()));
  assert.equal(app.title(), appTitle);
  app.visibility(false);
  assert.equal($("activeAlerts").children.length + $("recentAlerts").children.length, 0);
  assert.equal($("noAlerts").hidden, false);
  // The list is live also while the view is paused. The simulation shows no live data; the title still counts.
  $("freeze").click();
  await app.next(sessionsFrame(5, [claudeRow()], {}, alertsBlock([anAlert(6, 20)])));
  assert.equal($("activeAlerts").children.length, 1);
  $("simulation").click();
  assert.equal($("alertPanel").hidden, true);
  await app.next(sessionsFrame(6, [claudeRow()], {}, alertsBlock([anAlert(6, 20), memoryAlert(7, 21)])));
  assert.equal($("alertPanel").hidden, true);
  assert.equal(app.title(), "(2) " + appTitle);
  $("live").click();
  assert.equal($("alertPanel").hidden, false);
  assert.equal($("activeAlerts").children.length, 2);
  // An unreachable server keeps the last list. A tab whose code is refused hears nothing more: it drops them.
  await app.next(new Error("refused"));
  assert.equal(app.title(), "(2) " + appTitle);
  await app.next(401);
  assert.equal(app.title(), appTitle);
  assert.equal($("alertPanel").hidden, true);
});

test("without the key alerts, or with alerts off, the page is the one of an older server and asks the same", async () => {
  const run = async extra => {
    const server = idleServer();
    const reply = (now, options) => {
      const data = server.reply(now, options);
      return { ...sessionsFrame(data.sequence, [claudeRow()]), ...data, ...extra };
    };
    const app = await dashboard(reply(0));
    const seen = [app.page()];
    await runUntil(app, reply, 20000);
    app.visibility(true);
    await runUntil(app, reply, 200000);
    app.visibility(false);
    await runUntil(app, reply, 220000);
    app.$("sessions").click();
    seen.push(app.page());
    assert.equal(app.title(), appTitle);
    assert.equal(app.$("alertPanel").hidden, true);
    return { seen, asked: app.asked(), stored: JSON.stringify([...app.storage]) };
  };
  const older = await run({});
  const lists = { active: [anAlert(1)], recent: [memoryAlert(2, 0, { ended_utc: alertTime(1) })] };
  for (const alerts of [{ status: "off", run: "run-A", rules: [], active: [], recent: [] }, { status: "off", run: "run-A", ...lists },
    { status: "On", ...lists }, { status: ["on"], ...lists }, lists, null, "on", 1, true, [], [{ status: "on" }]]) {
    assert.deepEqual(await run({ alerts }), older);
  }
  // Alerts that a restarted server has switched off disappear.
  const app = await dashboard(sessionsFrame(5, [claudeRow()], {}, alertsBlock([anAlert(1)])));
  assert.equal(app.title(), "(1) " + appTitle);
  await app.next(sessionsFrame(1, [claudeRow()], {}, { alerts: { status: "off", run: "run-B", rules: [], active: [], recent: [] } }));
  assert.equal(app.title(), appTitle);
  assert.equal(app.$("alertPanel").hidden, true);
});

test("an alert about a session or a job leads to its row, if the page has it", async () => {
  const other = claudeRow({ id: "claude:other", name: "claude other", root_pid: 7, instance_key: "k-other" });
  const jobAlert = anAlert(3, 2, { rule: "job", scope: "job", scope_id: "j1", ended_utc: alertTime(2), message: "Job j1 failed." });
  const gone = anAlert(4, 1, { scope_id: "claude:gone", ended_utc: alertTime(2), message: "claude gone is waiting for you." });
  const block = alertsBlock([memoryAlert(1), anAlert(2, 1)], [jobAlert, gone]);
  const sample = (n, extra = {}) => sessionsFrame(n, [other, claudeRow()], {}, { ...block, jobs: [job], processes: [ordinary],
    process_discovery: processFrame(1, [ordinary]).process_discovery, ...extra });
  const { $, next } = await dashboard(sample(1));
  const entry = (id, i) => $(id).children[i].lastElementChild;
  const selected = () => $("rows").children.filter(tr => tr.className === "selected").map(tr => tr.cells[0].firstChild.title);
  assert.equal($("processes").attrs["aria-pressed"], "true", "the default list has no session rows");
  assert.deepEqual([entry("activeAlerts", 0), entry("activeAlerts", 1), entry("recentAlerts", 0), entry("recentAlerts", 1)]
    .map(el => [el.tag, Boolean(el.disabled)]), [["span", false], ["button", false], ["button", false], ["button", true]]);
  let scrolled = 0;
  $("sessions").click();
  $("rows").children[1].scrollIntoView = () => scrolled++;
  $("processes").click();
  entry("activeAlerts", 1).click();
  assert.equal($("sessions").attrs["aria-pressed"], "true");
  assert.deepEqual(selected(), [claudeRow().id]);
  assert.equal($("name").textContent, claudeRow().name);
  await next(sample(2));
  assert.deepEqual(selected(), [claudeRow().id], "the selection stays");
  // The same click from another selection of the same list, where the row is drawn already.
  $("rows").children[0].cells[0].firstChild.click();
  $("rows").children[1].scrollIntoView = () => scrolled++;
  entry("activeAlerts", 1).click();
  assert.deepEqual(selected(), [claudeRow().id]);
  assert.equal($("name").textContent, claudeRow().name);
  assert.equal(scrolled, 1);
  entry("recentAlerts", 0).click();
  assert.equal($("jobs").attrs["aria-pressed"], "true");
  assert.deepEqual(selected(), ["j1"]);
  // A row that is not there, or not shown because its source failed, changes nothing.
  for (const forced of [false, true]) {
    if (forced) entry("recentAlerts", 1).disabled = false;
    entry("recentAlerts", 1).click();
    assert.equal($("jobs").attrs["aria-pressed"], "true");
    assert.deepEqual(selected(), ["j1"]);
  }
  const failed = sample(3);
  failed.session_sampling.status = "error";
  await next(failed);
  assert.equal(entry("activeAlerts", 1).disabled, true);
  assert.equal(entry("recentAlerts", 0).disabled, false);
  await next(sample(4));
  assert.equal(entry("activeAlerts", 1).disabled, false);
  // The source can also fail without a new sample: the frame still has the row, but the list no longer shows it.
  failed.sequence = 4;
  await next(failed);
  assert.equal(entry("activeAlerts", 1).disabled, true);
  await next(sample(4));
  assert.equal(entry("activeAlerts", 1).disabled, false);
  // In a paused view the sample on the page counts, not the newest one.
  $("freeze").click();
  await next(sample(5, { sessions: [other] }));
  assert.equal(entry("activeAlerts", 1).disabled, false);
  $("freeze").click();
  await next(sample(6, { sessions: [other] }));
  assert.equal(entry("activeAlerts", 1).disabled, true);
});

test("an unchanged alert keeps its place in the list and the focus; a change touches only its own entry", async () => {
  const row = [claudeRow()];
  const app = await dashboard(sessionsFrame(1, row, {}, alertsBlock([memoryAlert(1), anAlert(2)])));
  const { $ } = app;
  const [memory, waiting] = $("activeAlerts").children;
  waiting.lastElementChild.focus();
  await app.next(sessionsFrame(2, row, {}, alertsBlock([memoryAlert(1), anAlert(2)])));
  assert.deepEqual([...$("activeAlerts").children], [memory, waiting]);
  await app.next(sessionsFrame(3, row, {}, alertsBlock([anAlert(2), anAlert(3, 5)], [memoryAlert(1, 0, { ended_utc: alertTime(6) })])));
  assert.equal($("activeAlerts").children.length, 2);
  assert.equal($("activeAlerts").children[0], waiting);
  assert.equal(waiting.lastElementChild.ownerDocument.activeElement, waiting.lastElementChild);
  assert.match($("recentAlerts").children[0].firstChild.textContent, new RegExp(clock(0) + " to " + clock(6) + "$"));
  // The same ID in another run is another alert.
  await app.next(sessionsFrame(4, row, {}, alertsBlock([anAlert(2, 8)], [], { run: "run-B" })));
  assert.match($("activeAlerts").children[0].firstChild.textContent, new RegExp(clock(8) + "$"));
});

test("whatever a frame puts into its alerts, the page shows text, no element made from it, and stays connected", async () => {
  const texts = $ => ["activeAlerts", "recentAlerts"].flatMap(id => alertLines($, id).map(([, text]) => text));
  const shown = async (alerts, count, expected) => {
    const app = await dashboard(sessionsFrame(1, [claudeRow()], {}, { alerts }));
    connected(app);
    const nodes = app.$("alertPanel").children.concat(app.$("activeAlerts").descendants(), app.$("recentAlerts").descendants());
    assert.ok(nodes.every(el => ["ol", "li", "time", "span", "button"].includes(el.tag) &&
      ![el.title, ...Object.values(el.attrs)].join(" ").includes("onerror")));
    assert.equal(app.title(), (count ? "(" + count + ") " : "") + appTitle);
    if (expected) assert.deepEqual(texts(app.$), expected);
    await app.next(sessionsFrame(2, [claudeRow()], {}, { alerts }));
    connected(app);
    return app;
  };
  const on = (active, recent = [], more = {}) => alertsBlock(active, recent, more).alerts;
  await shown({ status: "on" }, 0, []);
  for (const lists of [null, "abc", 7, {}, { length: 3 }]) await shown({ status: "on", active: lists, recent: lists }, 0, []);
  // Entries without a usable ID or sentence are left out.
  const values = [null, 3, "x", [], {}, ...[0, -1, 1.5, "7", null, [1], NaN, 2 ** 53].map(id => anAlert(id)),
    ...[null, 5, "", "  ", ["text"], { text: 1 }, "\u202e\u0007"].map(message => anAlert(9, 0, { message }))];
  await shown(on(values, values), 0, []);
  const app = await shown(on([anAlert(1, 0, { message: odd, rule: odd, scope: odd, scope_id: odd }), anAlert(2, 0, { scope_id: odd }),
    anAlert(3, 0, { scope: "constructor", scope_id: "__proto__" }), anAlert(4, 0, { scope_id: ["x"] }), anAlert(2)],
  [anAlert(1, 0, { message: "again" })], { run: { a: 1 }, rules: odd }), 4, [odd, waitingText, waitingText, waitingText]);
  assert.deepEqual(app.$("activeAlerts").children.map(item => [item.lastElementChild.tag, Boolean(item.lastElementChild.disabled)]),
    [["span", false], ["button", true], ["span", false], ["span", false]]);
  // Control and direction characters go, and so does everything after 200 characters.
  await shown(on([anAlert(1, 0, { message: "a\u202eb\u0000c" }), anAlert(2, 0, { message: "x".repeat(5000) })]), 2, ["abc", "x".repeat(200)]);
  // Times of any type, and in any order.
  for (const time of [null, undefined, 5, "yesterday", {}, [], odd, "9".repeat(400)]) {
    const page = await shown(on([anAlert(1, 0, { started_utc: time })], [anAlert(2, 0, { started_utc: time, ended_utc: alertTime(1) }),
      anAlert(3, 0, { ended_utc: time })]), 1, [waitingText, waitingText, waitingText]);
    const times = ["activeAlerts", "recentAlerts"].flatMap(id => alertLines(page.$, id).map(([text]) => text));
    assert.equal(times[0], "Since —");
    assert.match(times[1], /^— to \w{3} \d+ · [\d:]{8}$/);
    assert.match(times[2], /^\w{3} \d+ · [\d:]{8}$/);
  }
  // At most 64 of each list, whatever a server sends.
  const many = from => Array.from({ length: 3000 }, (_, i) => memoryAlert(from + i));
  const full = await shown(on(many(1), many(5000)), 64);
  assert.equal(full.$("activeAlerts").children.length, 64);
  assert.equal(full.$("recentAlerts").children.length, 64);
});

// A browser with notifications. `answer` is what its user replies to the question.
function browser(permission = "default", answer = "granted") {
  const web = { asked: 0, raised: [] };
  web.Notification = class {
    constructor(title, options) {
      if (web.broken) throw new TypeError("Illegal constructor");
      web.raised.push(Object.assign(this, { title, options, open: true }));
    }
    close() {
      this.open = false;
      this.closed = (this.closed ?? 0) + 1;
      if (web.stuck) throw new Error("cannot close");
    }
    static permission = permission;
    static async requestPermission() {
      web.asked++;
      return web.Notification.permission = answer;
    }
  };
  return web;
}
const openIn = (web, first, more = {}) => dashboard(first, undefined, undefined, { ...more, Notification: web.Notification });

test("the browser is asked for permission on a click on Enable notifications and at no other moment", async () => {
  const web = browser();
  const server = idleServer();
  const reply = (now, options) => {
    const data = server.reply(now, options);
    return { ...sessionsFrame(data.sequence, [claudeRow()], {}, { jobs: [job] }), ...data,
      ...alertsBlock([anAlert(data.sequence), memoryAlert(1000 + data.sequence)]) };
  };
  const app = await openIn(web, reply(0));
  const { $ } = app;
  assert.equal($("notifyState").textContent, "Not asked");
  assert.equal($("notifyEnable").textContent, "Enable notifications");
  assert.deepEqual([$("notifyEnable").hidden, Boolean($("notifyEnable").disabled)], [false, false]);
  await runUntil(app, reply, 30000);
  app.tick(0);
  app.visibility(true);
  await runUntil(app, reply, 300000);
  app.visibility(false);
  await runUntil(app, reply, 310000);
  // Every other control of the page, in both views.
  const others = [...html.matchAll(/<(?:button|input|select|summary)[^>]*\sid="([^"]+)"/g)].map(([, id]) => id)
    .filter(id => id !== "notifyEnable");
  assert.ok(others.length > 30);
  for (const view of ["live", "simulation", "live"]) {
    $(view).click();
    for (const id of others) if (!["live", "simulation"].includes(id)) $(id).click();
    for (const item of [...$("activeAlerts").children, ...$("rows").children]) item.lastElementChild.click();
    await flush();
    app.tick();
  }
  assert.equal(web.asked, 0);
  $("notifyEnable").click();
  assert.equal(web.asked, 1);
  await flush();
  $("notifyPause").click(); // Pressed three times above.
  assert.equal($("notifyState").textContent, "Notifications on");
  assert.equal($("notifyEnable").hidden, true);
  assert.equal(asset("app.js").split("requestPermission").length, 2, "one place in the page asks");
});

test("the status beside the button follows the browser's answer, also when it is changed in the browser's settings", async () => {
  const sample = n => sessionsFrame(n, [claudeRow()], {}, alertsBlock([anAlert(1)]));
  const look = $ => [$("notifyState").textContent, $("notifyEnable").textContent, $("notifyEnable").hidden,
    Boolean($("notifyEnable").disabled)];
  const blocked = ["Blocked by the browser. Its settings for this address can allow them again.", "Enable notifications", false, true];
  const open = ["Not asked", "Enable notifications", false, false];
  // Refused, and a question closed without an answer.
  for (const [answer, expected] of [["denied", blocked], ["default", open]]) {
    const web = browser("default", answer);
    const app = await openIn(web, sample(1));
    app.$("notifyEnable").click();
    await flush();
    assert.deepEqual(look(app.$), expected);
    app.$("notifyEnable").click();
    assert.equal(web.asked, answer === "denied" ? 1 : 2);
    assert.equal(app.$("activeAlerts").children.length, 1, "the list does not depend on it");
    assert.equal(app.title(), "(1) " + appTitle);
  }
  // An answer from an earlier visit or another tab, and one that the user takes back.
  const web = browser("granted");
  const app = await openIn(web, sample(1));
  assert.deepEqual(look(app.$), ["Notifications on", "Enable notifications", true, true]);
  web.Notification.permission = "denied";
  app.tick();
  assert.deepEqual(look(app.$), blocked);
  web.Notification.permission = "default";
  app.tick();
  assert.deepEqual(look(app.$), open);
  assert.equal(web.asked, 0);
  // A button that still says Enable although another tab got the permission meanwhile: nothing to ask.
  web.Notification.permission = "granted";
  app.$("notifyEnable").click();
  assert.equal(web.asked, 0);
});

test("without notifications in the browser, or on an address that is not secure, the button says so and does nothing", async () => {
  const web = browser();
  for (const [Notification, secure, reason] of [[undefined, true, /this browser offers no notifications\.$/],
    [web.Notification, false, /the page's address is not a secure one\.$/], [undefined, false, /not a secure one\.$/]]) {
    const app = await dashboard(sessionsFrame(1, [claudeRow()], {}, alertsBlock([anAlert(1)])), undefined, undefined,
      { Notification, secure });
    const { $ } = app;
    assert.match($("notifyState").textContent, /^Not supported here: /);
    assert.match($("notifyState").textContent, reason);
    assert.equal($("notifyEnable").textContent, "Notifications not supported");
    assert.equal($("notifyEnable").disabled, true);
    $("notifyEnable").click();
    $("notifyEnable").listeners.click();
    assert.equal(web.asked, 0);
    assert.equal($("activeAlerts").children.length, 1);
    assert.equal(app.title(), "(1) " + appTitle);
    connected(app);
  }
});

// A page beside a server whose clock runs on with the page's: `send` delivers a frame at the page's present moment.
async function watched(web, { block = alertsBlock(), hidden = true, storage = new Map(), at = 0, ...more } = {}) {
  let sequence = 0;
  const sample = (now, block, extra = {}) => sessionsFrame(++sequence, [claudeRow()], {},
    { timestamp_utc: alertTime(at + now / 1000), jobs: [job], ...block, ...extra });
  const app = await openIn(web, sample(0, block), { storage: { getItem: key => storage.get(key) ?? null,
    setItem: (key, value) => storage.set(key, value), removeItem: key => storage.delete(key) }, ...more });
  if (hidden) app.visibility(true);
  return { ...app, storage, send: (block, extra) => app.next(sample(app.now(), block, extra)) };
}
const raised = web => web.raised.map(({ options }) => options.tag);
const kept = app => JSON.parse(app.storage.get("wsl-resource.dashboard.alerts"));

test("each new alert raises one notification with the server's sentence; only a waiting agent's stays on the screen", async () => {
  const web = browser("granted");
  const app = await watched(web);
  app.advance(5000);
  const failed = anAlert(3, 4, { rule: "job", scope: "job", scope_id: "j1", ended_utc: alertTime(4), message: "Job j1 failed." });
  const block = alertsBlock([anAlert(1, 1), memoryAlert(2, 3)], [failed]);
  await app.send(block);
  assert.deepEqual(web.raised.map(({ title, options }) => [title, { ...options }]), [
    [appTitle, { body: waitingText, tag: "run-A:1", requireInteraction: true }],
    [appTitle, { body: memoryAlert(2).message, tag: "run-A:2", requireInteraction: false }],
    [appTitle, { body: "Job j1 failed.", tag: "run-A:3", requireInteraction: false }]
  ]);
  // The same frame again, the same alerts in later frames, and their end raise nothing.
  await app.next(sessionsFrame(2, [claudeRow()], {}, block));
  for (let i = 0; i < 3; i++) {
    app.advance(5000);
    await app.send(block);
  }
  await app.send(alertsBlock([], [anAlert(1, 1, { ended_utc: alertTime(20) }), memoryAlert(2, 3, { ended_utc: alertTime(20) }), failed]));
  assert.equal(web.raised.length, 3);
  // An alert that began and ended between two frames is new all the same. Every other rule goes like memory.
  for (const [i, rule] of ["finished", "swap", "session-memory", "gpu-memory", "a rule of a later version"].entries()) {
    app.advance(5000);
    await app.send(alertsBlock([], [anAlert(4 + i, 21, { rule, ended_utc: alertTime(21) })]));
    assert.equal(web.raised.length, 4 + i);
    assert.equal(web.raised.at(-1).options.requireInteraction, false);
    assert.equal(web.raised.at(-1).options.tag, "run-A:" + (4 + i));
  }
});

test("nothing is raised for a repeat, or while the tab is visible and focused; what was seen there is not raised later", async () => {
  const web = browser("granted");
  const app = await watched(web, { hidden: false });
  await app.send(alertsBlock([anAlert(1)]));
  assert.deepEqual(raised(web), []);
  app.visibility(true);
  await app.send(alertsBlock([anAlert(1)]));
  assert.deepEqual(raised(web), [], "seen while somebody looked");
  await app.send(alertsBlock([anAlert(1), memoryAlert(2, 0, { repeat: true })]));
  assert.deepEqual(raised(web), []);
  assert.equal(app.title(), "(2) " + appTitle);
  await app.send(alertsBlock([anAlert(1), anAlert(3)]));
  assert.deepEqual(raised(web), ["run-A:3"]);
  // Visible beside another window that has the focus.
  app.focused(false);
  app.visibility(false);
  await app.send(alertsBlock([anAlert(4)]));
  assert.deepEqual(raised(web), ["run-A:3", "run-A:4"]);
  app.focused(true);
  await app.send(alertsBlock([anAlert(4), anAlert(5)]));
  assert.equal(web.raised.length, 2);
  // Hidden, although the browser says the window has the focus.
  app.visibility(true);
  await app.send(alertsBlock([anAlert(4), anAlert(6)]));
  assert.deepEqual(raised(web), ["run-A:3", "run-A:4", "run-A:6"]);
});

test("an alert that began more than 60 s before the page was loaded is listed only, by the server's own clock", async () => {
  // The first frame arrives in a tab without the focus. The alerts began 61, 60 and 5 s before the page was loaded.
  const load = 1000;
  const block = alertsBlock([anAlert(1, load - 61), anAlert(2, load - 60), memoryAlert(3, load - 5)]);
  for (const age of [0, 38]) { // An idle server's newest sample can be 38 s old; the page is no older for that.
    const web = browser("granted");
    const storage = new Map();
    const app = await watched(web, { at: load, storage });
    const first = { sampling: { status: "ok", age_seconds: age }, timestamp_utc: alertTime(load - age) };
    await app.send(block, first);
    assert.deepEqual(raised(web), ["run-A:2", "run-A:3"]);
    assert.equal(app.$("activeAlerts").children.length + Number(app.title().slice(1, 2)), 3, "counted; drawn when shown");
    app.visibility(false);
    assert.equal(app.$("activeAlerts").children.length, 3);
    app.visibility(true);
    // Ten minutes later the page has been open for ten minutes: the limit stays where it was.
    app.advance(600000);
    await app.send(alertsBlock([anAlert(4, load - 59), anAlert(5, load + 1), anAlert(6, load - 62)]));
    assert.deepEqual(raised(web), ["run-A:2", "run-A:3", "run-A:4", "run-A:5"]);
  }
  // Without a time that can be read there is no telling: listed only.
  for (const started_utc of [null, undefined, 5e12, "soon", {}]) {
    const web = browser("granted");
    const app = await watched(web, { at: load });
    await app.send(alertsBlock([anAlert(1, 0, { started_utc })]));
    await app.send(alertsBlock([anAlert(2, load)]), { timestamp_utc: "now", sequence: 9 });
    assert.equal(web.raised.length, 0);
    await app.send(alertsBlock([anAlert(3, load)]), { sequence: 10 });
    assert.equal(web.raised.length, 1);
  }
});

test("more than three new alerts in one frame become one notification with their number", async () => {
  const web = browser("granted");
  const app = await watched(web);
  const memory = ids => ids.map(id => memoryAlert(id));
  await app.send(alertsBlock(memory([1, 2, 3])));
  assert.equal(web.raised.length, 3);
  await app.send(alertsBlock(memory([1, 2, 3, 4, 5, 6, 7])));
  assert.equal(web.raised.length, 4);
  assert.deepEqual({ ...web.raised[3].options }, { body: "4 new alerts. The dashboard lists them.", tag: "run-A:7", requireInteraction: false });
  // Repeats and old alerts do not count. With a waiting agent among them the notification stays.
  const old = memoryAlert(12, -100);
  await app.send(alertsBlock([...memory([8, 9]), anAlert(10), memoryAlert(11, 0, { repeat: true }), old]));
  assert.deepEqual(raised(web).slice(4), ["run-A:8", "run-A:9", "run-A:10"]);
  await app.send(alertsBlock([...memory([13, 14, 15, 16]), anAlert(17), memoryAlert(18, 0, { repeat: true })]));
  assert.equal(web.raised.length, 8);
  assert.deepEqual({ ...web.raised[7].options }, { body: "5 new alerts. The dashboard lists them.", tag: "run-A:17", requireInteraction: true });
  web.raised[7].onclick();
  assert.equal(app.focusCalls(), 1);
  assert.equal(web.raised[7].open, false);
});

test("a click on a notification brings the tab forward and selects the row, also from the simulation", async () => {
  const web = browser("granted");
  const app = await watched(web, { hidden: false });
  const { $ } = app;
  const other = claudeRow({ id: "claude:other", name: "claude other", root_pid: 7, instance_key: "k-other" });
  const rows = { sessions: [other, claudeRow()], processes: [ordinary],
    process_discovery: processFrame(1, [ordinary]).process_discovery };
  await app.send(alertsBlock(), rows);
  $("sessions").click();
  let scrolled = 0;
  $("rows").children[1].scrollIntoView = () => scrolled++;
  assert.equal($("name").textContent, "claude other");
  $("simulation").click();
  app.visibility(true);
  await app.send(alertsBlock([anAlert(1)]), rows);
  const [note] = web.raised;
  note.onclick();
  assert.deepEqual([app.focusCalls(), note.open, scrolled], [1, false, 0]);
  // The browser shows the tab after the click.
  app.visibility(false);
  assert.equal($("live").attrs["aria-pressed"], "true");
  assert.equal($("sessions").attrs["aria-pressed"], "true");
  assert.equal($("name").textContent, claudeRow().name);
  assert.equal(scrolled, 1);
  await app.send(alertsBlock([anAlert(1)]), rows);
  assert.equal($("name").textContent, claudeRow().name);
  app.visibility(true);
  app.visibility(false);
  assert.equal(scrolled, 1, "scrolled to once");
  // Visible without the focus; a job; the machine; a session that has gone.
  app.focused(false);
  const jobAlert = memoryAlert(2, 0, { rule: "job", scope: "job", scope_id: "j1" });
  await app.send(alertsBlock([jobAlert, memoryAlert(3), anAlert(4, 0, { scope_id: "claude:gone" })]), rows);
  web.raised[1].onclick();
  assert.equal($("jobs").attrs["aria-pressed"], "true");
  assert.equal($("name").textContent, job.name);
  for (const late of web.raised.slice(2)) late.onclick();
  assert.equal($("jobs").attrs["aria-pressed"], "true");
  assert.equal($("name").textContent, job.name);
  assert.equal(app.focusCalls(), 4);
  assert.ok(web.raised.every(note => !note.open));
  // A tab that was opened in the background has drawn nothing yet; the default list there is Processes.
  const late = browser("granted");
  const unseen = await watched(late, { block: alertsBlock([anAlert(1)]) });
  await unseen.send(alertsBlock([anAlert(2)]), rows);
  late.raised.at(-1).onclick();
  unseen.visibility(false);
  assert.equal(unseen.$("sessions").attrs["aria-pressed"], "true");
  assert.equal(unseen.$("name").textContent, claudeRow().name);
});

test("Pause notifications holds for this tab, over a reload, until it is switched back; nothing is made up for", async () => {
  const web = browser("granted");
  const storage = new Map();
  let app = await watched(web, { storage, hidden: false });
  const look = ({ $ }) => [$("notifyState").textContent, $("notifyPause").textContent, $("notifyPause").hidden, $("notifyEnable").hidden];
  assert.deepEqual(look(app), ["Notifications on", "Pause notifications", false, true]);
  app.$("notifyPause").click();
  assert.deepEqual(look(app), ["Paused in this tab", "Resume notifications", false, true]);
  app.visibility(true);
  await app.send(alertsBlock([anAlert(1)]));
  assert.equal(web.raised.length, 0);
  assert.equal(app.title(), "(1) " + appTitle);
  // The same tab, loaded again. Another tab has its own storage.
  app = await watched(web, { storage, hidden: false });
  assert.deepEqual(look(app), ["Paused in this tab", "Resume notifications", false, true]);
  app.visibility(true);
  await app.send(alertsBlock([anAlert(2)], [], { run: "run-B" }));
  assert.equal(web.raised.length, 0, "also in a new run of the server");
  const other = await watched(web, {});
  await other.send(alertsBlock([anAlert(2)], [], { run: "run-B" }));
  assert.deepEqual(raised(web), ["run-B:2"]);
  app.visibility(false);
  app.$("notifyPause").click();
  assert.deepEqual(look(app), ["Notifications on", "Pause notifications", false, true]);
  app.visibility(true);
  await app.send(alertsBlock([anAlert(2)], [], { run: "run-B" }));
  assert.equal(web.raised.length, 1, "nothing is made up for");
  await app.send(alertsBlock([anAlert(2), anAlert(3)], [], { run: "run-B" }));
  assert.deepEqual(raised(web), ["run-B:2", "run-B:3"]);
});

test("the pause and its end are kept at the click, also when no alert arrives before the tab is loaded again", async () => {
  const web = browser("granted");
  const storage = new Map();
  for (const word of ["Paused in this tab", "Notifications on"]) {
    (await watched(web, { storage, hidden: false })).$("notifyPause").click();
    const app = await watched(web, { storage, hidden: false });
    assert.equal(app.$("notifyState").textContent, word);
  }
});

test("a tab keeps the run and the last alert it has seen in its own storage; a new run starts the count again", async () => {
  const web = browser("granted");
  const storage = new Map();
  const app = await watched(web, { storage });
  assert.deepEqual([...storage.values()], [token], "nothing to keep before the first alert");
  await app.send(alertsBlock([anAlert(41)], [memoryAlert(40, 0, { ended_utc: alertTime(0) })]));
  assert.deepEqual(raised(web), ["run-A:40", "run-A:41"]);
  assert.deepEqual(kept(app), { run: "run-A", seen: 41, paused: false });
  // Loaded again: the same alerts are not new, the next one is.
  const again = await watched(web, { storage });
  await again.send(alertsBlock([anAlert(41)], [memoryAlert(40, 0, { ended_utc: alertTime(0) })]));
  assert.equal(web.raised.length, 2);
  await again.send(alertsBlock([anAlert(41), anAlert(42)]));
  assert.deepEqual(raised(web).slice(2), ["run-A:42"]);
  // The server has started anew: its IDs begin at 1 again.
  await again.send(alertsBlock([anAlert(1)], [], { run: "run-B" }));
  await again.send(alertsBlock([anAlert(1), anAlert(2)], [], { run: "run-B" }));
  assert.deepEqual(raised(web).slice(3), ["run-B:1", "run-B:2"]);
  assert.deepEqual(kept(again), { run: "run-B", seen: 2, paused: false });
  assert.deepEqual([...storage.keys()].sort(), ["delta-resource.dashboard.token", "wsl-resource.dashboard.alerts"]);
  assert.doesNotMatch(asset("app.js"), /localStorage/);
  // Whatever the storage holds, or if it holds nothing: the page works and starts afresh.
  for (const text of ["", "{", "null", "7", "[]", '{"run":5,"seen":9}', '{"run":"run-A","seen":"9"}', '{"run":"run-A","seen":-1,"paused":1}']) {
    const odd = browser("granted");
    const page = await watched(odd, { storage: new Map([["wsl-resource.dashboard.alerts", text]]) });
    await page.send(alertsBlock([anAlert(1)]));
    assert.deepEqual(raised(odd), ["run-A:1"], text);
    connected(page);
  }
  const full = browser("granted");
  const store = new Map();
  const page = await watched(full, { storage: { get: key => store.get(key), delete: key => store.delete(key), set(key, value) {
    if (key.endsWith("alerts")) throw new Error("full");
    store.set(key, value);
  } } });
  await page.send(alertsBlock([anAlert(1)]));
  await page.send(alertsBlock([anAlert(1)]));
  assert.deepEqual(raised(full), ["run-A:1"]);
  connected(page);
});

test("without permission nothing is raised, and a permission given later raises only what is new from then on", async () => {
  for (const before of ["default", "denied"]) {
    const web = browser(before);
    const app = await watched(web);
    await app.send(alertsBlock([anAlert(1)]));
    app.visibility(false);
    assert.equal(app.$("notifyPause").hidden, true);
    assert.equal(app.title(), "(1) " + appTitle);
    if (before === "default") {
      app.$("notifyEnable").focus();
      app.$("notifyEnable").click();
      await flush();
      const pause = app.$("notifyPause");
      assert.equal(pause.ownerDocument.activeElement, pause, "the focus does not vanish with the button");
    } else web.Notification.permission = "granted";
    app.visibility(true);
    await app.send(alertsBlock([anAlert(1)]));
    assert.equal(web.raised.length, 0);
    await app.send(alertsBlock([anAlert(1), anAlert(2)]));
    assert.deepEqual(raised(web), ["run-A:2"]);
  }
});

test("a malformed block raises no notification, and markup in a sentence stays the sentence's text", async () => {
  const web = browser("granted");
  const app = await watched(web);
  // Without a run of the expected kind an ID says nothing: the alerts are listed and counted only.
  for (const run of [null, undefined, "", 7, {}, ["run-A"], true, "r".repeat(129)]) {
    await app.send(alertsBlock([anAlert(1), anAlert(2)], [], { run }));
    assert.equal(app.title(), "(2) " + appTitle);
  }
  const malformed = [null, 5, [], ...[0, -1, 1.5, "9", null, {}].map(id => anAlert(id)),
    ...[null, 7, "", " ", {}, ["text"]].map((message, i) => anAlert(20 + i, 0, { message }))];
  await app.send(alertsBlock(malformed, malformed));
  for (const alerts of ["on", 1, null, [], { status: "on" }, { status: "off", run: "run-A", active: [anAlert(3)], recent: [] }]) {
    await app.send({ alerts });
  }
  assert.equal(web.raised.length, 0);
  assert.equal(app.storage.size, 1, "nothing kept either");
  await app.send(alertsBlock([anAlert(1, 0, { message: odd }), anAlert(2, 0, { message: "\u202e" + waitingText.repeat(9) })]));
  assert.deepEqual(web.raised.map(({ options }) => options.body), [odd, waitingText.repeat(9).slice(0, 199).trim()]);
  app.visibility(false);
  connected(app);
});

test("a browser that refuses to show a notification is not asked for another before a reload, and the page says so", async () => {
  const web = browser("granted");
  const app = await watched(web, { hidden: false });
  app.focused(false);
  web.broken = true;
  await app.send(alertsBlock([anAlert(1), anAlert(2)]));
  connected(app);
  const says = () => [app.$("notifyState").textContent, app.$("notifyEnable").textContent, app.$("notifyEnable").disabled,
    app.$("notifyEnable").hidden, app.$("notifyPause").hidden];
  const refusal = ["The browser refused to show a notification. Reload the page to try again.", "Enable notifications", true, false, true];
  assert.deepEqual(says(), refusal);
  assert.equal(app.$("activeAlerts").children.length, 2);
  // It holds although the browser would show the next one, or the user changes the permission.
  web.broken = false;
  await app.send(alertsBlock([anAlert(1), anAlert(2), anAlert(3)]));
  for (const permission of ["default", "granted"]) {
    web.Notification.permission = permission;
    app.tick();
    assert.deepEqual(says(), refusal);
    app.$("notifyEnable").click();
    app.$("notifyEnable").listeners.click();
  }
  assert.deepEqual([web.raised.length, web.asked], [0, 0]);
  assert.equal(app.$("activeAlerts").children.length, 3);
  // The page loaded again tries again.
  const next = await watched(web, { storage: app.storage });
  await next.send(alertsBlock([anAlert(3), anAlert(4)]));
  assert.deepEqual(raised(web), ["run-A:4"]);
  assert.equal(next.$("notifyState").textContent, "Notifications on");
});

// One session with a server that idles, or, with `idle` null, one that does not: visible, hidden for some minutes, a failure, a
// sampler error and a request that hangs, quick changes, a browser that holds timers back, a refused code at the end. Returns
// when each request went out, viewers' and peeks apart, and what the header said along the way.
async function hiddenSession({ block = {}, idle = 40, web, secure, paused = false } = {}) {
  const server = idleServer();
  const read = (now, options) => {
    const data = { ...server.reply(now, options), ...block };
    data.sampling.idle_interval_seconds = idle;
    return data;
  };
  const map = new Map(paused ? [["wsl-resource.dashboard.alerts", '{"run":null,"seen":0,"paused":true}']] : []);
  const storage = { getItem: key => map.get(key) ?? null, setItem: (key, value) => map.set(key, value), removeItem: key => map.delete(key) };
  const app = await dashboard(read(0), undefined, undefined, { Notification: web?.Notification, secure, storage });
  app.latency(15);
  const words = [];
  const look = () => {
    app.tick(0);
    words.push(app.$("status").textContent.slice("Live · ".length));
  };
  const step = async reply => {
    app.advance(Math.max(0, app.pollAt() - app.now()));
    await app.next(reply);
  };
  await runUntil(app, read, 21000);
  look();
  app.visibility(true);
  await runUntil(app, read, app.now() + 90000);
  for (const reply of [503, new Error("refused"), read, now => ({ ...read(now), sampling: { ...read(now).sampling, status: "error" } }), read]) {
    await step(reply);
  }
  app.advance(app.pollAt() - app.now());
  const hanging = await app.begin(new Promise(() => {}));
  app.expire();
  await hanging.done;
  await runUntil(app, read, app.now() + 45000);
  app.visibility(false);
  look();
  await runUntil(app, read, app.now() + 7000);
  look();
  for (let i = 0; i < 3; i++) {
    app.visibility(true);
    app.advance(300);
    app.visibility(false);
    app.advance(100);
  }
  await runUntil(app, read, app.now() + 5000);
  app.visibility(true);
  for (let i = 0; i < 3; i++) {
    app.advance(61000);
    await app.next(read);
  }
  app.visibility(false);
  look();
  await runUntil(app, read, app.now() + 5000);
  look();
  app.visibility(true);
  await step(read);
  await step(401);
  app.visibility(false);
  look();
  assert.equal(app.polls(), 0);
  const times = peek => app.requests.filter(request => peeked(request) === peek).map(request => request.at);
  return { viewers: times(false), peeks: times(true), words };
}

test("without permission, paused, unsupported, or with a server without alerts, a hidden page asks exactly as in 0.9.2", async () => {
  // Recorded from the page of 0.9.2 (delta_resource/static of tag v0.9.2) with this function.
  const recorded = [
    [40, {
      viewers: [0, 856, 2856, 4856, 6856, 8856, 10856, 12856, 14856, 16856, 18856, 20856, 391856, 392961, 394961, 396961,
        400056, 400961, 402961, 404961, 588336, 590401, 592441],
      peeks: [60856, 100856, 140856, 180856, 220856, 260856, 300856, 340856, 380856, 466056, 527071, 588086, 632441,
        672441],
      words: ["Connected", "Connected", "Connected", "Connected", "Connected", "Access required"]
    }],
    [10, {
      viewers: [0, 856, 2856, 4856, 6856, 8856, 10856, 12856, 14856, 16856, 18856, 20856, 221856, 223921, 225961, 227961,
        230056, 231961, 233961, 418336, 420401, 422441],
      peeks: [30856, 40856, 50856, 60856, 70856, 80856, 90856, 100856, 110856, 120856, 130856, 140856, 150856, 160856,
        170856, 180856, 190856, 200856, 210856, 220856, 296056, 357071, 418086, 432441, 442441],
      words: ["Connected", "Connected", "Connected", "Connected", "Connected", "Access required"]
    }],
    [5, {
      viewers: [0, 856, 2856, 4856, 6856, 8856, 10856, 12856, 14856, 16856, 18856, 20856, 191856, 193921, 195961, 197961,
        200056, 201961, 203961, 388336, 390401, 392441],
      peeks: [25856, 30856, 35856, 40856, 45856, 50856, 55856, 60856, 65856, 70856, 75856, 80856, 85856, 90856, 95856,
        100856, 105856, 110856, 115856, 120856, 125856, 130856, 135856, 140856, 147106, 152106, 157106, 162106, 167106,
        172106, 177106, 182106, 187106, 266056, 327071, 388086, 397441, 402441],
      words: ["Connected", "Connected", "Connected", "Connected", "Connected", "Access required"]
    }],
    [3, {
      viewers: [0, 856, 2856, 4856, 6856, 8856, 10856, 12856, 14856, 16856, 18856, 20856, 179856, 181921, 183961, 185961,
        188056, 189961, 191961, 376336, 378401, 380441],
      peeks: [23856, 26856, 29856, 32856, 35856, 38856, 41856, 44856, 47856, 50856, 53856, 56856, 59856, 62856, 65856,
        68856, 71856, 74856, 77856, 80856, 83856, 86856, 89856, 92856, 95856, 98856, 101856, 104856, 107856, 110856, 113856,
        116856, 119856, 122856, 125856, 128856, 135106, 138106, 141106, 144106, 147106, 150106, 153106, 156106, 159106,
        162106, 165106, 168106, 171106, 174106, 177106, 254056, 315071, 376086, 383441, 386441],
      words: ["Connected", "Connected", "Connected", "Connected", "Connected", "Access required"]
    }],
    [null, {
      viewers: [0, 856, 2856, 4856, 6856, 8856, 10856, 12856, 14856, 16856, 18856, 20856, 22856, 24856, 26856, 28856, 30856,
        32856, 34856, 36856, 38856, 40856, 42856, 44856, 46856, 48856, 50856, 52856, 54856, 56856, 58856, 60856, 62856, 64856,
        66856, 68856, 70856, 72856, 74856, 76856, 78856, 80856, 82856, 84856, 86856, 88856, 90856, 92856, 94856, 96856, 98856,
        100856, 102856, 104856, 106856, 108856, 110856, 112856, 114871, 116886, 118856, 120871, 122856, 130856, 132856,
        134856, 136856, 138856, 140856, 142856, 144856, 146856, 148856, 150856, 152856, 154856, 156856, 158856, 160856,
        162856, 164856, 166856, 168856, 170856, 172856, 173856, 174856, 176856, 178856, 180856, 182056, 182856, 184856,
        186856, 248056, 309071, 370086, 370336, 372151, 374191, 376191, 378191],
      peeks: [],
      words: ["Connected", "Connected", "Connected", "Connected", "Connected", "Access required"]
    }]
  ];
  const on = alertsBlock([anAlert(1), memoryAlert(2)]);
  const off = { alerts: { status: "off", run: "run-A", rules: [], active: [], recent: [] } };
  const cases = [{}, { web: browser("granted") }, { web: browser("granted"), block: off }, { block: on },
    { web: browser("default"), block: on }, { web: browser("denied"), block: on }, { web: browser("granted"), block: on, secure: false },
    { web: browser("granted"), block: on, paused: true }, { web: browser("granted"), block: { alerts: [on.alerts] } }];
  const faster = [];
  for (const [idle, expected] of recorded) {
    for (const options of cases) assert.deepEqual(await hiddenSession({ ...options, idle }), expected);
    // With notifications on: never less often. An idle interval of 5 s or less, or none, leaves everything as it was.
    const notified = await hiddenSession({ web: browser("granted"), block: on, idle });
    if (idle > 5) faster.push([notified, expected]);
    else assert.deepEqual(notified, expected);
  }
  assert.equal(faster.length, 2);
  for (const [notified, expected] of faster) {
    assert.deepEqual(notified.peeks.slice(0, 18), Array.from({ length: 18 }, (_, i) => 25856 + i * 5000));
    assert.ok(notified.peeks.length > expected.peeks.length + 10);
    assert.deepEqual(notified.words, expected.words, "it says the same on return");
    assert.deepEqual(notified, faster[0][0], "one pace whatever the idle interval");
  }
});

test("a hidden page with notifications on peeks every 5 s, wakes nothing, and asks as a viewer at once on return", async () => {
  // Default intervals; a sampling interval above 5 s; shorter idle intervals.
  for (const [interval, idle] of [[2000, 40000], [10000, 40000], [2000, 10000], [2000, 6000]]) {
    const web = browser("granted");
    const samples = [];
    for (const permission of ["denied", "granted"]) {
      web.Notification.permission = permission;
      const server = idleServer({ interval, idle, after: Math.max(10000, 5 * interval) });
      const reply = (now, options) => {
        return { ...server.reply(now, options), ...alertsBlock() };
      };
      const app = await openIn(web, reply(0));
      app.latency(5);
      await runUntil(app, reply, 20000);
      app.visibility(true);
      const seen = app.requests.length;
      const hour = 20000 + 3600 * 1000;
      const last = app.requests.at(-1).at;
      await runUntil(app, reply, hour);
      const hidden = app.requests.slice(seen);
      assert.ok(hidden.every(peeked), "every one carries the header of a peek");
      if (permission === "granted") {
        hidden.forEach((request, i) => assert.equal(request.at, last + (i + 1) * 5000));
        assert.ok(hidden.length >= 719);
      }
      server.run(hour);
      samples.push(server.starts.length);
      app.visibility(false);
      connected(app);
      assert.ok(app.pollDelay() <= 250, "no debt after an hour of peeks");
      await runUntil(app, reply, hour + 10 * interval);
      const back = app.requests.filter(request => request.at >= hour);
      assert.ok(back.length >= 9 && !back.some(peeked));
      connected(app);
    }
    assert.equal(samples[0], samples[1], "the server sampled as often as with a page that peeks every idle interval");
  }
});

test("the pace of a hidden page follows the permission, the pause and the server's alerts from one reply to the next", async () => {
  const web = browser("default");
  const storage = new Map();
  const app = await watched(web, { storage, hidden: false });
  const on = alertsBlock();
  const send = (block, extra) => app.send(block, { sampling: { status: "ok", age_seconds: 0, idle_interval_seconds: 40 }, ...extra });
  await send(on);
  app.visibility(true);
  assert.equal(app.pollDelay(), 40000);
  const steps = [
    ["granted", on, 5000], ["granted", alertsBlock([anAlert(1)]), 5000],
    ["granted", { alerts: { status: "off", run: "run-A", rules: [], active: [], recent: [] } }, 40000], ["granted", on, 5000],
    ["granted", {}, 40000], ["granted", on, 5000], ["denied", on, 40000], ["default", on, 40000], ["granted", on, 5000]
  ];
  for (const [permission, block, delay] of steps) {
    web.Notification.permission = permission;
    app.advance(app.pollAt() - app.now());
    await send(block);
    assert.equal(peeked(app.requests.at(-1)), true);
    assert.equal(app.pollDelay(), delay, permission);
  }
  // A failure, an answer that is no frame, and a request that hangs keep the pace and stay a single chain.
  for (const reply of [503, new Error("refused"), { schema: "other" }]) {
    app.advance(5000);
    await app.next(reply);
    assert.equal(app.pollDelay(), 5000);
  }
  app.advance(5000);
  const hanging = await app.begin(new Promise(() => {}));
  assert.equal(app.expire(), 6000);
  await hanging.done;
  assert.equal(app.pollDelay(), 250);
  app.advance(250);
  await send(on);
  assert.equal(app.pollDelay(), 5000);
  // Paused on a visit: the next hidden time has the pace of 0.9.2, and the fast one again once it is resumed.
  app.visibility(false);
  await send(on);
  app.$("notifyPause").click();
  app.visibility(true);
  assert.equal(app.pollDelay(), 40000);
  app.visibility(false);
  app.$("notifyPause").click();
  app.visibility(true);
  assert.equal(app.pollDelay(), 5000);
  // Visible without the focus it is a viewer as ever.
  app.focused(false);
  app.visibility(false);
  await send(on);
  assert.equal(peeked(app.requests.at(-1)), false);
  assert.ok(app.pollDelay() < 2500);
  // A browser that refuses to show a notification ends the fast pace as well.
  app.visibility(true);
  web.broken = true;
  app.advance(5000);
  await send(alertsBlock([anAlert(9)]));
  assert.equal(app.pollDelay(), 40000);
  // The first frame of a tab opened in the background is asked for as in 0.9.2.
  const late = await dashboard(new Error("not yet"), undefined, undefined, { Notification: browser("granted").Notification });
  late.visibility(true);
  assert.equal(late.pollDelay(), 2000);
  late.advance(2000);
  await late.next({ ...idlePaced(1), ...on });
  assert.deepEqual(late.requests.map(peeked), [false, false]);
  assert.equal(late.pollDelay(), 5000);
});

test("in a hidden tab an alert is a notification at most 5 s after the sample that has it", async () => {
  const web = browser("granted");
  const server = idleServer();
  let began = Infinity;
  const block = () => server.starts.at(-1) >= began ? alertsBlock([anAlert(1)]) : alertsBlock();
  const base = Date.UTC(2001, 0, 1);
  const reply = (now, options) => {
    const data = { ...server.reply(now, options) };
    const { alerts } = block();
    alerts.active.forEach(alert => { alert.started_utc = new Date(base + began).toISOString(); });
    return { ...data, alerts };
  };
  const app = await openIn(web, reply(0));
  await runUntil(app, reply, 20000);
  app.visibility(true);
  await runUntil(app, reply, 100000);
  // The server's own watch takes a sample between two idle ones.
  began = 103000;
  server.run(began);
  server.starts.push(began);
  while (!web.raised.length) {
    assert.ok(app.pollAt() <= began + 40 + 5000);
    await runUntil(app, reply, app.pollAt());
  }
  assert.deepEqual(raised(web), ["run-A:1"]);
  assert.equal(app.title(), "(1) " + appTitle);
});

test("the document names every word beside the button, and says what the page asks for and what cannot be promised", async () => {
  const guide = readFileSync(join(__dirname, "../docs/DASHBOARD.md"), "utf8");
  const section = guide.split("\n## Alerts and notifications\n")[1].split("\n## ")[0];
  const block = alertsBlock([anAlert(1), memoryAlert(2)]);
  const words = async (permission, pause, broken = false) => {
    const web = Object.assign(browser(permission), { broken });
    const { $, title, next, visibility } = await openIn(web, sessionsFrame(1, [claudeRow()], {}, block));
    if (broken) {
      visibility(true);
      await next(sessionsFrame(2, [claudeRow()], {}, alertsBlock([anAlert(1), memoryAlert(3)])));
      visibility(false);
    }
    assert.ok(section.includes("**" + title() + "**"));
    if (pause) $("notifyPause").click();
    const button = $("notifyEnable").hidden ? $("notifyPause") : $("notifyEnable");
    assert.ok(section.includes("**" + button.textContent + "**"), button.textContent);
    return $("notifyState").textContent;
  };
  for (const state of [["default"], ["granted"], ["granted", true], ["denied"], ["granted", false, true]]) {
    const text = (await words(...state)).split(". ")[0];
    assert.ok(section.includes("\n| **" + text + "** | "), text);
  }
  const { $ } = await dashboard(sessionsFrame(1, [claudeRow()], {}, block));
  assert.ok(section.includes("\n| **" + $("notifyState").textContent.split(": ")[0] + "** | "));
  assert.match(asset("app.js"), /const notifyPeek = 5000;/);
  assert.match(section, /asks every 5 seconds only while notifications are on, not paused, the server's alerts are on and the idle interval is longer than 5 seconds\./);
  assert.match(section, /The permission belongs to the address with its port/);
  assert.match(section, /Nothing arrives without an open dashboard tab in a running browser/);
  assert.match(section, /can delay it to about a minute/);
  // What stays on the screen, and which repeats notify. The tests on closing and on repeats show that the page does this.
  assert.match(section, /and so does one for several alerts if an agent waits among them\./);
  assert.match(section, /does not close one for several alerts, nor one from before you reloaded the page or the dashboard was restarted, nor any once the access code is refused/);
  assert.match(section, /one that comes back within a minute of its end, except an agent's wait,/);
  assert.match(section, /An agent's new wait raises a notification however soon it follows the last one/);
});

test("a notification that an agent waits is closed once its alert has ended, and by nothing else", async () => {
  const web = browser("granted");
  const app = await watched(web);
  const closed = () => web.raised.map(note => note.closed ?? 0);
  const ended = (id, changes) => anAlert(id, 0, { ended_utc: alertTime(30), ...changes });
  const memory = memoryAlert(3), finished = ended(4, { rule: "finished", message: "claude has finished." });
  await app.send(alertsBlock([anAlert(1), anAlert(2), memory]));
  await app.send(alertsBlock([anAlert(1), anAlert(2), memory], [finished]));
  assert.equal(web.raised.length, 4);
  // Whatever is no word of the server on its alerts closes nothing.
  const off = { alerts: { status: "off", run: "run-A", rules: [], active: [], recent: [] } };
  for (const reply of [503, new Error("refused"), { schema: "other" }]) await app.next(reply);
  for (const block of [{}, { alerts: null }, { alerts: [] }, off, alertsBlock([], [], { run: 7 }), alertsBlock([anAlert(1), anAlert(2), memory])]) {
    await app.send(block);
  }
  assert.deepEqual(closed(), [0, 0, 0, 0]);
  // One alert moves to the ended ones, the other vanishes. The others' notifications are left to the browser.
  await app.send(alertsBlock([anAlert(2), memory], [ended(1)]));
  assert.deepEqual(closed(), [1, 0, 0, 0]);
  await app.send(alertsBlock([], [ended(1)]));
  await app.send(alertsBlock([], [ended(1), ended(2)]));
  assert.deepEqual(closed(), [1, 1, 0, 0]);
  // Also while the tab is in use, paused, or no longer allowed to notify.
  const before = [[() => app.visibility(false), () => app.visibility(true)],
    [() => app.$("notifyPause").click(), () => app.$("notifyPause").click()],
    [() => { web.Notification.permission = "denied"; }, () => { web.Notification.permission = "granted"; }]];
  for (const [i, [change, back]] of before.entries()) {
    await app.send(alertsBlock([anAlert(5 + i)]));
    assert.equal(web.raised.length, 5 + i);
    change();
    await app.send(alertsBlock([anAlert(5 + i)]));
    assert.equal(web.raised.at(-1).closed, undefined);
    await app.send(alertsBlock());
    assert.equal(web.raised.at(-1).closed, 1);
    back();
  }
  // A click closes it; the end of its alert finds it closed.
  await app.send(alertsBlock([anAlert(8)]));
  web.raised.at(-1).onclick();
  assert.equal(web.raised.at(-1).open, false);
  const clicked = web.raised.at(-1);
  await app.send(alertsBlock([], [ended(8)]));
  assert.equal(clicked.closed, 1);
  // A summary stays.
  await app.send(alertsBlock([10, 11, 12, 13].map(id => anAlert(id))));
  assert.match(web.raised.at(-1).options.body, /^4 new alerts/);
  await app.send(alertsBlock());
  assert.equal(web.raised.at(-1).open, true);
});

test("a new run of the server closes no notification, a refused code none, and a close that fails breaks nothing", async () => {
  const web = browser("granted");
  const app = await watched(web);
  await app.send(alertsBlock([anAlert(1), anAlert(2)]));
  await app.send(alertsBlock([], [], { run: "run-B" }));
  await app.send(alertsBlock([anAlert(2)], [], { run: "run-B" }));
  await app.send(alertsBlock([], [], { run: "run-B" }));
  assert.deepEqual(web.raised.map(note => [note.options.tag, note.closed ?? 0]), [["run-A:1", 0], ["run-A:2", 0], ["run-B:2", 1]],
    "the same ID in another run is another alert");
  web.stuck = true;
  await app.send(alertsBlock([anAlert(3), anAlert(4)], [], { run: "run-B" }));
  await app.send(alertsBlock([], [], { run: "run-B" }));
  assert.deepEqual(web.raised.slice(3).map(note => note.closed), [1, 1]);
  await app.send(alertsBlock([], [], { run: "run-B" }));
  assert.deepEqual(web.raised.slice(3).map(note => note.closed), [1, 1], "tried once");
  await app.send(alertsBlock([anAlert(5)], [], { run: "run-B" }));
  web.raised.at(-1).onclick();
  app.visibility(false);
  connected(app);
  assert.equal(app.$("sessions").attrs["aria-pressed"], "true", "the click still opens the row's list");
  app.visibility(true);
  await app.send(alertsBlock([anAlert(5), anAlert(6)], [], { run: "run-B" }));
  await app.next(401);
  assert.equal(web.raised.at(-1).closed, undefined);
});

test("the page keeps at most 64 notifications to close; the oldest beyond that is dropped, not closed", async () => {
  const web = browser("granted");
  const app = await watched(web);
  const first = n => Array.from({ length: n }, (_, i) => anAlert(i + 1));
  for (let n = 3; n < 66; n += 3) await app.send(alertsBlock(first(n)));
  await app.send(alertsBlock(first(64)));
  assert.equal(web.raised.length, 64);
  // The 65th pushes the first out of the server's list, which says nothing about it, and out of the page's.
  await app.send(alertsBlock(first(65).slice(1)));
  assert.equal(web.raised.length, 65);
  assert.ok(web.raised.every(note => note.open));
  await app.send(alertsBlock());
  assert.deepEqual(web.raised.filter(note => note.open).map(note => note.options.tag), ["run-A:1"]);
});

test("events of kind alert are left out of the event list while the panel Alerts has them, and only then", async () => {
  const event = (id, kind, message) => ({ id: String(id), kind, message, severity: "warning", scope_id: claudeRow().id,
    timestamp_utc: alertTime(id) });
  const events = [event(1, "session", "Session started."), event(2, "alert", waitingText), event(3, "job", "Job j1 failed."),
    event(4, "alert", "Ended: " + waitingText), { ...event(5, "", "An event without a kind."), kind: undefined }];
  const listed = ({ $ }) => $("events").children.map(item => item.children[1].firstChild.textContent);
  const all = events.map(e => e.message).reverse();
  const others = events.filter(e => e.kind !== "alert").map(e => e.message).reverse();
  const sample = (n, block, more = events) => sessionsFrame(n, [claudeRow()], {}, { ...block, events: more });
  const block = alertsBlock([anAlert(1)]);
  const off = { alerts: { ...block.alerts, status: "off" } };
  const older = await dashboard(sample(1, {}));
  assert.deepEqual(listed(older), all);
  for (const without of [off, { alerts: null }, { alerts: "on" }, { alerts: [block.alerts] }, { alerts: { ...block.alerts, status: "On" } }]) {
    assert.equal((await dashboard(sample(1, without))).page(), older.page(), "exactly as from an older server");
  }
  const app = await dashboard(sample(1, block));
  assert.deepEqual(listed(app), others);
  assert.deepEqual(alertLines(app.$, "activeAlerts").map(([, text]) => text), [waitingText]);
  // Each sample is judged by its own block, also when an earlier one is inspected.
  await app.next(sample(2, off));
  assert.deepEqual(listed(app), all);
  await app.next(sample(3, block));
  assert.deepEqual(listed(app), others);
  app.$("history").scrub(1);
  assert.deepEqual(listed(app), all);
  app.$("freeze").click();
  // Alert events take no place among the latest 50, and alone they leave the list empty.
  const many = Array.from({ length: 96 }, (_, i) => event(10 + i, i % 2 ? "alert" : "job", "Event " + i));
  await app.next(sample(4, block, many));
  assert.equal(listed(app).length, 48);
  assert.equal(app.$("eventNote").textContent, "Sessions and jobs · Local time");
  await app.next(sample(5, block, [event(200, "alert", waitingText)]));
  assert.deepEqual(listed(app), []);
  assert.equal(app.$("noEvents").hidden, false);
});

test("a waiting notification is closed by what the server says ended, not by an alert's absence from a full list", async () => {
  const web = browser("granted");
  const app = await watched(web);
  const range = (from, to) => Array.from({ length: to - from + 1 }, (_, i) => anAlert(from + i));
  const over = id => anAlert(id, 0, { ended_utc: alertTime(1) });
  // 65 agents wait; the server sends the 64 that began last. The first one's notification stands alone, the others share one.
  await app.send(alertsBlock([anAlert(1)]));
  const first = web.raised[0];
  await app.send(alertsBlock(range(2, 65)));
  assert.deepEqual(raised(web), ["run-A:1", "run-A:65"]);
  assert.match(web.raised[1].options.body, /^64 new alerts/);
  await app.send(alertsBlock(range(2, 65), [over(66)]));
  // A full list stays full if the page cannot show one of its entries.
  for (const entry of [{ id: 2 }, null, "x"]) await app.send(alertsBlock([entry, ...range(3, 65)]));
  assert.equal(first.closed, undefined);
  await app.send(alertsBlock(range(3, 65)));
  assert.equal(first.closed, 1, "63 are all there are, and it is not among them");
  // Listed as ended: closed whatever the number of active ones.
  await app.send(alertsBlock([anAlert(70)]));
  const second = web.raised.at(-1);
  assert.equal(second.options.tag, "run-A:70");
  await app.send(alertsBlock(range(2, 65)));
  assert.equal(second.closed, undefined);
  await app.send(alertsBlock(range(2, 65), [over(69), over(70)]));
  assert.equal(second.closed, 1);
  // Still active by its ID, although the page cannot show the entry; also if it is listed as ended too.
  await app.send(alertsBlock([anAlert(80)]));
  const third = web.raised.at(-1);
  assert.equal(third.options.tag, "run-A:80");
  for (const entry of [{ id: 80 }, anAlert(80, 0, { message: "" }), anAlert(80, 0, { message: null }), anAlert(80, 0, { message: "\u0007 " })]) {
    await app.send(alertsBlock([entry]));
    assert.equal(app.title(), appTitle, "not shown");
    await app.send(alertsBlock([entry], [over(80)]));
  }
  // No list of active alerts says nothing about them.
  for (const active of [null, {}, "none"]) await app.send(alertsBlock(active));
  assert.equal(third.closed, undefined);
  await app.send(alertsBlock([anAlert("80")]));
  assert.equal(third.closed, 1, "an ID of the wrong type is none");
  await app.send(alertsBlock([anAlert(81)]));
  await app.send(alertsBlock(null, [{ id: 81 }]));
  assert.equal(web.raised.at(-1).closed, 1);
});

test("a wait that was over before the page heard of it raises nothing and does not count towards a summary", async () => {
  const web = browser("granted");
  const app = await watched(web);
  const over = (id, changes) => anAlert(id, 0, { ended_utc: alertTime(1), ...changes });
  await app.send(alertsBlock([], [over(1)]));
  assert.deepEqual(raised(web), []);
  assert.equal(kept(app).seen, 1, "it counts as seen");
  app.visibility(false);
  assert.deepEqual(alertLines(app.$, "recentAlerts").map(([, text]) => text), [waitingText], "and is listed");
  app.visibility(true);
  // First seen while the agent waits: raised, and closed when the wait ends.
  await app.send(alertsBlock([anAlert(2)], [over(1)]));
  assert.deepEqual(raised(web), ["run-A:2"]);
  assert.equal(web.raised[0].closed, undefined);
  await app.send(alertsBlock([], [over(2), over(1)]));
  assert.deepEqual([web.raised.length, web.raised[0].closed], [1, 1]);
  // Four new alerts, two of them waits already over: two notifications and no summary.
  await app.send(alertsBlock([anAlert(3), memoryAlert(4)], [over(6), over(5)]));
  assert.deepEqual(raised(web).slice(1), ["run-A:3", "run-A:4"]);
  // Seven of which four are left: the summary names four, and stays on the screen only for an agent that still waits.
  const memory = [7, 8, 9, 10].map(id => memoryAlert(id));
  await app.send(alertsBlock(memory, [over(13), over(12), over(11)]));
  assert.deepEqual({ ...web.raised.at(-1).options }, { body: "4 new alerts. The dashboard lists them.", tag: "run-A:10", requireInteraction: false });
  assert.equal(kept(app).seen, 13);
  // The other rules notify also when they ended before the page heard of them; "finished" and "job" are born that way.
  for (const [i, rule] of ["finished", "job", "memory"].entries()) {
    await app.send(alertsBlock([], [over(20 + i, { rule })]));
    assert.equal(raised(web).at(-1), "run-A:" + (20 + i));
  }
  assert.equal(web.raised.length, 7);
});

test("an agent's new wait notifies also as a repeat, since the notification of the wait before it is closed", async () => {
  const again = (id, at, changes) => anAlert(id, at, { repeat: true, ...changes });
  const over = (id, at, end, changes) => anAlert(id, at, { ended_utc: alertTime(end), ...changes });
  // A prompt is answered and the next one comes 30 s later. Or the page hears of the end and the new begin at once.
  for (const between of [[alertsBlock([], [over(1, 5, 60)])], []]) {
    const web = browser("granted");
    const app = await watched(web);
    app.advance(5000);
    await app.send(alertsBlock([anAlert(1, 5)]));
    app.advance(55000);
    for (const block of between) await app.send(block);
    app.advance(30000);
    // Nobody answers this one.
    for (let i = 0; i < 100; i++) {
      await app.send(alertsBlock([again(2, 90)], [over(1, 5, 60)]));
      app.advance(5000);
    }
    assert.deepEqual(web.raised.map(note => [note.options.tag, note.open, note.closed ?? 0]), [["run-A:1", false, 1], ["run-A:2", true, 0]]);
    assert.deepEqual({ ...web.raised[1].options }, { body: waitingText, tag: "run-A:2", requireInteraction: true });
    await app.send(alertsBlock([], [over(2, 90, 600, { repeat: true }), over(1, 5, 60)]));
    assert.deepEqual([web.raised.length, web.raised[1].closed], [2, 1], "and it is closed like any other");
  }
  const web = browser("granted");
  const app = await watched(web);
  // Not one that is over already, and no other rule.
  await app.send(alertsBlock([], [over(1, 0, 1, { repeat: true })]));
  await app.send(alertsBlock([memoryAlert(2, 0, { repeat: true })], ["finished", "job", "swap", "a rule of a later version"].map((rule, i) =>
    over(3 + i, 0, 0, { rule, repeat: true }))));
  assert.deepEqual(raised(web), []);
  assert.equal(kept(app).seen, 6);
  // It counts towards a summary.
  await app.send(alertsBlock([memoryAlert(7), memoryAlert(8), again(9), memoryAlert(10), memoryAlert(11, 0, { repeat: true })]));
  assert.deepEqual(web.raised.map(({ options }) => ({ ...options })),
    [{ body: "4 new alerts. The dashboard lists them.", tag: "run-A:10", requireInteraction: true }]);
  // Otherwise it goes like any wait: silent while somebody looks, and if it began more than 60 s before the page was loaded.
  app.visibility(false);
  await app.send(alertsBlock([again(12)]));
  app.visibility(true);
  await app.send(alertsBlock([again(12), again(13, -61)]));
  assert.equal(web.raised.length, 1);
});
