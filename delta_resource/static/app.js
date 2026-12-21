"use strict";

(() => {
  const $ = id => document.getElementById(id);
  const list = value => Array.isArray(value) ? value : [];
  const known = value => Number.isFinite(value) && value >= 0;
  const validText = value => typeof value === "string" && value.length > 0;
  const dash = "—";
  function number(value) {
    if (!known(value)) return dash;
    if (value > 0 && value < 0.001) return "<0.001";
    return Number(value.toFixed(value < 1 ? 3 : 1)).toLocaleString("en-US");
  }
  const percent = value => known(value) ? number(value) + "%" : dash;
  const seconds = value => known(value) ? number(value) + " s" : dash;
  const words = value => validText(value) ? value.replaceAll("_", " ") : "unknown";
  const pad = value => String(value).padStart(2, "0");
  const elapsed = t => pad(Math.floor(t / 60)) + ":" + pad(t % 60);
  const MiB = 1024 ** 2;
  const capacity = 180;
  const processCap = 512;
  const pageSize = 25;
  const schema = "delta-resource/dashboard-v1";

  function bytes(value) {
    if (!known(value)) return dash;
    const units = ["B", "KiB", "MiB", "GiB", "TiB", "PiB"];
    let unit = 0;
    while (value >= 1024 && unit < units.length - 1) {
      value /= 1024;
      unit++;
    }
    return number(value) + " " + units[unit];
  }
  const rate = value => known(value) ? bytes(value) + "/s" : dash;
  const identifier = value => Number.isSafeInteger(value) && value >= 0 ? String(value) : dash;

  // One formatter for every date label. Building one per call dominated a poll.
  const dayFormat = new Intl.DateTimeFormat("en-US", { month: "short", day: "numeric" });
  function time(timestamp, date = false) {
    const d = new Date(timestamp);
    if (!timestamp || !Number.isFinite(d.getTime())) return dash;
    const prefix = date ? dayFormat.format(d) + " · " : "";
    return prefix + [d.getHours(), d.getMinutes(), d.getSeconds()].map(pad).join(":");
  }

  function sampleTime(frame) {
    if (!frame) return dash;
    frame.localTime ??= time(frame.timestamp, true);
    return frame.localTime;
  }

  function node(tag, className, text) {
    const item = document.createElement(tag);
    if (className) item.className = className;
    if (text !== undefined) item.textContent = text;
    return item;
  }

  function svg(tag, attributes) {
    const item = document.createElementNS("http://www.w3.org/2000/svg", tag);
    for (const [name, value] of Object.entries(attributes)) item.setAttribute(name, value);
    return item;
  }

  function icon(id) {
    const image = svg("svg", { "aria-hidden": true });
    image.append(svg("use", { href: "#" + id }));
    return image;
  }

  function pressed(button, selected) {
    button.setAttribute("aria-pressed", String(selected));
  }

  // A new or replaced agent is withheld until Orca metadata fetched at least
  // 10 s after it started confirms it (reason code metadata_stale). That is
  // normal, not a failure. A frame without reason codes (an older server)
  // still carries the server's fixed sentence for that reason.
  const confirming = "Waiting for current Orca metadata.";
  const confirmingNote = "Waiting for Orca to confirm this new or replaced agent, normally about 10 s after it starts.";

  // Normalize scopes separately. A session label is never evidence of job ownership.
  function workload(row, job) {
    const inconsistent = job && (row.record_consistent === false || row.status === "inconsistent");
    const archived = job && !inconsistent && (validText(row.outcome) ||
      ["finished", "completed", "succeeded", "failed", "oom", "timeout", "stopped",
        "cancelled", "launch_failed"].includes(row.status));
    const active = !inconsistent && !archived && (job ?
      ["running", "stopping"].includes(row.status) : row.mapping_status === "verified");
    const source = !inconsistent && job && (
      (row.limits_source === "verified_receipt" && archived && "Verified receipt") ||
      (row.limits_source === "live_kernel" && !archived && "Kernel limits"));
    const coverage = list(row.coverage).filter(validText);
    const waiting = !job && row.mapping_status === "unavailable" &&
      (Array.isArray(row.reasons) ? row.reasons.includes("metadata_stale") : coverage.includes(confirming));
    return {
      key: (job ? "job/" : "session/") + row.id, job, active, archived, inconsistent,
      id: row.id, name: row.name || row.id, session: job ? row.session_id : null,
      instance: !job && validText(row.instance_key) && row.instance_key.trim() ? row.instance_key : null, source,
      state: inconsistent ? "inconsistent" : waiting ? "waiting for confirmation" :
        words(job ? row.outcome || row.status : row.mapping_status),
      metrics: (active || archived) && row.metrics || {},
      limits: source && row.limits || {},
      coverage: waiting ? coverage.map(note => note === confirming ? confirmingNote : note) : coverage
    };
  }

  // The history keeps up to 512 rows in each of 180 frames. Share what does
  // not change between consecutive frames: one frozen empty list, a bounded
  // set of fixed note sentences, and the identity strings of a row whose PID
  // and full instance key both match the previous frame. A PID alone never
  // shares anything, so a reused PID still gets its own key.
  const none = Object.freeze([]);
  const sentences = new Map();
  const sentence = text => sentences.get(text) ??
    (sentences.size < 256 ? (sentences.set(text, text), text) : text);
  const noteList = value => {
    const items = list(value).filter(validText);
    return items.length ? items.map(sentence) : none;
  };
  let identities = new Map();

  // A PID locates a row within one sample. Pin selections and join history
  // only with the stronger instance identity. Unkeyed readings stand alone.
  function processSample(data) {
    const info = data.process_discovery;
    const previous = identities;
    identities = new Map();
    if (!info && !Array.isArray(data.processes)) return null;
    const raw = list(data.processes);
    const status = info?.status || (Array.isArray(data.processes) ? "ok" : "unavailable");
    const rows = new Map();
    const duplicates = new Set();
    if (status === "ok" || status === "partial") {
      for (const item of raw.slice(0, processCap)) {
        const pid = item?.pid;
        if (!Number.isSafeInteger(pid) || pid <= 0) continue;
        if (rows.has(pid)) {
          duplicates.add(pid);
          continue;
        }
        const claimed = validText(item.instance_key) && item.instance_key.trim() ? item.instance_key : null;
        const prior = claimed && previous.get(pid);
        const same = prior && prior.instance === claimed ? prior : null;
        const instance = same ? same.instance : claimed;
        const recognition = ["matched", "ambiguous", "none"].includes(item.recognition_status) ?
          item.recognition_status : "unavailable";
        const source = item.recognition_source === "builtin" ? "Built-in" :
          item.recognition_source === "custom" ? "Custom" : "Unknown";
        const rawLabel = recognition === "matched" && validText(item.agent_label) ? item.agent_label : null;
        const label = same && same.label === rawLabel ? same.label : rawLabel;
        const rawName = validText(item.name) ? item.name : "Unnamed process";
        const name = same && same.name === rawName ? same.name : rawName;
        const key = same ? same.key : "process/" + pid + (instance ? "/id/" + instance : "/frame/" + data.sequence);
        if (instance) identities.set(pid, { instance, key, name, label });
        const m = item.metrics || {};
        rows.set(pid, {
          key, process: true, active: true, instance, pid, ppid: item.ppid, uid: item.uid,
          name, recognition, source, label, coverage: noteList(item.coverage),
          metrics: {
            cpu_percent_one_core: m.cpu_percent_one_core, cpu_percent_machine: m.cpu_percent_machine,
            memory_bytes: m.memory_bytes, tasks: m.tasks, read_bytes_per_second: m.read_bytes_per_second,
            write_bytes_per_second: m.write_bytes_per_second
          }
        });
      }
    }
    for (const pid of duplicates) rows.delete(pid);
    const notes = list(info?.coverage).filter(validText);
    if (duplicates.size) notes.push("Duplicate PIDs omitted.");
    return {
      rows, status, mode: info?.mode, scope: info?.scope, notes,
      seen: info?.total_seen, sampled: info?.sampled, returned: info?.returned,
      truncated: info?.truncated === true || raw.length > processCap,
      totals: processTotals(info?.totals), omitted: processTotals(info?.omitted)
    };
  }

  // Census sums over every sampled process (totals) or the sampled processes
  // left out of the rows (omitted). An absent field (an older server) stays
  // undefined. A null or malformed object is unavailable, never zero. A sum
  // is null when no counted process has the value. A sum with a missing
  // count above zero, or an unknown one, is only a lower bound.
  function processTotals(value) {
    if (value === undefined) return undefined;
    if (!value || typeof value !== "object" || !Number.isSafeInteger(value.count) || value.count < 0) return null;
    const missing = value.missing && typeof value.missing === "object" ? value.missing : {};
    const sum = field => ({
      value: known(value[field]) ? value[field] : null,
      missing: Number.isSafeInteger(missing[field]) && missing[field] >= 0 ? missing[field] : null
    });
    return { count: value.count, cpu: sum("cpu_percent_one_core"), memory: sum("memory_bytes"), tasks: sum("tasks") };
  }

  function totalParts(totals) {
    const part = (label, sum, format) => {
      if (sum.value === null) return label + " unavailable";
      if (sum.missing === 0) return label + " " + format(sum.value);
      return label + " at least " + format(sum.value) +
        (sum.missing ? " (" + number(sum.missing) + " not measured)" : "");
    };
    return [part("CPU", totals.cpu, v => percent(v) + " / core"), part("RSS", totals.memory, bytes),
      part("Threads", totals.tasks, number)];
  }

  // Device indexes can change. Give ambiguous or unkeyed rows a reference
  // valid for a single sample so they can never extend a trend.
  function gpuDevices(data) {
    const devices = list(data.host?.gpu?.devices).filter(d => d && typeof d === "object");
    const counts = new Map();
    for (const { device_key: key } of devices) counts.set(key, (counts.get(key) || 0) + 1);
    return devices.map((device, i) => {
      const key = device.device_key;
      const identified = validText(key) && key.trim() !== "" && counts.get(key) === 1;
      const ref = identified ? "key/" + key : "sample/" + data.sequence + "/" + i;
      const label = (known(device.index) ? "GPU " + device.index : "Device " + (i + 1)) +
        (validText(device.name) ? " · " + device.name : "");
      return { ref, identified, label, metrics: device };
    });
  }

  function workloads(items, job) {
    return list(items).filter(row => validText(row?.id)).map(row => workload(row, job));
  }

  // Attempts can span several host samples. Freeze age and retry countdown
  // at read time for the inspector while the live view uses monotonic time.
  function sourceSample(data, name, previous, now, globalStamp) {
    const info = data[name + "_sampling"];
    if (info === undefined) return null; // Older dashboard-v1 servers.
    const { sequence, timestamp_utc: timestamp, interval_seconds: interval, age_seconds: age } = info || {};
    const stamp = previous && previous.timestamp === timestamp ? previous.stamp :
      validText(timestamp) ? Date.parse(timestamp) : NaN;
    const attempted = Number.isSafeInteger(sequence) && sequence > 0 && Number.isFinite(stamp);
    const status = ["waiting", "disabled"].includes(info?.status) ||
      (attempted && ["ok", "partial", "unavailable", "error"].includes(info?.status)) ? info.status : "error";
    const usable = status === "ok" || status === "partial";
    const same = attempted && previous?.sequence === sequence &&
      (name === "gpu" || previous.timestamp === timestamp);
    let sampleAt = known(age) ? now - age * 1000 : null;
    if (same && previous.sampleAt !== null) {
      sampleAt = sampleAt === null ? previous.sampleAt : Math.min(sampleAt, previous.sampleAt);
    }
    const failures = ["unavailable", "error"].includes(status) &&
      Number.isSafeInteger(info?.consecutive_failures) && info.consecutive_failures > 0 ?
      info.consecutive_failures : 0;
    let retryAt = failures && known(info.retry_after_seconds) ? now + info.retry_after_seconds * 1000 : null;
    if (same && retryAt !== null && previous.retryAt !== null) retryAt = Math.min(retryAt, previous.retryAt);
    // A GPU result can start before or after the host frame that publishes
    // it. Only a repeated GPU sequence can be a cached completion.
    const cached = attempted && (
      (name === "session" && (stamp < globalStamp || (usable && data.sampling.status === "error"))) ||
      (same && (previous.cached || data.sequence !== live.sequence)));
    const source = {
      sequence, timestamp, stamp, interval, status, usable, cached, sampleAt,
      age: sampleAt === null ? null : (now - sampleAt) / 1000,
      failures, retryAt, retry: retryAt === null ? null : Math.max(0, (retryAt - now) / 1000),
      warnings: list(info?.warnings).filter(validText)
    };
    if (name === "session") {
      source.rows = !usable ? [] : same && previous.usable ? previous.rows : workloads(data.sessions, false);
      // Orca metadata has its own age, which keeps growing between polls.
      const metaAge = info?.metadata_age_seconds;
      let metaAt = known(metaAge) ? now - metaAge * 1000 : null;
      if (metaAt !== null && previous?.metadataAt != null && previous.metadataSequence === info?.metadata_sequence) {
        metaAt = Math.min(metaAt, previous.metadataAt);
      }
      source.metadataStatus = ["waiting", "ok", "partial", "unavailable", "error", "disabled"]
        .includes(info?.metadata_status) ? info.metadata_status : null;
      source.metadataSequence = info?.metadata_sequence;
      source.metadataAt = metaAt;
      source.metadataAge = metaAt === null ? null : (now - metaAt) / 1000;
      source.metadataInterval = known(info?.metadata_interval_seconds) ? info.metadata_interval_seconds : null;
    } else {
      source.mode = ["stream", "oneshot"].includes(info?.mode) ? info.mode : null;
      source.inFlight = info?.in_flight === true;
      source.timeout = info?.probe_timeout_seconds;
      source.devices = !usable ? [] : same && previous.usable ? previous.devices : gpuDevices(data);
    }
    return source;
  }

  // The server resends up to 96 events with every frame. Keep one object per
  // event while its ID and content stay the same.
  let eventObjects = new Map();
  function shareEvents(items) {
    const previous = eventObjects;
    eventObjects = new Map();
    return items.map(e => {
      const old = validText(e.id) ? previous.get(e.id) : null;
      const item = old && old.message === e.message && old.timestamp_utc === e.timestamp_utc &&
        old.severity === e.severity && old.scope_id === e.scope_id ? old : e;
      if (validText(e.id)) eventObjects.set(e.id, item);
      return item;
    });
  }

  // The dashboard's own cumulative counters. Absent (an older server) stays
  // undefined; null or malformed is unavailable.
  function monitorSample(value) {
    if (value === undefined) return undefined;
    if (!value || typeof value !== "object") return null;
    return {
      cpu: known(value.cpu_seconds) && known(value.children_cpu_seconds) ?
        value.cpu_seconds + value.children_cpu_seconds : null,
      rss: known(value.rss_bytes) ? value.rss_bytes : null
    };
  }

  // CPU of the server and its children over up to the last 30 s of retained
  // frames, as a share of one core, and the server's resident memory. Time
  // between frames is each tick start on this page's clock (receipt minus the
  // server's age), never the server's wall clock, which can step.
  function monitorCost() {
    const latest = live.frames.at(-1);
    const own = latest?.monitor;
    if (own === undefined) return "";
    if (own === null) return "Monitor · cost unavailable";
    let cpu = null;
    const since = own.cpu === null || latest.at === null ? null : live.frames.find(f => f !== latest &&
      f.monitor?.cpu != null && f.at !== null && f.at < latest.at && f.at >= latest.at - 30000);
    if (since) {
      const used = own.cpu - since.monitor.cpu;
      if (used >= 0) cpu = used / ((latest.at - since.at) / 1000) * 100;
    }
    return "Monitor · CPU " + (cpu === null ? dash : percent(cpu) + " / core") + " · RSS " + bytes(own.rss);
  }

  function frameFor(data, session, gpu, stamp) {
    const rows = (session?.rows || workloads(data.sessions, false)).concat(workloads(data.jobs, true));
    rows.sort((a, b) => Number(b.active) - Number(a.active));
    return {
      sequence: data.sequence, timestamp: data.timestamp_utc, stamp, interval: data.interval_seconds,
      at: live.sampleAt, // Tick start on this page's monotonic clock, if the age is known.
      gapAfter: data.sampling.status === "error", session, gpu,
      host: hostSample(data.host || {}), aggregate: data.aggregate,
      devices: gpu ? gpu.devices : gpuDevices(data),
      events: shareEvents(list(data.events).filter(e => e?.message)),
      warnings: list(data.sampling.warnings).filter(validText),
      rows: new Map(rows.map(row => [row.key, row])), discovery: processSample(data),
      monitor: monitorSample(data.monitor)
    };
  }

  const live = {
    frames: [], paused: null, sequences: [], filter: "all", selected: null, inspectedKey: null,
    process: { selected: null, page: 0, sort: "cpu_percent_one_core", descending: true, query: "", agentsOnly: false },
    gpuRef: null, gpuPinned: false,
    sequence: -1, interval: 2, state: "connecting", sampleAt: null, received: null,
    warnings: [], session: null, gpu: null, cost: ""
  };
  let simulating = false;

  // Read age from the server's monotonic measurement, then let it grow locally
  // even if fetch stalls or the same envelope keeps arriving.
  const problems = {
    access: ["Access required", "Open the complete dashboard link printed by the running command in this tab."],
    storage: ["Storage blocked", "Allow tab session storage and reopen the dashboard link."],
    offline: ["Offline", "Cannot reach the local dashboard. Retrying automatically."],
    invalid: ["Invalid response", "The response does not match the dashboard format. Retrying automatically."],
    error: ["Sampler error", "The sampler reported an error. Check the dashboard command."],
    stale: ["Stale", "The sampler has stopped providing fresh readings."],
    waiting: ["Waiting", "Waiting for the first sample from the local monitor."],
    partial: ["Partial", "Some measurements are unavailable."],
    connecting: ["Connecting", "Connecting to the local monitor."],
    unknown: ["Age unknown", "Sample freshness is unknown."]
  };

  function sourceHealth(name, label) {
    const source = (live.paused || live)[name];
    const note = $(name + "Sampling");
    note.hidden = !source;
    if (!source) return;
    if (name === "gpu") {
      // A stream reading is stamped when its last row arrives; a one-shot query when it starts.
      setText($("gpuTime"), source.timestamp ? (live.paused ? "Paused · " :
        source.mode === "stream" ? "Received · " : "Query started · ") + sampleTime(source) : "");
    }
    const age = live.paused || source.sampleAt === null ? source.age : (performance.now() - source.sampleAt) / 1000;
    const stale = source.usable && known(age) && age > Math.max(5, 2 * source.interval);
    const parts = [label + " · " + source.status];
    if (source.cached && source.usable) parts.push("cached");
    if (stale) parts.push("stale");
    if (!["waiting", "disabled"].includes(source.status)) {
      if (name === "session") parts.push(time(source.timestamp));
      parts.push((live.paused ? "age at read " : "age ") +
        (known(age) ? Math.floor(age) + " s" : "unknown"));
      if (known(source.interval) && source.interval > 0) parts.push(seconds(source.interval) + " target");
    }
    let outdated = false;
    if (name === "session" && source.metadataStatus && source.metadataStatus !== "disabled") {
      const meta = live.paused || source.metadataAt === null ? source.metadataAge :
        (performance.now() - source.metadataAt) / 1000;
      // The server warns past twice the metadata interval. Keep that colour as the age grows here.
      outdated = known(meta) && source.metadataInterval > 0 && meta > 2 * source.metadataInterval;
      if (known(meta)) parts.push("metadata " + Math.floor(meta) + " s old" + (live.paused ? " at read" : ""));
      else if (source.metadataStatus === "waiting") parts.push("metadata pending");
      if (source.usable && ["unavailable", "error"].includes(source.metadataStatus)) {
        parts.push("last metadata refresh failed");
      }
    }
    if (name === "gpu" && source.mode) parts.push(source.mode === "stream" ? "stream mode" : "one-shot mode");
    if (source.failures) {
      parts.push(source.failures + (source.failures === 1 ? " failure" : " consecutive failures"));
      if (!source.inFlight && source.retryAt !== null) {
        const remaining = live.paused ? source.retry : (source.retryAt - performance.now()) / 1000;
        parts.push((remaining > 0 ? "retry in " + Math.ceil(remaining) + " s" : "retry due") +
          (live.paused ? " at read" : ""));
      }
    }
    if (source.inFlight) {
      const probe = source.failures ? "Retry" : source.usable ? "Next probe" : "Probe";
      const budget = known(source.timeout) && source.timeout > 0 ? " (" + seconds(source.timeout) + " budget)" : "";
      parts.push(probe + " in progress" + (live.paused ? " at read" : "") + budget);
    }
    note.dataset.warning = String(stale || outdated || ["partial", "error", "unavailable"].includes(source.status));
    if (name === "gpu") {
      note.title = source.mode === "stream" ? "One long-running nvidia-smi reports every interval." :
        source.mode === "oneshot" ? "One nvidia-smi query per reading after the stream failed. The stream is retried later." : "";
    }
    setText(note, parts.concat(source.warnings).join(" · "));
  }

  function health() {
    if (document.hidden) return;
    if (!simulating) {
      sourceHealth("session", "Orca");
      sourceHealth("gpu", "GPU");
    }
    const now = performance.now();
    const age = live.sampleAt === null ? null : (now - live.sampleAt) / 1000;
    let state = live.state;
    if (["ok", "partial", "waiting"].includes(state)) {
      const unchanged = (now - live.received) / 1000;
      if (Math.max(age || 0, unchanged) > Math.max(5, live.interval * 2)) state = "stale";
      else if (age === null && state === "ok") state = "unknown";
    }
    const issue = problems[state];
    $("health").dataset.state = state;
    const status = "Live · " + (issue ? issue[0] : "Connected");
    if ($("status").textContent !== status) $("status").textContent = status;
    $("age").textContent = age === null ? (live.frames.length ? "Sample age unknown" : "No sample yet") :
      "Last sample " + Math.floor(age) + "s ago";
    $("cost").hidden = !live.cost;
    setText($("cost"), live.cost);
    const notice = $("notice");
    notice.hidden = simulating || (!issue && !live.warnings.length);
    if (notice.hidden) return;
    const message = [];
    if (issue) message.push(issue[1]);
    if (live.frames.length && !["partial", "ok"].includes(state)) message.push("Readings may be out of date.");
    message.push(...live.warnings.map(words));
    const text = message.join(" ");
    if (notice.textContent !== text) notice.textContent = text;
  }

  function receive(data) {
    if (data?.schema !== schema || !Number.isSafeInteger(data.sequence) || data.sequence < 0 ||
        !["waiting", "ok", "partial", "error"].includes(data.sampling?.status)) {
      live.state = "invalid";
      return;
    }
    const now = performance.now();
    const changed = data.sequence !== live.sequence;
    const age = data.sampling.age_seconds;
    if (data.sequence < live.sequence) {
      live.frames = [];
      live.paused = null;
      live.selected = null;
      live.process.selected = null;
      live.process.page = 0;
      live.gpuRef = null;
      live.gpuPinned = false;
      live.sampleAt = null;
      live.session = null;
      live.gpu = null;
    }
    const previousSession = live.session;
    const previousGpu = live.gpu;
    const stamp = changed || !live.frames.length ? Date.parse(data.timestamp_utc) : live.frames.at(-1).stamp;
    live.session = sourceSample(data, "session", previousSession, now, stamp);
    live.gpu = sourceSample(data, "gpu", previousGpu, now, stamp);
    live.sequence = data.sequence;
    live.state = data.sampling.status;
    if (known(data.interval_seconds) && data.interval_seconds > 0) live.interval = data.interval_seconds;
    live.warnings = list(data.sampling.warnings).filter(validText);
    if (changed) live.received = now;
    // A failed probe republishes the last sample. Mark its outgoing edge
    // once, even if healthy duplicate polls arrive before the next sequence.
    const latest = live.frames.at(-1);
    const duplicate = latest?.sequence === data.sequence;
    if (duplicate && live.state === "error") latest.gapAfter = true;
    // An unsuccessful source attempt can be published over the last good
    // global frame. Preserve that frame for inspection, and split its trend.
    if (duplicate && live.session && !live.session.usable) latest.sessionGapAfter = true;
    if (duplicate && !live.paused && previousSession?.usable !== live.session?.usable) updateWorkloads();
    if (duplicate && live.gpu && !live.gpu.usable) latest.gpuGapAfter = true;
    if (duplicate && !live.paused && previousGpu?.usable !== live.gpu?.usable) updateGpu();
    if (live.state === "waiting" || (live.state === "error" && !data.timestamp_utc)) {
      if (!simulating && !live.paused && !live.frames.length) renderLive();
      return;
    }
    if (changed || live.sampleAt === null) live.sampleAt = known(age) ? now - age * 1000 : null;
    else if (known(age)) live.sampleAt = Math.min(live.sampleAt, now - age * 1000);
    if (duplicate) return;
    live.frames.push(frameFor(data, live.session, live.gpu, stamp));
    // A paused sample occupies one of the same 180 slots. Only its sequence
    // numbers and cursor are retained for the slider, never a second history.
    if (live.frames.length > capacity) live.frames.splice(live.frames[0] === live.paused ? 1 : 0, 1);
    live.cost = monitorCost();
    if (!simulating && !live.paused) renderLive();
  }

  const tokenKey = "delta-resource.dashboard.token";
  function authenticate() {
    const fragment = location.hash.slice(1);
    try {
      if (fragment) {
        history.replaceState(null, "", location.pathname);
        const token = fragment.startsWith("token=") ?
          new URLSearchParams(fragment).get("token") : fragment;
        if (!/^[A-Za-z0-9._~-]+$/.test(token)) {
          sessionStorage.removeItem(tokenKey);
        } else {
          sessionStorage.setItem(tokenKey, token);
        }
      }
      if (sessionStorage.getItem(tokenKey)) return true;
      live.state = "access";
    } catch {
      live.state = "storage";
    }
    return false;
  }

  function dashboardRequest(path, signal, body) {
    const token = sessionStorage.getItem(tokenKey);
    if (!authorized || !token) throw new Error("Dashboard access required");
    const options = {
      headers: { Authorization: "Bearer " + token },
      mode: "same-origin", redirect: "error", cache: "no-store", credentials: "omit", signal
    };
    if (body) {
      options.method = "POST";
      options.headers["Content-Type"] = "application/json";
      options.body = JSON.stringify(body);
    }
    return fetch(path, options);
  }

  function revokeAccess() {
    authorized = false;
    live.state = "access";
    sessionStorage.removeItem(tokenKey);
    renderLimitControls();
    health();
  }

  // Poll scheduling. Aim each request just after the server's next
  // publication instead of a fixed delay after the previous reply, which
  // drifts against the sampler and skips sequences. Only durations are used:
  // the server's age of its frame, its own tick duration, differences between
  // its own timestamps, and this page's monotonic clock. The browser's and
  // the server's wall clocks are never compared.
  //   aim = tick start of the latest frame (receipt time minus its age)
  //       + start of the next tick: max(interval, that frame's tick_seconds),
  //         as the server's loop schedules it; without tick_seconds, the
  //         median spacing of recent server timestamps, never below the interval
  //       + publication offset: longest of the last five tick_seconds (without
  //         them, the smallest age of a fresh frame, from 250 ms down), plus
  //         50 ms and a learned extra margin, but never past interval plus the
  //         shortest recent tick minus 50 ms, the earliest the publication
  //         after the next one can come
  // A reply that repeats the frame after the aim retries after 250, 500,
  // 1000 ms ... up to the interval, and adds 100 ms (at most the interval;
  // the offset cap above still applies) to the extra margin, which fades by
  // 2 ms per on-time frame. A frame that was skipped never reports its tick,
  // so this margin is all the page learns from it. Without a usable
  // frame (offline, invalid, waiting, sampler error) the next poll follows
  // the interval, at least 500 ms. Every request spends a token from a bucket
  // of four that refills at 1.25 per interval, so polling never exceeds 1.25
  // requests per interval on average, and request starts are at least 250 ms
  // apart whatever the server reports. The bucket is a safety net: at one
  // token per interval each retry after a late publication was repaid later
  // with a skipped sequence once the bucket ran dry.
  const pacing = {
    floor: 250, burst: 4, rate: 1.25, margin: 50, lag: 250,
    tokens: 4, filled: null, started: -Infinity, timer: null, inFlight: false,
    due: null, late: 0, extra: 0, tick: null, periods: [], ticks: [], last: null
  };
  const pollInterval = () => Math.max(pacing.floor, live.interval * 1000);
  const tokenTime = () => pollInterval() / pacing.rate; // ms to refill one token
  // Browsers run a timer at once when its delay is above 2^31 - 1 ms (about
  // 24.8 days) or not finite. The CLI accepts intervals up to a year.
  const timerLimit = 2 ** 31 - 1;
  const timerDelay = ms => Math.min(Number.isFinite(ms) ? ms : timerLimit, timerLimit);

  function refill(now) {
    if (pacing.filled !== null) {
      pacing.tokens = Math.min(pacing.burst, pacing.tokens + (now - pacing.filled) / tokenTime());
    }
    pacing.filled = now;
  }

  function resetPacing() {
    Object.assign(pacing, { due: null, late: 0, extra: 0, lag: 250, tick: null, periods: [], ticks: [], last: null });
  }

  // Learn from one reply. `expected` means a new frame should have been out
  // when the request started.
  function learn(data, before, expected) {
    if (live.sequence < before) resetPacing(); // A restarted server.
    if (!["ok", "partial"].includes(live.state) || live.sampleAt === null) {
      pacing.late = 0;
      return;
    }
    if (data.sequence === before) {
      // Published later than predicted: retry soon and aim later from now on.
      if (expected && ++pacing.late === 1) pacing.extra = Math.min(pacing.extra + 100, pollInterval());
      return;
    }
    const stamp = Date.parse(data.timestamp_utc);
    const last = pacing.last;
    const steps = last ? data.sequence - last.sequence : 0;
    if (Number.isFinite(stamp) && steps > 0 && steps <= 10) {
      const spacing = (stamp - last.stamp) / steps;
      if (spacing > 0 && spacing <= Math.max(10 * pollInterval(), pollInterval() + 60000)) {
        pacing.periods = [...pacing.periods.slice(-8), spacing];
      }
    }
    pacing.last = Number.isFinite(stamp) ? { sequence: data.sequence, stamp } : null;
    const tick = data.monitor?.tick_seconds;
    pacing.tick = known(tick) ? tick * 1000 : null;
    if (pacing.tick !== null) pacing.ticks = [...pacing.ticks.slice(-4), pacing.tick];
    // Without the tick duration, a fresh frame's age bounds the lag from
    // above. Only lower it here: requests aimed later read older frames, and
    // late replies already raise the extra margin.
    const age = data.sampling.age_seconds;
    if (known(age)) pacing.lag = Math.min(pacing.lag, age * 1000);
    // On time at the first attempt: let a past hiccup's margin fade slowly.
    if (!pacing.late) pacing.extra = Math.max(0, pacing.extra - 2);
    pacing.late = 0;
  }

  function pollDelay(now) {
    const interval = pollInterval();
    let delay;
    pacing.due = null;
    if (live.sampleAt === null || !["ok", "partial"].includes(live.state)) {
      // No usable phase: offline, invalid, waiting or a sampler error.
      delay = Math.max(500, interval);
    } else if (pacing.late) {
      delay = Math.min(interval, pacing.floor * 2 ** (pacing.late - 1));
    } else {
      const sorted = [...pacing.periods].sort((a, b) => a - b);
      const period = Math.max(interval, pacing.tick ?? (sorted.length ? sorted[sorted.length >> 1] : 0));
      const ticks = pacing.ticks.length;
      const longest = ticks ? Math.max(...pacing.ticks) : pacing.lag;
      const shortest = ticks ? Math.min(...pacing.ticks) : 0;
      const offset = Math.min(longest + pacing.margin + pacing.extra, interval + shortest - pacing.margin);
      pacing.due = live.sampleAt + period + offset;
      delay = pacing.due - now;
    }
    refill(now);
    const token = pacing.tokens >= 1 ? 0 : (1 - pacing.tokens) * tokenTime();
    return Math.max(0, delay, pacing.started + pacing.floor - now, token);
  }

  // A tab shown again polls at once, still at most one request at a time and
  // 250 ms after the previous start. It may borrow one token, repaid by the
  // following polls.
  function pollSoon() {
    if (!authorized || pacing.inFlight || pacing.timer === null) return;
    clearTimeout(pacing.timer);
    const now = performance.now();
    refill(now);
    const token = pacing.tokens >= 0 ? 0 : -pacing.tokens * tokenTime();
    pacing.timer = setTimeout(poll, timerDelay(Math.max(0, pacing.started + pacing.floor - now, token)));
  }

  async function poll() {
    pacing.timer = null;
    if (!authorized) return;
    const started = performance.now();
    refill(started);
    pacing.tokens--;
    pacing.started = started;
    pacing.inFlight = true;
    const expected = pacing.late > 0 || (pacing.due !== null && started >= pacing.due);
    const before = live.sequence;
    const request = new AbortController();
    const timeout = setTimeout(() => request.abort(), 6000);
    try {
      const response = await dashboardRequest("/api/snapshot", request.signal);
      if (!authorized) return;
      if (response.status === 401 || response.status === 403) {
        revokeAccess();
      } else if (!response.ok) {
        live.state = "offline";
      } else {
        const data = await response.json();
        if (authorized) {
          receive(data);
          learn(data, before, expected);
        }
      }
    } catch {
      if (authorized) live.state = "offline";
    } finally {
      clearTimeout(timeout);
      pacing.inFlight = false;
      health();
      if (authorized) pacing.timer = setTimeout(poll, timerDelay(pollDelay(performance.now())));
    }
  }

  // The cards and trends share one validated host reading per retained frame.
  // CPU already covers all logical CPUs. Only swap can have zero capacity.
  function hostSample(host) {
    function count(value, total) {
      return Number.isSafeInteger(value) && value >= 0 && (!known(total) || value <= total) ? value : null;
    }
    const cpu = host.cpu_percent_all_cores;
    const ram = count(host.memory_total_bytes) || null;
    const swap = count(host.swap_total_bytes);
    const available = count(host.memory_available_bytes, ram);
    const free = count(host.swap_free_bytes, swap);
    return {
      capacity: { cpu: count(host.logical_cpus) || null, ram, swap },
      available, free,
      metrics: {
        cpu: known(cpu) && cpu <= 100 ? cpu : null,
        ram: known(ram) && known(available) ? ram - available : null,
        swap: known(swap) && known(free) ? swap - free : null
      }
    };
  }

  function gauge(symbol, label, value, note, ratio, subtext) {
    const card = node("article", "panel card " + symbol);
    const heading = node("h2");
    heading.append(icon(symbol), label);
    const reading = node("div", "reading");
    reading.append(node("strong", "", value), node("span", "", note));
    const bar = node("progress");
    bar.setAttribute("aria-hidden", "true");
    bar.value = known(ratio) ? Math.min(1, ratio) : 0;
    if (!known(ratio)) bar.className = "unavailable";
    card.append(heading, reading, bar);
    if (subtext) card.append(node("p", "", subtext));
    return card;
  }

  function memoryCard(symbol, label, host, free) {
    const total = host.capacity[symbol];
    const used = host.metrics[symbol];
    return gauge(symbol, label, bytes(used), known(total) ? "of " + bytes(total) : "Total unknown",
      known(used) && total > 0 ? used / total : null, total === 0 && used === 0 ? "No swap configured" :
        (symbol === "ram" ? "Available " : "Free ") + bytes(free));
  }

  function gpuCard(device) {
    const gpu = device?.metrics || {};
    const util = gpu.utilization_percent;
    const source = (live.paused || live).gpu;
    const note = device ? (source?.cached ? "Cached · " : "") + "VRAM " + vram(gpu.memory_used_bytes) +
      " / " + vram(gpu.memory_total_bytes) : source?.status === "waiting" ? "Waiting" : "Unavailable";
    return gauge("gpu", "Shared GPU" + (known(gpu.index) ? " " + gpu.index : ""),
      percent(util), note, known(util) ? util / 100 : null, gpu.name || "Device use only · No GPU quota");
  }

  function renderOverview(frame, device) {
    const host = frame?.host || hostSample({});
    const cpu = host.metrics.cpu;
    const cpus = host.capacity.cpu;
    const cards = [
      gauge("cpu", "CPU", percent(cpu), "All cores", known(cpu) ? cpu / 100 : null,
        known(cpus) ? number(cpus) + (cpus === 1 ? " logical CPU" : " logical CPUs") : "Logical CPU count unknown"),
      memoryCard("ram", "RAM", host, host.available),
      memoryCard("swap", "Swap", host, host.free),
      gpuCard(device)
    ];
    $("host").replaceChildren(...cards);
    const slice = frame?.aggregate;
    const target = $("aggregate");
    if (!slice) {
      target.textContent = frame ? "No slice reading. A verified active job is needed to inspect shared limits." :
        "No slice reading available.";
      return;
    }
    const values = node("dl");
    for (const [label, field, format] of [
      ["CPU / core", "cpu_percent_one_core", percent], ["RAM", "memory_bytes", bytes],
      ["Swap", "swap_bytes", bytes], ["Tasks", "tasks", number]
    ]) {
      const cell = node("div");
      const reading = node("dd", "", format(slice.metrics?.[field]));
      reading.append(node("span", "", " / " + format(slice.limits?.[field])));
      cell.append(node("dt", "", label), reading);
      values.append(cell);
    }
    target.replaceChildren(values);
  }

  function renderOverall(frames, index) {
    const frame = frames[index];
    const note = $("overallNote");
    $("overallTime").textContent = frame ? (live.paused ? "Paused · " : "Sample · ") + sampleTime(frame) : "";
    if ($("overallDetails").hidden) return;
    $("overallData").hidden = !frame;
    if (!frame) {
      note.textContent = "Waiting for the first WSL sample.";
      note.hidden = false;
      for (const id of ["overallCpuChart", "overallRamChart", "overallSwapChart"]) $(id).replaceChildren();
      return;
    }
    const points = series(frames, sample => sample.host);
    const { capacity, metrics, available, free } = frame.host;
    const changed = [];
    function plot(id, field, label, subtitle) {
      // Use one byte scale for the visible window, with the selected capacity
      // in the subtitle. Changes interrupt just the affected series.
      const totals = points.map(point => point.row.capacity[field]);
      const sizes = new Set(totals.filter((total, i) => known(total) && known(points[i].row.metrics[field])));
      if (sizes.size > 1) changed.push(label);
      const series = points.map((point, i) => totals[i] !== totals[i - 1] ? { ...point, gap: true } : point);
      const cpu = field === "cpu";
      const scale = cpu ? 100 : sizes.size ? Math.max(...sizes) : null;
      chart($(id), series, index, field, label, cpu ? percent : bytes, subtitle, scale);
    }
    function memoryNote(total, remaining, label) {
      if (!known(total)) return "Capacity unavailable";
      if (!known(remaining)) return "Capacity " + bytes(total) + " · usage unavailable";
      if (total === 0) return "No swap configured";
      return "of " + bytes(total) + " · " + bytes(remaining) + " " + label;
    }
    const cpus = capacity.cpu;
    plot("overallCpuChart", "cpu", "CPU", cpus === 1 ? "1 logical CPU" :
      "Across all " + (known(cpus) ? number(cpus) + " " : "") + "logical CPUs");
    plot("overallRamChart", "ram", "RAM used", memoryNote(capacity.ram, available, "available"));
    plot("overallSwapChart", "swap", "Swap used", memoryNote(capacity.swap, free, "free"));
    const messages = [];
    if (!Object.values(metrics).some(known)) messages.push("WSL usage readings are unavailable for this sample.");
    if (changed.length) messages.push("Capacity changed (" + changed.join(", ") +
      "). Lines break at each change. RAM and swap scales use the largest capacities with valid readings.");
    note.textContent = messages.join(" ");
    note.hidden = !messages.length;
  }

  const vram = value => known(value) ? number(value / MiB) + " MiB" : dash;
  const watts = value => known(value) ? value.toLocaleString("en-US",
    { minimumFractionDigits: 2, maximumFractionDigits: 3 }) + " W" : dash;

  function selectGpu(frame) {
    const source = (live.paused || live).gpu;
    const devices = source ? source.devices : frame?.devices || [];
    let selected = devices.find(device => device.ref === live.gpuRef);
    // Keep an explicitly selected device through a disappearance. The user
    // can still select another device in that sample, including while paused.
    const retain = live.gpuRef?.startsWith("key/") && (live.gpuPinned || live.paused);
    if (!selected && !retain && devices.length) {
      selected = devices[0];
      live.gpuRef = selected.ref;
      live.gpuPinned = false;
    }
    const select = $("gpuSelect");
    const multiple = devices.length > 1 || (!selected && devices.length > 0);
    $("gpuChoice").hidden = !multiple;
    $("gpuName").hidden = multiple;
    $("gpuName").textContent = multiple ? "" : selected?.label || (source?.status === "waiting" ? "" : "Unavailable");
    const choices = multiple ? devices.slice() : [];
    if (multiple && !selected) choices.unshift({ ref: "", label: "Selected GPU unavailable" });
    // Avoid rebuilding an open native picker on every poll.
    if (choices.length !== select.children.length || choices.some(({ ref, label }, i) =>
      select.children[i].value !== ref || select.children[i].textContent !== label)) {
      select.replaceChildren(...choices.map(({ ref, label }) => {
        const option = node("option", "", label);
        option.value = ref;
        option.disabled = !ref;
        return option;
      }));
    }
    select.value = selected?.ref || "";
    return selected;
  }

  function renderGpu(frames, index, device) {
    const frame = frames[index];
    const gpu = device?.metrics || {};
    const source = (live.paused || live).gpu;
    if (!source) {
      $("gpuTime").textContent = frame ? (live.paused ? "Paused · " : "Sample · ") + sampleTime(frame) : "";
    }
    if ($("gpuDetails").hidden) return;
    $("gpuBusy").textContent = percent(gpu.memory_utilization_percent);
    $("gpuTemp").textContent = known(gpu.temperature_celsius) ? number(gpu.temperature_celsius) + " °C" : dash;
    $("gpuPower").textContent = watts(gpu.power_draw_watts);
    $("gpuPowerLimit").textContent = watts(gpu.power_limit_watts);
    const points = !live.gpuRef ? [] : series(frames, (sample, i) =>
      i === index ? device : sample.devices.find(d => d.identified && d.ref === live.gpuRef), true);
    const hasHistory = points.some(point => point.row);
    let note = "";
    if (source?.status === "waiting") note = "Waiting for the first GPU result.";
    else if (!frame) note = "No live GPU sample yet.";
    else if (source && !source.usable) note = "GPU activity is unknown.";
    else if (!device) note = frame.devices.length ? "The selected GPU is absent from this sample." :
      "No GPU readings in this sample. Device activity is unknown.";
    else if (source?.cached) note = "Showing the last completed reading. No new GPU point for this frame.";
    else if (!device.identified) note = "No unique device identity. Only the selected sample is shown.";
    $("gpuNote").hidden = !note;
    $("gpuNote").textContent = note;
    $("gpuData").hidden = !hasHistory;
    if (!hasHistory) {
      $("gpuUtilChart").replaceChildren();
      $("gpuVramChart").replaceChildren();
      return;
    }
    chart($("gpuUtilChart"), points, index, "utilization_percent", "GPU utilization", percent, "", 100);
    chart($("gpuVramChart"), points, index, "memory_used_bytes", "VRAM used", vram,
      "Capacity " + vram(gpu.memory_total_bytes), gpu.memory_total_bytes);
  }

  function matchesProcess(row) {
    const { query, agentsOnly } = live.process;
    if (agentsOnly && row.recognition !== "matched") return false;
    if (!query) return true;
    if (/^[0-9]+$/.test(query)) return String(row.pid) === query;
    return row.name.toLowerCase().includes(query) || row.label?.toLowerCase().includes(query);
  }

  function processPage(discovery) {
    const state = live.process;
    const scope = discovery.scope === "user" ? "Current Linux user" :
      discovery.scope === "all-readable" ? "All readable Linux processes" : "Scope unknown";
    const line = scope + " · " + number(discovery.seen) + " seen · " +
      number(discovery.sampled) + " sampled · " + number(discovery.returned) + " returned";
    const usable = ["ok", "partial"].includes(discovery.status);
    const { totals, omitted } = discovery;
    const sums = !usable || totals === undefined ? "" : totals === null ? "All sampled · totals unavailable" :
      ["All sampled"].concat(totalParts(totals)).join(" · ");
    const shown = $("processScope");
    if (shown.textContent !== line + sums) {
      shown.textContent = line;
      if (sums) shown.append(node("span", "totals", sums));
    }
    const notes = [];
    if (discovery.status === "partial") notes.push("Partial coverage.");
    if (discovery.status === "unavailable") notes.push("Process discovery unavailable.");
    const unlisted = usable && omitted?.count > 0;
    if (discovery.truncated) notes.push("Truncated list." + (unlisted ? "" : " Some processes are missing."));
    if (unlisted) {
      notes.push(number(omitted.count) + (omitted.count === 1 ? " process" : " processes") + " not listed: " +
        totalParts(omitted).join(" · ") + ".");
    } else if (usable && omitted === null && (discovery.truncated || discovery.returned < discovery.sampled)) {
      notes.push("Totals for unlisted processes unavailable.");
    }
    notes.push(...discovery.notes.map(words));
    $("processNotice").textContent = notes.join(" ");
    $("processNotice").hidden = !notes.length;

    const matches = Array.from(discovery.rows.values()).filter(matchesProcess);
    matches.sort((a, b) => {
      const left = a.metrics[state.sort], right = b.metrics[state.sort];
      if (known(left) !== known(right)) return known(left) ? -1 : 1;
      if (known(left) && left !== right) return state.descending ? right - left : left - right;
      return a.pid - b.pid;
    });
    const count = matches.length;
    state.page = Math.min(state.page, Math.max(0, Math.ceil(count / pageSize) - 1));
    const start = state.page * pageSize;
    const visible = matches.slice(start, start + pageSize);
    const selected = state.selected ? matches.find(row => row.key === state.selected.key) : visible[0];
    if (selected) state.selected = { key: selected.key, pid: selected.pid };
    const summary = count ? (start + 1) + "–" + (start + visible.length) + " of " + count : "0 matches";
    if ($("processResults").textContent !== summary) $("processResults").textContent = summary;
    $("processPrev").disabled = start === 0;
    $("processNext").disabled = start + pageSize >= count;
    $("processPrev").hidden = $("processNext").hidden = count <= pageSize;
    $("locateProcess").hidden = !selected || visible.includes(selected);
    $("processPages").hidden = count <= pageSize && !state.query && !state.agentsOnly;
    state.selectedPage = selected ? Math.floor(matches.indexOf(selected) / pageSize) : 0;
    const empty = discovery.status === "unavailable" ? "Waiting for process readings." :
      discovery.rows.size ? "No matches in this sample. Try a different name, PID or agent filter." :
        "No processes returned for this scope.";
    return { visible, selected, empty };
  }

  function processBadge(row) {
    if (row.recognition === "matched") return "Rule · " + (row.label || "Unlabeled");
    if (row.recognition === "ambiguous") return "Ambiguous match";
    if (row.recognition === "unavailable") return "Match unknown";
    return "";
  }

  // Keep row buttons mounted across polls so keyboard focus survives live updates.
  const rowNodes = new Map();
  function markSelected(tr, selected) {
    if (!tr) return;
    pressed(tr.cells[0].firstChild, selected);
    tr.className = selected ? "selected" : "";
  }

  function selectWorkload(key, pid) {
    if (pid) {
      live.process.selected = { key, pid };
      live.process.selectedPage = live.process.page;
      $("locateProcess").hidden = true;
    } else live.selected = key;
    updatePanel((frames, index) => {
      if (key === live.inspectedKey) return;
      const frame = frames[index];
      const row = pid ? frame.discovery.rows.get(pid) : frame.rows.get(key);
      if (row?.key !== key) return;
      markSelected(rowNodes.get(live.inspectedKey), false);
      markSelected(rowNodes.get(key), true);
      renderInspector(frames, index, row);
    });
  }

  function renderRows(visible, selected, message, sameFrame) {
    const table = $("rows");
    const focused = document.activeElement;
    const keys = new Set(visible.map(row => row.key));
    for (const [key, tr] of rowNodes) {
      if (!keys.has(key)) {
        tr.remove();
        rowNodes.delete(key);
      }
    }
    visible.forEach((row, index) => {
      let tr = rowNodes.get(row.key);
      const reuse = sameFrame && tr;
      if (!tr) {
        tr = node("tr");
        const button = node("button");
        const { key, pid } = row;
        tr.addEventListener("click", () => selectWorkload(key, pid));
        tr.append(node("td"), node("td"), node("td"));
        tr.cells[0].append(button);
        rowNodes.set(key, tr);
      }
      if (table.children[index] !== tr) table.insertBefore(tr, table.children[index] || null);
      if (!reuse || (tr.className === "selected") !== (row === selected)) markSelected(tr, row === selected);
      if (reuse) return;
      const button = tr.cells[0].firstChild;
      const title = node("span");
      const scope = row.archived ? "Job record" : row.job ? "Controlled" : "Orca · Observe only";
      const caption = row.process ? "PID " + row.pid : scope + " · " + row.state;
      title.append(node("strong", "", row.name), node("small", "", caption));
      if (row.process) {
        const badge = processBadge(row);
        if (badge) title.append(node("small", "ruleLabel", badge));
        button.replaceChildren(title);
        button.title = [row.name, caption, badge].filter(Boolean).join(" · ");
      } else {
        button.replaceChildren(icon(row.job ? "job" : "terminal"), title);
        button.title = row.id;
      }
      // A final reading isn't comparable with current interval rates.
      tr.cells[1].textContent = row.archived ? "Past" : percent(row.metrics.cpu_percent_one_core);
      tr.cells[2].textContent = row.archived ? dash : bytes(row.metrics.memory_bytes);
      if (row.process) {
        tr.cells[1].append(node("small", "", "Read " + rate(row.metrics.read_bytes_per_second)));
        tr.cells[2].append(node("small", "", "Write " + rate(row.metrics.write_bytes_per_second)));
      }
    });
    // Moving a row with insertBefore can detach a focused button.
    if (focused && document.activeElement !== focused && table.contains(focused)) focused.focus({ preventScroll: true });
    $("table").hidden = !visible.length;
    const empty = $("noRows");
    empty.hidden = Boolean(visible.length);
    if (!visible.length) empty.textContent = message;
    return selected;
  }

  const scopes = ["all", "processes", "sessions", "jobs"];
  function renderTable(frame, sameFrame = false) {
    const discovery = frame?.discovery;
    const enabled = discovery && discovery.status !== "disabled";
    // The legacy All view combines the two original lists. Keep process
    // observations separate so they cannot be counted again as sessions.
    if (enabled && live.filter === "all") live.filter = "processes";
    if (!enabled && live.filter === "processes") live.filter = "all";
    $("all").hidden = Boolean(enabled);
    $("processes").hidden = !enabled;
    for (const id of scopes) pressed($(id), id === live.filter);
    const processes = live.filter === "processes";
    $("processTools").hidden = !processes;
    if (!processes) $("processPages").hidden = true;
    $("nameColumn").textContent = processes ? "Name / PID" : "Name / status";
    $("memoryColumn").textContent = processes ? "RSS" : "Memory";
    $("table").className = processes ? "processTable" : "";
    $("table").dataset.sort = processes ? live.process.sort : "";
    const source = live.paused ? frame.session : live.session;
    let rows = frame ? Array.from(frame.rows.values()) : [];
    const jobs = rows.filter(r => r.job);
    if (source && !source.usable) rows = jobs;
    $("allCount").textContent = rows.length;
    $("jobCount").textContent = jobs.length;
    $("sessionCount").textContent = rows.length - jobs.length;
    $("processCount").textContent = discovery?.status === "unavailable" ? dash : discovery?.rows.size || 0;
    if (processes) {
      $("scopeNote").textContent = "Rule matches suggest agents without verifying identity. Shared RSS may overlap. " +
        "Storage I/O rates can differ from physical disk activity. After a parent waits for a child, " +
        "the parent’s counters may include I/O already shown in the child’s row.";
      const page = processPage(discovery);
      return renderRows(page.visible, page.selected, page.empty, sameFrame);
    }
    $("scopeNote").textContent = "Session RSS can overlap. Jobs use cgroup charges. Keep these scopes separate." +
      (discovery?.status === "disabled" ? " Process discovery is off." : "");
    const visible = rows.filter(row => live.filter === "all" || row.job === (live.filter === "jobs"));
    const selected = visible.find(row => row.key === live.selected) ||
      (live.paused && live.selected ? null : visible[0]);
    if (selected) live.selected = selected.key;
    const empty = !frame ? "No live samples loaded yet." : live.filter === "jobs" ?
      "No controlled jobs in this sample. Jobs launched with wsl-resource run appear here." :
      live.filter === "sessions" && discovery?.mode === "process" ? "Orca discovery is off in process mode." :
      live.filter === "sessions" && source && !source.usable ? "No current Orca readings." :
      live.filter === "sessions" ? "No Orca sessions in this sample. Check the CLI connection if you expected one." :
      "No sessions or jobs in this sample. Workloads appear here when detected.";
    return renderRows(visible, selected, empty, sameFrame);
  }

  // Share parsed times and lazy labels across plots. Check the actual neighbor
  // each time because an outage or eviction can change a retained frame's edge.
  function series(frames, reading, gpu = false) {
    return frames.map((frame, i) => {
      const prev = frames[i - 1];
      let gap = !prev || prev.gapAfter || frame.sequence !== prev.sequence + 1 ||
        frame.stamp - prev.stamp > frame.interval * 3000;
      if (gpu && frame.gpu) {
        const source = frame.gpu;
        gap ||= prev.gpuGapAfter || !prev.gpu?.usable || source.sequence !== prev.gpu.sequence + 1 ||
          source.stamp <= prev.gpu.stamp || source.stamp - prev.gpu.stamp > source.interval * 3000;
        source.label ??= source.cached ? dash : time(source.timestamp);
        // The card and sensors can show a labeled cached result during the
        // next query. The chart only gets the frame that first carried it.
        return { row: source.cached ? null : reading(frame, i), gap, label: source.label };
      }
      frame.label ??= time(frame.timestamp);
      return { row: reading(frame, i), gap, label: frame.label };
    });
  }

  // Project the global inspection cursor onto distinct Orca attempts. Keep
  // failures as empty points and carry any intervening outage to the next edge.
  function sessionHistory(frames, index) {
    const samples = [];
    let cursor;
    frames.forEach((frame, i) => {
      const source = frame.session;
      const last = samples.at(-1);
      if (source && last?.session && source.sequence === last.sequence && source.timestamp === last.timestamp) {
        if (frame.gapAfter || frame.sessionGapAfter || !source.usable) last.gapAfter = true;
      } else {
        if (last && (Boolean(source) !== last.session || (source && source.stamp <= last.stamp))) last.gapAfter = true;
        const { sequence, timestamp, stamp, interval } = source || frame;
        samples.push({ sequence, timestamp, stamp, interval, rows: frame.rows, session: Boolean(source),
          gapAfter: frame.gapAfter || frame.sessionGapAfter });
      }
      if (i === index) cursor = samples.length - 1;
    });
    return { frames: samples, index: cursor };
  }

  function trend(frames, current) {
    return series(frames, frame => {
      const row = current.process ? frame.discovery?.rows.get(current.pid) : frame.rows.get(current.key);
      const same = row && row.active && (row.job ||
        (row.instance && row.instance === current.instance) || row === current);
      return same ? row : null;
    });
  }

  function chart(target, points, index, field, label, format, subtitle, fullScale) {
    const value = points[index].row?.metrics[field];
    const cap = points[index].row?.limits?.[field];
    const values = points.map(item => item.row?.metrics[field]);
    const limits = points.map(item => item.row?.limits?.[field]);
    const hasReadings = values.some(known);
    const max = Math.max(...[...values, ...limits].filter(known), 0);
    const baseline = format === bytes || format === vram ? MiB : 100;
    let scale = max > 0 ? max * 1.12 : baseline;
    if (known(fullScale)) scale = Math.max(max, fullScale);
    if (field === "tasks") scale = Math.ceil(scale);
    // A tenth of a viewBox unit is at most about a third of a pixel on screen.
    const round = v => Math.round(v * 10) / 10;
    const x = i => points.length === 1 ? 398 : round(2 + i * 396 / (points.length - 1));
    const y = v => scale === 0 ? 118 : round(118 - v * 114 / scale);
    const title = node("h3", "", label);
    const valueLine = node("div", "chartValue");
    valueLine.append(node("strong", "", format(value)));
    if (known(cap)) valueLine.append(node("span", "cap", "Limit " + format(cap)));
    const description = !hasReadings && !limits.some(known) ? "no readings" :
      scale === 0 ? "zero capacity" : "scale from 0 to " + format(scale);
    const graph = svg("svg", {
      class: "plot", viewBox: "0 0 400 122", preserveAspectRatio: "none",
      role: "img", "aria-label": label + " trend, " + description
    });
    graph.append(svg("path", { class: "grid", d: scale === 0 ? "M0 118H400" : "M0 4H400M0 42H400M0 80H400M0 118H400" }));
    function lines(series, kind) {
      let start = 0;
      let d = "";
      series.forEach((v, i) => {
        if (!known(v)) return;
        if (!d) start = i;
        d += (d ? "L" : "M") + x(i) + " " + y(v);
        if (known(series[i + 1]) && !points[i + 1].gap) return;
        if (kind === "usage" && i !== start) {
          graph.append(svg("path", { class: "area", d: d + "V118H" + x(start) + "Z" }));
        }
        graph.append(svg("path", { class: kind, d: d + (i === start ? "h0.01" : "") }));
        d = "";
      });
    }
    lines(values, "usage");
    lines(limits, "limit");
    graph.append(svg("path", { class: "cursor", d: "M" + x(index) + " 0V122" }));
    if (known(value)) graph.append(svg("path", { class: "point", d: "M" + x(index) + " " + y(value) + "h0.01" }));
    const plot = node("div", "plotWrap");
    const ticks = node("div", "scale");
    ticks.append(node("span", "", format(scale)), node("span", "", "0"));
    if (max > 0 || (hasReadings && scale > 0)) plot.append(ticks);
    plot.append(graph);
    if (!hasReadings) plot.append(node("span", "noData", "No readings"));
    const axis = node("div", "axis");
    axis.append(node("span", "", points.length > 1 ? points[0].label : "First sample"),
      node("span", "", points.at(-1).label));
    target.replaceChildren(title, valueLine, node("p", "", subtitle), plot, axis);
  }

  function metrics(row) {
    const m = row.metrics;
    const fields = [];
    function add(label, value, limit) {
      const cell = node("div");
      const reading = node("dd", "", value);
      if (limit !== undefined && limit !== dash) reading.append(node("span", "", " / " + limit));
      cell.append(node("dt", "", label), reading);
      fields.push(cell);
    }
    if (row.archived) {
      add("Last CPU / core", percent(m.cpu_percent_one_core), percent(row.limits.cpu_percent_one_core));
      add("Last charge", bytes(m.memory_bytes), bytes(row.limits.memory_bytes));
    }
    if (row.process) {
      add("PID", identifier(row.pid));
      add("Threads", number(m.tasks));
      add("Parent PID", identifier(row.ppid));
      add("User ID", identifier(row.uid));
    } else if (row.job) {
      const prefix = row.archived ? "Last " : "";
      add(prefix + "Tasks", number(m.tasks), number(row.limits.tasks));
      add("Peak charge", bytes(m.memory_peak_bytes));
      add(prefix + "Swap", bytes(m.swap_bytes), bytes(row.limits.swap_bytes));
      add("Task limit hits", number(m.pids_limit_hits));
      add("Throttled periods", number(m.throttled_periods));
      add("Throttled time", seconds(m.throttled_seconds));
      add("OOM kills", number(m.oom_kills));
    } else {
      add("Threads", number(m.tasks));
      add("Processes", number(m.processes));
    }
    if (row.job || known(m.cpu_usage_seconds)) add("CPU time", seconds(m.cpu_usage_seconds));
    $("metrics").replaceChildren(...fields);
  }

  function processMessage(frame) {
    const selected = live.process.selected;
    if (!selected) return ["No process selected", "Select a process to inspect its usage and coverage."];
    const row = frame?.discovery?.rows.get(selected.pid);
    const pid = "PID " + selected.pid;
    if (!row) return [pid + " absent from this sample",
      "The process may have exited or been missed. Inspect nearby samples or select another row."];
    if (row.key !== selected.key) return [pid + " has a different or unverified identity",
      "The previous selection stays separate. Select the current row to inspect this process."];
    return [pid + " outside the current filters", "Change the filters or select another process."];
  }

  function details(row, points, index, frames = []) {
    $("selection").hidden = !row;
    $("readings").hidden = !row;
    $("noSelection").hidden = Boolean(row);
    $("charts").hidden = !row?.active;
    if (!row?.active) {
      $("cpuChart").replaceChildren();
      $("memoryChart").replaceChildren();
    }
    $("scenarioChart").hidden = true;
    $("scenarioChart").replaceChildren();
    for (const id of ["readChart", "writeChart"]) {
      $(id).hidden = !row?.process;
      if (!row?.process) $(id).replaceChildren();
    }
    if (!row) {
      for (const id of ["name", "control", "context", "metrics", "coverage", "ids"]) $(id).replaceChildren();
      const [heading, hint] = live.filter === "processes" ? processMessage(frames[index]) :
        [live.paused && live.selected ? "Workload absent from this sample" : "No workload selected",
          "Select a session or job to inspect it here. Try Simulation to explore the limits with illustrative data."];
      $("noSelection").replaceChildren(icon("activity"), node("h2", "", heading), node("p", "", hint));
      return;
    }
    $("name").textContent = row.name;
    $("control").textContent = simulating ? "Simulation" : row.archived ? "Job record" :
      row.inconsistent ? "Inconsistent" : row.job ? "Controlled job" : "Observe only";
    const context = [];
    if (simulating) context.push("Illustrative job", row.state, "8 logical CPUs");
    else if (row.process) {
      context.push("PID " + row.pid, "Individual Linux process");
      if (row.recognition === "matched") context.push("Agent candidate · " + (row.label || "Unlabeled"),
        row.source + " rule");
      else if (row.recognition === "ambiguous") context.push("Ambiguous agent match");
      else context.push(row.recognition === "none" ? "No agent rule matched" : "Agent recognition unavailable");
    } else if (row.inconsistent) context.push("Conflicting records. Readings, outcome and limits withheld.");
    else if (row.job) {
      context.push((row.archived ? "Historical outcome · " : "Status · ") + row.state,
        row.source || "No verified limits");
      if (row.archived) context.push("Last sample and totals");
    } else {
      context.push("Mapping · " + row.state, "Sampled process tree");
      const source = live.paused ? live.paused.session : live.session;
      if (source) context.push("Orca " + (source.cached ? "cached · " : "") + time(source.timestamp));
    }
    $("context").textContent = context.join("  /  ");
    if (row.active) {
      chart($("cpuChart"), points, index, "cpu_percent_one_core", "CPU / one core", percent,
        percent(row.metrics.cpu_percent_machine) + " of machine");
      chart($("memoryChart"), points, index, "memory_bytes", row.job ? "Memory charge" : "Sampled RSS", bytes,
        row.job ? "Cgroup, including cache" : "Shared pages may overlap");
      if (row.process) {
        chart($("readChart"), points, index, "read_bytes_per_second", "Storage read", rate, "");
        chart($("writeChart"), points, index, "write_bytes_per_second", "Storage write", rate, "");
      }
    }
    metrics(row);
    const notes = row.coverage.map(words);
    if (row.process) {
      if (!row.instance) notes.unshift("Unverified instance. Only this sample is shown.");
      else if (frames.some(frame => {
        const prior = frame.discovery?.rows.get(row.pid);
        return prior?.instance && prior.instance !== row.instance;
      })) notes.unshift("The recorded identity changed for this PID. Charts follow only the selected instance.");
    }
    $("coverage").textContent = notes.join(" · ");
    $("identity").hidden = simulating;
    if (row.process) {
      $("ids").textContent = "PID " + row.pid + " · Instance " + (row.instance || "unknown") +
        ". CPU, RSS and thread count describe this process. The monitor does not sum child processes recursively. " +
        "A recognition rule cannot verify ownership or grant control.";
    } else {
      $("ids").textContent = simulating ? "" : (row.job ? "Job " : "Session ") + row.id +
        (row.session ? " · Declared session " + row.session : "");
    }
  }

  // Key each entry by everything it displays. An unchanged list touches no
  // node, and a new event adds one entry instead of rebuilding fifty.
  let eventNodes = new Map();
  function events(items) {
    const shown = items.slice(-50).reverse();
    setText($("eventTitle"), simulating ? "Simulation events" : "Controller events");
    setText($("eventNote"), simulating ? "Illustrative only" :
      items.length > shown.length ? "Latest 50 · Local time" : "Orca and jobs · Local time");
    const previous = eventNodes;
    eventNodes = new Map();
    const entries = shown.map(e => {
      let key = JSON.stringify([simulating, e.id, e.at, e.message, e.severity, e.scope_id, e.timestamp_utc]);
      while (eventNodes.has(key)) key += "+";
      let item = previous.get(key);
      if (!item) {
        item = node("li", ["warning", "error"].includes(e.severity) ? e.severity : "");
        const text = node("div");
        text.append(node("strong", "", e.message), node("span", "", e.scope_id || "Unknown scope"));
        item.append(node("time", "", simulating ? elapsed(e.at) : time(e.timestamp_utc, true)), text);
      }
      eventNodes.set(key, item);
      return item;
    });
    const target = $("events");
    if (entries.length !== target.children.length || entries.some((item, i) => target.children[i] !== item)) {
      target.replaceChildren(...entries);
    }
    $("noEvents").hidden = Boolean(shown.length);
    setText($("noEvents"), "No recent lifecycle or counter changes reported.");
  }

  const liveSliders = [$("history"), $("gpuHistory"), $("overallHistory")];

  function liveWindow() {
    const frames = live.paused ? live.frames.filter(f => f.sequence <= live.sequences.at(-1)) : live.frames;
    const index = live.paused ? frames.indexOf(live.paused) : frames.length - 1;
    return { frames, index };
  }

  let viewDirty = false;
  function updatePanel(draw) {
    if (simulating) return;
    if (document.hidden) {
      viewDirty = true;
      return;
    }
    const { frames, index } = liveWindow();
    // A long pause may have evicted part of the slider's original window.
    // Synchronize every cursor when the time axis itself has changed.
    if (frames.length !== live.sequences.length) renderLive();
    else draw(frames, index);
  }

  function renderInspector(frames, index, row) {
    live.inspectedKey = row?.key;
    const history = row?.active && !row.process && !row.job && frames.some(f => f.session) ?
      sessionHistory(frames, index) : { frames, index };
    details(row, row?.active ? trend(history.frames, row) : [], history.index, frames);
  }

  function updateWorkloads() {
    updatePanel((frames, index) => {
      const row = renderTable(frames[index], true);
      if (!row || row.key !== live.inspectedKey) renderInspector(frames, index, row);
    });
  }

  function updateGpu() {
    updatePanel((frames, index) => {
      const device = selectGpu(frames[index]);
      $("host").lastElementChild.replaceWith(gpuCard(device));
      renderGpu(frames, index, device);
    });
  }

  function renderLive() {
    if (document.hidden) {
      viewDirty = true;
      return;
    }
    const { frames, index } = liveWindow();
    live.sequences = frames.map(f => f.sequence);
    const frame = frames[index];
    sourceHealth("session", "Orca");
    sourceHealth("gpu", "GPU");
    $("freeze").disabled = !frame;
    $("freeze").replaceChildren(icon(live.paused ? "play" : "pause"), live.paused ? "Resume view" : "Pause view");
    $("overallFreeze").disabled = !frame;
    $("overallFreeze").textContent = live.paused ? "Resume" : "Pause";
    $("overallFreeze").setAttribute("aria-label", (live.paused ? "Resume" : "Pause") + " all live charts");
    $("paused").hidden = !live.paused;
    $("paused").textContent = "View paused. Sampling continues. Resume to see the latest readings. " +
      (live.paused ? frame.warnings.map(words).join(" ") : "");
    $("inspect").hidden = !live.paused && frames.length < 2;
    $("latest").hidden = !live.paused;
    $("inspectLabel").hidden = Boolean(live.paused);
    $("sampleTime").textContent = frame ? (live.paused ? "Paused · " : "") + sampleTime(frame) : "";
    const device = selectGpu(frame);
    renderOverview(frame, device);
    renderOverall(frames, index);
    renderGpu(frames, index, device);
    const row = renderTable(frame);
    $("gpuInspect").hidden = $("inspect").hidden;
    $("gpuLatest").hidden = !live.paused;
    for (const slider of liveSliders) {
      slider.max = String(Math.max(0, frames.length - 1));
      slider.disabled = frames.length < 2;
      slider.value = String(Math.max(0, index));
      slider.setAttribute("aria-valuetext", sampleTime(frame));
    }
    $("window").textContent = time(frame?.timestamp) + " · " + frames.length + " / " + capacity;
    renderInspector(frames, index, row);
    events(frame?.events || []);
  }

  // These fixtures never enter the live frame buffer or invoke a system probe.
  const scenarios = [
    { id: "normal", name: "Normal", icon: "activity", steps: [
      [6, "The job settles below its CPU, memory and task limits. No throttle or rejection counters rise."],
      [21, "Demand eases. Unused CPU quota is not a reservation for this job."]
    ] },
    { id: "cpu", name: "CPU throttling", icon: "cpu", steps: [
      [7, "Demand reaches the one-core quota. The scheduler pauses work in each exhausted period.", "CPU throttling begins", "warning"],
      [22, "Demand falls below the quota. Throttled periods stop rising, while the cumulative total remains.", "CPU throttling subsides"]
    ] },
    { id: "oom", name: "Memory limit/OOM", icon: "ram", end: 24, steps: [
      [6, "Memory charge climbs. Linux can reclaim cache to try to stay within the 512 MiB limit."],
      [20, "Little headroom remains. Reclaim may fail if more memory is needed.", "Memory approaches the limit", "warning"],
      [24, "Reclaim fails. An OOM kill ends this example job. The charts show its final sample.", "OOM kill · Job ended", "error"]
    ] },
    { id: "tasks", name: "Task limit", icon: "layers", steps: [
      [9, "All 16 task slots are occupied. Attempts to create more threads fail. Existing tasks keep running.", "New task rejected", "warning"],
      [21, "Some threads finish, freeing task slots. Earlier rejections still count toward the total.", "Task count falls below the limit"]
    ] },
    { id: "timeout", name: "Wall timeout", icon: "clock", end: 24, steps: [
      [6, "The wall clock advances even when CPU use is low. This example allows 24 seconds."],
      [20, "Runtime is nearly exhausted. Even idle and throttled periods count toward the deadline.", "Runtime nearly exhausted", "warning"],
      [24, "The runtime expires. Systemd stops the example job even though usage stayed below the other limits.", "Wall timeout · Job ended", "error"]
    ] },
    { id: "missing", name: "Missing telemetry", icon: "gap", steps: [
      [9, "Readings are unavailable. The gaps represent unknown usage. The configured limits are still known.", "Telemetry interrupted", "warning"],
      [16, "Memory readings resume. CPU needs a fresh interval before a rate is available.", "Telemetry resumes"],
      [17, "CPU rates resume. No values were filled in across the missing interval."]
    ] }
  ];
  const sim = { scenario: scenarios[0], t: 12, timer: null };
  const simLimits = { cpu_percent_one_core: 100, memory_bytes: 512 * MiB, tasks: 16, swap_bytes: 0 };

  function example(id, t) {
    const ramp = Math.min(1, (t + 1) / 7);
    const busy = id === "cpu" && t >= 7 && t < 22;
    const missing = id === "missing" && t >= 9 && t <= 15;
    const cpu = busy ? 99 + Math.sin(t) :
      (52 + 12 * Math.sin(t * 0.73) + 7 * Math.cos(t * 1.45)) * ramp * (t > 20 ? 0.62 : 1);
    const memory = id === "oom" ? 104 + 17 * t : 105 + ramp * 128 + 16 * Math.sin(t / 3);
    const throttles = id === "cpu" ? Math.max(0, Math.min(15, t - 6)) * 8 : 0;
    const metrics = missing ? {} : {
      cpu_percent_one_core: cpu, cpu_percent_machine: cpu / 8, memory_bytes: memory * MiB,
      tasks: id === "tasks" ? (t < 21 ? Math.min(16, 7 + t) : 11) : 3 + Math.round(5 * ramp),
      pids_limit_hits: id === "tasks" ? Math.min(12, Math.max(0, t - 8)) : 0,
      throttled_periods: throttles, throttled_seconds: throttles * 0.04,
      oom_kills: id === "oom" && t === 24 ? 1 : 0, swap_bytes: 0
    };
    if (id === "missing" && t === 16) {
      metrics.cpu_percent_one_core = null;
      metrics.cpu_percent_machine = null;
    }
    return metrics;
  }

  function renderSimulation() {
    if (document.hidden) {
      viewDirty = true;
      return;
    }
    const { scenario, t } = sim;
    const end = scenario.end || 30;
    const ended = t === scenario.end;
    const steps = [[0, "The example starts under a 100% CPU quota, 512 MiB memory limit and 16 tasks.",
      "Illustrative job starts"], ...scenario.steps].filter(step => step[0] <= t);
    $("stage").textContent = steps.at(-1)[1];
    $("timeline").max = String(end);
    $("timeline").value = String(t);
    $("timeline").setAttribute("aria-valuetext", t + " of " + end + " seconds");
    $("clockReadout").textContent = elapsed(t) + " / " + elapsed(end);
    $("playback").replaceChildren(icon(sim.timer ? "pause" : "play"), sim.timer ? "Pause" : t === end ? "Replay" : "Play");
    for (const item of scenarios) pressed($("sim-" + item.id), item === scenario);
    const row = {
      name: scenario.name, job: true, active: true, limits: simLimits, coverage: [],
      state: ended ? (scenario.id === "oom" ? "OOM · final sample" : "Timeout · final sample") :
        (scenario.id === "timeout" ? (end - t) + " s until timeout" : "Running")
    };
    let peak = 0;
    let total = 0;
    const points = Array.from({ length: end + 1 }, (_, i) => {
      const metrics = i <= t ? example(scenario.id, i) : {};
      if (known(metrics.memory_bytes)) {
        peak = Math.max(peak, metrics.memory_bytes);
        metrics.memory_peak_bytes = peak;
      }
      if (i > 0) total = known(total) && known(metrics.cpu_percent_one_core) ?
        total + metrics.cpu_percent_one_core / 100 : null;
      if (known(total)) metrics.cpu_usage_seconds = total;
      if (i <= t) metrics.elapsed = i;
      return { label: elapsed(i), row: { limits: { ...simLimits, elapsed: end }, metrics } };
    });
    row.metrics = points[t].row.metrics;
    details(row, points, t);
    if (scenario.id === "tasks" || scenario.id === "timeout") {
      $("scenarioChart").hidden = false;
      if (scenario.id === "tasks") {
        chart($("scenarioChart"), points, t, "tasks", "Task count", number, "Includes threads");
      } else {
        chart($("scenarioChart"), points, t, "elapsed", "Wall time", seconds, "Elapsed since launch");
      }
    }
    events(steps.filter(step => step[2]).map(([at, , message, severity]) =>
      ({ at, message, severity, scope_id: "Simulation · " + scenario.name })));
  }

  function stopPlayback() {
    clearInterval(sim.timer);
    sim.timer = null;
  }

  // Real tests have their own API and UI. The scenario clock above never
  // dispatches an action or supplies a measurement to these results.
  const plans = [
    ["cpu", "CPU throttling", "35% CPU · 96 MiB · 12 tasks · 12 s"],
    ["memory", "Memory limit", "40% CPU · 64 MiB · 12 tasks · 12 s"],
    ["tasks", "Task limit", "40% CPU · 96 MiB · 8 tasks · 12 s"],
    ["timeout", "Wall timeout", "40% CPU · 96 MiB · 12 tasks · 5 s"],
    ["shared", "Shared budget and stop/cancel", "2 jobs · each 50% CPU · 96 MiB · 12 tasks · 18 s"]
  ];
  const caseLabels = {
    not_run: "Not run", queued: "Queued", running: "Running", passed: "Passed",
    failed: "Failed", inconclusive: "Inconclusive", cancelled: "Cancelled"
  };
  const cleanupLabels = { not_needed: "Not needed", pending: "Pending", verified: "Verified", unverified: "Unverified" };
  const testApi = "/api/limit-tests";
  const tests = {
    status: null, checked: null, request: null, pending: null, stopping: null,
    issue: "", advisory: "", unsupported: false, exhausted: false, lastPoll: -Infinity
  };
  const canGenerateId = typeof crypto !== "undefined" && typeof crypto.getRandomValues === "function";
  const validId = value => typeof value === "string" && /^[0-9a-f]{32}$/.test(value);
  const running = data => data?.state === "running" || data?.state === "cancelling";
  const planFor = id => plans.find(plan => plan[0] === id);
  const readable = value => validText(value) ? value.slice(0, 400) : "";
  function setText(el, text) {
    if (el.textContent !== text) el.textContent = text;
  }

  function validTestStatus(data) {
    if (data?.schema !== "wsl-resource/limit-tests-v1" ||
        !["idle", "running", "cancelling", "finished", "blocked"].includes(data.state) ||
        typeof data.cleanup?.status !== "string" || !Object.hasOwn(cleanupLabels, data.cleanup.status) ||
        !Array.isArray(data.cases) || data.cases.length !== plans.length) return false;
    if (data.state === "idle") {
      if (data.run_id !== null || data.request_id !== null || data.selection !== null) return false;
    } else if (!validId(data.run_id) || !validId(data.request_id) ||
               !(planFor(data.selection) || data.selection === "all")) return false;
    return data.cases.every((item, i) => item?.id === plans[i][0] && typeof item.status === "string" &&
      Object.hasOwn(caseLabels, item.status) && Array.isArray(item.checks) && item.checks.length <= 64);
  }

  function checkValue(value) {
    if (typeof value === "boolean" || Number.isFinite(value)) return String(value);
    return readable(value) || dash;
  }

  function resultTable(checks) {
    const table = node("table");
    const headers = node("tr");
    for (const text of ["Check", "Expected", "Observed", "Result"]) {
      const th = node("th", "", text);
      th.setAttribute("scope", "col");
      headers.append(th);
    }
    const head = node("thead");
    head.append(headers);
    const body = node("tbody");
    for (const check of checks.slice(0, 64)) {
      const tr = node("tr");
      tr.append(node("td", "", readable(check?.label) || "Unnamed check"),
        node("td", "", checkValue(check?.expected)), node("td", "", checkValue(check?.observed)),
        node("td", "", check?.passed === true ? "Pass" : check?.passed === false ? "Fail" : "Unknown"));
      body.append(tr);
    }
    table.append(head, body);
    return table;
  }

  // Keep native disclosure elements and their open/focus state across polls.
  const caseViews = plans.map(([id, label, budget]) => {
    const option = node("option", "", label);
    option.value = id;
    $("limitCase").append(option);
    const result = node("details");
    const summary = node("summary");
    const line = node("span", "caseLine");
    const duration = node("span", "caseTime");
    const badge = node("span", "caseStatus", "Unknown");
    line.append(node("span", "", label), node("span", "caseBudget", budget), duration, badge);
    summary.append(line);
    const body = node("div", "caseDetail", "No result available.");
    result.append(summary, body);
    $("limitResults").append(result);
    return { duration, badge, body };
  });
  $("limitCase").value = plans[0][0];

  function outcome(item) {
    if (item.status !== "passed") return item.status;
    if (item.checks.some(check => check?.passed === false)) return "failed";
    return item.checks.some(check => check?.passed !== true) ? "inconclusive" : "passed";
  }

  function renderTestCase(item, i, verified) {
    const view = caseViews[i];
    const result = outcome(item);
    const signature = JSON.stringify([item, verified]);
    if (view.signature === signature) return;
    view.signature = signature;
    view.badge.textContent = result === "passed" && !verified ? "Checks matched" : caseLabels[result];
    view.badge.dataset.tone = result === "failed" ? "bad" : result === "passed" && verified ? "good" :
      result === "running" ? "active" : ["inconclusive", "cancelled"].includes(result) ? "warn" : "";
    view.duration.textContent = seconds(item.elapsed_seconds);
    const metrics = item.metrics;
    const values = "Job CPU time (sum) " + seconds(metrics?.cpu_seconds) +
      " · Highest single-job memory peak " + bytes(metrics?.memory_peak_bytes);
    view.body.replaceChildren(node("p", "", readable(item.detail)), node("p", "caseMetrics", values),
      item.checks.length ? resultTable(item.checks) : node("p", "", "No checks reported."));
  }

  function renderTestReport(data) {
    if (document.hidden) {
      tests.reportDirty = true;
      return;
    }
    tests.reportDirty = false;
    const rows = data.selection && data.selection !== "all" ?
      data.cases.filter(item => item.id === data.selection) : data.cases;
    const results = rows.map(outcome);
    const cleanup = data.cleanup.status;
    const verified = cleanup === "verified";
    const counts = ["passed", "failed", "inconclusive", "cancelled", "not_run"].map(key =>
      [results.filter(value => value === key).length,
        key === "passed" && !verified ? "matched checks" : caseLabels[key].toLowerCase()]);
    const completed = counts.slice(0, 4).reduce((sum, [n]) => sum + n, 0);
    const passed = verified && results.every(value => value === "passed") && !data.summary?.failed;
    const selection = data.selection === "all" ? "All tests" : planFor(data.selection)?.[1];
    const finish = results.includes("failed") || data.summary?.failed ? "Failed" :
      results.includes("inconclusive") ? "Inconclusive" : results.includes("cancelled") ? "Cancelled" :
        passed ? "Passed" : "Incomplete";
    const label = { idle: "Ready", running: "Running", cancelling: "Stopping", blocked: "Preflight blocked",
      finished: finish }[data.state];
    tests.label = (selection ? selection + " · " : "") + (cleanup === "unverified" ? "Cleanup unverified" : label);
    tests.tone = cleanup === "unverified" || label === "Failed" ? "bad" : running(data) ? "active" :
      label === "Passed" ? "good" : data.state === "idle" ? "" : "warn";
    $("limitProgress").max = rows.length;
    $("limitProgress").value = completed;
    setText($("limitCount"), completed + " of " + rows.length + " reported");
    $("limitSummary").textContent = counts.filter(([n]) => n).map(([n, name]) => n + " " + name).join(" · ");
    $("limitMessage").textContent = readable(data.message);
    const text = ["Cleanup " + cleanupLabels[cleanup], readable(data.cleanup.detail)].filter(Boolean).join(" · ");
    setText($("limitCleanup"), text);
    $("limitCleanup").dataset.tone = cleanup === "unverified" ? "bad" : cleanup === "pending" ? "warn" : "";
    data.cases.forEach((item, i) => renderTestCase(item, i, verified));
  }

  function testControls() {
    const data = tests.status;
    const active = running(data);
    const busy = tests.request?.action;
    const stale = tests.checked === null || performance.now() - tests.checked > 4500;
    const fresh = authorized && !document.hidden && !stale && !tests.issue && data;
    const safe = fresh && !busy && !active && ["verified", "not_needed"].includes(data.cleanup.status);
    return {
      active, busy, stale, fresh,
      start: safe && !tests.pending && !tests.exhausted && canGenerateId,
      retry: safe && tests.pending && tests.pending.previous === data.run_id && !tests.exhausted,
      stop: fresh && !busy && data.state === "running" && !tests.pending && !tests.stopping
    };
  }

  function renderLimitControls() {
    if (document.hidden) return;
    const data = tests.status;
    const { active, busy, stale, fresh, start, retry, stop } = testControls();
    if (active && planFor(data.selection)) $("limitCase").value = data.selection;
    const plan = planFor($("limitCase").value);
    $("limitRun").disabled = !start || !plan;
    $("limitAll").disabled = !start;
    $("limitStop").disabled = !stop;
    $("limitCase").disabled = !!(busy || tests.pending || active);
    $("limitRefresh").disabled = !authorized || !!busy;
    $("limitRetry").hidden = !retry;
    for (const id of ["limitMessage", "limitSummary", "limitCleanup", "limitProgress", "limitCount", "limitElapsed"]) {
      $(id).hidden = !data || !!tests.pending;
    }
    $("limitResults").hidden = !!tests.pending;
    const budget = (active && data.selection === "all") || tests.pending?.body.case === "all" ?
      "All five cases · per-job ceilings below" : plan ? "Selected · " + plan[2] : "";
    setText($("limitBudget"), budget ? budget + " · zero swap. CPU is relative to one logical CPU." : "");
    const label = busy === "start" ? "Starting real test…" : busy === "cancel" ? "Requesting stop…" :
      tests.pending ? "Start unconfirmed" : tests.stopping ? "Stop unconfirmed" :
        data ? (fresh ? "" : "Last report · ") + tests.label : tests.request ? "Checking status…" : "Status unavailable";
    setText($("limitState"), label);
    $("limitState").dataset.tone = !fresh || tests.pending || tests.stopping ? "warn" : busy ? "active" : tests.tone;
    const notes = [];
    if (!authorized) notes.push("Access required. Reopen the complete link from the running dashboard.");
    else if (tests.issue) notes.push(tests.issue);
    else if (data && stale) notes.push("Status is stale. Refresh to confirm the current test and cleanup.");
    if (tests.exhausted) notes.push("This server has reached its test request limit. New starts are disabled.");
    if (!canGenerateId) notes.push("Secure request IDs are unavailable in this browser.");
    if (tests.pending && !busy) {
      const title = planFor(tests.pending.body.case)?.[1] || "All tests";
      notes.push(title + " may have started. No request will be repeated automatically.");
      if (retry) notes.push("Retry uses the same request ID and can launch the test if the original never arrived.");
    }
    if (tests.stopping && !busy) notes.push("The stop request is unconfirmed. Cleanup is unknown.");
    if (tests.advisory) notes.push(tests.advisory);
    setText($("limitIssue"), notes.join(" "));
    $("limitAlert").hidden = !notes.length;
    $("limitActive").hidden = simulating || !(active || busy || tests.pending || tests.stopping ||
      data?.cleanup.status === "unverified" || data?.cleanup.status === "pending");
    setText($("limitActive"), "Real test · " + label + " · View");
    const startTime = Date.parse(readable(data?.started_at));
    const endTime = Date.parse(readable(data?.finished_at));
    const elapsedMs = (active && fresh ? Date.now() : endTime) - startTime;
    setText($("limitElapsed"), data && data.state !== "idle" ?
      "Elapsed " + seconds(active ? Math.floor(elapsedMs / 1000) : elapsedMs / 1000) : "");
  }

  function acceptTestStatus(data) {
    if (tests.pending) {
      const pending = tests.pending;
      if (data.request_id === pending.body.request_id && data.selection === pending.body.case) {
        tests.pending = null;
        tests.advisory = "";
      } else if (data.run_id && data.run_id !== pending.previous) {
        tests.pending = null;
        tests.advisory = "The server is reporting a different run. The previous start could not be confirmed.";
      }
    }
    if (tests.stopping) {
      if (data.run_id !== tests.stopping) {
        tests.advisory = "The reported run changed. The previous stop and cleanup could not be confirmed.";
      } else if (data.state === "running") {
        tests.advisory = "The server still reports this test running. You can request a stop again.";
      } else {
        tests.advisory = "";
      }
      tests.stopping = null;
    } else if (running(tests.status) && tests.status.run_id !== data.run_id) {
      tests.advisory = "The previous test is no longer reported. Its outcome and cleanup are unknown.";
    }
    if (running(tests.status) && tests.status.run_id === data.run_id && data.state !== "running") tests.advisory = "";
    tests.status = data;
    tests.checked = performance.now();
    tests.issue = "";
    tests.unsupported = false;
    renderTestReport(data);
  }

  // A user action may supersede a GET. Only the current request can publish
  // a response, even if the old response body resolves after the new one.
  async function requestTests(action = "", body) {
    if (!authorized || tests.request?.action || (tests.request && !action)) return;
    tests.request?.controller.abort();
    const request = { action, controller: new AbortController() };
    tests.request = request;
    tests.lastPoll = performance.now();
    const timeout = setTimeout(() => request.controller.abort(), 4000);
    const current = () => authorized && tests.request === request;
    renderLimitControls();
    try {
      const response = await dashboardRequest(testApi + (action ? "/" + action : ""), request.controller.signal, body);
      if (!current()) return;
      if (response.status === 401 || response.status === 403) {
        revokeAccess();
        return;
      }
      if (response.status === 404 || response.status === 405) {
        tests.unsupported = true;
        tests.issue = "This dashboard does not provide the real test API. Illustrative playback is still available.";
        return;
      }
      if (action && [400, 409, 411, 413, 415, 429].includes(response.status)) {
        tests.pending = null;
        tests.stopping = null;
        tests.issue = "Checking status after a refused request.";
        if (response.status === 429) tests.exhausted = true;
        else if (response.status === 409) {
          tests.advisory = action === "start" ? "Start refused. Another run or request conflicts." :
            "Stop refused. The selected run is no longer current.";
        } else tests.advisory = "The dashboard rejected the test request. Check server compatibility.";
        return;
      }
      if (!response.ok) throw new Error();
      const data = await response.json();
      if (!current()) return;
      if (!validTestStatus(data) || request.controller.signal.aborted ||
          (action === "start" && (data.request_id !== body.request_id || data.selection !== body.case)) ||
          (action === "cancel" && data.run_id !== body.run_id)) {
        tests.issue = "Unrecognized test status. Refresh to check the server.";
        return;
      }
      acceptTestStatus(data);
    } catch {
      if (current()) tests.issue = "Could not confirm real test status. Check the local dashboard.";
    } finally {
      clearTimeout(timeout);
      if (tests.request === request) {
        tests.request = null;
        renderLimitControls();
        // Lost replies and conflicts are reconciled exclusively by reading.
        if (action && tests.issue && !tests.unsupported && authorized) requestTests();
      }
    }
  }

  function pollTests(force = false) {
    const frequent = simulating || running(tests.status) || tests.pending || tests.stopping ||
      tests.status?.cleanup.status === "pending";
    const due = performance.now() - tests.lastPoll >= (frequent ? 1000 : 10000);
    if (authorized && !document.hidden && !tests.request && !tests.unsupported && (force || due)) requestTests();
    else renderLimitControls();
  }

  function startTest(selection, retry = false) {
    const controls = testControls();
    if (!simulating || !(retry ? controls.retry : controls.start)) return;
    if (!retry) {
      if (selection !== "all" && !planFor(selection)) return;
      const random = new Uint8Array(16);
      try {
        crypto.getRandomValues(random);
      } catch {
        tests.advisory = "Secure request ID generation failed. No request sent.";
        renderLimitControls();
        return;
      }
      const id = Array.from(random, byte => byte.toString(16).padStart(2, "0")).join("");
      tests.pending = { body: { case: selection, request_id: id }, previous: tests.status.run_id };
    }
    tests.advisory = "";
    requestTests("start", tests.pending.body);
  }

  $("limitCase").addEventListener("change", renderLimitControls);
  $("limitRun").addEventListener("click", () => startTest($("limitCase").value));
  $("limitAll").addEventListener("click", () => startTest("all"));
  $("limitRetry").addEventListener("click", () => startTest(null, true));
  $("limitStop").addEventListener("click", () => {
    if (!simulating || !testControls().stop) return;
    tests.stopping = tests.status.run_id;
    tests.advisory = "";
    requestTests("cancel", { run_id: tests.stopping });
  });
  $("limitRefresh").addEventListener("click", () => requestTests());
  $("limitActive").addEventListener("click", () => {
    mode(true);
    $("limitTitle").focus?.();
  });
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) return;
    if (viewDirty) {
      viewDirty = false;
      if (simulating) renderSimulation();
      else renderLive();
    }
    if (tests.reportDirty) renderTestReport(tests.status);
    health();
    pollTests(true);
    pollSoon();
  });

  function mode(simulation) {
    simulating = simulation;
    pressed($("live"), !simulation);
    pressed($("simulation"), simulation);
    $("heading").textContent = simulation ? "Simulation & tests" : "WSL overview";
    for (const id of ["liveTools", "overview", "overallPanel", "gpuPanel", "workloads", "paused"]) $(id).hidden = simulation;
    for (const id of ["controls", "illustration", "limitPanel"]) $(id).hidden = !simulation;
    document.body.classList.toggle("simulation", simulation);
    if (simulation) {
      renderSimulation();
    } else {
      stopPlayback();
      renderLive();
    }
    if (simulation) pollTests(true);
    renderLimitControls();
    health();
  }

  for (const filter of scopes) {
    $(filter).addEventListener("click", () => {
      if (live.filter !== filter) live.selected = null;
      live.filter = filter;
      $("workloadScroll").scrollTop = 0;
      updateWorkloads();
    });
  }
  function showProcessPage(page) {
    live.process.page = page;
    $("workloadScroll").scrollTop = 0;
    updateWorkloads();
  }
  function filterProcesses() {
    live.process.query = $("processSearch").value.trim().toLowerCase();
    live.process.agentsOnly = $("agentsOnly").checked;
    const selected = live.process.selected;
    const row = (live.paused || live.frames.at(-1))?.discovery?.rows.get(selected?.pid);
    if (!row || !matchesProcess(row)) live.process.selected = null;
    showProcessPage(0);
  }
  $("processSearch").addEventListener("input", filterProcesses);
  $("agentsOnly").addEventListener("change", filterProcesses);
  $("processSort").addEventListener("change", event => {
    live.process.sort = event.target.value;
    showProcessPage(0);
  });
  $("processOrder").addEventListener("click", () => {
    live.process.descending = !live.process.descending;
    $("processOrder").textContent = live.process.descending ? "High first ↓" : "Low first ↑";
    showProcessPage(0);
  });
  $("processPrev").addEventListener("click", () => showProcessPage(live.process.page - 1));
  $("processNext").addEventListener("click", () => showProcessPage(live.process.page + 1));
  $("locateProcess").addEventListener("click", () => {
    showProcessPage(live.process.selectedPage);
    rowNodes.get(live.process.selected?.key)?.scrollIntoView?.({ block: "nearest" });
  });
  $("freeze").addEventListener("click", () => {
    live.paused = live.paused ? null : live.frames.at(-1);
    renderLive();
  });
  $("gpuSelect").addEventListener("change", event => {
    live.gpuRef = event.target.value;
    live.gpuPinned = true;
    updateGpu();
  });
  for (const [toggle, details, label] of [
    [$("gpuToggle"), $("gpuDetails"), "details"], [$("overallToggle"), $("overallDetails"), "charts"]
  ]) {
    toggle.addEventListener("click", () => {
      details.hidden = !details.hidden;
      toggle.setAttribute("aria-expanded", String(!details.hidden));
      toggle.textContent = (details.hidden ? "Show " : "Hide ") + label;
      if (details.hidden) return;
      if (toggle === $("overallToggle")) updatePanel(renderOverall);
      else updatePanel((frames, index) => renderGpu(frames, index, selectGpu(frames[index])));
    });
  }
  for (const id of ["latest", "gpuLatest", "overallFreeze"]) $(id).addEventListener("click", () => $("freeze").click());
  function inspectSample(event) {
    const sequence = live.sequences[Number(event.target.value)];
    const requested = live.frames.find(frame => frame.sequence === sequence);
    if (requested) live.paused = requested;
    renderLive();
    if (!requested) $("paused").append("That sample has left the 180-frame window.");
  }
  for (const slider of liveSliders) slider.addEventListener("input", inspectSample);
  for (const item of scenarios) {
    const button = node("button");
    button.id = "sim-" + item.id;
    button.append(icon(item.icon), item.name);
    button.addEventListener("click", () => {
      stopPlayback();
      sim.scenario = item;
      sim.t = 12;
      renderSimulation();
    });
    $("scenarios").append(button);
  }
  $("timeline").addEventListener("input", event => {
    stopPlayback();
    sim.t = Number(event.target.value);
    renderSimulation();
  });
  $("playback").addEventListener("click", () => {
    if (sim.timer) {
      stopPlayback();
    } else {
      const end = sim.scenario.end || 30;
      if (sim.t === end) sim.t = 0;
      sim.timer = setInterval(() => {
        sim.t++;
        if (sim.t === end) stopPlayback();
        renderSimulation();
      }, 1000);
    }
    renderSimulation();
  });
  $("reset").addEventListener("click", () => {
    sim.t = 0;
    renderSimulation();
  });
  $("live").addEventListener("click", () => mode(false));
  $("simulation").addEventListener("click", () => mode(true));
  window.addEventListener("hashchange", () => {
    if (location.hash) location.reload();
  });
  let authorized = authenticate();
  mode(false);
  setInterval(health, 1000);
  if (authorized) poll();
  pollTests(true);
  setInterval(pollTests, 1000);
})();
