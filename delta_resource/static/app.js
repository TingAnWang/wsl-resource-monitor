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

  function time(timestamp, date = false) {
    const d = new Date(timestamp);
    if (!timestamp || !Number.isFinite(d.getTime())) return dash;
    const prefix = date ? d.toLocaleDateString("en-US", { month: "short", day: "numeric" }) + " · " : "";
    return prefix + [d.getHours(), d.getMinutes(), d.getSeconds()].map(pad).join(":");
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
    return {
      key: (job ? "job/" : "session/") + row.id, job, active, archived, inconsistent,
      id: row.id, name: row.name || row.id, session: job ? row.session_id : null,
      instance: job ? null : row.instance_key, source,
      state: inconsistent ? "inconsistent" : words(job ? row.outcome || row.status : row.mapping_status),
      metrics: (active || archived) && row.metrics || {},
      limits: source && row.limits || {},
      coverage: list(row.coverage).filter(validText)
    };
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

  function frameFor(data) {
    const rows = [];
    for (const job of [false, true]) {
      for (const row of list(job ? data.jobs : data.sessions)) {
        if (validText(row?.id)) rows.push(workload(row, job));
      }
    }
    rows.sort((a, b) => Number(b.active) - Number(a.active));
    return {
      sequence: data.sequence, timestamp: data.timestamp_utc, interval: data.interval_seconds,
      host: data.host || {}, devices: gpuDevices(data), aggregate: data.aggregate,
      events: list(data.events).filter(e => e?.message),
      warnings: list(data.sampling.warnings).filter(validText),
      rows: new Map(rows.map(row => [row.key, row]))
    };
  }

  const live = {
    frames: [], paused: null, sequences: [], filter: "all", selected: null,
    gpuRef: null, gpuPinned: false,
    sequence: -1, interval: 2, state: "connecting", sampleAt: null, received: null,
    warnings: []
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

  function health() {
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
      live.gpuRef = null;
      live.gpuPinned = false;
      live.sampleAt = null;
    }
    live.sequence = data.sequence;
    live.state = data.sampling.status;
    if (known(data.interval_seconds) && data.interval_seconds > 0) live.interval = data.interval_seconds;
    live.warnings = list(data.sampling.warnings).filter(validText);
    if (changed) live.received = now;
    if (live.state === "waiting" || (live.state === "error" && !data.timestamp_utc)) {
      if (!simulating && !live.paused && !live.frames.length) renderLive();
      return;
    }
    if (changed || live.sampleAt === null) live.sampleAt = known(age) ? now - age * 1000 : null;
    else if (known(age)) live.sampleAt = Math.min(live.sampleAt, now - age * 1000);
    if (live.frames.at(-1)?.sequence === data.sequence) return;
    live.frames.push(frameFor(data));
    // A paused sample occupies one of the same 180 slots. Only its sequence
    // numbers and cursor are retained for the slider, never a second history.
    if (live.frames.length > capacity) live.frames.splice(live.frames[0] === live.paused ? 1 : 0, 1);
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

  async function poll() {
    const request = new AbortController();
    const timeout = setTimeout(() => request.abort(), 6000);
    try {
      const response = await fetch("/api/snapshot", {
        headers: { Authorization: "Bearer " + sessionStorage.getItem(tokenKey) },
        mode: "same-origin", redirect: "error", cache: "no-store", credentials: "omit",
        signal: request.signal
      });
      if (response.status === 401 || response.status === 403) {
        live.state = "access";
        sessionStorage.removeItem(tokenKey);
      } else if (!response.ok) {
        live.state = "offline";
      } else {
        receive(await response.json());
      }
    } catch {
      live.state = "offline";
    } finally {
      clearTimeout(timeout);
      health();
      if (live.state !== "access") setTimeout(poll, Math.min(5000, Math.max(500, live.interval * 1000)));
    }
  }

  // Host gauges always use host denominators, never a sum of selected workloads.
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

  function memoryCard(symbol, label, total, free) {
    const used = known(total) && known(free) && total >= free ? total - free : null;
    return gauge(symbol, label, bytes(used), known(total) ? "of " + bytes(total) : "Total unknown",
      known(used) && total > 0 ? used / total : null, total === 0 ? "No capacity configured" :
        (symbol === "ram" ? "Available " : "Free ") + bytes(free));
  }

  function renderOverview(frame, device) {
    const host = frame?.host || {};
    const cpu = host.cpu_percent_all_cores;
    const gpu = device?.metrics || {};
    const util = gpu.utilization_percent;
    const cards = [
      gauge("cpu", "CPU", percent(cpu), "All cores", known(cpu) ? cpu / 100 : null,
        known(host.logical_cpus) ? number(host.logical_cpus) + " logical CPUs" : "Logical CPU count unknown"),
      memoryCard("ram", "RAM", host.memory_total_bytes, host.memory_available_bytes),
      memoryCard("swap", "Swap", host.swap_total_bytes, host.swap_free_bytes),
      gauge("gpu", "Shared GPU" + (known(gpu.index) ? " " + gpu.index : ""),
        percent(util), device ? "VRAM " + vram(gpu.memory_used_bytes) + " / " + vram(gpu.memory_total_bytes) : "Unavailable",
        known(util) ? util / 100 : null, gpu.name || "Device use only · No GPU quota")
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

  const vram = value => known(value) ? number(value / MiB) + " MiB" : dash;
  const watts = value => known(value) ? value.toLocaleString("en-US",
    { minimumFractionDigits: 2, maximumFractionDigits: 3 }) + " W" : dash;

  function selectGpu(devices) {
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
    $("gpuName").textContent = multiple ? "" : selected?.label || "Unavailable";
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
    $("gpuTime").textContent = frame ? (live.paused ? "Paused · " : "Sample · ") + time(frame.timestamp, true) : "";
    $("gpuBusy").textContent = percent(gpu.memory_utilization_percent);
    $("gpuTemp").textContent = known(gpu.temperature_celsius) ? number(gpu.temperature_celsius) + " °C" : dash;
    $("gpuPower").textContent = watts(gpu.power_draw_watts);
    $("gpuPowerLimit").textContent = watts(gpu.power_limit_watts);
    const points = !live.gpuRef ? [] : frames.map((sample, i) => ({
      row: i === index ? device : sample.devices.find(d => d.identified && d.ref === live.gpuRef),
      gap: gapBefore(frames, i), label: time(sample.timestamp)
    }));
    const hasHistory = points.some(point => point.row);
    let note = "";
    if (!frame) note = "No live GPU sample yet.";
    else if (!device) note = frame.devices.length ? "The selected GPU is absent from this sample." :
      "No GPU readings in this sample. Device activity is unknown.";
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

  // Keep row buttons mounted across polls so keyboard focus survives live updates.
  const rowNodes = new Map();
  function renderTable(frame) {
    const rows = frame ? Array.from(frame.rows.values()) : [];
    const jobs = rows.filter(r => r.job);
    $("allCount").textContent = rows.length;
    $("jobCount").textContent = jobs.length;
    $("sessionCount").textContent = rows.length - jobs.length;
    const visible = rows.filter(row => live.filter === "all" || row.job === (live.filter === "jobs"));
    const selected = visible.find(row => row.key === live.selected) ||
      (live.paused && live.selected ? null : visible[0]);
    if (selected) live.selected = selected.key;
    const table = $("rows");
    const keys = new Set(visible.map(row => row.key));
    for (const [key, tr] of rowNodes) {
      if (!keys.has(key)) {
        tr.remove();
        rowNodes.delete(key);
      }
    }
    visible.forEach((row, index) => {
      let tr = rowNodes.get(row.key);
      if (!tr) {
        tr = node("tr");
        const button = node("button");
        const key = row.key;
        tr.addEventListener("click", () => {
          live.selected = key;
          renderLive();
        });
        tr.append(node("td"), node("td"), node("td"));
        tr.cells[0].append(button);
        rowNodes.set(key, tr);
      }
      if (table.children[index] !== tr) table.insertBefore(tr, table.children[index] || null);
      const button = tr.cells[0].firstChild;
      const title = node("span");
      const scope = row.archived ? "Job record" : row.job ? "Controlled" : "Observe only";
      title.append(node("strong", "", row.name), node("small", "", scope + " · " + row.state));
      button.replaceChildren(icon(row.job ? "job" : "terminal"), title);
      button.title = row.id;
      pressed(button, row === selected);
      tr.className = row === selected ? "selected" : "";
      // A final reading isn't comparable with current interval rates.
      tr.cells[1].textContent = row.archived ? "Past" : percent(row.metrics.cpu_percent_one_core);
      tr.cells[2].textContent = row.archived ? dash : bytes(row.metrics.memory_bytes);
    });
    $("table").hidden = !visible.length;
    const empty = $("noRows");
    empty.hidden = Boolean(visible.length);
    if (!visible.length) {
      empty.textContent = !frame ? "No live samples loaded yet." : live.filter === "jobs" ?
        "No controlled jobs in this sample. Jobs launched under Delta appear here." : live.filter === "sessions" ?
        "No Orca sessions in this sample. Check the CLI connection if you expected one." :
        "No sessions or jobs in this sample. Workloads appear here when detected.";
    }
    return selected;
  }

  // Omit disconnected samples entirely from a path. A changed session instance,
  // missing sequence, or unreadable counter must not create a continuous trend.
  function gapBefore(frames, index) {
    const frame = frames[index];
    const prev = frames[index - 1];
    return !prev || frame.sequence !== prev.sequence + 1 ||
      Date.parse(frame.timestamp) - Date.parse(prev.timestamp) > frame.interval * 3000;
  }

  function trend(frames, current) {
    return frames.map((frame, i) => {
      const row = frame.rows.get(current.key);
      const same = row && row.active && (row.job ||
        (row.instance && row.instance === current.instance) || row === current);
      return { row: same ? row : null, gap: gapBefore(frames, i), label: time(frame.timestamp) };
    });
  }

  function chart(target, points, index, field, label, format, subtitle, fullScale) {
    const value = points[index].row?.metrics[field];
    const cap = points[index].row?.limits?.[field];
    const values = points.map(item => item.row?.metrics[field]);
    const limits = points.map(item => item.row?.limits?.[field]);
    const max = Math.max(...[...values, ...limits].filter(known), 0);
    const baseline = format === bytes || format === vram ? MiB : 100;
    let scale = max > 0 ? max * 1.12 : baseline;
    if (known(fullScale) && fullScale > 0) scale = Math.max(max, fullScale);
    if (field === "tasks") scale = Math.ceil(scale);
    const x = i => points.length === 1 ? 398 : 2 + i * 396 / (points.length - 1);
    const y = v => 118 - v * 114 / scale;
    const title = node("h3", "", label);
    const valueLine = node("div", "chartValue");
    valueLine.append(node("strong", "", format(value)));
    if (known(cap)) valueLine.append(node("span", "cap", "Limit " + format(cap)));
    const graph = svg("svg", {
      class: "plot", viewBox: "0 0 400 122", preserveAspectRatio: "none",
      role: "img", "aria-label": label + " trend, scale from 0 to " + format(scale)
    });
    graph.append(svg("path", { class: "grid", d: "M0 4H400M0 42H400M0 80H400M0 118H400" }));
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
    if (max > 0 || values.some(known)) plot.append(ticks);
    plot.append(graph);
    if (!values.some(known)) plot.append(node("span", "noData", "No readings"));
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
    if (row.job) {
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

  function details(row, points, index) {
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
    if (!row) {
      for (const id of ["name", "control", "context", "metrics", "coverage", "ids"]) $(id).replaceChildren();
      const empty = live.paused && live.selected ? "Workload absent from this sample" : "No workload selected";
      $("noSelection").replaceChildren(icon("activity"), node("h2", "", empty),
        node("p", "", "Select a session or job to inspect it here. Try Simulation to explore the limits with illustrative data."));
      return;
    }
    $("name").textContent = row.name;
    $("control").textContent = simulating ? "Simulation" : row.archived ? "Job record" :
      row.inconsistent ? "Inconsistent" : row.job ? "Controlled job" : "Observe only";
    const context = [];
    if (simulating) context.push("Illustrative job", row.state, "8 logical CPUs");
    else if (row.inconsistent) context.push("Conflicting records. Readings, outcome and limits withheld.");
    else if (row.job) {
      context.push((row.archived ? "Historical outcome · " : "Status · ") + row.state,
        row.source || "No verified limits");
      if (row.archived) context.push("Last sample and totals");
    } else {
      context.push("Mapping · " + row.state, "Sampled process tree");
    }
    $("context").textContent = context.join("  /  ");
    if (row.active) {
      chart($("cpuChart"), points, index, "cpu_percent_one_core", "CPU / one core", percent,
        percent(row.metrics.cpu_percent_machine) + " of machine");
      chart($("memoryChart"), points, index, "memory_bytes", row.job ? "Memory charge" : "Sampled RSS", bytes,
        row.job ? "Cgroup, including cache" : "Shared pages may overlap");
    }
    metrics(row);
    $("coverage").textContent = row.coverage.map(words).join(" · ");
    $("identity").hidden = simulating;
    $("ids").textContent = simulating ? "" : (row.job ? "Job " : "Session ") + row.id +
      (row.session ? " · Declared session " + row.session : "");
  }

  function events(items) {
    const shown = items.slice(-50).reverse();
    $("eventTitle").textContent = simulating ? "Simulation events" : "Controller events";
    $("eventNote").textContent = simulating ? "Illustrative only" :
      items.length > shown.length ? "Latest 50 · Local time" : "All scopes · Local time";
    $("events").replaceChildren(...shown.map(e => {
      const item = node("li", ["warning", "error"].includes(e.severity) ? e.severity : "");
      const text = node("div");
      text.append(node("strong", "", e.message), node("span", "", e.scope_id || "Unknown scope"));
      item.append(node("time", "", simulating ? elapsed(e.at) : time(e.timestamp_utc, true)), text);
      return item;
    }));
    $("noEvents").hidden = Boolean(shown.length);
    $("noEvents").textContent = "No recent lifecycle or counter changes reported.";
  }

  function renderLive() {
    const frames = live.paused ? live.frames.filter(f => f.sequence <= live.sequences.at(-1)) : live.frames;
    live.sequences = frames.map(f => f.sequence);
    const index = live.paused ? frames.indexOf(live.paused) : frames.length - 1;
    const frame = frames[index];
    $("freeze").disabled = !frame;
    $("freeze").replaceChildren(icon(live.paused ? "play" : "pause"), live.paused ? "Resume view" : "Pause view");
    $("paused").hidden = !live.paused;
    $("paused").textContent = "View paused. Sampling continues. Resume to see the latest readings. " +
      (live.paused ? frame.warnings.map(words).join(" ") : "");
    $("inspect").hidden = !live.paused && frames.length < 2;
    $("latest").hidden = !live.paused;
    $("inspectLabel").hidden = Boolean(live.paused);
    $("sampleTime").textContent = frame ? (live.paused ? "Paused · " : "") + time(frame.timestamp, true) : "";
    const device = selectGpu(frame?.devices || []);
    renderOverview(frame, device);
    renderGpu(frames, index, device);
    const row = renderTable(frame);
    $("gpuInspect").hidden = $("inspect").hidden;
    $("gpuLatest").hidden = !live.paused;
    for (const slider of [$("history"), $("gpuHistory")]) {
      slider.max = String(Math.max(0, frames.length - 1));
      slider.disabled = frames.length < 2;
      slider.value = String(Math.max(0, index));
      slider.setAttribute("aria-valuetext", time(frame?.timestamp, true));
    }
    $("window").textContent = time(frame?.timestamp) + " · " + frames.length + " / " + capacity;
    details(row, row?.active ? trend(frames, row) : [], index);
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

  function mode(simulation) {
    simulating = simulation;
    pressed($("live"), !simulation);
    pressed($("simulation"), simulation);
    $("heading").textContent = simulation ? "Controller simulation" : "WSL overview";
    for (const id of ["liveTools", "overview", "gpuPanel", "workloads", "paused"]) $(id).hidden = simulation;
    for (const id of ["controls", "illustration"]) $(id).hidden = !simulation;
    document.body.classList.toggle("simulation", simulation);
    if (simulation) {
      renderSimulation();
    } else {
      stopPlayback();
      renderLive();
    }
    health();
  }

  for (const filter of ["all", "sessions", "jobs"]) {
    $(filter).addEventListener("click", () => {
      if (live.filter !== filter) live.selected = null;
      live.filter = filter;
      for (const id of ["all", "sessions", "jobs"]) pressed($(id), id === filter);
      renderLive();
    });
  }
  $("freeze").addEventListener("click", () => {
    live.paused = live.paused ? null : live.frames.at(-1);
    renderLive();
  });
  $("gpuSelect").addEventListener("change", event => {
    live.gpuRef = event.target.value;
    live.gpuPinned = true;
    renderLive();
  });
  $("gpuToggle").addEventListener("click", () => {
    const details = $("gpuDetails");
    details.hidden = !details.hidden;
    $("gpuToggle").setAttribute("aria-expanded", String(!details.hidden));
    $("gpuToggle").textContent = details.hidden ? "Show details" : "Hide details";
  });
  for (const id of ["latest", "gpuLatest"]) $(id).addEventListener("click", () => $("freeze").click());
  function inspectSample(event) {
    const sequence = live.sequences[Number(event.target.value)];
    const requested = live.frames.find(frame => frame.sequence === sequence);
    if (requested) live.paused = requested;
    renderLive();
    if (!requested) $("paused").append("That sample has left the 180-frame window.");
  }
  for (const id of ["history", "gpuHistory"]) $(id).addEventListener("input", inspectSample);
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
  const authorized = authenticate();
  mode(false);
  setInterval(health, 1000);
  if (authorized) poll();
})();
