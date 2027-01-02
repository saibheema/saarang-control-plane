const view = document.querySelector("#view");
const shortcut = /Mac|iPhone|iPad/.test(navigator.platform) ? "⌘" : "Ctrl+";
document.querySelector("#search").placeholder = "Find jobs  " + shortcut + "K";
const search = document.querySelector("#search");
const error = document.querySelector("#error");
let secret = location.hash.slice(1) || sessionStorage.getItem("session");
if (location.hash) {
  history.replaceState(null, "", location.pathname || "/");
}
let data = {jobs: [], events: []};
let page = "Home";
let selected = null;
let revisionDraft = null;
let tab = "Timeline";
let systemTab = "Health";
let graph = null;
let layout = "Board";
let dashboardFilter = "all";
let dashboardProvider = "all";
let dashboardLimit = 25;
let agentDraft = null;
let agentSavedMessage = "";
let policyDraft = null;
let policySavedMessage = "";
let pending = Promise.resolve();
let polling = false;
const refreshingPR = new Set();
let lastFullSnapshot = 0;
let stopEpoch = 0;
let stopping = false;
let connected = false;
let authenticating = false;
let loaded = false;
const states = {
  queued: "Queued", planning: "Planning", design: "Approve plan",
  approved: "Ready to build", building: "Building", review: "Review candidate",
  draft: "Demo draft", interrupted: "Interrupted", failed: "Failed",
  publish_pending: "Draft queued", publishing: "Creating draft", publication_pending: "Check GitHub",
  blocked: "Needs clarification", rejected: "Rejected", held: "Taken over", complete: "Complete"
};
const lanes = {
  Queued: ["queued", "approved", "publish_pending"], Working: ["planning", "building", "publishing"],
  "Needs you": ["design", "review", "blocked", "failed", "interrupted", "held", "publication_pending"],
  Delivered: ["draft", "complete"], Rejected: ["rejected"]
};
const needsCI = job => ["failed", "missing", "unconfirmed"].includes(job.ci?.status);
const inbox = job => lanes["Needs you"].includes(job.state) || needsCI(job);
const PAGE_ALIASES = {
  home: "Home", dashboard: "Dashboard", inbox: "Inbox", jobs: "Jobs", linear: "Linear",
  agents: "Agents", system: "System", job: "Job", execution: "Execution",
  benchmarks: "Benchmarks", repositories: "Repositories"
};
const LEGACY_SYSTEM_TABS = {health: "Health", spend: "Spend", activity: "Activity"};
const SYSTEM_TABS = ["Health", "Spend", "Activity"];

function normalizeSystemTab(value) {
  const key = String(value || "").toLowerCase();
  return SYSTEM_TABS.find(item => item.toLowerCase() === key) || "Health";
}

function normalizeRoute(destination, initialTab = "Timeline") {
  const key = String(destination || "home").toLowerCase();
  if (Object.prototype.hasOwnProperty.call(LEGACY_SYSTEM_TABS, key)) {
    return {page: "System", tab: LEGACY_SYSTEM_TABS[key]};
  }
  const normalized = PAGE_ALIASES[key] || "Home";
  if (normalized === "System") {
    return {page: "System", tab: normalizeSystemTab(initialTab || systemTab)};
  }
  return {page: normalized, tab: initialTab};
}

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function group(className, ...children) {
  const node = element("div", undefined, className);
  node.append(...children);
  return node;
}

function button(label, click, className) {
  const node = element("button", label, className);
  node.onclick = click;
  return node;
}

function navigate(destination, id, initialTab = "Timeline") {
  const next = normalizeRoute(destination, initialTab);
  if (next.page !== "Job") id = null;
  if (next.page !== page || id !== selected) revisionDraft = null;
  page = next.page;
  if (page === "System") systemTab = normalizeSystemTab(next.tab);
  selected = id;
  graph = null;
  tab = initialTab;
  if (page !== "Jobs" && page !== "Dashboard") search.value = "";
  if (page !== "Agents") { agentDraft = null; agentSavedMessage = ""; policyDraft = null; policySavedMessage = ""; }
  render();
}

function openJob(id, initialTab = "Timeline") {
  navigate("Job", id, initialTab);
}

function eventLabel(event, interrupted = false) {
  const detail = event.detail;
  if (event.kind.startsWith("CI ") && typeof detail?.head === "string") return event.kind + " · " + detail.head.slice(0, 12);
  if (event.kind === "model call" && detail?.role) {
    const role = detail.role[0].toUpperCase() + detail.role.slice(1);
    const stage = detail.phase === "planning" ? "Plan" : "Candidate";
    return stage + " · " + role;
  }
  if (event.kind === "verification check" && detail?.case) {
    const phase = detail.phase === "baseline" ? "Baseline" : "Candidate";
    const status = interrupted ? "Interrupted" : detail.passed === null ? "Started" : detail.passed ? "Passed" : "Failed";
    const build = detail.build ? " · Build " + detail.build : "";
    return phase + " · " + detail.case + " · " + status + build;
  }
  return states[event.kind] || event.kind;
}

function card(job) {
  const recent = ["planning", "building"].includes(job.state) &&
    data.events.find(event => event.job === job.id);
  const node = button("", () => openJob(Number.isSafeInteger(job.id) && job.id > 0 ? job.id : job), "card");
  node.append(element("small", job.linear?.identifier || "Job " + job.id),
              element("strong", job.task),
              group("row", element("span", recent ? eventLabel(recent) : refreshingPR.has(job.id) ? "Checking CI…" :
                    job.ci ? "CI " + job.ci.status :
                    job.pr_status ? job.pr_status + " PR" : states[job.state]),
                    element("small", "Rev " + job.revision, "push")));
  return node;
}

function trim(text) {
  return text.replace(/^[\p{White_Space}\u001c-\u001f]+|[\p{White_Space}\u001c-\u001f]+$/gu, "");
}

function home() {
  if ((data.factory || data.planner_scope) && data.repository) {
    if (view.querySelector(".composer")?.dataset.repository === data.repository) return;
    const title = element("input");
    title.setAttribute("aria-label", "Story title");
    title.placeholder = "Task, story or feature";
    title.maxLength = 250;
    const description = element("textarea");
    description.setAttribute("aria-label", "Acceptance criteria");
    description.placeholder = "Describe the change and acceptance criteria";
    const repository = data.repository;
    const panel = group("panel composer", element("h2", data.repository), title, description);
    panel.dataset.repository = repository;
    const create = button("Create story", async () => {
      if (!trim(title.value) || !trim(description.value)) {
        (trim(title.value) ? description : title).focus();
        return;
      }
      create.disabled = true;
      const epoch = stopEpoch;
      try {
        const fields = {title: trim(title.value), description: trim(description.value)};
        const bytes = new TextEncoder().encode(JSON.stringify([repository, fields]));
        const key = "story:" + Array.from(new Uint8Array(await crypto.subtle.digest("SHA-256", bytes))).join("-");
        if (epoch !== stopEpoch) return;
        const delivery = localStorage.getItem(key) || crypto.randomUUID();
        localStorage.setItem(key, delivery);
        const result = await request("/story", {delivery, repository, ...fields});
        if (result) {
          localStorage.removeItem(key);
          openJob(result.jobs.find(job => job.ticket === "story:" + delivery).id);
        }
      } finally {
        create.disabled = false;
      }
    }, "primary");
    const intake = button(data.linear_writer ? "Create a Linear issue" : "Open Linear", () => {
      navigate("Linear");
      const form = view.querySelector("details");
      if (form && data.linear_writer) form.open = true;
    }, "primary");
    const actions = group("row", create, button("View jobs", () => navigate("Jobs")));
    if (data.linear_configured) actions.append(intake);
    if (data.planner_scope) panel.append(element("small", "Plan this story with the planner CLI. Coding agent · Codex CLI only"));
    panel.append(actions);
    view.replaceChildren(element("h1", "What should Saarang build?"), panel);
    return;
  }
  if (view.querySelector(".composer:not([data-repository])")) return;
  const task = element("textarea");
  const delivery = crypto.randomUUID();
  const execution = element("select");
  execution.setAttribute("aria-label", "Execution");
  execution.append(new Option(data.factory ? "Factory" : "Local", "local"));
  if (data.cloud_enabled) execution.append(new Option("GitHub Actions", "cloud"));
  let submitting = false;
  task.placeholder = "Describe the change you want to make";
  task.setAttribute("aria-label", "Task");
  task.maxLength = 4000;
  const submit = async () => {
    if (submitting) return;
    if (!task.value.trim()) {
      task.focus();
      return;
    }
    submitting = true;
    const result = await request("/file", {task: task.value, ticket: delivery, delivery,
                                           executor: execution.value});
    submitting = false;
    if (result) openJob(result.jobs.find(job => job.ticket === "demo:" + delivery).id);
  };
  task.onkeydown = event => {
    if (event.key === "Enter" && (event.metaKey || event.ctrlKey)) {
      event.preventDefault();
      submit();
    }
  };
  const composer = group("panel composer", task,
    group("row", element("small", "Demo repository · labels.py"), execution,
          button("Create job", submit, "primary push")));
  const sample = button("Use sample task", () => {
    task.value = data.sample;
    task.focus();
  });
  view.replaceChildren(element("h1", "What should Saarang build?"), composer,
    group("row space", sample, element("small", shortcut + "Enter to create")));
}

function jobs() {
  const query = search.value.toLowerCase().trim();
  const matches = data.jobs.filter(job => [job.task, job.id, job.ticket, states[job.state]]
    .some(value => String(value).toLowerCase().includes(query)));
  const list = page === "Inbox" ? matches.filter(inbox) : matches;
  const controls = group("row space", element("h2", list.length + (list.length === 1 ? " job" : " jobs")));
  if (page === "Jobs") {
    for (const option of ["Board", "List"]) {
      const toggle = button(option, () => { layout = option; render(); });
      toggle.setAttribute("aria-pressed", layout === option);
      controls.append(toggle);
    }
  }
  const board = page === "Jobs" && layout === "Board";
  const body = group(board ? "board" : "list");
  if (board) {
    for (const [label, stages] of Object.entries(lanes)) {
      const items = list.filter(job => stages.includes(needsCI(job) ? "failed" : job.state));
      body.append(group("column", element("h2", label + " " + items.length), ...items.map(card)));
    }
  } else if (list.length) {
    body.append(...list.map(card));
  } else {
    body.append(element("p", page === "Inbox" ? "No decisions waiting." : "No matching jobs."));
  }
  view.replaceChildren(controls, body);
}

function execution() {
  const panel = group("execution");
  if (data.planner_error) panel.append(element("p", data.planner_error, "warn"));
  if (!data.jobs.length) panel.append(element("p", "Create a job to see its execution history."));
  for (const job of data.jobs) {
    const events = data.events.filter(event => event.job === job.id && event.revision === job.revision);
    const trace = data.planner_timelines?.[job.id] || [];
    const ends = new Set(trace.filter(entry => entry.id.endsWith(":end")).map(entry => entry.id));
    const running = trace.filter(entry => entry.status === "running" &&
      !ends.has(entry.id.replace(":start", ":end")));
    const terminal = trace.findLast(entry => entry.stage === "delivery" &&
      ["merged", "closed", "approved", "awaiting_review", "changes_requested", "blocked"].includes(entry.status));
    const latest = running.at(-1) || (trace.at(-1)?.stage === "watch" ? terminal : null) || trace.at(-1);
    const current = events[0];
    const node = button("", () => openJob(job.id), "card execution-job");
    node.dataset.job = job.id;
    node.append(group("row", element("strong", "Job " + job.id + " · " + job.task),
                      element("small", "Revision " + job.revision, "push")));
    if (latest) {
      const stage = latest.stage === "delivery" ? latest.status : latest.stage + " · " + latest.status;
      node.append(group("row", element("span", latest.agent + " · " + stage),
                        element("small", ends.size + " of " + trace.filter(e => e.status === "running").length +
                                " started steps finished", "push")));
      node.append(element("small", new Date(latest.timestamp).toLocaleString() +
                          (latest.reason && latest.reason !== "complete" ? " · " + latest.reason : "")));
      const live = running.map(entry => [entry.stage, entry.task_id, entry.attempt].filter(Boolean).join(" · "));
      if (live.length > 1) node.append(element("p", live.join("  /  ")));
    } else {
      const stage = current?.stage || "worker";
      const reason = current?.detail?.error || current?.detail?.question || "";
      node.append(group("row", element("span", stage + " · " + states[job.state]),
                        element("small", "Attempt " + job.attempt, "push")));
      if (current) node.append(element("small", new Date(current.created * 1000).toLocaleString()));
      if (reason) node.append(element("p", reason, "warn"));
    }
    const approved = trace.some(e => e.stage === "approve" && e.status === "passed") ||
      events.some(e => e.kind === "approved");
    const waiting = latest ? latest.status === "waiting" || latest.status === "scheduled" :
      ["design", "review"].includes(job.state);
    const gate = waiting ? "Waiting for you" : approved ? "Approved" : "";
    if (gate) node.append(element("small", gate, waiting ? "warn" : "good"));
    if (data.planner_metrics?.[job.id]?.hawkeye === "waiting") {
      node.append(element("p", "Awaiting independent Hawkeye evidence", "warn"));
    }
    panel.append(node);
  }
  return panel;
}

function timeline(id) {
  const events = data.events.filter(event => id === null || event.job === id);
  // A revoked worker cannot write a final verdict. Follow the job transitions in reverse order.
  const stopped = new Set(data.jobs.filter(job => job.state !== "building").map(job => job.id));
  const finished = new Set();
  const rows = events.map(event => {
    let interrupted = false;
    if (event.kind === "building") stopped.add(event.job);
    if (event.kind === "verification check" && event.detail?.build) {
      const key = JSON.stringify([event.job, event.detail.build, event.detail.phase, event.detail.case]);
      if (event.detail.passed === null) interrupted = stopped.has(event.job) && !finished.has(key);
      else finished.add(key);
    }
    const label = new Date(event.created * 1000).toLocaleTimeString() + "  ·  " +
      (event.job ? "Job " + event.job + "  ·  " : "") + eventLabel(event, interrupted);
    const row = event.job ? button(label, () => openJob(event.job)) : element("p", label, "muted");
    row.dataset.eventId = event.id;
    row.dataset.kind = event.kind;
    if (event.run_id) row.dataset.runId = event.run_id;
    return row;
  });
  const journal = group("timeline", ...rows);
  const planner = data.planner_timelines?.[id];
  if (id === null || (!planner?.length && !data.planner_error)) return journal;
  const history = group("timeline");
  if (data.planner_error) history.append(element("p", data.planner_error));
  if (Array.isArray(planner) && planner.length && planner.every(entry => entry && typeof entry.run_id === "string" && /^[0-9a-f]{64}$/.test(entry.run_id) && entry.run_id === planner[0].run_id && (typeof entry.timestamp === "string" || typeof entry.timestamp === "number"))) {
    history.append(element("h3", "Planner run " + planner[0].run_id.slice(0, 12)));
    for (const entry of [...planner].reverse()) {
      const label = [new Date(entry.timestamp).toLocaleTimeString(), entry.stage, entry.task_id,
                     entry.attempt && "Attempt " + entry.attempt, entry.status].filter(Boolean).join("  ·  ");
      const row = element("p", label);
      if (entry.reason && entry.reason !== "complete") row.title = entry.reason;
      row.dataset.traceId = entry.id;
      row.dataset.runId = entry.run_id;
      history.append(row);
    }
  }
  return group("stack", history, journal);
}

// BEGIN JOB EXPORT
function serializeJobExport(snapshot, jobId) {
  const invalid = () => { throw new Error("Invalid export data"); };
  const integer = value => Number.isSafeInteger(value) && value >= 0;
  const digest = value => typeof value === "string" && /^[0-9a-f]{64}$/.test(value);
  const stages = new Set(["intake", "planner", "approval", "developer", "tester", "delivery", "worker", "runner"]);
  const statuses = new Set(["accepted", "revised", "running", "waiting", "approved", "draft", "complete", "queued", "blocked", "failed", "interrupted", "held", "rejected", "superseded", "passed", "started", "pending", "success", "failure", "cancelled", "skipped", "neutral", "timed_out", "action_required", "stale", "requested", "reconciled", "published", "resumed", "filed", "planning", "building", "review", "design", "model call", "verification check", "Linear import", "on", "off", "pause"]);
  const journalProducerStatuses = new Map([
    ["delivery", new Set(["CI failed","CI missing","CI passed","CI pending","CI requested","branch requested","branch retired locally","draft requested","publication absence confirmed"])],
    ["intake", new Set(["Linear comment absent","Linear comment cancelled","Linear comment confirmed","Linear comment reserved"])],
    ["worker", new Set(["closed PR archived","cloud ended","cloud link corrected","cloud started","cloud work resumed","dispatch","duplicate runs","legacy evidence abandoned","legacy run linked","operator confirmed absent","unrelated candidate","unrelated workflow excluded"])]
  ]);
  const outcomes = new Set(["queued", "planning", "design", "approved", "building", "review", "draft", "interrupted", "failed", "publish_pending", "publishing", "publication_pending", "blocked", "rejected", "held", "complete"]);
  const plannerStages = new Set(["approve", "assess", "browser_diagnostic", "browser_gate", "browser_probe", "build", "check_draft", "check_methods", "check_ui", "clarify", "compose_tests", "compose_ui", "context", "control", "delivery", "dispatch", "draft", "extension", "extensions", "graphify_index", "handoff", "handoff_review", "hawkeye", "implement", "intake_review", "integrate", "measure", "memory_read", "merge_preview", "method_feedback", "model", "preflight", "prepare", "public_evidence", "public_search", "publish", "recall", "recheck", "repo_read", "research", "restore", "review", "review_static", "rewrite", "route_model", "sandbox", "security_scan", "test_acceptance", "test_behavior", "test_browser", "test_design", "test_plan", "test_plan_review", "test_scenarios", "test_wave", "triage", "validate", "watch"]);
  const plannerStatuses = new Set(["running", "passed", "failed", "blocked", "waiting", "scheduled", "skipped", "cancelled", "paused", "resumed", "approved", "approval_continuity", "merged", "closed", "awaiting_review", "changes_requested", "complete"]);
  const plannerDeliveryStatuses = new Set(["branch_intent","build_verified","feedback","followup_filed","followup_queued","learning_proposed","publication_prepared","pull_request_intent","recheck_failed","recheck_passed"]);
  const timestamp = value => typeof value === "string" && /^\d{4}-\d\d-\d\d[ T]\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d(?::?\d\d)?)$/.test(value) && Number.isFinite(Date.parse(value));
  if (!integer(jobId) || !snapshot || !Array.isArray(snapshot.jobs) || !Array.isArray(snapshot.events)) invalid();
  const matches = snapshot.jobs.filter(item => item && item.id === jobId);
  if (matches.length !== 1) invalid();
  const job = matches[0];
  if (!integer(job.revision) || !integer(job.attempt) || !outcomes.has(job.state)) invalid();
  const events = snapshot.events.filter(event => event && event.job === jobId && event.revision === job.revision).slice().sort((a, b) => a.id - b.id);
  if (!events.length || !digest(events[0].run_id)) invalid();
  const runId = events[0].run_id;
  const ids = new Map();
  for (const event of events) {
    if (!integer(event.id) || !integer(event.attempt) || event.run_id !== runId || ids.has(event.id)) invalid();
    if (!stages.has(event.stage) || !(statuses.has(event.status) || journalProducerStatuses.get(event.stage)?.has(event.status))) invalid();
    if (!(typeof event.created === "number" && Number.isFinite(event.created)) && !timestamp(event.created)) invalid();
    ids.set(event.id, event);
  }
  const history = [];
  const groups = new Map();
  for (const event of events) {
    if (event.kind !== "verification check") continue;
    const detail = event.detail;
    if (!detail || detail.revision !== job.revision || detail.attempt !== event.attempt || !integer(detail.build)) invalid();
    const build = ids.get(detail.build);
    if (!build || build.kind !== "building" || build.id >= event.id || build.attempt !== event.attempt) invalid();
    if (!["baseline", "candidate"].includes(detail.phase) || typeof detail.case !== "string" || ![true, false, null].includes(detail.passed)) invalid();
    const key = JSON.stringify([event.attempt, detail.build, detail.phase]);
    if (!groups.has(key)) groups.set(key, new Map());
    const positions = groups.get(key);
    if (!positions.has(detail.case)) positions.set(detail.case, positions.size);
    history.push({position: positions.get(detail.case), attempt: event.attempt, build: detail.build, phase: detail.phase, passed: detail.passed});
  }
  const planned = Array.isArray(job.plan?.expected_checks) ? job.plan.expected_checks : Array.isArray(job.plan?.checks) ? job.plan.checks : [];
  const result = {
    job_id: job.id, revision: job.revision, run_id: runId, outcome: job.state,
    requirements: {job_id: job.id, revision: job.revision},
    events: events.map(event => ({id: event.id, stage: event.stage, status: event.status, created: event.created, attempt: event.attempt})),
    approvals: events.filter(event => (event.kind === "approved" && event.detail?.action === "approve") || (event.kind === "complete" && event.detail?.action === "accept_story")).map(event => ({id: event.id, kind: event.kind, action: event.detail.action})),
    planned_checks: planned.map((_, index) => index), verification_history: history
  };
  const currentBuild = events.findLast(event => event.kind === "building" && event.attempt === job.attempt);
  if (job.evidence && typeof job.evidence === "object" && !Array.isArray(job.evidence)) {
    const evidence = {};
    for (const key of ["candidate", "base", "suite"]) {
      const value = job.evidence[key];
      if (digest(value) || (key === "base" && typeof value === "string" && /^[0-9a-f]{40}$/.test(value))) evidence[key] = value;
    }
    for (const phase of ["before", "after"]) {
      const source = job.evidence[phase];
      if (!source || typeof source !== "object" || Array.isArray(source)) continue;
      const item = {};
      if (Number.isSafeInteger(source.exit)) item.exit = source.exit;
      const checks = source.checks;
      if (checks && typeof checks === "object" && Object.values(checks).every(value => typeof value === "boolean")) {
        // Evidence maps are stored with sorted keys; their order is not the journal's check order.
        const historyPhase = phase === "before" ? "baseline" : "candidate";
        const positions = currentBuild && groups.get(JSON.stringify([job.attempt, currentBuild.id, historyPhase]));
        if (Array.isArray(checks)) {
          item.checks = checks.slice();
        } else if (positions && positions.size) {
          item.checks = Array.from(positions.keys(), name => Object.hasOwn(checks, name) ? checks[name] : null);
          for (const name of Object.keys(checks)) {
            if (!positions.has(name)) item.checks.push(checks[name]);
          }
        } else {
          item.checks = Object.values(checks);
        }
      }
      if (Object.keys(item).length) evidence[phase] = item;
    }
    if (Object.keys(evidence).length) result.evidence = evidence;
  }
  const source = snapshot.planner_timelines?.[job.id];
  if (Array.isArray(source) && typeof job.ticket === "string") {
    const entries = source.filter(entry => entry && entry.request_id === job.ticket && entry.revision === job.revision);
    if (entries.length && digest(entries[0].run_id) && entries.every(entry => entry.run_id === entries[0].run_id && plannerStages.has(entry.stage) && (plannerStatuses.has(entry.status) || (entry.stage === "delivery" && plannerDeliveryStatuses.has(entry.status)) || (entry.stage !== "control" && entry.stage !== "delivery" && entry.status === "stopped")) && (entry.attempt === null || integer(entry.attempt)) && timestamp(entry.timestamp))) {
      const timeline = entries.map(entry => ({stage: entry.stage, status: entry.status, attempt: entry.attempt, timestamp: entry.timestamp}));
      // Date.parse retains the millisecond; compare the remaining fractional digits on ties.
      const submillisecond = value => (/:\d{2}\.(\d+)/.exec(value)?.[1] ?? "").slice(3);
      timeline.sort((a, b) => {
        const milliseconds = Date.parse(a.timestamp) - Date.parse(b.timestamp);
        if (milliseconds) return milliseconds;
        const left = submillisecond(a.timestamp), right = submillisecond(b.timestamp);
        const width = Math.max(left.length, right.length);
        const lhs = left.padEnd(width, "0"), rhs = right.padEnd(width, "0");
        return lhs < rhs ? -1 : lhs > rhs ? 1 : 0;
      });
      result.planner = {run_id: entries[0].run_id, timeline};
    }
  }
  return result;
}
// END JOB EXPORT

function graphRun(job) {
  const current = data.planner_current_runs?.[job.id];
  if (current) {
    return current.ticket === job.ticket && current.revision === job.revision ? current.run : null;
  }
  const planner = data.planner_timelines?.[job.id];
  if (Array.isArray(planner) && planner.length) {
    const run = planner[0]?.run_id;
    return planner.every(entry => entry?.run_id === run &&
      (entry.revision === undefined || entry.revision === job.revision) &&
      (entry.request_id === undefined || entry.request_id === job.ticket)) ? run : null;
  }
  return job.run_id ?? data.events.find(event =>
    event.job === job.id && event.revision === job.revision)?.run_id;
}

function spatialGraph(nodes, edges, selectNode) {
  function svgElement(tag, attributes) {
    const shape = document.createElementNS("http://www.w3.org/2000/svg", tag);
    for (const [name, value] of Object.entries(attributes)) shape.setAttribute(name, value);
    return shape;
  }

  const svg = svgElement("svg", {"data-graph-3d": "", viewBox: "0 0 640 480",
    role: "group", "aria-label": "3D dependency graph"});
  if (typeof svg.createSVGPoint !== "function" || typeof svg.setPointerCapture !== "function") {
    throw new Error("Graph unavailable");
  }
  // Keep the edge endpoints at the node centers and offset the arrowhead to the rim.
  const radius = 38;
  const marker = svgElement("marker", {id: "graph-arrow", refX: radius + 14, refY: 7,
    markerWidth: radius + 14, markerHeight: 14, markerUnits: "userSpaceOnUse", orient: "auto"});
  marker.append(svgElement("path", {d: "M0 0 L12 7 L0 14 Z", fill: "context-stroke"}));
  const defs = svgElement("defs", {});
  defs.append(marker);
  svg.append(defs);

  const points = new Map();
  for (const id of nodes.keys()) {
    const angle = 2 * Math.PI * points.size / nodes.size - Math.PI / 2;
    const shape = svgElement("g", {"data-graph-node": id, role: "button", tabindex: 0,
      "aria-pressed": "false"});
    const circle = svgElement("circle", {r: radius});
    const label = svgElement("text", {"text-anchor": "middle", "dominant-baseline": "central"});
    label.textContent = id;
    shape.append(circle, label);
    shape.onclick = event => { if (!dragged || event.detail === 0) selectNode(id); };
    shape.onkeydown = event => {
      if (event.key === "Enter" || event.key === " ") {
        event.preventDefault();
        selectNode(id);
      }
    };
    points.set(id, {shape, circle, label, x: 212 * Math.cos(angle), y: 150 * Math.sin(angle),
      z: 90 * Math.sin(2 * angle + 0.25)});
  }
  const arrows = [];
  for (const {source, target} of edges) {
    if (!points.has(source) || !points.has(target)) continue;
    const shape = svgElement(source === target ? "path" : "line", {
      "data-graph-source": source, "data-graph-target": target, "marker-end": "url(#graph-arrow)"
    });
    arrows.push({source, target, shape});
    svg.append(shape);
  }
  for (const {shape} of points.values()) svg.append(shape);

  let yaw = 0, pitch = 0, zoom = 1;
  let drag = null, dragged = false;
  function project() {
    const cosYaw = Math.cos(yaw), sinYaw = Math.sin(yaw);
    const cosPitch = Math.cos(pitch), sinPitch = Math.sin(pitch);
    let fit = 1;
    for (const point of points.values()) {
      const side = point.x * cosYaw + point.z * sinYaw;
      const back = point.z * cosYaw - point.x * sinYaw;
      const depth = point.y * sinPitch + back * cosPitch;
      const perspective = 1000 / (1000 - depth);
      point.u = side * perspective;
      point.v = (point.y * cosPitch - back * sinPitch) * perspective;
      point.shape.dataset.graphDepth = depth;
      fit = Math.min(fit, 230 / Math.abs(point.u), 165 / Math.abs(point.v));
    }
    for (const point of points.values()) {
      point.screenX = 320 + point.u * fit * zoom;
      point.screenY = 240 + point.v * fit * zoom;
      point.circle.setAttribute("cx", point.screenX);
      point.circle.setAttribute("cy", point.screenY);
      point.label.setAttribute("x", point.screenX);
      point.label.setAttribute("y", point.screenY);
    }
    for (const {source, target, shape} of arrows) {
      const start = points.get(source), end = points.get(target);
      const x = start.screenX, y = start.screenY;
      if (source === target) {
        shape.setAttribute("d", `M${x} ${y} C${x - 90} ${y - 90} ${x + 90} ${y - 90} ${x} ${y}`);
        continue;
      }
      shape.setAttribute("x1", x);
      shape.setAttribute("y1", y);
      shape.setAttribute("x2", end.screenX);
      shape.setAttribute("y2", end.screenY);
    }
  }

  svg.onpointerdown = event => {
    if (event.button !== 0 || drag) return;
    dragged = false;
    drag = {id: event.pointerId, x: event.clientX, y: event.clientY, yaw, pitch};
    const node = event.target.closest("[data-graph-node]");
    (node || svg).setPointerCapture(event.pointerId);
  };
  svg.onpointermove = event => {
    if (drag?.id !== event.pointerId) return;
    const dx = event.clientX - drag.x, dy = event.clientY - drag.y;
    if (!dragged && Math.hypot(dx, dy) < 4) return;
    dragged = true;
    yaw = drag.yaw + dx * 0.012;
    pitch = drag.pitch + dy * 0.009;
    project();
  };
  svg.onlostpointercapture = event => {
    if (drag?.id === event.pointerId) drag = null;
  };
  const controls = group("row",
    button("Zoom in", () => { zoom = Math.min(1.18, zoom * 1.18); project(); }),
    button("Zoom out", () => { zoom = Math.max(0.5, zoom / 1.18); project(); }),
    button("Reset view", () => {
      drag = null;
      dragged = false;
      yaw = pitch = 0;
      zoom = 1;
      project();
    }));
  project();
  return {
    panel: group("space", controls, svg),
    highlight(id) {
      for (const [key, {shape}] of points) shape.setAttribute("aria-pressed", key === id);
      for (const {source, target, shape} of arrows) {
        if (source === id) shape.dataset.graphHighlight = "outgoing";
        else if (target === id) shape.dataset.graphHighlight = "incoming";
        else shape.removeAttribute("data-graph-highlight");
      }
    }
  };
}

function dependencyGraph(job, refresh = false) {
  const run = graphRun(job);
  const identity = JSON.stringify([job.id, job.revision, run]);
  if (!refresh && graph?.identity === identity) return graph.panel;

  // Keep the open view mounted, but give each request its own generation.
  const panel = graph?.panel ?? group("space");
  panel.dataset.graph = "";
  const inspector = graph?.inspector ?? group("space");
  inspector.dataset.graphInspector = "";
  inspector.replaceChildren();
  const spatial = graph?.spatial ?? false;
  const current = graph = {identity, panel, inspector, spatial};
  const choices = group("row");
  const scene = group("space");
  const links = group("row");
  const status = element("p", "Loading graph…", "muted");
  const listView = button("List view", () => switchView(false));
  const spatialView = button("3D view", () => switchView(true));
  function switchView(showSpatial) {
    if (current !== graph) return;
    current.spatial = showSpatial;
    listView.setAttribute("aria-pressed", !showSpatial);
    spatialView.setAttribute("aria-pressed", showSpatial);
    choices.hidden = showSpatial;
    scene.hidden = !showSpatial;
  }
  switchView(spatial);
  panel.replaceChildren(group("row", listView, spatialView,
    button("Refresh graph", () => {
      if (current === graph) dependencyGraph(job, true);
    })), status, choices, scene, inspector, links);
  const unavailable = () => { status.textContent = "Graph unavailable"; };
  if (!Number.isSafeInteger(job.id) || job.id < 1 || !Number.isSafeInteger(job.revision) ||
      job.revision < 1 || typeof run !== "string" || !/^[0-9a-f]{64}$/.test(run)) {
    unavailable();
    return panel;
  }
  const query = new URLSearchParams({job: job.id, revision: job.revision, run});
  fetch("/planner/graph?" + query, {
    headers: {Authorization: "Bearer " + secret},
    redirect: "error",
    signal: AbortSignal.timeout(15000)
  }).then(response => {
    // Finish reading successful responses before checking which request owns the view.
    if (response.ok) return response.json();
    if (current !== graph || authRejected(response)) return;
    throw new Error();
  }).then(result => {
    if (current !== graph) return;
    if (result?.availability !== "available" || !Array.isArray(result.nodes) ||
        !Array.isArray(result.edges)) return unavailable();
    if (!result.nodes.length) {
      status.textContent = "No dependencies";
      return;
    }
    const nodes = new Map();
    for (const node of result.nodes) {
      if (typeof node?.id !== "string" || !node.id || nodes.has(node.id)) return unavailable();
      nodes.set(node.id, node);
    }
    let renderer;
    function selectNode(id) {
      if (current !== graph) return;
      const node = nodes.get(id);
      renderer?.highlight(id);
      for (const choice of choices.children) {
        choice.setAttribute("aria-pressed", choice.textContent === id);
      }
      inspector.replaceChildren(element("h2", id));
      if (typeof node.file !== "string" || !node.file) {
        inspector.append(" ", element("p", "Reference unavailable"));
      } else {
        const location = typeof node.location === "string" && node.location
          ? "Location · " + node.location : "Location unavailable";
        const symbol = typeof node.symbol === "string" && node.symbol
          ? "Symbol · " + node.symbol : "Symbol unavailable";
        inspector.append(" ", element("p", "File · " + node.file),
                         " ", element("p", location),
                         " ", element("p", symbol));
      }
      links.replaceChildren();
      for (const {source, target} of result.edges) {
        if (!nodes.has(source) || !nodes.has(target)) continue;
        if (source === id) links.append(button("Outgoing " + target, () => selectNode(target)));
        if (target === id) links.append(button("Incoming " + source, () => selectNode(source)));
      }
    }
    for (const id of nodes.keys()) {
      const choice = button(id, () => selectNode(id));
      choice.setAttribute("aria-pressed", "false");
      choices.append(choice);
    }
    status.hidden = true;
    try {
      renderer = spatialGraph(nodes, result.edges, selectNode);
      scene.append(renderer.panel);
    } catch (_) {
      scene.append(element("p", "Graph unavailable"));
    }
  }).catch(() => {
    if (current === graph) unavailable();
  });
  return panel;
}

function detail() {
  const job = selected && typeof selected === "object" ? selected : data.jobs.find(item => item.id === selected);
  if (!job) return navigate("Jobs");
  const prior = view.querySelector("details[open]");
  const editor = view.querySelector("details[data-job]");
  const sameJob = editor?.dataset.job === String(selected);
  const previous = sameJob ? editor.querySelector("textarea") : null;
  const draft = revisionDraft?.task ?? (editor?.open && previous ? previous.value : null);
  const original = revisionDraft?.approval ?? (draft === null ? job.approval : editor.dataset.approval);
  const cursor = previous && [previous.selectionStart, previous.selectionEnd, previous.selectionDirection];
  const editing = previous === document.activeElement;
  const actions = group("row space");
  actions.append(button("Export JSON", () => {
    let exported;
    try {
      exported = serializeJobExport(data, job.id);
    } catch (_) {
      window.alert("Unable to export this job.");
      return;
    }
    const link = element("a");
    link.download = "saarang-job-" + exported.job_id + "-rev-" + exported.revision + ".json";
    link.href = URL.createObjectURL(new Blob([JSON.stringify(exported, null, 2)], {type: "application/json;charset=utf-8"}));
    link.click();
    setTimeout(() => URL.revokeObjectURL(link.href), 1000);
  }));
  const act = (label, action) => {
    const control = button(label, () => request("/act", {
      id: job.id, action, approval: job.approval
    }), action === "approve" ? "primary" : "");
    if (job.state === "review" && action === "approve" && data.mode !== "on") {
      control.disabled = true;
      control.title = "Turn on the runner to create the draft";
    }
    if (action === "refresh_ci" || action === "refresh_pr") control.disabled = refreshingPR.has(job.id);
    actions.append(control);
  };
  if ((job.state === "design" && (!job.story || job.plan?.image)) ||
      (job.state === "review" && !job.linear && !job.story)) {
    act(job.state === "design" ? "Approve plan" : "Create demo draft", "approve");
    act("Reject", "reject");
  }
  if (job.state === "interrupted") act("Resume", "resume");
  if (job.state === "held") act("Hand back", "handback");
  if (["queued", "planning", "approved", "building"].includes(job.state)) act("Interrupt", "interrupt");
  if (["queued", "planning", "approved", "building", "design", "review", "blocked"].includes(job.state)) {
    act("Take over", "takeover");
  }
  if (["failed", "rejected"].includes(job.state) || ((job.linear || job.story) && job.state === "blocked")) act("Retry", "retry");
  if (job.linear && job.state === "review") {
    if (data.publishing_enabled && data.mode === "on") act("Create draft PR", "publish");
    act("Reject", "reject");
  }
  if (job.story && job.state === "review") {
    if (data.mode === "on") act("Accept change", "accept_story");
    act("Reject", "reject");
    act("Replan", "replan");
  }
  if (job.story && job.state === "complete") {
    actions.append(button("Download patch", async () => {
      const result = await request("/story/patch", {id: job.id, approval: job.approval});
      if (!result) return;
      const name = "saarang-" + job.id + "-" + job.plan.commit.slice(0, 12) + ".patch";
      const save = window.webkit?.messageHandlers?.savePatch;
      if (save) {
        save.postMessage({name, patch: result.patch});
        return;
      }
      const link = element("a");
      link.download = name;
      link.href = URL.createObjectURL(new Blob([result.patch], {type: "text/plain;charset=utf-8"}));
      link.click();
      setTimeout(() => URL.revokeObjectURL(link.href), 1000);
    }));
  }
  if (job.state === "publication_pending" && job.draft_sent && data.publishing_enabled) {
    act("Reconcile PR", "reconcile");
  }
  if (job.pr && job.linear && data.publishing_enabled) act("Refresh PR", "refresh_pr");
  if (job.pr && job.linear && job.ci_available && data.publishing_enabled && data.ci_enabled &&
      ["open", "draft"].includes(job.pr_status) && !job.base_changed) act("Check GitHub CI", "refresh_ci");
  if (job.state === "publication_pending" && job.can_continue && data.mode === "on") {
    act("Continue draft", "continue_draft");
  }
  if (job.state === "publication_pending" && !job.branch_sent && !job.draft_sent) {
    act("Return to review", "abandon");
  }
  if (job.state === "publication_pending" && job.branch_sent) {
    const check = element("details");
    check.open = Boolean(prior?.dataset.recovery === String(job.id));
    check.dataset.recovery = String(job.id);
    check.append(element("summary", "Missing branch or draft?"),
      element("p", job.draft_branch + " · " + job.draft_head),
      element("p", "Check GitHub first. Saarang will look for the branch and pull request before allowing another approval."));
    check.append(button("Confirm absence", () => request("/act", {
      id: job.id, action: "confirm_missing", approval: job.approval
    })));
    if (job.can_retire) {
      check.append(element("p", "For a changed issue, changed base or older draft without an App ID, retire this attempt locally and replan. The GitHub branch stays in place."));
      check.append(button("Retire attempt", () => request("/act", {
        id: job.id, action: "retire_branch", approval: job.approval
      })));
    }
    actions.append(check);
  }
  if (job.state === "failed" && job.cloud?.conclusion === "success") {
    act("Start fresh run", "fresh");
  }
  const plan = group("panel", element("h2", job.pr_status ? job.pr_status + " PR" : states[job.state]),
    element("small", "Revision " + job.revision + " · Attempt " + job.attempt));
  if (job.model_limit) plan.append(element("small", job.model_calls + " of " + job.model_limit + " model calls"));
  if (job.plan) {
    plan.append(element("p", job.plan.change || job.plan.question || job.plan.error));
    if (job.plan.commit) {
      plan.append(element("p", job.plan.branch + " · " + job.plan.commit, "muted"),
                  element("p", "Edits · " + job.plan.files.join(", ")),
                  element("p", "Scope · " + job.plan.scope.join(", ")),
                  element("p", "Required checks · " + job.plan.expected_checks.join(", ")),
                  element("p", job.plan.image || "Planning only", "muted"),
                  element("pre", job.plan.test_command));
    }
    for (const check of job.plan.checks || []) plan.append(element("p", check, "muted"));
    if (job.plan.assessment) {
      const review = job.plan.assessment;
      plan.append(element("h3", "Plan review"));
      if (review.critic) plan.append(element("p", "Critic · " + review.critic));
      if (review.judge) plan.append(element("p", "Judge · " + (review.passed ? "Passed" : "Blocked") + " · " + review.judge));
      if (review.error) plan.append(element("p", review.error));
    }
  }
  if (job.linear) {
    if (job.state === "design" || job.state === "review") act("Replan", "replan");
    plan.append(element("p", job.linear.identifier + " · " + job.repository),
                element("p", job.linear.url, "muted"));
    if (job.state === "approved" && !job.plan?.image) {
      plan.append(element("p", "To build, configure SAARANG_TEST_IMAGE and replan this issue."));
      act("Replan", "replan");
    }
    if (job.publication_error) plan.append(element("p", job.publication_error));
    if (job.comment) {
      const summary = element("details");
      summary.dataset.summary = String(job.id);
      summary.open = prior?.dataset.summary === String(job.id) || Boolean(job.comment.id && !job.comment.confirmed);
      summary.append(element("summary", "Linear verification summary"), element("pre", job.comment.body));
      if (job.comment.confirmed) {
        summary.append(element("p", "Posted to " + job.linear.identifier, "good"));
      } else if (job.comment.id && job.comment.status !== "absent") {
        summary.append(element("p", "Awaiting confirmation · " + job.comment.id),
          button("Check comment", () => request("/linear/comment/check", {id: job.id, approval: job.approval})));
        summary.append(element("p", "Verify the comment is absent in Linear before allowing a retry."),
          button("Confirm comment absent", () => request("/linear/comment/absent", {id: job.id, approval: job.approval})));
      } else if (data.linear_comments && data.publishing_enabled) {
        const post = button((job.comment.id ? "Retry post to " : "Post to ") + job.linear.identifier, () =>
          request("/linear/comment", {id: job.id, approval: job.comment.approval}));
        post.disabled = data.mode !== "on" || stopping || !job.comment.approval;
        summary.append(post);
      }
      plan.append(summary);
    }
  }
  if (job.story) {
    plan.append(element("p", job.repository, "muted"));
    if (job.state === "design") {
      act("Replan", "replan");
    }
    if (job.state === "design" && !job.plan?.image) {
      plan.append(element("p", "Configure a verification image and replan this story."));
      act("Reject", "reject");
    }
  }
  if (job.evidence?.critic) {
    plan.append(element("h3", "Candidate review"), element("p", "Critic · " + job.evidence.critic));
    if (job.evidence.review) plan.append(element("p", "Judge · " + (job.evidence.passed ? "Passed" : "Rejected") +
                                             " · " + job.evidence.review));
  } else if (job.evidence?.review) {
    plan.append(element("p", job.evidence.review));
  }
  if (job.evidence?.error) plan.append(element("p", job.evidence.error));
  if (job.pr) plan.append(element("p", job.pr, "good"));
  if (job.pr && data.ci_error) plan.append(element("p", data.ci_error));
  if (job.pr && job.linear && data.ci_enabled && !job.ci_available) {
    plan.append(element("p", "GitHub CI requires the original publishing App ID."));
  }
  if (job.ci || refreshingPR.has(job.id)) {
    plan.append(element("p", "GitHub CI · " + (refreshingPR.has(job.id) ? "Checking…" : job.ci.status)));
    if (!refreshingPR.has(job.id) && job.ci.checked_at) {
      plan.append(element("small", job.ci.head + " · " + new Date(job.ci.checked_at * 1000).toLocaleString()));
      for (const item of job.ci.results) {
        const source = item.app ? "App " + item.app : "Status";
        plan.append(element("p", source + " · " + item.name + " · " + item.result));
      }
      const additional = job.ci.additional;
      if (additional && Object.values(additional).some(Boolean)) {
        plan.append(element("p", "Other checks · " + additional.passed + " passed · " +
                            additional.pending + " pending · " + additional.failed + " failed"));
      }
    }
  }
  if (job.pr_status === "closed") plan.append(element("p", "Import a newer issue revision to start a follow-up."));
  if (job.base_changed) plan.append(element("p", "The base branch moved. Review the draft against the current base before merging."));
  if (job.executor === "cloud") {
    plan.append(element("p", "GitHub Actions"));
    if (job.cloud?.run) {
      plan.append(element("p", "Run " + job.cloud.run + " · " + (job.cloud.conclusion || "Running")));
    }
  }
  plan.append(actions);
  if (!job.linear && ["held", "blocked", "design", "review"].includes(job.state)) {
    const edit = element("details");
    edit.dataset.job = String(job.id);
    edit.dataset.approval = original;
    edit.open = sameJob ? editor.open : draft !== null;
    const revision = element("textarea");
    revision.value = draft ?? job.task;
    revision.setAttribute("aria-label", "Revised task");
    const remember = () => { revisionDraft = {task: revision.value, approval: original}; };
    revision.oninput = remember;
    const submit = button("Submit revision", async () => {
      const submitted = revisionDraft;
      const result = await request("/act", {
        id: job.id, action: "revise", approval: original, task: revision.value.replace(/\r\n/g, "\n")
      });
      if (result && page === "Job" && selected === job.id && revisionDraft === submitted) {
        revisionDraft = null;
        view.replaceChildren();
        render();
      }
    });
    edit.append(element("summary", "Revise task and replan"), revision);
    if (job.story) edit.append(element("p", "Keep the title and acceptance criteria on either side of a blank line."));
    else edit.append(button("Use sample task", () => { revision.value = data.sample; remember(); }));
    edit.append(submit);
    if (original !== job.approval) {
      submit.disabled = true;
      edit.append(element("p", "This job changed. Check the new task before revising."),
        button("Load current task", () => { revisionDraft = null; view.replaceChildren(); render(); }));
    }
    plan.append(edit);
  }
  const tabs = group("row");
  for (const name of ["Checklist", "Timeline", "Diff", "Evidence", "History", "Dependency graph"]) {
    const control = button(name, () => {
      if (name === "Dependency graph" && tab === name) {
        dependencyGraph(job, true);
        return;
      }
      graph = null;
      tab = name;
      render();
    });
    control.setAttribute("aria-pressed", name === tab);
    tabs.append(control);
  }
  const output = group("panel", tabs);
  if (tab === "Checklist") output.append(jobChecklist(job));
  if (tab === "Dependency graph") output.append(dependencyGraph(job));
  if (tab === "Timeline") output.append(timeline(job.id));
  if (tab === "Diff") output.append(element("pre", job.evidence?.diff || "No candidate yet."));
  if (tab === "Evidence") {
    output.append(element("pre", job.evidence ? JSON.stringify(job.evidence, null, 2) : "No evidence yet."));
  }
  if (tab === "History") {
    const history = data.events.filter(item => item.job === job.id);
    output.append(element("pre", JSON.stringify(history, null, 2)));
  }
  view.replaceChildren(element("h1", job.task), group("detail", plan, output));
  if (cursor && draft !== null) {
    const editor = view.querySelector("textarea");
    if (editor) {
      if (editing) editor.focus();
      editor.setSelectionRange(...cursor);
    }
  }
}

function linearPreview() {
  const pendingIds = JSON.stringify([data.pending_creations, data.linear_retries]);
  const existing = view.firstElementChild?.dataset.linear === String(data.linear_configured);
  const panel = existing ? view.firstElementChild : group("panel", element("h2", "Linear issues"));
  const updateNotice = panel.querySelector("[role=status]") || element("p");
  if (existing) {
    const pending = panel.querySelector("[data-pending]");
    if (pending && pending.dataset.pending !== pendingIds) pending.replaceWith(pendingIssues());
    return;
  }
  panel.dataset.linear = String(data.linear_configured);
  view.replaceChildren(panel);
  if (!data.linear_configured) {
    panel.append(element("p", data.factory ? "Configure a Linear team and read key on the factory deployment." :
      "Set LINEAR_TEAM_ID and SAARANG_LINEAR_READ_FILE. On macOS you can use the Saarang Linear Keychain item with account api."));
    return;
  }
  const results = group("timeline");
  updateNotice.setAttribute("role", "status");
  updateNotice.hidden = true;
  panel.append(updateNotice);
  const repository = data.repository;
  async function linearRequest(path, payload) {
    const epoch = stopEpoch;
    const response = await fetch(path, {
      method: "POST", body: JSON.stringify(payload),
      headers: {"Authorization": "Bearer " + secret, "Content-Type": "application/json"},
      signal: AbortSignal.timeout(60000)
    });
    if (epoch !== stopEpoch) throw new Error("Request superseded.");
    if (authRejected(response)) throw new Error("Check the factory access token.");
    const result = await response.json();
    if (epoch !== stopEpoch) throw new Error("Request superseded.");
    if (!response.ok) throw new Error(result.error);
    // Linear may finish after a newer poll. Only the serialized queue can replace the view.
    if (result.snapshot) {
      updateNotice.hidden = true;
      const refreshed = await request("/snapshot", undefined, true);
      if (epoch !== stopEpoch) throw new Error("Request superseded.");
      if (!refreshed) {
        updateNotice.textContent = "Open Jobs to check the Linear update.";
        updateNotice.hidden = false;
        throw new Error(updateNotice.textContent);
      }
    }
    return result;
  }
  const refresh = button("Preview issues", async () => {
    refresh.disabled = true;
    results.replaceChildren(element("p", "Loading issues…"));
    try {
      const result = await linearRequest("/linear/preview", {});
      results.replaceChildren(element("p", result.tickets.length + " eligible issues"));
      for (const ticket of result.tickets) {
        const issue = element("details");
        issue.append(element("summary", ticket.identifier + " · " + ticket.title),
                     element("small", "Updated " + ticket.updated_at),
                     element("p", ticket.description || ""), element("p", ticket.url));
        if (repository) {
          const notice = element("p");
          const submit = button("Import issue", async () => {
            submit.disabled = true;
            notice.textContent = "Checking the current issue…";
            try {
              const epoch = stopEpoch;
              const imported = await linearRequest("/linear/import", {
                id: ticket.id, fingerprint: ticket.fingerprint, repository
              });
              if (epoch !== stopEpoch) {
                notice.textContent = "Issue imported. Open Jobs to view it.";
              } else if (view.contains(issue)) {
                openJob(imported.job);
              }
            } catch (failure) {
              notice.textContent = failure.message;
            } finally {
              submit.disabled = false;
            }
          }, "primary");
          issue.append(submit, notice);
        }
        results.append(issue);
      }
    } catch (failure) {
      results.replaceChildren(element("p", failure.message));
    } finally {
      refresh.disabled = false;
    }
  });
  if (data.intake_enabled) {
    const status = element("p");
    const sync = button("Sync inbox", async () => {
      sync.disabled = true;
      const epoch = stopEpoch;
      status.textContent = "Checking Linear…";
      try {
        const result = await linearRequest("/linear/sync", {});
        if (epoch !== stopEpoch || !view.contains(sync)) return;
        status.textContent = result.synced + " eligible issues synced.";
        render();
      } catch (failure) {
        status.textContent = failure.message;
      } finally {
        sync.disabled = false;
      }
    });
    panel.append(group("row", sync, status));
  }
  panel.append(element("p", "Unstarted issues labeled saarang"),
               element("p", repository || "Set SAARANG_REPOSITORY to owner/repository to enable import."),
               refresh, results);
  function pendingIssues() {
    const list = group("timeline");
    list.dataset.pending = pendingIds;
    const retryable = Object.keys(data.linear_retries || {});
    list.hidden = !data.pending_creations?.length && !retryable.length;
    for (const id of [...(data.pending_creations || []), ...retryable]) {
      const notice = element("p");
      const retry = button("Check issue " + id, async () => {
        const epoch = stopEpoch;
        retry.disabled = true;
        try {
          const result = await linearRequest("/linear/recover", {id});
          if (epoch === stopEpoch && view.contains(panel)) {
            openJob(result.job);
          }
        } catch (failure) {
          notice.textContent = failure.message;
        } finally {
          retry.disabled = false;
        }
      });
      const recovery = element("details");
      recovery.append(element("summary", "Issue missing in Linear?"),
        element("p", "Check this ID in Linear first. Confirming absence checks archived issues too. Submit the original title and criteria again to retry."));
      const confirm = button("Confirm issue absence", async () => {
        const epoch = stopEpoch;
        confirm.disabled = true;
        try {
          const result = await linearRequest("/linear/acknowledge", {id});
          if (epoch === stopEpoch && view.contains(panel)) {
            render();
          }
        } catch (failure) {
          notice.textContent = failure.message;
        } finally {
          confirm.disabled = false;
        }
      });
      recovery.append(confirm);
      list.append(retry, retryable.includes(id) ? element("p", "Absence confirmed. Resubmit the original issue to retry.") : recovery, notice);
    }
    return list;
  }
  panel.prepend(pendingIssues());
  if (data.linear_writer) {
    const form = element("details");
    const title = element("input");
    title.setAttribute("aria-label", "Issue title");
    title.placeholder = "Issue title";
    title.maxLength = 250;
    const description = element("textarea");
    description.setAttribute("aria-label", "Acceptance criteria");
    description.placeholder = "Describe the change and acceptance criteria";
    const status = element("p");
    const create = button("Create Linear issue", async () => {
      // Match Python str.strip() before validation, fingerprinting and submission.
      const fields = {title: trim(title.value), description: trim(description.value)};
      if (!fields.title || !fields.description) {
        status.textContent = "Enter a title and acceptance criteria.";
        return;
      }
      create.disabled = true;
      const epoch = stopEpoch;
      try {
        const requestKey = JSON.stringify([data.linear_team, repository, fields.title, fields.description])
          .replace(/[\u007f-\uffff]/g, char => "\\u" + char.charCodeAt(0).toString(16).padStart(4, "0"));
        const fingerprint = Array.from(new Uint8Array(await crypto.subtle.digest("SHA-256",
          new TextEncoder().encode(requestKey)))).map(byte => byte.toString(16).padStart(2, "0")).join("");
        const retryId = data.linear_retry_ids?.[fingerprint];
        const retries = retryId ? {[retryId]: data.linear_retries[retryId]} : {};
        const bytes = new TextEncoder().encode(JSON.stringify([repository, fields]));
        const key = "linear:" + Array.from(new Uint8Array(await crypto.subtle.digest("SHA-256", bytes))).join("-");
        if (epoch !== stopEpoch) return;
        const id = sessionStorage.getItem(key) || crypto.randomUUID();
        sessionStorage.setItem(key, id);
        const result = await linearRequest("/linear/create", {id, ...fields, retries});
        sessionStorage.removeItem(key);
        if (epoch === stopEpoch && view.contains(form)) {
          openJob(result.job);
        }
      } catch (failure) {
        status.textContent = failure.message;
      } finally {
        create.disabled = false;
      }
    }, "primary");
    form.append(element("summary", "New Linear issue"), title, description, create, status);
    panel.prepend(form);
  }
}

function repositories() {
  const existing = view.querySelector(".settings");
  if (existing) {
    const submit = existing.querySelector("[type=submit]");
    if (existing.dataset.baseline === JSON.stringify(data.settings || {})) {
      existing.dataset.generation = String(data.generation);
    }
    if (submit) submit.disabled = data.mode !== "off" || stopping;
    return;
  }
  const panel = group("panel", element("h2", "Repository connection"));
  const form = element("form", undefined, "settings");
  const values = data.settings || {};
  const fields = {};
  form.dataset.baseline = JSON.stringify(values);
  form.dataset.generation = String(data.generation);
  function field(key, title, example) {
    const input = element("input");
    input.placeholder = example;
    input.value = values[key] ?? (key === "repository" && !data.desktop ? data.repository || "" : "");
    input.autocomplete = "off";
    const label = element("label", title);
    label.append(input);
    fields[key] = input;
    form.append(label);
  }
  field("repository", "GitHub repository", "owner/repository");
  const feedback = element("p");
  fields.repository.oninput = () => { feedback.textContent = ""; };
  const check = button("Check GitHub access", async () => {
    const repository = fields.repository.value;
    check.disabled = true;
    feedback.textContent = "Checking GitHub CLI access…";
    const result = await request("/repository/check", {repository});
    if (repository === fields.repository.value) {
      feedback.textContent = result ? result.repository + " · " + result.branch : "";
    }
    check.disabled = false;
  });
  check.type = "button";
  form.append(group("row", check, feedback));
  if (data.desktop) {
    field("team", "Linear team UUID", "Optional");
    const cloud = element("input");
    cloud.type = "checkbox";
    cloud.checked = values.cloud ?? false;
    const label = element("label", "Enable GitHub Actions for the sample job");
    label.prepend(cloud);
    form.append(label, element("h2", "Repository verification"));
    field("files", "Source paths", "src/client.ts,src/client.test.ts");
    field("protected", "Protected paths", "src/client.test.ts");
    field("command", "Test command", "python3 verify.py");
    field("image", "Docker image ID", "sha256:…");
    field("cases", "Acceptance cases file", "/absolute/path/cases.json");
    const save = element("button", "Save settings", "primary");
    save.type = "submit";
    save.disabled = data.mode !== "off" || stopping;
    const notice = element("p", data.fault || "Save with the runner Off. Reopen Saarang to apply the settings.");
    form.onsubmit = async event => {
      event.preventDefault();
      const settings = {cloud: cloud.checked};
      for (const [key, input] of Object.entries(fields)) settings[key] = input.value;
      save.disabled = true;
      const result = await request("/settings", {settings, generation: Number(form.dataset.generation)});
      if (result) {
        form.dataset.generation = String(result.generation);
        form.dataset.baseline = JSON.stringify(result.settings);
        notice.textContent = "Saved. Quit and reopen Saarang to apply these settings.";
      }
      save.disabled = data.mode !== "off" || stopping;
    };
    form.append(group("row", save, notice));
    if (data.overrides?.length) {
      form.append(element("p", "Launch overrides take precedence over saved settings · " +
        data.overrides.join(", "), "muted"));
    }
  }
  panel.append(form);
  view.replaceChildren(panel);
}

async function downloadAudit(format) {
  try {
    const res = await fetch("/audit/export?format=" + encodeURIComponent(format), {
      headers: {Authorization: "Bearer " + secret}
    });
    if (!res.ok) throw new Error("Audit export failed");
    const blob = await res.blob();
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = "saarang-audit." + format;
    document.body.append(link);
    link.click();
    link.remove();
    URL.revokeObjectURL(url);
  } catch (err) {
    error.hidden = false;
    error.textContent = err.message || "Audit export failed";
  }
}

function jobChecklist(job) {
  const runs = data.runs_dashboard?.runs || [];
  const run = runs.find(r => r.job_id === job.id && r.revision === job.revision)
    || runs.find(r => r.job_id === job.id);
  const section = group("checklist-section");
  section.dataset.jobChecklist = String(job.id);
  if (!run) {
    section.append(element("p", "No checklist data recorded for this job yet.", "muted"));
    return section;
  }
  const cs = run.checklist_summary || {total: 0, passed: 0, failed: 0, pending: 0};
  section.append(group("row",
    element("h3", "Agent Work & Verification Checklist"),
    element("span", cs.passed + "/" + cs.total + " passed" +
      (cs.failed ? " · " + cs.failed + " failed" : "") +
      (cs.pending ? " · " + cs.pending + " pending" : ""),
      "badge " + (cs.failed ? "failed" : cs.passed === cs.total && cs.total > 0 ? "passed" : "waiting"))
  ));

  const stageGrid = group("stage-cards");
  const cfg = data.agent_config || {};
  const stageRoleMap = {
    Planner: "planner", "Plan Review": "planner", Developer: "developer",
    "Code Review": "reviewer", Tester: "tester", Delivery: "developer"
  };
  const matrixAgentOrder = ["Planner", "Plan Review", "Developer", "Code Review", "Tester", "Delivery"];
  for (const st of run.stages || []) {
    const roleKey = stageRoleMap[st.name];
    const roleCfg = cfg[roleKey];
    const cardEl = group("stage-card " + st.status,
      group("row", element("strong", st.name), element("span", st.status, "badge " + st.status + " push")),
      element("small", roleCfg ? roleCfg.provider + " / " + roleCfg.model : (st.elapsed_ms != null ? (st.elapsed_ms / 1000).toFixed(1) + "s" : ""), "muted")
    );
    cardEl.dataset.stage = st.name;
    cardEl.dataset.stageStatus = st.status;
    stageGrid.append(cardEl);
  }
  section.append(stageGrid);

  const matrix = run.checklist_matrix;
  const matrixAgents = Array.isArray(matrix?.agents) ? matrix.agents : [];
  const matrixRows = Array.isArray(matrix?.rows) ? matrix.rows : [];
  const matrixEnabled = matrixAgents.length > 0 && matrixRows.length > 0;

  function matrixCell(cells, agentName) {
    const cell = cells && typeof cells === "object" ? cells[agentName] : null;
    const rawStatus = String(cell?.status || "pending").toLowerCase();
    const status = ["na", "passed", "failed", "running", "waiting", "pending"].includes(rawStatus) ? rawStatus : "pending";
    const comment = String(cell?.comment || "");
    return {status, comment};
  }

  function matrixBadge(status) {
    const badgeText = status === "na" ? "N/A" : status;
    const badgeClass = "badge " + status + (status === "na" ? " status-na" : "");
    return element("span", badgeText, badgeClass);
  }

  function appendMatrixAgentCells(tr, cells) {
    for (const agentName of matrixAgentOrder) {
      const cell = matrixCell(cells, agentName);
      const tdStatus = document.createElement("td");
      tdStatus.append(matrixBadge(cell.status));
      const tdComment = document.createElement("td");
      tdComment.className = "matrix-comment-cell";
      tdComment.append(element("small", cell.comment, "muted"));
      tr.append(tdStatus, tdComment);
    }
  }

  if (matrixEnabled) {
    const matrixWrap = group("checklist-matrix-wrap");
    const matrixTable = document.createElement("table");
    matrixTable.className = "checklist-matrix-table";

    const matrixHead = document.createElement("thead");
    const headRow1 = document.createElement("tr");
    const itemHeader = document.createElement("th");
    itemHeader.textContent = "Item";
    itemHeader.rowSpan = 2;
    itemHeader.className = "sticky-item";
    headRow1.append(itemHeader);
    for (const agentName of matrixAgentOrder) {
      const thGroup = document.createElement("th");
      thGroup.textContent = agentName;
      thGroup.colSpan = 2;
      headRow1.append(thGroup);
    }
    const headRow2 = document.createElement("tr");
    for (const _agentName of matrixAgentOrder) {
      const statusHeader = document.createElement("th");
      statusHeader.textContent = "Status";
      const commentsHeader = document.createElement("th");
      commentsHeader.textContent = "Comments";
      headRow2.append(statusHeader, commentsHeader);
    }
    matrixHead.append(headRow1, headRow2);
    matrixTable.append(matrixHead);

    const matrixBody = document.createElement("tbody");
    for (const parent of matrixRows) {
      const parentId = String(parent?.id || "");
      const parentLabel = String(parent?.label || "");
      const children = Array.isArray(parent?.children) ? parent.children : [];
      const childRows = [];

      const parentTr = document.createElement("tr");
      parentTr.className = "matrix-parent-row";
      parentTr.dataset.matrixParentId = parentId;

      const itemTd = document.createElement("td");
      itemTd.className = "matrix-item-cell matrix-item-parent sticky-item";
      const toggle = document.createElement("button");
      toggle.type = "button";
      toggle.className = "matrix-toggle";
      toggle.setAttribute("aria-expanded", "true");
      toggle.textContent = children.length ? "v" : "-";
      itemTd.append(toggle);
      if (parentId) itemTd.append(element("strong", parentId + " "));
      itemTd.append(element("span", parentLabel));
      parentTr.append(itemTd);
      appendMatrixAgentCells(parentTr, parent?.cells);
      matrixBody.append(parentTr);

      for (const child of children) {
        const childTr = document.createElement("tr");
        childTr.className = "matrix-child-row";
        childTr.dataset.matrixParentId = parentId;

        const childItemTd = document.createElement("td");
        childItemTd.className = "matrix-item-cell matrix-item-child sticky-item";
        childItemTd.append(element("span", "- ", "matrix-child-indent"));
        if (child?.id) childItemTd.append(element("strong", String(child.id) + " "));
        childItemTd.append(element("span", String(child?.label || "")));
        childTr.append(childItemTd);
        appendMatrixAgentCells(childTr, child?.cells);
        matrixBody.append(childTr);
        childRows.push(childTr);
      }

      if (!childRows.length) {
        toggle.disabled = true;
      }
      toggle.onclick = () => {
        const expanded = toggle.getAttribute("aria-expanded") !== "false";
        const nextExpanded = !expanded;
        toggle.setAttribute("aria-expanded", nextExpanded ? "true" : "false");
        toggle.textContent = nextExpanded ? "v" : ">";
        for (const childRow of childRows) childRow.hidden = !nextExpanded;
      };
    }
    matrixTable.append(matrixBody);
    matrixWrap.append(matrixTable);
    section.append(matrixWrap);
  } else {
    const tableWrap = group("table-wrap");
    const table = document.createElement("table");
    table.className = "checklist-table";
    const thead = document.createElement("thead");
    const hrow = document.createElement("tr");
    for (const col of ["ID", "Agent", "Work / Check", "Status", "Details"]) {
      const th = document.createElement("th");
      th.textContent = col;
      hrow.append(th);
    }
    thead.append(hrow);
    table.append(thead);

    const tbody = document.createElement("tbody");
    for (const item of run.checklist || []) {
      const tr = document.createElement("tr");
      tr.dataset.checkId = item.id || "";
      tr.dataset.checkStatus = item.status || "pending";
      const tdId = document.createElement("td");
      tdId.append(element("strong", item.id || "-"));
      const tdRole = document.createElement("td");
      tdRole.append(element("span", item.role || "agent", "badge"));
      const tdLabel = document.createElement("td");
      tdLabel.textContent = item.label || "";
      const tdStatus = document.createElement("td");
      tdStatus.append(element("span", item.status || "pending", "badge " + (item.status || "pending")));
      const tdReason = document.createElement("td");
      tdReason.append(element("small", item.reason || "", "muted"));
      tr.append(tdId, tdRole, tdLabel, tdStatus, tdReason);
      tbody.append(tr);
    }
    table.append(tbody);
    tableWrap.append(table);
    section.append(tableWrap);
  }

  const workSteps = run.agent_work || [];
  if (workSteps.length) {
    const stepsWrap = document.createElement("details");
    stepsWrap.open = true;
    const stepsSummary = document.createElement("summary");
    stepsSummary.textContent = "Agent activity steps (" + workSteps.length + ")";
    stepsWrap.append(stepsSummary);
    const stepList = group("timeline");
    for (const entry of workSteps) {
      stepList.append(element("p",
        (entry.stage || "system") + " · " + (entry.kind || "") + " (" + (entry.status || "") + ")" +
        (entry.timestamp ? " · " + new Date(entry.timestamp).toLocaleString() : "")
      ));
    }
    stepsWrap.append(stepList);
    section.append(stepsWrap);
  }
  return section;
}

function runsDashboard() {
  const payload = data.runs_dashboard || {summary: {total: 0, running: 0, waiting: 0, passed: 0, failed: 0, paused: 0}, runs: []};
  const summary = payload.summary || {total: 0, running: 0, waiting: 0, passed: 0, failed: 0, paused: 0};
  const query = search.value.toLowerCase().trim();
  const perms = new Set(data.principal?.permissions || ["read", "approve_job"]);
  const stats = group("summary-grid",
    group("stat-card", element("small", "Total runs"), element("strong", String(summary.total || 0))),
    group("stat-card", element("small", "Running"), element("strong", String(summary.running || 0))),
    group("stat-card", element("small", "Waiting"), element("strong", String(summary.waiting || 0))),
    group("stat-card", element("small", "Passed"), element("strong", String(summary.passed || 0), "good")),
    group("stat-card", element("small", "Failed"), element("strong", String(summary.failed || 0), "warn")),
    group("stat-card", element("small", "Paused"), element("strong", String(summary.paused || 0)))
  );
  const filters = group("row space");
  for (const [key, label] of [
    ["all", "All"], ["running", "Running"], ["waiting", "Waiting"],
    ["passed", "Passed"], ["failed", "Failed"], ["paused", "Paused"]
  ]) {
    const toggle = button(label, () => { dashboardFilter = key; dashboardLimit = 25; render(); });
    toggle.setAttribute("aria-pressed", dashboardFilter === key);
    filters.append(toggle);
  }
  const provFilter = document.createElement("select");
  provFilter.setAttribute("aria-label", "Filter by provider");
  for (const [val, text] of [["all", "All providers"], ["copilot", "Copilot"], ["codex", "Codex"], ["claude", "Claude"]]) {
    const opt = document.createElement("option");
    opt.value = val;
    opt.textContent = text;
    if (val === dashboardProvider) opt.selected = true;
    provFilter.append(opt);
  }
  provFilter.onchange = () => { dashboardProvider = provFilter.value; dashboardLimit = 25; render(); };
  filters.append(provFilter,
    button("Audit JSON", () => downloadAudit("json"), "push"),
    button("Audit CSV", () => downloadAudit("csv"))
  );
  const filtered = (payload.runs || []).filter(run => {
    if (dashboardFilter !== "all" && run.status !== dashboardFilter) return false;
    if (dashboardProvider !== "all" && !(run.providers || []).includes(dashboardProvider)) return false;
    if (!query) return true;
    return [run.run_id, run.ticket, run.task, run.repository, run.status, ...(run.models || []), ...(run.providers || [])]
      .some(value => String(value || "").toLowerCase().includes(query));
  });
  const visible = filtered.slice(0, dashboardLimit);
  const listWrap = group("execution");
  listWrap.dataset.runsDashboard = "true";

  if (!visible.length) {
    listWrap.append(group("panel", element("p", payload.runs?.length ? "No runs match this filter." : "No runs recorded yet. Create a job from Home to see runs and checklists.")));
  } else {
    const tableWrap = group("table-wrap");
    const table = document.createElement("table");
    table.className = "runs-table";
    const thead = document.createElement("thead");
    const hrow = document.createElement("tr");
    for (const col of ["Run", "Task", "Status", "Stages", "Checklist", "Providers & Models", "Updated", ""]) {
      const th = document.createElement("th");
      th.textContent = col;
      hrow.append(th);
    }
    thead.append(hrow);
    table.append(thead);

    const tbody = document.createElement("tbody");
    for (const run of visible) {
      const tr = document.createElement("tr");
      tr.dataset.runId = run.run_id;
      tr.dataset.runStatus = run.status;
      if (run.job_id) {
        tr.tabIndex = 0;
        tr.setAttribute("role", "button");
        tr.onclick = () => openJob(run.job_id, "Checklist");
        tr.onkeydown = event => {
          if (event.key === "Enter" || event.key === " ") {
            event.preventDefault();
            openJob(run.job_id, "Checklist");
          }
        };
      }

      const tdRun = document.createElement("td");
      tdRun.append(element("strong", run.job_id ? "Job " + run.job_id : run.run_id.slice(0, 8)),
                   document.createElement("br"),
                   element("small", run.ticket + " · r" + run.revision, "muted"));

      const tdTask = document.createElement("td");
      tdTask.append(element("span", run.task || ""));
      if (run.repository) {
        tdTask.append(document.createElement("br"), element("small", run.repository, "muted"));
      }

      const tdStatus = document.createElement("td");
      tdStatus.append(element("span", run.status, "badge " + run.status));

      const tdStages = document.createElement("td");
      const stageStrip = group("stages-strip");
      for (const stage of run.stages || []) {
        const pill = element("span", stage.name + " · " + stage.status, "stage-pill " + stage.status);
        pill.dataset.stage = stage.name;
        pill.dataset.stageStatus = stage.status;
        stageStrip.append(pill);
      }
      tdStages.append(stageStrip);

      const cs = run.checklist_summary || {total: 0, passed: 0, failed: 0, pending: 0};
      const tdCheck = document.createElement("td");
      const checkClass = cs.failed ? "failed" : (cs.passed === cs.total && cs.total > 0 ? "passed" : "waiting");
      tdCheck.append(element("span", cs.passed + "/" + cs.total + " passed", "badge " + checkClass));
      if (cs.failed) {
        tdCheck.append(document.createElement("br"), element("small", cs.failed + " failed", "warn"));
      }

      const tdModels = document.createElement("td");
      tdModels.append(
        element("small", (run.providers || []).join(", ") || "-"),
        document.createElement("br"),
        element("small", (run.models || []).join(", ") || "-", "muted")
      );

      const tdUpdated = document.createElement("td");
      tdUpdated.append(element("small", run.updated_at ? new Date(run.updated_at).toLocaleString() : "-", "muted"));

      const tdAction = document.createElement("td");
      const liveJob = run.job_id ? data.jobs.find(j => j.id === run.job_id) : null;
      if (liveJob && liveJob.state === "design" && liveJob.approval && perms.has("approve_job")) {
        const approveBtn = button("Approve", event => {
          event.stopPropagation();
          request("/act", {id: liveJob.id, action: "approve", approval: liveJob.approval});
        }, "primary");
        tdAction.append(approveBtn);
      } else if (run.job_id) {
        const openBtn = button("Checklist →", event => {
          event.stopPropagation();
          openJob(run.job_id, "Checklist");
        });
        tdAction.append(openBtn);
      }

      tr.append(tdRun, tdTask, tdStatus, tdStages, tdCheck, tdModels, tdUpdated, tdAction);
      tbody.append(tr);
    }
    table.append(tbody);
    tableWrap.append(table);
    listWrap.append(tableWrap);
  }

  if (filtered.length > visible.length) {
    listWrap.append(button("Show more (" + (filtered.length - visible.length) + " remaining)", () => {
      dashboardLimit += 25;
      render();
    }));
  }
  const container = group("execution",
    group("row space",
      element("h2", "Runs dashboard"),
      element("small", "Click any run row to open its Job & Agent Checklist · " + visible.length + " of " + filtered.length + " shown", "push")
    ),
    stats, filters, listWrap
  );
  view.replaceChildren(container);
}

function agentsPage() {
  const catalog = data.provider_catalog || {
    copilot: {label: "GitHub Copilot CLI", models: ["gemini-4-neon", "gemini-4-hydrogen", "claude-sonnet-5.5", "claude-opus-5.5", "gpt-5.6-sol", "auto"],
      default_models: {planner: "gemini-4-neon", developer: "gemini-4-hydrogen", reviewer: "gemini-4-neon", tester: "gemini-4-hydrogen"}},
    codex: {label: "Codex CLI", models: ["gpt-6.1-terra", "gpt-5.4", "o3"],
      default_models: {planner: "gpt-6.1-terra", developer: "gpt-6.1-terra", reviewer: "gpt-6.1-terra", tester: "gpt-6.1-terra"}},
    claude: {label: "Claude Code CLI", models: ["claude-opus-4-6", "claude-sonnet-4-6", "claude-haiku-4-5"],
      default_models: {planner: "claude-opus-4-6", developer: "claude-sonnet-4-6", reviewer: "claude-opus-4-6", tester: "claude-sonnet-4-6"}}
  };
  const current = agentDraft || structuredClone(data.agent_config || {
    planner: {provider: "copilot", model: "gemini-4-neon"},
    developer: {provider: "copilot", model: "gemini-4-hydrogen"},
    reviewer: {provider: "copilot", model: "gemini-4-neon"},
    tester: {provider: "copilot", model: "gemini-4-hydrogen"}
  });
  agentDraft = current;

  const roles = [
    ["planner", "Planner"],
    ["developer", "Developer (Implementer)"],
    ["reviewer", "Reviewer"],
    ["tester", "Tester"]
  ];

  const applyPreset = preset => {
    agentDraft = structuredClone(preset);
    agentSavedMessage = "";
    render();
  };

  const presets = group("row space",
    element("small", "Presets:", "muted"),
    button("Copilot · Gemini Neon + Hydrogen", () => applyPreset({
      planner: {provider: "copilot", model: "gemini-4-neon"},
      developer: {provider: "copilot", model: "gemini-4-hydrogen"},
      reviewer: {provider: "copilot", model: "gemini-4-neon"},
      tester: {provider: "copilot", model: "gemini-4-hydrogen"}
    })),
    button("Codex · GPT-6.1 Terra", () => applyPreset({
      planner: {provider: "codex", model: "gpt-6.1-terra"},
      developer: {provider: "codex", model: "gpt-6.1-terra"},
      reviewer: {provider: "codex", model: "gpt-6.1-terra"},
      tester: {provider: "codex", model: "gpt-6.1-terra"}
    })),
    button("Claude Code · Opus + Sonnet", () => applyPreset({
      planner: {provider: "claude", model: "claude-opus-4-6"},
      developer: {provider: "claude", model: "claude-sonnet-4-6"},
      reviewer: {provider: "claude", model: "claude-opus-4-6"},
      tester: {provider: "claude", model: "claude-sonnet-4-6"}
    }))
  );

  const grid = group("agents-grid");
  for (const [role, title] of roles) {
    const entry = current[role] || {provider: "copilot", model: "gemini-4-neon"};
    const provSelect = document.createElement("select");
    provSelect.setAttribute("aria-label", title + " provider");
    provSelect.dataset.agentProvider = role;
    for (const [key, info] of Object.entries(catalog)) {
      const opt = document.createElement("option");
      opt.value = key;
      opt.textContent = info.label || key;
      if (key === entry.provider) opt.selected = true;
      provSelect.append(opt);
    }

    const modelInput = document.createElement("input");
    modelInput.type = "text";
    modelInput.value = entry.model || "";
    modelInput.setAttribute("aria-label", title + " model");
    modelInput.dataset.agentModel = role;
    const listId = "models-" + role;
    modelInput.setAttribute("list", listId);
    const datalist = document.createElement("datalist");
    datalist.id = listId;
    for (const m of (catalog[entry.provider]?.models || [])) {
      const opt = document.createElement("option");
      opt.value = m;
      datalist.append(opt);
    }

    provSelect.onchange = () => {
      const nextProvider = provSelect.value;
      const defaultModel = catalog[nextProvider]?.default_models?.[role] || (catalog[nextProvider]?.models?.[0] || "");
      current[role] = {provider: nextProvider, model: defaultModel};
      agentSavedMessage = "";
      render();
    };
    modelInput.oninput = () => {
      current[role] = {provider: provSelect.value, model: modelInput.value.trim()};
      agentSavedMessage = "";
    };

    const row = group("agent-row",
      element("strong", title),
      provSelect,
      group("row", modelInput, datalist)
    );
    grid.append(row);
  }

  const saveBtn = button("Save agent configuration", async () => {
    const ok = await request("/agents/config", {agents: current});
    if (ok !== false) {
      agentDraft = null;
      agentSavedMessage = "Saved per-agent provider and model configuration.";
      render();
    }
  }, "primary");

  const preflight = data.provider_preflight || {providers: {}, roles: {}};
  const preflightRow = group("row space", element("small", "Provider preflight:", "muted"));
  for (const [key, info] of Object.entries(preflight.providers || {})) {
    const statusText = info.ready ? "ready" : (!info.allowed ? "blocked by policy" : "CLI missing");
    preflightRow.append(element("span", (info.label || key) + " · " + statusText, "badge " + (info.ready ? "passed" : "failed")));
  }

  const pDraft = policyDraft || structuredClone(data.provider_policy || {
    allowed_providers: ["copilot", "codex", "claude"],
    allowed_models: [],
    require_four_eyes: false,
    max_spend_usd: 0,
    retention_days: 90
  });
  policyDraft = pDraft;

  const allowedChecks = group("row");
  for (const key of ["copilot", "codex", "claude"]) {
    const lbl = document.createElement("label");
    const box = document.createElement("input");
    box.type = "checkbox";
    box.checked = (pDraft.allowed_providers || []).includes(key);
    box.onchange = () => {
      const next = new Set(pDraft.allowed_providers || []);
      if (box.checked) next.add(key); else next.delete(key);
      pDraft.allowed_providers = [...next];
    };
    lbl.append(box, document.createTextNode(" " + (catalog[key]?.label || key)));
    allowedChecks.append(lbl);
  }
  const modelsInput = document.createElement("input");
  modelsInput.type = "text";
  modelsInput.placeholder = "Optional glob allowlist, e.g. gemini-4-*, claude-*";
  modelsInput.value = (pDraft.allowed_models || []).join(", ");
  modelsInput.oninput = () => {
    pDraft.allowed_models = modelsInput.value.split(",").map(s => s.trim()).filter(Boolean);
  };
  const fourEyesBox = document.createElement("input");
  fourEyesBox.type = "checkbox";
  fourEyesBox.checked = Boolean(pDraft.require_four_eyes);
  fourEyesBox.onchange = () => { pDraft.require_four_eyes = fourEyesBox.checked; };
  const fourEyesLabel = document.createElement("label");
  fourEyesLabel.append(fourEyesBox, document.createTextNode(" Require 4-eyes separation of duties (job author cannot self-approve)"));

  const spendInput = document.createElement("input");
  spendInput.type = "number";
  spendInput.min = "0";
  spendInput.step = "0.5";
  spendInput.value = String(pDraft.max_spend_usd || 0);
  spendInput.oninput = () => { pDraft.max_spend_usd = Number(spendInput.value) || 0; };

  const retentionInput = document.createElement("input");
  retentionInput.type = "number";
  retentionInput.min = "1";
  retentionInput.max = "3650";
  retentionInput.value = String(pDraft.retention_days || 90);
  retentionInput.oninput = () => { pDraft.retention_days = parseInt(retentionInput.value, 10) || 90; };

  const savePolicyBtn = button("Save governance policy", async () => {
    const ok = await request("/policy/providers", {policy: pDraft});
    if (ok !== false) {
      policyDraft = null;
      policySavedMessage = "Saved enterprise governance policy.";
      render();
    }
  });

  const panel = group("execution",
    group("panel",
      element("h2", "Agent providers & models"),
      element("p", "Choose which CLI provider (GitHub Copilot, Codex, or Claude Code) and model runs each agent role.", "muted"),
      preflightRow,
      presets,
      grid,
      group("row space", saveBtn, agentSavedMessage ? element("small", agentSavedMessage, "good") : element("small", ""))
    ),
    group("panel settings",
      element("h2", "Enterprise governance policy"),
      element("p", "Enforce org-approved providers, model allowlists, 4-eyes approvals, spend caps, and retention.", "muted"),
      group("row", element("strong", "Allowed providers:"), allowedChecks),
      group("row", element("strong", "Allowed models:"), modelsInput),
      fourEyesLabel,
      group("row", element("strong", "Max USD spend cap (0 = off):"), spendInput, element("strong", "Retention days:"), retentionInput),
      group("row space", savePolicyBtn, policySavedMessage ? element("small", policySavedMessage, "good") : element("small", ""))
    )
  );
  view.replaceChildren(panel);
}

function spend() {
  const usageByJob = new Map();
  for (const event of data.events) {
    const detail = event.detail;
    if (!detail?.usage) continue;
    const calls = Array.isArray(detail.usage) ? detail.usage : [detail.usage, ...(detail.assessment?.usage || [])];
    usageByJob.set(event.job, [...(usageByJob.get(event.job) || []), ...calls]);
  }
  const calls = data.jobs.filter(job => job.model_calls || usageByJob.has(job.id));
  return calls.length ? group("timeline", ...calls.map(job => {
    const usage = usageByJob.get(job.id) || [];
    const total = field => usage.reduce((sum, call) => sum + (call[field] || 0), 0);
    const budget = job.model_limit ? " · " + job.model_calls + " of " + job.model_limit + " model calls reserved · Lifetime" : "";
    return element("p", (job.linear?.identifier || "Job " + job.id) + budget + " · " + total("input_tokens") +
                   " input tokens · " + total("output_tokens") + " output tokens · Unpriced");
  })) : element("p", "No recorded model calls.");
}

function health() {
  const cfg = data.agent_config || {};
  const activeSummary = Object.keys(cfg).length
    ? Object.entries(cfg).map(([role, item]) => role + ": " + item.provider + "/" + item.model).join(" · ")
    : "Coding agent · " + (data.coding_provider || "codex");
  const who = data.principal ? ("Signed in as " + data.principal.subject + " (" + data.principal.role + " via " + data.principal.auth_method + ")") : "";
  const healthPanel = group("timeline",
    ...(who ? [element("p", who)] : []),
    element("p", activeSummary),
    element("p", (data.fault || (data.runner ? "Runner available" : "Runner stopped")) +
      (data.factory ? " · Factory service" : " · Local SQLite · " +
        (data.cloud_enabled ? "GitHub Actions enabled" : "Local fixture"))));
  for (const [role, status] of Object.entries(data.provider_preflight?.roles || {})) {
    healthPanel.append(element("p", role + " preflight (" + status.provider + "/" + status.model + "): " +
      (status.ready ? "ready" : (status.issue || "unavailable")), status.ready ? "good" : "warn"));
  }
  for (const name of data.pending_workers || []) {
    if (!data.acknowledge_workers?.includes(name)) {
      healthPanel.append(element("p", name + " · Waiting for Kubernetes cleanup or the Job deadline."));
      continue;
    }
    healthPanel.append(element("p", name + " · Check the Job and its pods in Kubernetes before confirming absence."));
    healthPanel.append(button("Confirm Job absence", () => request("/worker/acknowledge", {name})));
  }
  return healthPanel;
}

function systemPage() {
  const tabs = group("system-tabs");
  for (const name of SYSTEM_TABS) {
    const control = button(name, () => navigate("system", null, name));
    control.setAttribute("aria-pressed", systemTab === name);
    tabs.append(control);
  }
  const panel = group("panel", element("h2", "System"), tabs);
  if (systemTab === "Spend") panel.append(spend());
  else if (systemTab === "Activity") panel.append(timeline(null));
  else panel.append(health());
  return panel;
}

function render() {
  const status = stopping ? "stopping" : connected ? data.mode : "disconnected";
  window.webkit?.messageHandlers?.status?.postMessage(status);
  if (!loaded) {
    document.querySelector("#status").textContent = "Disconnected";
    return;
  }
  document.querySelector("#title").textContent = page === "Job" ? "Job " + selected : page;
  document.querySelector("#count").textContent = data.jobs.filter(inbox).length || "";
  const linearNav = document.querySelector("#nav-linear");
  if (linearNav) linearNav.hidden = !(data.linear_configured || data.linear_writer);
  document.querySelector("#status").textContent =
    stopping ? "Stopping…" : !connected ? "Disconnected" :
      (data.factory ? "Factory · " : data.repository ? "Runner · " : "Demo · ") +
      (data.mode === "pause" ? "Paused" : data.mode);
  for (const control of document.querySelectorAll("[data-power]")) {
    control.setAttribute("aria-pressed", connected && control.dataset.power === data.mode);
    control.disabled = stopping || ((!connected || data.restart_required) && control.dataset.power !== "off") ||
      (control.dataset.power === "pause" && data.mode === "off");
  }
  for (const control of document.querySelectorAll("nav button")) {
    control.setAttribute("aria-current", control.dataset.page?.toLowerCase() === page.toLowerCase() ? "page" : "false");
  }
  view.className = page === "Home" ? "home" : "";
  if (page === "Home") return home();
  if (page === "Dashboard") return runsDashboard();
  if (page === "Agents") return agentsPage();
  if (page === "Linear") return linearPreview();
  if (page === "System") return view.replaceChildren(systemPage());
  if (page === "Repositories") return repositories();
  if (page === "Job") return detail();
  if (page === "Jobs" || page === "Inbox") return jobs();
  const report = {
    Execution: execution,
    Benchmarks: () => {
      const panel = group("execution");
      const summaries = Object.entries(data.planner_metrics || {});
      if (!summaries.length) panel.append(element("p", data.planner_error || "No planner runs for these jobs."));
      for (const [job, metrics] of summaries) {
        const rate = metrics.success_rate === null ? "Unknown" : Math.round(metrics.success_rate * 100) + "%";
        const card = group("card", element("strong", "Job " + job + " · " + (data.coding_provider || "codex")),
          element("p", metrics.completed + " completed / " + metrics.attempted + " attempted · " +
                  metrics.verified + " independently verified · " + rate),
          element("p", (metrics.elapsed_ms / 1000).toFixed(2) + " s elapsed · " +
                  metrics.interventions + " human interventions · " + metrics.calls + " model calls"),
          element("p", (metrics.input_tokens ?? "Unknown") + " input tokens · " +
                  (metrics.output_tokens ?? "Unknown") + " output tokens · Cost " + (metrics.cost ?? "unknown")),
          element("small", metrics.models.join(" · ")));
        panel.append(card);
      }
      return panel;
    },
    Activity: () => timeline(null),
    Spend: spend,
    Health: health
  };
  view.replaceChildren(group("panel", element("h2", page), report[page]()));
}

function request(route, payload, refresh = false) {
  if (!secret || (route !== "/snapshot" && (!loaded || (!connected && payload?.mode !== "off")))) {
    if (payload?.mode) {
      error.textContent = "Connect to the factory before sending power commands.";
      error.hidden = false;
    }
    return;
  }
  if (payload?.mode === "off") {
    if (stopping) return;
    stopEpoch++;
    polling = false;
    refreshingPR.clear();
    stopping = true;
    render();
    return send(route, payload, stopEpoch);
  }
  if (stopping) return;
  const epoch = stopEpoch;
  const prRefresh = payload?.action === "refresh_ci" || payload?.action === "refresh_pr";
  if (prRefresh) {
    if (refreshingPR.has(payload.id)) return;
    refreshingPR.add(payload.id);
    render();
  }
  if (!payload && polling && !refresh) return;
  if (payload?.mode && payload.mode !== "off") payload.generation = data.generation;
  if (!payload && !refresh) polling = true;
  pending = pending.then(() => epoch === stopEpoch && !stopping ? send(route, payload, epoch) : null).finally(() => {
    if (epoch === stopEpoch && !payload && !refresh) polling = false;
    if (epoch === stopEpoch && prRefresh) {
      refreshingPR.delete(payload.id);
      render();
    }
  });
  return pending;
}

function authRejected(response) {
  if (response.status !== 401 && response.status !== 403) return false;
  stopEpoch++;
  sessionStorage.removeItem("session");
  secret = null;
  data = {jobs: [], events: []};
  lastFullSnapshot = 0;
  pending = Promise.resolve();
  polling = false;
  refreshingPR.clear();
  page = "Home";
  selected = null;
  revisionDraft = null;
  graph = null;
  tab = "Timeline";
  systemTab = "Health";
  search.value = "";
  const linearNav = document.querySelector("#nav-linear");
  if (linearNav) linearNav.hidden = true;
  document.querySelector("#title").textContent = "Home";
  document.querySelector("#count").textContent = "";
  for (const control of document.querySelectorAll("nav button")) {
    control.removeAttribute("aria-current");
  }
  for (const control of document.querySelectorAll("[data-power]")) {
    control.setAttribute("aria-pressed", "false");
  }
  loaded = false;
  connected = false;
  stopping = false;
  error.textContent = "Check the factory access token.";
  error.hidden = false;
  connect();
  return true;
}

async function send(route, payload, epoch) {
  const prRefresh = payload?.action === "refresh_ci" || payload?.action === "refresh_pr";
  if (prRefresh) {
    const job = data.jobs.find(item => item.id === payload.id);
    if (job?.ci) job.ci = {status: "unconfirmed"};
  }
  const headers = {"Authorization": "Bearer " + secret, "Content-Type": "application/json"};
  if (route === "/snapshot" && loaded && connected && data.event_cursor &&
      performance.now() - lastFullSnapshot < 30000) {
    headers["X-Saarang-Cursor"] = data.event_cursor;
  }
  try {
    const response = await fetch(route, {
      method: payload ? "POST" : "GET", headers, body: JSON.stringify(payload),
      signal: AbortSignal.timeout(prRefresh ? 100000 :
                                  payload?.mode === "off" || route === "/linear/comment" ? 60000 : 15000)
    });
    if (epoch !== stopEpoch) return;
    if (authRejected(response)) return;
    const result = await response.json();
    if (epoch !== stopEpoch) return;
    if (!response.ok) throw new Error(result.error);
    if (route === "/snapshot") {
      sessionStorage.setItem("session", secret);
      if (result.events_since) {
        if (result.events_since !== data.event_cursor || result.events_since !== headers["X-Saarang-Cursor"]) {
          throw new Error("Activity changed. Reloading the factory history.");
        }
        result.events = result.events.length ? [...result.events, ...data.events] : data.events;
      } else {
        lastFullSnapshot = performance.now();
      }
    }
    if (route === "/repository/check" || route === "/story/patch") {
      error.hidden = true;
      return result;
    }
    if (payload?.mode === "off") {
      stopping = false;
      const form = view.querySelector(".settings");
      if (form && form.dataset.baseline === JSON.stringify(result.settings)) {
        form.dataset.generation = String(result.generation);
      }
    }
    delete result.events_since;
    const {events: previousEvents, ...previous} = data;
    const {events, ...current} = result;
    const changed = !connected || JSON.stringify(previous) !== JSON.stringify(current) ||
      (previousEvents !== events && JSON.stringify(previousEvents) !== JSON.stringify(events));
    const connectedBefore = connected;
    connected = true;
    loaded = true;
    data = result;
    if (payload || !connectedBefore) error.hidden = true;
    if (changed || payload) render();
    return result;
  } catch (failure) {
    if (epoch !== stopEpoch) return;
    if (payload?.mode === "off") stopping = false;
    error.textContent = failure.message;
    error.hidden = false;
    if (!payload || payload.mode) connected = false;
    render();
    if (prRefresh) await send("/snapshot", undefined, epoch);
  }
}

for (const control of document.querySelectorAll("[data-page]")) {
  control.onclick = () => navigate(control.dataset.page);
}
for (const control of document.querySelectorAll("[data-power]")) {
  control.onclick = () => request("/power", {mode: control.dataset.power});
}
search.oninput = () => navigate("Jobs");
document.onkeydown = event => {
  if (!connected) return;
  if ((event.metaKey || event.ctrlKey) && event.key === "k") {
    event.preventDefault();
    navigate("Jobs");
    search.focus();
  }
};
function connect() {
  document.querySelector("#status").textContent = "Disconnected";
  window.webkit?.messageHandlers?.status?.postMessage("disconnected");
  const form = element("form", undefined, "panel");
  const field = element("input");
  field.type = "password";
  field.required = true;
  field.autocomplete = "current-password";
  field.setAttribute("aria-label", "Factory access token");
  field.placeholder = "Factory access token";
  const submit = element("button", "Connect", "primary");
  submit.type = "submit";
  form.append(element("h2", "Connect to Saarang"), group("row", field, submit));
  view.replaceChildren(form);
  document.querySelector("aside").inert = true;
  document.querySelector("header").inert = true;
  form.onsubmit = async event => {
    event.preventDefault();
    submit.disabled = true;
    authenticating = true;
    secret = field.value.trim();
    // Authentication must be independent of an outstanding poll from the expired session.
    const result = await send("/snapshot", undefined, stopEpoch);
    authenticating = false;
    if (!result) {
      secret = null;
      connect();
      return;
    }
    sessionStorage.setItem("session", secret);
    document.querySelector("aside").inert = false;
    document.querySelector("header").inert = false;
    view.replaceChildren();
    error.hidden = true;
    render();
  };
}
if (secret) request("/snapshot");
else connect();
setInterval(() => { if (secret && !authenticating) request("/snapshot"); }, 750);
