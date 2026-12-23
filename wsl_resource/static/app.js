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

  // Session rows from 0.9.0 say where they come from (source: orca,
  // agent_file, process_tree), what was checked (evidence) and, for rows the
  // monitor found itself, the root process, its terminal and age, sums with
  // counts of members that lack a value, and opt-in labels. Frames from older
  // servers lack these fields: every row then is an Orca row. Unchanged
  // values share the previous frame's object, so the 180-frame history keeps
  // one copy while a row stays the same.
  const count = value => Number.isSafeInteger(value) && value >= 0 ? value : null;
  // The server sends printable labels and fixed values, but the page does not
  // rely on it: a control or format character, such as a bidirectional
  // override, would reorder or hide the page's own words around the value. A
  // value shown as a name or reading must be printable and not blank (the
  // server's rule for labels), else it is left out; an unknown value named in
  // a sentence loses those characters.
  const unprintable = /\p{C}|[^\S ]/u;
  const printable = (value, max) => validText(value) && value.trim() && !unprintable.test(value) ? value.slice(0, max) : null;
  const visible = value => words(value.replace(/\p{C}/gu, ""));
  const labelText = value => printable(value, 128);
  function sessionDetail(row, prior) {
    if (row.source === undefined && row.evidence === undefined) return null;
    const labels = row.labels && typeof row.labels === "object" ? row.labels : {};
    const missing = row.missing && typeof row.missing === "object" ? row.missing : {};
    const detail = {
      origin: validText(row.source) ? row.source : "unknown",
      evidence: validText(row.evidence) ? row.evidence : null,
      agent: printable(row.agent, 32),
      rootPid: Number.isSafeInteger(row.root_pid) && row.root_pid > 0 ? row.root_pid : null,
      terminal: printable(row.terminal, 32),
      nested: count(row.nested_agents), sessions: count(row.sessions_count),
      missingCpu: count(missing.cpu_percent_one_core), missingMemory: count(missing.memory_bytes),
      missingTasks: count(missing.tasks),
      labelName: labelText(labels.name), labelDirectory: labelText(labels.directory)
    };
    return prior && Object.keys(detail).every(key => prior[key] === detail[key]) ? prior : detail;
  }
  const codeList = (value, prior) => {
    const codes = value.filter(validText).slice(0, 32);
    if (!codes.length) return none;
    return prior?.length === codes.length && prior.every((code, i) => code === codes[i]) ? prior : codes;
  };
  // Local rows publish their sums whenever the process tree is intact,
  // whatever the session identity: the tree is a kernel fact.
  const measured = metrics => Boolean(metrics) && typeof metrics === "object" &&
    ["cpu_percent_one_core", "memory_bytes", "tasks", "processes"].some(field => known(metrics[field]));
  function localState(row, detail) {
    if (row.mapping_status === "verified") return "verified";
    if (row.mapping_status === "ambiguous") {
      return "ambiguous" + (detail.sessions ? ", " + detail.sessions + " sessions" : "");
    }
    if (detail.origin === "process_tree") return "no session ID";
    return validText(row.mapping_status) ? visible(row.mapping_status) : "unknown";
  }

  // The inspector's sentences for a session row: what was checked (evidence)
  // and, for each reason code the server sends, what it means for the reader
  // and what they can do. Failures of the monitor (contract rule 13) are
  // warnings; every other code is a neutral note. A code, source or evidence
  // this page does not know gets a neutral sentence that names it.
  const plural = (n, one, many = one + "s") => number(n) + " " + (n === 1 ? one : many);
  const unknownCode = code => "“" + visible(code).slice(0, 48) + "”";
  const trust = "A session record is the agent's own statement: the checks guard against accidents, such as " +
    "a reused PID or a record left by a crashed process, not against a program of your user that wants to mislead.";
  // Tables looked up by values from the frame have no prototype, so a value
  // such as "constructor" or "valueOf" finds nothing instead of a built-in.
  const evidenceText = { __proto__: null,
    claude_session_file: "The session ID comes from Claude Code's own session record and was cross-checked " +
      "against this exact process: the same PID, start time and PID namespace.",
    codex_rollout_descriptor: "The session ID comes from the conversation file this Codex process keeps open " +
      "and was cross-checked against this exact process: the same PID, start time and PID namespace.",
    orca_pane_and_procfs: "Orca's mapping was verified: the agent in this Orca terminal pane is this exact " +
      "process tree, checked in the kernel's process table.",
    orca_terminal_and_procfs: "Orca's terminal was verified against this exact process tree. Orca gave no " +
      "session ID, so the row is named after its terminal."
  };
  const reasonText = { __proto__: null,
    no_session_identity: "No session ID: the monitor reads session records only from Claude Code and, when " +
      "switched on, Codex, and has none for this process. The readings do not depend on it.",
    agent_file_settling: "The agent has not written its session record yet. The session ID normally " +
      "appears within a few seconds.",
    agent_file_stale: "The agent's session record describes an earlier process with this PID, so it was not " +
      "used and the row shows the process tree.",
    agent_file_unreadable: "The agent's session record could not be read safely, so the row shows the process " +
      "tree. Check that the agent's configuration directory belongs to you and is not writable by others.",
    agent_file_unsupported: "The agent's session record has a format this monitor does not know, perhaps from " +
      "a newer agent version, so the row shows the process tree. A monitor update may add support.",
    multiple_sessions: row => "This process serves " + (row.detail?.sessions ? plural(row.detail.sessions, "session") :
      "several sessions") + " at once, so their use cannot be told apart: the readings cover all of them and " +
      "the row has no session ID.",
    cpu_baseline: "CPU needs a second sample of this tree. It appears with the next observation.",
    membership_changed: "Processes started or ended between the last two samples, so this interval has no " +
      "comparable CPU rate. The next steady interval has one.",
    member_changed: "A process in this tree changed or exited while it was read, so it is left out of this sample.",
    cpu_reset: "A CPU counter went backwards, so this interval has no CPU rate. The next interval normally has one.",
    cpu_count_unavailable: "The number of logical CPUs was unknown or changed, so the share of the whole " +
      "machine is not shown.",
    instance_changed: "This session now runs in a new process, so its charts start again here.",
    partial_baseline: "The previous measurement of this tree was incomplete, so this interval has no CPU rate.",
    missing_counters: "Some processes in this tree had no readable memory or thread counters, so those sums " +
      "are incomplete.",
    nested_overlap: "This process tree lies inside, or contains, another session's tree: the same processes " +
      "count in both rows, so do not add them up.",
    member_limit: "This tree has more processes than the monitor follows, so its totals are withheld.",
    metadata_incomplete: "Orca's session lists were incomplete, so this session cannot be verified. Check that " +
      "Orca is running.",
    census_incomplete: "The process census was incomplete in this sample, so this tree has no totals. The next " +
      "complete sample measures it again.",
    no_local_root: "Orca lists this session, but no matching agent process runs on this machine. It may have " +
      "ended or run elsewhere.",
    identity_conflict: "Orca names this session, pane or terminal more than once, so it cannot be matched to " +
      "one process.",
    unreadable_identity: "The identity of this agent process could not be read, so it cannot be verified.",
    terminal_inactive: "Orca reports this session's terminal as inactive, so no process is matched to it.",
    pid_namespace_mismatch: "Part of this tree runs in another PID namespace and could not be followed.",
    metadata_stale: confirmingNote
  };
  // The same codes on a row the monitor found itself can mean something narrower.
  const localReasonText = { __proto__: null,
    partial_baseline: row => (row.detail.missingCpu > 0 ? plural(row.detail.missingCpu, "process", "processes") +
      " in this tree" : "Some processes in this tree") + (row.detail.missingCpu === 1 ? " has" : " have") +
      " no CPU rate yet, so the CPU shown is a lower bound.",
    missing_counters: "Some processes in this tree had no readable memory or thread counters, so those sums " +
      "are lower bounds.",
    pid_namespace_mismatch: "The agent's session record was written in another PID namespace, such as a " +
      "container, so it cannot describe this process and was not used.",
    identity_conflict: "Another agent process claims the same session ID, so neither row gets it. A copied or " +
      "leftover session record can cause this.",
    nested_overlap: "This process tree overlaps an Orca session's tree: the same processes count in both rows, " +
      "so do not add them up.",
    member_changed: "A process in this tree named a parent that started after it (a reused PID), so that " +
      "branch is left out of this sample."
  };
  const failureReasons = new Set(["agent_file_unreadable", "agent_file_unsupported", "identity_conflict",
    "census_incomplete", "member_limit", "missing_counters", "metadata_incomplete", "unreadable_identity",
    "cpu_reset", "cpu_count_unavailable"]);
  function evidenceSentence(row) {
    const { origin, evidence } = row.detail;
    const verified = row.state === "verified";
    const unknown = "This page does not know how the session was checked (" + unknownCode(evidence || "none") +
      "); a newer monitor may explain it.";
    if (origin === "orca") {
      if (!verified) return "Orca lists this session, but no process on this machine is verified for it in " +
        "this observation, so it has no readings.";
      return evidenceText[evidence] || unknown;
    }
    if (origin === "agent_file") {
      // Ambiguous: several sessions in one process, or one session claimed by two processes.
      if (!verified) return "The agent's own record was read, but it does not give this process exactly one " +
        "session of its own, so the row has no session ID.";
      return evidenceText[evidence] || unknown;
    }
    if (origin === "process_tree") return "Only the process tree is known: this agent process and everything " +
      "it started, as the kernel lists them. The row has no session ID.";
    return "This row comes from a source this page does not know (" + unknownCode(origin) +
      "); a newer monitor may explain it.";
  }
  // failures: the codes the server counts as failures (session_discovery.failure_codes),
  // or null. They class only codes that this page does not know.
  function sessionNotes(row, failures) {
    const detail = row.detail;
    const quiet = [];
    const warnings = [];
    if (detail) quiet.push(evidenceSentence(row));
    if (detail?.origin === "agent_file") quiet.push(trust);
    const local = detail && detail.origin !== "orca";
    for (const code of row.codes) {
      const text = (local && localReasonText[code]) || reasonText[code];
      const failure = code in reasonText ? failureReasons.has(code) : failures?.has(code) === true;
      (failure ? warnings : quiet).push(typeof text === "function" ? text(row) : text ||
        "The monitor reported " + unknownCode(code) + ", which this page does not know; a newer monitor may explain it.");
    }
    // A server's own sentence for a partial row without a code.
    if (!row.codes.length) warnings.push(...row.coverage.map(words));
    if (detail?.nested > 0) {
      quiet.push("Includes " + plural(detail.nested, "other agent process", "other agent processes") +
        " started inside it.");
    }
    return { quiet, warnings };
  }
  const originPhrase = detail => detail.origin === "orca" ? "Orca" : detail.origin === "process_tree" ?
    "Process tree only" : detail.origin !== "agent_file" ? "Unknown " + unknownCode(detail.origin) :
      detail.evidence === "claude_session_file" ? "Claude Code session record" :
        detail.evidence === "codex_rollout_descriptor" ? "Codex conversation file" : "Agent record";
  function duration(value) {
    const minutes = Math.floor(value / 60);
    if (minutes < 1) return Math.floor(value) + " s";
    if (minutes < 60) return minutes + " min";
    const hours = Math.floor(minutes / 60);
    return hours < 48 ? hours + " h " + (minutes % 60) + " min" : Math.floor(hours / 24) + " d " + (hours % 24) + " h";
  }

  // The state an agent reports about itself (agent_state, from 0.10.0). It is a
  // label with a source and an age, passed on by a monitor that cannot check
  // it. A row without the key (an older server) has undefined here, a row
  // without a reported state has null. Of what the server sends only the age is
  // ever shown, as a duration; every word comes from these tables.
  const stateWords = { __proto__: null,
    busy: ["●", "Busy"], idle: ["○", "Idle"], background: ["◐", "Background commands"],
    waiting: ["◆", "Waiting for you"], other: ["", "State not known to this page"]
  };
  const stateSources = { __proto__: null,
    claude_session_file: "Reported by Claude Code in its session record.", orca_agent_list: "Reported by Orca."
  };
  const stateNotes = { __proto__: null,
    busy: "Busy includes background agents of the session.",
    background: "The agent's turn has ended; commands it started are still running."
  };
  function reportedState(value, prior) {
    if (value === undefined) return undefined;
    if (!value || typeof value !== "object" || Array.isArray(value)) return null;
    const state = validText(value.state) && value.state in stateWords ? value.state : "other";
    const source = validText(value.source) && value.source in stateSources ? value.source : null;
    const age = known(value.age_seconds) ? value.age_seconds : null;
    return prior && prior.state === state && prior.source === source && prior.age === age ? prior : { state, source, age };
  }
  // How long a state lasts says nothing when the state itself is not known.
  const stateText = ({ state, age }) => stateWords[state][1] + (age === null || state === "other" ? "" : " " + duration(age));

  // The inspector's line on the state.
  function stateSentence(report) {
    if (!report) return "State: the monitor has no reported state for this session.";
    const { state, source, age } = report;
    const lasting = age === null ? "" : duration(age);
    const what = state === "other" ? "not known to this page" + (lasting && ", unchanged for " + lasting) :
      stateWords[state][1] + (lasting && " for " + lasting);
    // That busy includes background agents is known of Claude Code's record only.
    const note = state === "busy" && source !== "claude_session_file" ? "" : stateNotes[state];
    return ["State: " + what + ".", stateSources[source], "The monitor cannot check this.", note]
      .filter(Boolean).join(" ");
  }

  // Normalize scopes separately. A session label is never evidence of job ownership.
  function workload(row, job, prior) {
    const inconsistent = job && (row.record_consistent === false || row.status === "inconsistent");
    const archived = job && !inconsistent && (validText(row.outcome) ||
      ["finished", "completed", "succeeded", "failed", "oom", "timeout", "stopped",
        "cancelled", "launch_failed"].includes(row.status));
    const detail = job ? null : sessionDetail(row, prior?.detail);
    const local = Boolean(detail) && detail.origin !== "orca";
    const active = !inconsistent && !archived && (job ? ["running", "stopping"].includes(row.status) :
      row.mapping_status === "verified" || (local && measured(row.metrics)));
    const source = !inconsistent && job && (
      (row.limits_source === "verified_receipt" && archived && "Verified receipt") ||
      (row.limits_source === "live_kernel" && !archived && "Kernel limits"));
    const coverage = list(row.coverage).filter(validText);
    const waiting = !job && row.mapping_status === "unavailable" &&
      (Array.isArray(row.reasons) ? row.reasons.includes("metadata_stale") : coverage.includes(confirming));
    const generated = row.name || row.id;
    return {
      key: (job ? "job/" : "session/") + row.id, job, active, archived, inconsistent,
      // A label, when the dashboard was asked for labels, is the readable
      // name: the session name first, as it tells apart sessions that share
      // a directory; else the directory. The generated name stays otherwise.
      id: row.id, name: detail?.labelName || detail?.labelDirectory || generated, generated,
      session: job ? row.session_id : null, detail, codes: !job && Array.isArray(row.reasons) ?
        codeList(row.reasons, prior?.codes) : null, age: local && known(row.age_seconds) ? row.age_seconds : null,
      instance: !job && validText(row.instance_key) && row.instance_key.trim() ? row.instance_key : null, source,
      reported: job ? undefined : reportedState(row.agent_state, prior?.reported),
      state: inconsistent ? "inconsistent" : waiting ? "waiting for confirmation" : local ? localState(row, detail) :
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
    // From 0.9.0 the server tells expected gaps (notes, expected_gaps) from
    // failures (coverage). Without expected_gaps it did not classify them.
    const gaps = info?.expected_gaps;
    return {
      rows, status, mode: info?.mode, scope: info?.scope, notes,
      quiet: noteList(info?.notes), classified: Boolean(gaps) && typeof gaps === "object",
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

  function workloads(items, job, prior) {
    const before = prior?.length ? new Map(prior.map(row => [row.key, row])) : null;
    return list(items).filter(row => validText(row?.id)).map(row =>
      workload(row, job, before?.get((job ? "job/" : "session/") + row.id)));
  }

  // session_discovery (0.9.0): which session sources are on and in what
  // state, in words for someone who has never heard of Orca. Its notes are
  // expected gaps (quiet); its coverage holds the failures, which the session
  // status line already lists among its warnings. An unchanged block shares
  // the previous frame's object.
  const sourceNames = [["orca", "Orca"], ["claude", "Claude Code records"], ["codex", "Codex files"],
    ["process_tree", "Process tree"]];
  const saidBySources = new Set(["Orca is not installed.", "Waiting for the first Orca observation."]);
  function discoverySample(value, previous) {
    // A server before 0.9.0, or a block this page cannot read: Orca as before.
    if (!value || typeof value !== "object" || !value.sources || typeof value.sources !== "object") return null;
    const signature = JSON.stringify(value);
    if (previous?.signature === signature) return previous;
    const { sources } = value;
    const names = new Map(sourceNames);
    const keys = [...names.keys(), ...Object.keys(sources).filter(key => !names.has(key)).slice(0, 8)];
    const on = key => sources[key]?.enabled === true && sources[key].state !== "disabled";
    const local = keys.some(key => key !== "orca" && on(key));
    const items = [];
    const off = [];
    for (const key of keys) {
      const entry = sources[key];
      if (!entry || typeof entry !== "object") continue;
      const label = names.get(key) || visible(key).slice(0, 40);
      if (on(key)) items.push(sourceState(key, label, entry, local));
      else off.push(label);
    }
    // Not one source this page can read: as from a server before 0.9.0.
    if (!items.length && !off.length) return null;
    const any = items.length > 0;
    if (off.length) items.push({ text: "Off: " + off.join(", "), failing: false });
    const roots = value.roots && typeof value.roots === "object" ? value.roots : {};
    // The durations the server applies before a new agent gets a row (settle)
    // and while Orca may still report it (hold); the contract's 3 and 30 s
    // for a server that does not send them.
    const span = (field, fallback) => known(value[field]) ? value[field] : fallback;
    return {
      signature, local, any, items, orcaAbsent: sources.orca?.state === "absent",
      notes: noteList(value.notes).filter(note => !saidBySources.has(note)).map(visible), coverage: noteList(value.coverage),
      settling: count(roots.settling) || 0, held: count(roots.held) || 0, hidden: count(roots.hidden) || 0,
      settle: span("settle_seconds", 3), hold: span("hold_seconds", 30),
      failures: Array.isArray(value.failure_codes) ? new Set(value.failure_codes.filter(validText).slice(0, 256)) : null
    };
  }
  function sourceState(key, label, entry, local) {
    const rows = count(entry.rows) || 0;
    const { state } = entry;
    const text = state === "working" ? (rows ? plural(rows, key === "process_tree" ? "agent" : "session") : "on") :
      state === "idle" ? "on, none to check" : state === "waiting" ? "starting" : state === "failing" ? "failing" :
        state !== "absent" ? "state unknown" : key === "orca" ? "not installed" + (local ? ", which is fine" : "") :
          key === "claude" ? "no records on this machine" : key === "codex" ? "none on this machine" : "not found";
    return { text: label + ": " + text, failing: state === "failing" };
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
      source.rows = !usable ? [] : same && previous.usable ? previous.rows :
        workloads(data.sessions, false, previous?.rows);
      // With a local source on, session_sampling describes the merged list.
      source.discovery = discoverySample(data.session_discovery, previous?.discovery);
      source.heading = source.discovery?.local ? "Sessions" : "Orca";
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
      // The server also sends each begin and end of an alert as an event, for older pages. This one has the list Alerts.
      events: shareEvents(list(data.events).filter(e => e?.message && !(e.kind === "alert" && alertsOn(data.alerts)))),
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
    // The server's sampling interval while nobody looks; null without idle sampling.
    idleInterval: null,
    // From hiding the tab to the first viewer reply after its return: a frame's age is no fault.
    quiet: false,
    warnings: [], session: null, gpu: null, cost: "",
    alerts: null // The server's alerts as last received; null when it sends none or has them switched off.
  };
  let simulating = false;

  // Read age from the server's monotonic measurement, then let it grow locally
  // even if fetch stalls or the same envelope keeps arriving.
  const problems = {
    access: ["Access required", "The address of this page came without a usable access code. The page removes the code " +
      "from the address bar as soon as it has loaded, so an address copied from another tab, or typed without the code, " +
      "cannot open the dashboard. Copy the whole link from the terminal line that starts with \"Open\", " +
      "including the part after #."],
    refused: ["Access required", "The dashboard refused the access code of this page. The link comes from an earlier " +
      "start of the dashboard, or part of it is missing. Every start prints a new link. Copy the whole link from the " +
      "latest terminal line that starts with \"Open\"."],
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
  // Selects which of the two access texts is shown, nothing else.
  let codeRefused = false;
  const problem = state => problems[state === "access" && codeRefused ? "refused" : state];

  function sourceHealth(name) {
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
    // The age of a paused reading is fixed, so hiding the tab changes nothing about it.
    const stale = (live.paused || !live.quiet) && source.usable && known(age) && age > Math.max(5, 2 * source.interval);
    // With a local session source the line describes the merged list; Orca
    // keeps its own metadata, named as such.
    const parts = [(name === "gpu" ? "GPU" : source.heading) + " · " + source.status];
    const orca = name === "session" && source.heading !== "Orca" ? "Orca " : "";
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
      if (known(meta)) parts.push(orca + "metadata " + Math.floor(meta) + " s old" + (live.paused ? " at read" : ""));
      else if (source.metadataStatus === "waiting") parts.push(orca + "metadata pending");
      if (source.usable && ["unavailable", "error"].includes(source.metadataStatus)) {
        parts.push("last " + orca + "metadata refresh failed");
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
    // An optional Orca that is not installed is an expected gap (contract
    // rule 13), also when it is the only session source: the server reports
    // that state only when its one warning is the optional CLI's absence.
    const absent = name === "session" && source.discovery?.orcaAbsent && !source.discovery.local;
    note.dataset.warning = String(stale || outdated ||
      (!absent && ["partial", "error", "unavailable"].includes(source.status)));
    if (name === "gpu") {
      note.title = source.mode === "stream" ? "One long-running nvidia-smi reports every interval." :
        source.mode === "oneshot" ? "One nvidia-smi query per reading after the stream failed. The stream is retried later." : "";
    }
    setText(note, parts.concat(source.warnings).join(" · "));
  }

  function health() {
    if (document.hidden) return;
    renderAlerts();
    if (!simulating) {
      sourceHealth("session");
      sourceHealth("gpu");
    }
    const now = performance.now();
    const age = live.sampleAt === null ? null : (now - live.sampleAt) / 1000;
    let state = live.state;
    if (["ok", "partial", "waiting"].includes(state)) {
      const unchanged = (now - live.received) / 1000;
      if (!live.quiet && Math.max(age || 0, unchanged) > Math.max(5, live.interval * 2)) state = "stale";
      else if (age === null && state === "ok") state = "unknown";
    }
    const issue = problem(state);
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
    setAlerts(alertSample(data.alerts, live.alerts));
    if (live.alerts) notifyNew(live.alerts, data, now);
    const previousSession = live.session;
    const previousGpu = live.gpu;
    const stamp = changed || !live.frames.length ? Date.parse(data.timestamp_utc) : live.frames.at(-1).stamp;
    live.session = sourceSample(data, "session", previousSession, now, stamp);
    live.gpu = sourceSample(data, "gpu", previousGpu, now, stamp);
    live.sequence = data.sequence;
    live.state = data.sampling.status;
    if (known(data.interval_seconds) && data.interval_seconds > 0) live.interval = data.interval_seconds;
    const idle = data.sampling.idle_interval_seconds;
    live.idleInterval = known(idle) && idle > 0 ? idle : null;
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

  function dashboardRequest(path, signal, body, peek) {
    const token = sessionStorage.getItem(tokenKey);
    if (!authorized || !token) throw new Error("Dashboard access required");
    const options = {
      headers: { Authorization: "Bearer " + token },
      mode: "same-origin", redirect: "error", cache: "no-store", credentials: "omit", signal
    };
    if (peek) options.headers["Dashboard-Peek"] = "1";
    if (body) {
      options.method = "POST";
      options.headers["Content-Type"] = "application/json";
      options.body = JSON.stringify(body);
    }
    return fetch(path, options);
  }

  function revokeAccess() {
    authorized = false;
    live.quiet = false; // No viewer's reply will come to end it.
    live.state = "access";
    codeRefused = true;
    sessionStorage.removeItem(tokenKey);
    setAlerts(null); // This tab hears no more of them: no count that can never change.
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
  //
  // A hidden tab is not a viewer. Once a frame has named the server's idle
  // interval, the hidden page starts one request per idle interval and marks
  // it as a peek: the server answers with the frame it has and does not wake
  // its sampler. The reply is stored like any other, but its age says nothing
  // about the sampler's phase, so it teaches no pacing. A tab shown again is a
  // viewer at once and learns afresh. Without an idle interval (an older
  // server, or idle sampling off) a hidden page polls like a visible one.
  //
  // A hidden tab that raises notifications (the server's alerts are on, the
  // browser allows them, they are not paused here) peeks every 5 s instead of
  // once per idle interval, if that is longer. It never asks less often than it
  // would without them. These peeks take no token: with a long sampling interval
  // the bucket refills more slowly than they come, and the tab's return would
  // have to wait until the debt was repaid.
  const pacing = {
    floor: 250, burst: 4, rate: 1.25, margin: 50, lag: 250,
    tokens: 4, filled: null, started: -Infinity, timer: null, inFlight: false,
    peek: null, // The controller of a peek in flight.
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

  const peeking = () => Boolean(document.hidden) && live.idleInterval !== null;
  const notifyPeek = 5000;
  const watching = () => live.idleInterval * 1000 > notifyPeek && live.alerts !== null && notifying();
  // Counted from the previous request's start, so hiding a tab again and again
  // cannot put the next peek off.
  const peekDelay = now => Math.max(pacing.floor,
    pacing.started + (watching() ? notifyPeek : Math.max(pollInterval(), live.idleInterval * 1000)) - now);

  // At once, but 250 ms after the previous start. It may borrow one token,
  // repaid by the following polls.
  function soonDelay(now) {
    refill(now);
    const token = pacing.tokens >= 0 ? 0 : -pacing.tokens * tokenTime();
    return Math.max(0, pacing.started + pacing.floor - now, token);
  }

  // Move the waiting poll, if there is one. Never add a second.
  function rearm(delay) {
    if (!authorized || pacing.inFlight || pacing.timer === null) return;
    clearTimeout(pacing.timer);
    pacing.timer = setTimeout(poll, timerDelay(delay(performance.now())));
  }

  function hidePolling() {
    if (!authorized || live.idleInterval === null) return;
    live.quiet = true;
    rearm(peekDelay);
  }

  // A tab shown again polls at once, still at most one request at a time. A
  // viewer request in flight schedules the next poll when it ends. A peek in
  // flight is given up: poll() then follows it at once with a viewer request.
  function showPolling() {
    if (live.quiet) resetPacing();
    const peek = pacing.peek;
    pacing.peek = null;
    peek?.abort();
    rearm(soonDelay);
  }

  async function poll() {
    pacing.timer = null;
    if (!authorized) return;
    const peek = peeking();
    const started = performance.now();
    refill(started);
    if (!peek || !watching()) pacing.tokens--;
    pacing.started = started;
    pacing.inFlight = true;
    const expected = pacing.late > 0 || (pacing.due !== null && started >= pacing.due);
    const before = live.sequence;
    const request = new AbortController();
    pacing.peek = peek ? request : null;
    // The failure of a peek that was given up says nothing about the server.
    const failed = () => {
      if (!peek || pacing.peek === request) live.state = "offline";
    };
    const timeout = setTimeout(() => request.abort(), 6000);
    try {
      const response = await dashboardRequest("/api/snapshot", request.signal, null, peek);
      if (!authorized) return;
      if (response.status === 401 || response.status === 403) {
        revokeAccess();
      } else if (!response.ok) {
        failed();
      } else {
        const data = await response.json();
        if (authorized) {
          receive(data);
          if (!peek) learn(data, before, expected);
        }
      }
    } catch {
      if (authorized) failed();
    } finally {
      clearTimeout(timeout);
      pacing.inFlight = false;
      pacing.peek = null;
      // Quiet while hidden, and on from there until a viewer's reply is in.
      live.quiet = authorized && live.idleInterval !== null && (Boolean(document.hidden) || (peek && live.quiet));
      health();
      if (authorized) {
        const delay = peeking() ? peekDelay : peek ? soonDelay : pollDelay;
        pacing.timer = setTimeout(poll, timerDelay(delay(performance.now())));
      }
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
    // Warnings (amber) are failures only. Expected gaps are quiet notes
    // (contract rule 13): once the server classifies its census, a table
    // that stops at its row cap while the totals cover every sampled process
    // is a count. A server that does not classify keeps the earlier warning.
    const notes = [];
    const quiet = discovery.quiet.map(words);
    if (discovery.status === "partial") notes.push("Partial coverage.");
    if (discovery.status === "unavailable") notes.push("Process discovery unavailable.");
    const unlisted = usable && omitted?.count > 0;
    if (discovery.truncated && !discovery.classified) {
      notes.push("Truncated list." + (unlisted ? "" : " Some processes are missing."));
    }
    if (unlisted) {
      (discovery.classified ? quiet : notes).push(number(omitted.count) +
        (omitted.count === 1 ? " process" : " processes") + " not listed: " + totalParts(omitted).join(" · ") + ".");
    } else if (usable && omitted === null && (discovery.truncated || discovery.returned < discovery.sampled)) {
      notes.push("Totals for unlisted processes unavailable.");
    }
    notes.push(...discovery.notes.map(words));
    setText($("processNotice"), notes.join(" "));
    $("processNotice").hidden = !notes.length;
    setText($("processNotes"), quiet.join(" "));
    $("processNotes").hidden = !quiet.length;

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

  // The list names where a session row comes from in a few words; the
  // inspector says what was checked. A row that has only its process tree is
  // an ordinary row, not a warning: some agents never name a session.
  const originWords = { __proto__: null, orca: "Orca", agent_file: "Agent record", process_tree: "Process tree only" };
  function sessionCaption(row) {
    const detail = row.detail;
    const caption = node("small");
    if (row.reported) {
      // The mark repeats the word for the eye only. renderRows fills in the word and the age.
      const { state } = row.reported;
      const [mark] = stateWords[state];
      const label = node("span", "state " + state);
      if (mark) {
        const symbol = node("span", "", mark);
        symbol.setAttribute("aria-hidden", "true");
        label.append(symbol, " ");
      }
      label.append(node("span"));
      caption.append(label, " · ");
    }
    if (!detail) {
      // A server before 0.9.0 lists Orca rows only: as the 0.8.0 page showed them.
      caption.append("Orca · Observe only · " + row.state);
      return caption;
    }
    // A label replaces the generated name, which held the agent and an ID
    // or PID: keep the agent, the directory beside a session name, and the
    // root PID to tell apart rows with the same label.
    const labelled = row.name !== row.generated;
    if (labelled) {
      caption.append(detail.agent || "agent");
      if (detail.labelName && detail.labelDirectory) caption.append(" in ", node("bdi", "", detail.labelDirectory));
      caption.append(" · ");
    }
    const parts = [originWords[detail.origin] || "Other source", row.state];
    if (detail.terminal) parts.push(detail.terminal);
    if (labelled && detail.rootPid) parts.push("PID " + detail.rootPid);
    caption.append(parts.join(" · "));
    return caption;
  }

  // Everything sessionCaption reads, as one string.
  const captionKey = row => (row.reported?.state || "") + "\n" + (!row.detail ? "" : [row.generated, row.detail.origin,
    row.detail.agent, row.detail.terminal, row.detail.rootPid, row.detail.labelName, row.detail.labelDirectory].join("\n"));

  // Sums of a local row over members of which some lack a value are lower
  // bounds (missing counts; partial_baseline for CPU without counts).
  const noBounds = Object.freeze({ cpu: false, memory: false, tasks: false });
  function lowerBounds(row) {
    const detail = row.detail;
    if (!detail || detail.origin === "orca") return noBounds;
    return {
      cpu: detail.missingCpu > 0 || (detail.missingCpu === null && row.codes?.includes("partial_baseline") === true),
      memory: detail.missingMemory > 0, tasks: detail.missingTasks > 0
    };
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
      const session = !row.process && !row.job;
      // Readings change every frame, names and captions rarely: rebuild the
      // button's text only when what it shows changes.
      const shown = row.process ? row.name + "\n" + row.pid + "\n" + processBadge(row) :
        row.name + "\n" + row.id + "\n" + row.state + "\n" + (row.job ? row.archived : captionKey(row));
      if (tr.shown !== shown) {
        tr.shown = shown;
        const button = tr.cells[0].firstChild;
        const title = node("span");
        const caption = session ? sessionCaption(row) : node("small", "", row.process ? "PID " + row.pid :
          (row.archived ? "Job record" : "Controlled") + " · " + row.state);
        const name = node("strong", "", row.name);
        title.append(name, caption);
        if (row.process) {
          const badge = processBadge(row);
          if (badge) title.append(node("small", "ruleLabel", badge));
          button.replaceChildren(title);
          button.title = [row.name, caption.textContent, badge].filter(Boolean).join(" · ");
        } else {
          button.replaceChildren(icon(row.job ? "job" : "terminal"), title);
          // The button's title is its accessible description, read after its
          // text: the ID, as before. A long label is cut in the list: the
          // whole text is in the name's own tooltip, in the accessible name
          // and, on keyboard focus, in the row itself.
          button.title = row.id;
          if (row.name !== row.generated) name.title = row.name;
        }
        tr.stateNode = session && row.reported ? caption.firstChild.lastElementChild : null;
      }
      // A state's age can move with every observation. Its words change in
      // place, so the name keeps its tooltip and a press on the button its target.
      if (tr.stateNode) setText(tr.stateNode, stateText(row.reported));
      // A final reading isn't comparable with current interval rates. A sum
      // over members of which some have no value yet is a lower bound.
      const bounds = session ? lowerBounds(row) : noBounds;
      const cpu = row.metrics.cpu_percent_one_core, memory = row.metrics.memory_bytes;
      tr.cells[1].textContent = row.archived ? "Past" : (bounds.cpu && known(cpu) ? "≥ " : "") + percent(cpu);
      tr.cells[2].textContent = row.archived ? dash : (bounds.memory && known(memory) ? "≥ " : "") + bytes(memory);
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
    renderSources(source, frame && !processes && live.filter !== "jobs");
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
      (!live.paused && successor(frame, visible)) || (live.paused && live.selected ? null : visible[0]);
    if (selected) live.selected = selected.key;
    const empty = !frame ? "No live samples loaded yet." : live.filter === "jobs" ?
      "No controlled jobs in this sample. Jobs launched with wsl-resource run appear here." :
      live.filter === "sessions" ? noSessions(source, discovery) :
      "No sessions or jobs in this sample. Workloads appear here when detected.";
    return renderRows(visible, selected, empty, sameFrame);
  }

  // A session row gets a new key when its root process gets its identity from
  // another source (process tree, agent record, Orca). Keep the selection on
  // that process, not on the first row: the selected row of the previous
  // sample is gone and exactly one new row has its root PID, started when that
  // row's root started (ages and sample times), or before the previous sample
  // when only the new row has an age. Orca rows carry no age: Orca verifies a
  // root only after it has known it for 10 seconds, so a PID reused since the
  // previous sample cannot be one. A local row without an age is not followed.
  function successor(frame, visible) {
    const before = live.frames.at(-2);
    const last = frame === live.frames.at(-1) && before?.rows.get(live.selected);
    const pid = last?.detail?.rootPid;
    if (!pid) return null;
    const found = visible.filter(row => row.detail?.rootPid === pid && !before.rows.has(row.key));
    if (found.length !== 1) return null;
    const [next] = found;
    if (next.age === null) return next.detail.origin === "orca" ? next : null;
    const start = frame.stamp - next.age * 1000;
    const same = last.age === null ? start <= before.stamp + 1000 :
      Math.abs(start - (before.stamp - last.age * 1000)) <= 2000;
    return same ? next : null;
  }

  // The session sources under the status line: one line of sources and
  // states, then neutral notes, then failures not already in the status line.
  let sourcesShown = null;
  function renderSources(source, show) {
    const target = $("sessionSources");
    const info = show ? source?.discovery : null;
    target.hidden = !info;
    if (!info) return;
    const coverage = info.coverage.filter(text => !source.warnings.includes(text));
    const signature = info.signature + "\n" + coverage.join("\n");
    if (sourcesShown === signature) return;
    sourcesShown = signature;
    const line = node("p");
    info.items.forEach((item, i) => line.append(i ? " · " : "", item.failing ? node("span", "failing", item.text) : item.text));
    const parts = [line];
    if (info.notes.length) parts.push(node("p", "quiet", info.notes.map(words).join(" ")));
    if (coverage.length) parts.push(node("p", "failing", coverage.map(words).join(" ")));
    target.replaceChildren(...parts);
  }

  // An empty session list says why: no agent, sources off, or agents that
  // are starting or waiting for Orca (a count, not an alarm).
  function noSessions(source, discovery) {
    const info = source?.discovery;
    if (!info) { // A server before 0.9.0: Orca is the only session source.
      return discovery?.mode === "process" ? "Orca discovery is off in process mode." :
        source && !source.usable ? "No current Orca readings." :
          "No Orca sessions in this sample. Check the CLI connection if you expected one.";
    }
    if (!info.any) return "Every session source is off.";
    if (!info.local && info.orcaAbsent) return "Orca is not installed and the other session sources are off, " +
      "so no sessions are listed.";
    if (source && !source.usable) return "No current session readings. The status line above says why.";
    const { settling, held, hidden } = info;
    // The server's notes, in the box above, state these counts: say them
    // once (sessions contract, section 12, decision 3). The page states them
    // only for a server that sends counts without notes.
    if ((settling || held || hidden) && info.notes.length) {
      return "No sessions to show" + (settling || held ? " yet" : "") + "; the note above says why.";
    }
    const settle = plural(info.settle, "second"), hold = plural(info.hold, "second");
    const parts = [];
    if (settling) parts.push(settling === 1 ? "1 agent is starting; its row appears once it has run for " + settle + "." :
      number(settling) + " agents are starting; their rows appear once each has run for " + settle + ".");
    if (held) parts.push(held === 1 ? "1 new agent is waiting for Orca to report it, for at most " + hold + "." :
      number(held) + " new agents are waiting for Orca to report them, for at most " + hold + ".");
    if (hidden) parts.push(hidden === 1 ? "1 agent has no session ID and is not listed while the process-tree " +
      "source is off." : number(hidden) + " agents have no session ID and are not listed while the process-tree " +
      "source is off.");
    if (parts.length) return parts.join(" ");
    return info.local ? "No agent is running. Agents appear here about " + settle + " after they start." :
      "No Orca sessions in this sample. Check the CLI connection if you expected one.";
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
      add("Threads", (lowerBounds(row).tasks && known(m.tasks) ? "≥ " : "") + number(m.tasks));
      add("Processes", number(m.processes));
      if (row.detail?.rootPid) add("Root PID", identifier(row.detail.rootPid));
      if (row.detail?.terminal) add("Terminal", row.detail.terminal);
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
      paragraphs($("explain"), none);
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
      context.push("Mapping · " + row.state, row.detail ? "Source · " + originPhrase(row.detail) : "Sampled process tree");
      if (row.age !== null) context.push("Running " + duration(row.age));
      const source = live.paused ? live.paused.session : live.session;
      if (source) context.push(source.heading + " " + (source.cached ? "cached · " : "") + time(source.timestamp));
    }
    $("context").textContent = context.join("  /  ");
    if (row.active) {
      const bounds = row.job || row.process ? noBounds : lowerBounds(row);
      chart($("cpuChart"), points, index, "cpu_percent_one_core", "CPU / one core", percent,
        (bounds.cpu ? "Lower bound · " : "") + percent(row.metrics.cpu_percent_machine) + " of machine");
      chart($("memoryChart"), points, index, "memory_bytes", row.job ? "Memory charge" : "Sampled RSS", bytes,
        row.job ? "Cgroup, including cache" : (bounds.memory ? "Lower bound · " : "") + "Shared pages may overlap");
      if (row.process) {
        chart($("readChart"), points, index, "read_bytes_per_second", "Storage read", rate, "");
        chart($("writeChart"), points, index, "write_bytes_per_second", "Storage write", rate, "");
      }
    }
    metrics(row);
    let notes = row.coverage.map(words);
    let quiet = none;
    if (row.process) {
      if (!row.instance) notes.unshift("Unverified instance. Only this sample is shown.");
      else if (frames.some(frame => {
        const prior = frame.discovery?.rows.get(row.pid);
        return prior?.instance && prior.instance !== row.instance;
      })) notes.unshift("The recorded identity changed for this PID. Charts follow only the selected instance.");
      // A process row's notes describe its own readings (a first CPU sample,
      // counters the kernel withholds). Census failures are the section's
      // status and warning, so these stay neutral (contract rule 13).
      // A census the server did not classify (before 0.9.0) keeps its warning.
      if (frames[index]?.discovery?.classified) {
        if (notes.length) quiet = [notes.join(" · ")];
        notes = [];
      }
    } else if (row.detail && row.codes) {
      // Sentences by reason code: what was checked, then each reason; only
      // failures of the monitor are warnings. A row of a server before 0.9.0
      // (no source) keeps the server's sentences, as the 0.8.0 page showed them.
      const source = live.paused ? live.paused.session : live.session;
      ({ quiet, warnings: notes } = sessionNotes(row, source?.discovery?.failures));
    }
    // An older server says nothing about states, so neither does the page.
    if (row.reported !== undefined) quiet = [stateSentence(row.reported), ...quiet];
    paragraphs($("explain"), quiet);
    $("coverage").textContent = notes.join(" · ");
    $("identity").hidden = simulating;
    if (row.process) {
      $("ids").textContent = "PID " + row.pid + " · Instance " + (row.instance || "unknown") +
        ". CPU, RSS and thread count describe this process. The monitor does not sum child processes recursively. " +
        "A recognition rule cannot verify ownership or grant control.";
    } else {
      // A row without a session ID is keyed by its process tree.
      $("ids").textContent = simulating ? "" : (row.job ? "Job " : row.detail && row.detail.origin !== "orca" &&
        row.state !== "verified" ? "Row " : "Session ") + row.id + (row.session ? " · Declared session " + row.session : "");
    }
  }

  // Key each entry by everything it displays. An unchanged list touches no
  // node, and a new event adds one entry instead of rebuilding fifty.
  let eventNodes = new Map();
  function events(items) {
    const shown = items.slice(-50).reverse();
    setText($("eventTitle"), simulating ? "Simulation events" : "Controller events");
    setText($("eventNote"), simulating ? "Illustrative only" :
      items.length > shown.length ? "Latest 50 · Local time" :
        ((live.paused || live).session?.heading || "Orca") + " and jobs · Local time");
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
    sourceHealth("session");
    sourceHealth("gpu");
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

  // Alerts (the frame's key alerts, from 0.10.0). The server decides what is an
  // alert and writes its sentence. The page lists the active and the ended ones
  // and counts the active ones in the tab's title, also while the tab is hidden.
  // An older server sends no such key, and a server with alerts off says so: then
  // there is no list and the title is the plain one. An entry without a usable ID
  // or sentence is left out. An unchanged alert keeps its object, and with it its
  // place on the page.
  const appTitle = "WSL Resource Monitor";
  const alertCap = 64;
  function alertItem(value, active) {
    if (!value || !Number.isSafeInteger(value.id) || value.id < 1 || !validText(value.message)) return null;
    const message = value.message.slice(0, 200).replace(/\p{C}/gu, "").trim();
    if (!message) return null;
    return {
      id: value.id, active, message, waiting: value.rule === "waiting", repeat: Boolean(value.repeat),
      row: ["session", "job"].includes(value.scope) && validText(value.scope_id) ? value.scope + "/" + value.scope_id : null,
      started: validText(value.started_utc) ? value.started_utc : null,
      ended: !active && validText(value.ended_utc) ? value.ended_utc : null
    };
  }
  const alertsOn = value => value?.status === "on";
  function alertSample(value, previous) {
    if (!alertsOn(value)) return null;
    const before = new Map(previous ? [...previous.active, ...previous.recent].map(alert => [alert.id, alert]) : []);
    const seen = new Set();
    const read = (items, active) => list(items).slice(0, alertCap).flatMap(item => {
      const alert = alertItem(item, active);
      if (!alert || seen.has(alert.id)) return [];
      seen.add(alert.id);
      const old = before.get(alert.id);
      return [old && Object.keys(alert).every(key => old[key] === alert[key]) ? old : alert];
    });
    return { run: validText(value.run) && value.run.length <= 128 ? value.run : null,
      active: read(value.active, true), recent: read(value.recent, false) };
  }
  function setAlerts(alerts) {
    live.alerts = alerts;
    const count = alerts?.active.length;
    const title = (count ? "(" + count + ") " : "") + appTitle;
    if (document.title !== title) document.title = title;
  }

  // An event such as "finished" ends at once and has one time.
  function alertTimes({ active, started, ended }) {
    const from = time(started, true);
    if (active) return "Since " + from;
    const to = time(ended, true);
    if (to === dash || to === from) return from;
    const day = text => text.split(" · ")[0];
    return from + " to " + time(ended, day(from) !== day(to));
  }

  // The row an alert is about, if the sample on the page lists it.
  function alertRow(key) {
    const frame = live.paused || live.frames.at(-1);
    const source = live.paused ? live.paused.session : live.session;
    const row = frame?.rows.get(key);
    return row && (row.job || !source || source.usable) ? row : null;
  }
  function openRow(key) {
    if (simulating) mode(false);
    const row = alertRow(key);
    if (!row) return;
    live.filter = row.job ? "jobs" : "sessions";
    live.selected = key;
    updateWorkloads();
    revealed = key;
    revealRow();
  }
  // A notification can be clicked before the tab is visible. Its row is drawn, and scrolled to, once it is.
  let revealed = null;
  function revealRow() {
    if (document.hidden || revealed === null) return;
    rowNodes.get(revealed)?.scrollIntoView?.({ block: "center" });
    revealed = null;
  }

  // The browser's permission to notify belongs to this address with its port.
  // The page asks for it on a click on this one button and nowhere else. The
  // browser's answer is read anew each time, since the user can change it in the
  // browser's settings at any moment.
  const secure = globalThis.isSecureContext === true;
  const canNotify = secure && typeof globalThis.Notification === "function";
  let refused = false; // The browser would not show a notification, although allowed to. It is not tried again before a reload.
  function permission() {
    if (!canNotify) return "unsupported";
    if (refused) return "refused";
    return ["granted", "denied"].includes(Notification.permission) ? Notification.permission : "default";
  }
  const permissionText = {
    default: "Not asked", granted: "Notifications on",
    denied: "Blocked by the browser. Its settings for this address can allow them again.",
    refused: "The browser refused to show a notification. Reload the page to try again.",
    unsupported: "Not supported here: " + (secure ? "this browser offers no notifications." :
      "the page's address is not a secure one.")
  };
  function renderPermission() {
    const state = permission();
    const granted = state === "granted";
    setText($("notifyState"), granted && tab.paused ? "Paused in this tab" : permissionText[state]);
    const button = $("notifyEnable");
    const pause = $("notifyPause");
    setText(pause, (tab.paused ? "Resume" : "Pause") + " notifications");
    pause.hidden = !granted;
    if (granted && document.activeElement === button) pause.focus();
    setText(button, state === "unsupported" ? "Notifications not supported" : "Enable notifications");
    button.hidden = granted;
    button.disabled = state !== "default";
  }
  $("notifyEnable").addEventListener("click", () => {
    if (permission() === "default") Promise.resolve(Notification.requestPermission()).then(health, health);
  });

  // What belongs to this tab: the last alert it has received in a run of the
  // server, and the pause. Kept in the tab's storage, so that a reload neither
  // repeats a notification nor ends the pause.
  const tabKey = "wsl-resource.dashboard.alerts";
  const tab = { run: null, seen: 0, paused: false };
  try {
    const { run, seen, paused } = JSON.parse(sessionStorage.getItem(tabKey));
    if (validText(run) && Number.isSafeInteger(seen) && seen >= 0) Object.assign(tab, { run, seen });
    tab.paused = paused === true;
  } catch {
    // Nothing kept yet, or no storage: the tab starts afresh.
  }
  function keepTab() {
    try {
      sessionStorage.setItem(tabKey, JSON.stringify(tab));
    } catch {
      // Without storage it holds until the page is loaded again.
    }
  }
  const notifying = () => permission() === "granted" && !tab.paused;
  $("notifyPause").addEventListener("click", () => {
    tab.paused = !tab.paused;
    keepTab();
    renderPermission();
  });

  // One notification for each alert that this tab has not received before.
  // Every alert counts as received, also one that raises none: one that arrives
  // while somebody looks at the page, while notifications are paused or not
  // allowed, a repeat, a wait that was over before the page heard of it, or one
  // that began more than a minute before the page was loaded. When that was is
  // read off the server's own clock, as the time of this frame minus the time the
  // page has been open: the browser's wall clock is never compared with the
  // server's. An agent's wait is raised also as a repeat: the notification of the
  // wait before it has been closed, so nothing else would tell of it.
  const loaded = performance.now();
  function notifyNew({ run, active, recent }, data, now) {
    if (run === null) return; // Without a run an ID says nothing.
    if (tab.run !== run) {
      Object.assign(tab, { run, seen: 0 });
      waitingNotes.clear();
    }
    closeEnded(run, data.alerts);
    const fresh = [...active, ...recent].filter(alert => alert.id > tab.seen).sort((a, b) => a.id - b.id);
    if (!fresh.length) return;
    tab.seen = fresh.at(-1).id;
    keepTab();
    if (!notifying() || (!document.hidden && document.hasFocus())) return;
    const age = data.sampling.age_seconds;
    const opened = Date.parse(data.timestamp_utc) + (known(age) ? age * 1000 : 0) - (now - loaded);
    const due = fresh.filter(alert => (alert.waiting ? alert.active : !alert.repeat) &&
      Date.parse(alert.started) >= opened - 60000);
    if (due.length <= 3) {
      for (const alert of due) {
        const tag = run + ":" + alert.id;
        const note = raise(alert.message, tag, alert.waiting, alert.row);
        if (note && alert.waiting) keepNote(tag, note);
      }
    } else {
      raise(due.length + " new alerts. The dashboard lists them.", run + ":" + due.at(-1).id, due.some(alert => alert.waiting), null);
    }
  }
  // It stays on the screen until it is dismissed only if it tells of a waiting agent, alone or among others.
  function raise(body, tag, requireInteraction, row) {
    try {
      const note = new Notification(appTitle, { body, tag, requireInteraction });
      note.onclick = () => {
        window.focus();
        waitingNotes.delete(tag);
        closeNote(note);
        openRow(row);
      };
      return note;
    } catch {
      refused = true;
      return null;
    }
  }

  // A notification that an agent waits would stay on the screen after the agent
  // has its answer. This tab closes the ones it raised itself, found by their
  // tag, once the server lists the alert as ended or in neither list. The server
  // sends at most 64 active alerts, so while it sends that many, one in neither
  // list may have been cut and stays. The server's own entries decide, also those
  // the page cannot show. A failed request, a frame without the block or a new
  // run closes nothing.
  const waitingNotes = new Map();
  function keepNote(tag, note) {
    waitingNotes.set(tag, note);
    if (waitingNotes.size > alertCap) waitingNotes.delete(waitingNotes.keys().next().value);
  }
  function closeEnded(run, { active, recent }) {
    const tags = items => new Set(list(items).filter(item => Number.isSafeInteger(item?.id)).map(item => run + ":" + item.id));
    const going = tags(active), ended = tags(recent);
    const complete = Array.isArray(active) && active.length < alertCap;
    for (const [tag, note] of waitingNotes) {
      if (going.has(tag) || !(complete || ended.has(tag))) continue;
      waitingNotes.delete(tag);
      closeNote(note);
    }
  }
  function closeNote(note) {
    try {
      note.close();
    } catch {
      // It stays until the user dismisses it.
    }
  }

  let alertNodes = new Map();
  function alertNode(alert) {
    const item = node("li", alert.active ? "active" : "");
    // An alert about a session or a job leads to its row.
    const text = node(alert.row ? "button" : "span", "", alert.message);
    if (alert.row) text.addEventListener("click", () => openRow(alert.row));
    item.append(node("time", "", alertTimes(alert)), text);
    return item;
  }
  function renderAlerts() {
    const alerts = live.alerts;
    $("alertPanel").hidden = simulating || !alerts;
    if (simulating || !alerts) return;
    renderPermission();
    const previous = alertNodes;
    alertNodes = new Map();
    for (const [id, items] of [["activeAlerts", alerts.active], ["recentAlerts", alerts.recent]]) {
      const entries = items.map(alert => {
        const item = previous.get(alert) ?? alertNode(alert);
        if (alert.row) item.lastElementChild.disabled = !alertRow(alert.row);
        alertNodes.set(alert, item);
        return item;
      });
      const target = $(id);
      if (entries.length === target.children.length && entries.every((item, i) => target.children[i] === item)) continue;
      const focused = document.activeElement;
      target.replaceChildren(...entries);
      if (focused && document.activeElement !== focused && target.contains(focused)) focused.focus({ preventScroll: true });
    }
    $("noAlerts").hidden = alertNodes.size > 0;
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
  // One paragraph per sentence, rebuilt only when the sentences change.
  function paragraphs(el, items) {
    const text = items.join("\n");
    if (el.shownText === text) return;
    el.shownText = text;
    el.replaceChildren(...items.map(item => node("p", "", item)));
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
    if (!authorized) notes.push(problem(live.state).join(". "));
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
    if (document.hidden) {
      hidePolling();
      return;
    }
    if (viewDirty) {
      viewDirty = false;
      if (simulating) renderSimulation();
      else renderLive();
    }
    if (tests.reportDirty) renderTestReport(tests.status);
    revealRow();
    health();
    pollTests(true);
    showPolling();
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
