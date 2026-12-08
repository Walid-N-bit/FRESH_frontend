import { api } from "./api.js";
import {
  drawBarChart,
  drawLineChart,
  PALETTE,
  renderLegend,
} from "./charts.js";
import {
  escapeHtml,
  formatBytes,
  formatDuration,
  formatMs,
  formatNumber,
  formatPercent,
  formatTime,
  parseEpoch,
  shortId,
  statusLabel,
  timeAgo,
} from "./format.js";

const state = {
  view: "dashboard",
  clientInfo: null,
  status: null,
  monitoring: null,
  paths: null,
  probeEvents: [],
  experiments: [],
  selectedExperimentId: null,
  results: null,
  resultsLoading: false,
  pollBusy: false,
  lastErrorAt: 0,
  auth: { user: null, mode: "login", dismissed: false },
};

const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => Array.from(root.querySelectorAll(selector));

function setText(id, value) {
  const element = document.getElementById(id);
  if (element) element.textContent = value ?? "—";
}

function setBadge(id, text, kind = "neutral") {
  const element = document.getElementById(id);
  if (!element) return;
  element.className = `badge badge-${kind}`;
  element.textContent = text;
}

function badgeKind(value) {
  switch (String(value || "").toLowerCase()) {
    case "running":
    case "ready":
    case "online":
    case "completed":
    case "synced":
      return "good";
    case "stopping":
    case "starting":
    case "stopped":
    case "configured":
    case "pending":
      return "warn";
    case "failed":
    case "offline":
    case "error":
      return "bad";
    default:
      return "neutral";
  }
}

function toast(message, kind = "info", timeout = 5000) {
  const container = document.getElementById("toast-container");
  if (!container) return;
  const element = document.createElement("div");
  element.className = `toast ${kind}`;
  element.textContent = message;
  container.appendChild(element);
  window.setTimeout(() => {
    element.style.opacity = "0";
    element.style.transition = "opacity .2s";
    window.setTimeout(() => element.remove(), 220);
  }, timeout);
}

function reportError(error, context = "") {
  console.error(context, error);
  const now = Date.now();
  if (now - state.lastErrorAt < 4000) return;
  state.lastErrorAt = now;
  toast(`${context ? `${context}: ` : ""}${error?.message || error}`, "error");
}

function metricCard(label, value, sub = "", small = false) {
  return `<div class="metric">
    <div class="metric-label">${escapeHtml(label)}</div>
    <div class="metric-value${small ? " small" : ""}">${escapeHtml(value)}</div>
    ${sub ? `<div class="metric-sub">${escapeHtml(sub)}</div>` : ""}
  </div>`;
}

function kv(key, value) {
  return `<div class="kv"><div class="kv-key">${escapeHtml(key)}</div><div class="kv-value">${escapeHtml(value ?? "—")}</div></div>`;
}

function emptyRow(cols, message) {
  return `<tr><td colspan="${cols}" class="empty">${escapeHtml(message)}</td></tr>`;
}

// ------------------------------------------------------------------ navigation

function setView(view) {
  state.view = view;
  $$(".tab").forEach((tab) => tab.classList.toggle("is-active", tab.dataset.view === view));
  $$(".view").forEach((section) => {
    section.hidden = section.id !== `view-${view}`;
  });
  const loaders = {
    dashboard: refreshDashboard,
    experiments: refreshExperiments,
    monitoring: refreshMonitoring,
    paths: refreshPaths,
    results: refreshResultsView,
  };
  (loaders[view] || (() => Promise.resolve()))().catch((error) =>
    reportError(error, `Loading ${view}`)
  );
}

function renderTopbar() {
  const client = state.status?.client || state.clientInfo?.client;
  if (!client) return;
  const chip = document.getElementById("client-chip");
  if (chip) {
    chip.textContent = `${client.name || "client"} · ${shortId(client.id, 14)}`;
    chip.title = `${client.name || "client"} (${client.id})`;
  }
  renderAuthChrome();
}

// ------------------------------------------------------------------ auth

function authenticated() {
  return Boolean(state.auth.user);
}

function renderAuthChrome() {
  const userChip = document.getElementById("user-chip");
  const logout = document.getElementById("logout-btn");
  const user = state.auth.user;
  if (userChip) {
    userChip.hidden = !user;
    userChip.textContent = user ? `signed in · ${user.username}` : "";
    userChip.title = user ? `Cloud user ${user.username} (${user.id})` : "";
  }
  if (logout) logout.hidden = !user;

  const gate = document.getElementById("auth-gate");
  if (gate) gate.hidden = Boolean(user) || state.auth.dismissed;
}

function setAuthMode(mode) {
  state.auth.mode = mode;
  $$(".auth-tab").forEach((tab) =>
    tab.classList.toggle("is-active", tab.dataset.authMode === mode)
  );
  const submit = document.getElementById("auth-submit");
  if (submit) submit.textContent = mode === "login" ? "Sign in" : "Create account";
  const password = document.getElementById("auth-password");
  if (password) password.autocomplete = mode === "login" ? "current-password" : "new-password";
  const error = document.getElementById("auth-error");
  if (error) error.textContent = "";
}

async function checkAuth() {
  try {
    state.auth.user = await api.get("/api/auth/me");
  } catch {
    state.auth.user = null;
  }
  renderAuthChrome();
}

async function handleAuthSubmit(event) {
  event.preventDefault();
  const username = document.getElementById("auth-username")?.value.trim();
  const password = document.getElementById("auth-password")?.value;
  const errorElement = document.getElementById("auth-error");
  if (errorElement) errorElement.textContent = "";
  const path = state.auth.mode === "login" ? "/api/auth/login" : "/api/auth/register";
  try {
    const data = await api.post(path, { username, password });
    state.auth.user = data.user;
    state.auth.dismissed = false;
    toast(`Signed in as ${data.user.username}`, "success");
    renderAuthChrome();
    await refreshDashboard().catch(() => {});
  } catch (error) {
    if (errorElement) errorElement.textContent = error.message;
  }
}

async function logout() {
  try {
    await api.post("/api/auth/logout");
  } catch (error) {
    reportError(error, "Signing out");
  }
  state.auth.user = null;
  state.auth.dismissed = false;
  renderAuthChrome();
  toast("Signed out", "info");
}

function openAuthGate() {
  state.auth.dismissed = false;
  renderAuthChrome();
  document.getElementById("auth-username")?.focus();
}

// ------------------------------------------------------------------ dashboard

async function refreshDashboard() {
  const [statusResult, pathsResult, monitoringResult] = await Promise.allSettled([
    api.get("/api/status"),
    api.get("/api/paths"),
    api.get("/api/monitoring?limit=10"),
  ]);
  if (statusResult.status === "fulfilled") {
    state.status = statusResult.value;
    renderTopbar();
  } else {
    reportError(statusResult.reason, "Backend status");
  }
  if (pathsResult.status === "fulfilled") state.paths = pathsResult.value;
  if (monitoringResult.status === "fulfilled") state.monitoring = monitoringResult.value;
  renderDashboard();
}

function renderDashboard() {
  const status = state.status;
  if (!status) return;

  const client = status.client || {};
  setText("dash-client-name", client.name || "—");
  setText("dash-client-id", client.id || "—");
  setBadge("dash-client-badge", "local", "neutral");

  const user = status.user?.username ? status.user : state.auth.user;
  setBadge("dash-user-badge", user ? "signed in" : "anonymous", user ? "good" : "neutral");
  setText("dash-user-name", user ? user.username : "Not signed in");
  setText(
    "dash-user-detail",
    user ? shortId(user.id, 26) : "experiments require sign-in"
  );

  const fresh = status.fresh || {};
  const freshState = fresh.control_ready ? "ready" : fresh.running ? "starting" : "offline";
  setBadge("dash-fresh-badge", freshState, badgeKind(freshState));
  setText(
    "dash-fresh-detail",
    fresh.error
      ? fresh.error
      : fresh.external
        ? "Attached to an existing process"
        : fresh.disabled
          ? "Process supervision disabled"
          : fresh.control_ready
            ? `Control ${fresh.host}:${fresh.port}`
            : fresh.last_error || "Not running"
  );
  setText("dash-fresh-pid", fresh.pid ? `pid ${fresh.pid}` : `control ${fresh.host || "—"}:${fresh.port || "—"}`);

  const cloud = status.cloud || {};
  setBadge("dash-cloud-badge", cloud.connected ? "online" : "offline", badgeKind(cloud.connected ? "online" : "offline"));
  setText("dash-cloud-detail", cloud.connected ? "Connected" : cloud.error || "Unavailable");
  setText(
    "dash-cloud-latency",
    cloud.connected && Number.isFinite(cloud.latency_ms)
      ? `${formatMs(cloud.latency_ms)} · ${cloud.base_url}`
      : cloud.base_url || "—"
  );

  const record = status.experiment;
  const runtime = status.runtime;
  const expState = runtime?.state || record?.status || "idle";
  setBadge("dash-exp-badge", expState, badgeKind(expState));
  setText("dash-exp-name", record?.name || "No active experiment");
  setText(
    "dash-exp-elapsed",
    runtime && runtime.state === "running"
      ? `Elapsed ${formatDuration(runtime.elapsed_s)}`
      : record?.created_at
        ? `Created ${timeAgo(record.created_at)}`
        : "—"
  );

  const upload = status.upload;
  if (upload) {
    const uploadState = upload.pending > 0 ? "pending" : upload.cloud_connected ? "synced" : "offline";
    setBadge("dash-upload-badge", uploadState, badgeKind(uploadState));
    setText("dash-upload-pending", `${formatNumber(upload.pending)} pending`);
    setText(
      "dash-upload-detail",
      upload.last_success_at
        ? `Last sync ${timeAgo(upload.last_success_at)}${upload.consecutive_failures ? ` · ${upload.consecutive_failures} failures` : ""}`
        : upload.last_error || "No uploads yet"
    );
    setText("dash-upload-sync", upload.running ? `every ${formatMs(upload.interval_ms)}` : "uploader stopped");
  } else {
    setBadge("dash-upload-badge", "unknown", "neutral");
    setText("dash-upload-pending", "—");
    setText("dash-upload-detail", "FRESH is not reachable");
    setText("dash-upload-sync", "—");
  }

  renderDashboardExperiment(record, runtime);
  renderDashboardUpload(upload);
  renderDashboardPaths();
  renderDashboardDecisions();
  renderDashboardTransmissions();
}

function renderDashboardExperiment(record, runtime) {
  const container = document.getElementById("dash-experiment-body");
  if (!container) return;
  if (!record) {
    container.innerHTML = `<div class="empty" style="padding:24px 0">No experiment yet. Create one in the Experiments tab.</div>`;
    return;
  }
  const config = record.config || {};
  const heuristic = config.heuristic || {};
  const counters = runtime?.counters || {};
  const progress =
    config.duration_s && runtime
      ? Math.min(100, (Number(runtime.elapsed_s || 0) / Number(config.duration_s)) * 100)
      : null;

  container.innerHTML = `
    <div class="kv-grid">
      ${kv("Experiment", record.name)}
      ${kv("Status", statusLabel(record.status))}
      ${kv("Configuration", shortId(record.experiment_id, 20))}
      ${kv("Payload", formatBytes(config.payload_size_bytes))}
      ${kv("Interval", formatMs(config.generation_interval_ms))}
      ${kv("Deadline", formatMs(config.deadline_ms))}
      ${kv("Duration", config.duration_s ? `${formatNumber(config.duration_s, 1)} s` : "until stopped")}
      ${kv("Heuristic", `M=${heuristic.history_size} · α=${heuristic.ewma_alpha} · drop=${heuristic.drop_threshold}`)}
    </div>
    ${progress !== null ? `<div class="progress"><span style="width:${progress.toFixed(1)}%"></span></div>` : ""}
    <div class="metric-grid">
      ${metricCard("Generated", formatNumber(counters.updates_generated ?? 0), "updates")}
      ${metricCard("Drop", formatNumber(counters.decisions_drop ?? 0), "decisions")}
      ${metricCard("Send", formatNumber(counters.decisions_send ?? 0), "decisions")}
      ${metricCard("Replicate", formatNumber(counters.decisions_replicate ?? 0), "decisions")}
      ${metricCard("Transmissions", formatNumber(counters.transmissions ?? 0), `${formatNumber(counters.transmissions_failed ?? 0)} failed`)}
      ${metricCard("Receptions", formatNumber(counters.receptions ?? 0), "server side")}
      ${metricCard("Transmitted", formatBytes(counters.bytes_transmitted ?? 0), "application payload")}
      ${metricCard("Elapsed", formatDuration(runtime?.elapsed_s ?? 0), runtime?.state || "—")}
    </div>
    ${record.error ? `<div class="banner">${escapeHtml(record.error)}</div>` : ""}
  `;
}

function renderDashboardUpload(upload) {
  const container = document.getElementById("dash-upload-body");
  if (!container) return;
  if (!upload) {
    container.innerHTML = `<div class="empty" style="padding:24px 0">Upload status unavailable while FRESH is offline.</div>`;
    return;
  }
  container.innerHTML = `
    <div class="metric-grid">
      ${metricCard("Pending", formatNumber(upload.pending), "events in outbox")}
      ${metricCard("Uploaded", formatNumber(upload.uploaded), "acknowledged")}
      ${metricCard("Batches", formatNumber(upload.batches_uploaded), `batch ≤ ${formatNumber(upload.batch_size)}`)}
      ${metricCard("Last sync", upload.last_success_at ? timeAgo(upload.last_success_at) : "never", upload.last_success_at ? formatTime(upload.last_success_at) : "—")}
    </div>
    ${upload.last_error ? `<div class="banner">${escapeHtml(upload.last_error)}</div>` : ""}
    <p class="muted small">Events remain in the local SQLite outbox until the cloud acknowledges their persistence. Failed uploads are retried without affecting the experiment.</p>
  `;
}

function mergedPaths() {
  const pathInfos = state.paths?.paths || state.status?.paths || [];
  const measurements = new Map(
    (state.paths?.measurements || []).map((measurement) => [measurement.path_id, measurement])
  );
  return pathInfos.map((path) => ({
    ...path,
    measurement: measurements.get(path.path_id) || null,
  }));
}

function renderDashboardPaths() {
  const body = document.getElementById("dash-paths-body");
  if (!body) return;
  const target = state.clientInfo?.paths?.target;
  if (target) setText("dash-paths-target", `Probe target ${target.host}:${target.port}`);

  const rows = mergedPaths();
  if (!rows.length) {
    body.innerHTML = emptyRow(7, "No paths discovered");
    return;
  }
  body.innerHTML = rows
    .map((path) => {
      const m = path.measurement;
      const available = path.available && m?.available !== false;
      return `<tr>
        <td><span class="mono">${escapeHtml(path.path_id)}</span>${path.server_path_id ? `<div class="muted small mono">server ${escapeHtml(shortId(path.server_path_id, 12))}</div>` : ""}</td>
        <td>${escapeHtml(path.interface || "—")}</td>
        <td class="mono">${escapeHtml(path.source_ip || "default")}</td>
        <td><span class="pill ${available ? "pill-ok" : "pill-error"}">${available ? "available" : "unavailable"}</span></td>
        <td>${m?.ewma_rtt_ms != null ? formatMs(m.ewma_rtt_ms) : "—"}</td>
        <td>${m ? formatPercent(m.success_probability) : "—"}</td>
        <td class="muted small">${m?.last_probe_utc ? timeAgo(m.last_probe_utc) : "never"}</td>
      </tr>`;
    })
    .join("");
}

function renderDashboardDecisions() {
  const body = document.getElementById("dash-decisions-body");
  if (!body) return;
  const decisions = state.monitoring?.decisions || [];
  if (!decisions.length) {
    body.innerHTML = emptyRow(4, "No decisions yet");
    return;
  }
  body.innerHTML = decisions
    .slice(0, 8)
    .map((event) => {
      const payload = event.payload || {};
      const decision = String(payload.decision || "").toUpperCase();
      return `<tr>
        <td class="muted small nowrap">${escapeHtml(formatTime(event.created_at))}</td>
        <td>${pill(decision)}</td>
        <td class="mono small">${escapeHtml(decisionPaths(payload).join(", ") || "—")}</td>
        <td>${formatPercent(decisionProbability(payload))}</td>
      </tr>`;
    })
    .join("");
}

function renderDashboardTransmissions() {
  const body = document.getElementById("dash-transmissions-body");
  if (!body) return;
  const transmissions = state.monitoring?.transmissions || [];
  if (!transmissions.length) {
    body.innerHTML = emptyRow(4, "No transmissions yet");
    return;
  }
  body.innerHTML = transmissions
    .slice(0, 8)
    .map((event) => {
      const payload = event.payload || {};
      const ok = payload.success;
      return `<tr>
        <td class="muted small nowrap">${escapeHtml(formatTime(payload.sent_at_utc || event.created_at))}</td>
        <td class="mono small">${escapeHtml(payload.path_id || "—")}</td>
        <td><span class="pill ${ok ? "pill-ok" : "pill-error"}">${ok ? "delivered" : "failed"}</span></td>
        <td>${formatBytes(payload.payload_size_bytes)}</td>
      </tr>`;
    })
    .join("");
}

function pill(value) {
  const text = String(value || "").toLowerCase();
  const cls = ["send", "replicate", "drop"].includes(text) ? `pill-${text}` : "";
  return `<span class="pill ${cls}">${escapeHtml(value || "—")}</span>`;
}

function decisionPaths(payload) {
  return payload?.selected_path_ids || payload?.selected_paths || [];
}

function decisionProbability(payload) {
  const value = payload?.combined_probability ?? payload?.best_probability;
  return value === undefined ? null : value;
}

// ------------------------------------------------------------------ experiments

async function refreshExperiments() {
  const [statusResult, listResult] = await Promise.allSettled([
    api.get("/api/status"),
    api.get("/api/experiments"),
  ]);
  if (statusResult.status === "fulfilled") {
    state.status = statusResult.value;
    renderTopbar();
  }
  if (listResult.status === "fulfilled") {
    state.experiments = listResult.value.experiments || [];
  } else {
    reportError(listResult.reason, "Experiments");
  }
  renderExperimentList();
  renderExperimentDetail();
}

function renderExperimentList() {
  const body = document.getElementById("experiments-list");
  if (!body) return;
  if (!state.experiments.length) {
    body.innerHTML = emptyRow(6, "No experiments yet. Create one on the left.");
    return;
  }
  body.innerHTML = state.experiments
    .map((record) => {
      const config = record.config || {};
      const runtimeState = record.runtime?.state;
      const liveStatus = runtimeState || record.status;
      const running = ["running", "stopping"].includes(liveStatus);
      const canStart = ["configured", "stopped", "completed", "failed"].includes(record.status);
      return `<tr data-experiment-id="${escapeHtml(record.experiment_id)}">
        <td>
          <strong>${escapeHtml(record.name)}</strong>
          <div class="mono small muted">${escapeHtml(shortId(record.experiment_id, 22))}</div>
        </td>
        <td class="muted small nowrap">${escapeHtml(formatTime(record.created_at, { withDate: true }))}</td>
        <td><span class="pill pill-${escapeHtml(liveStatus)}">${escapeHtml(statusLabel(liveStatus))}</span></td>
        <td>${formatBytes(config.payload_size_bytes)}</td>
        <td>${formatMs(config.deadline_ms)}</td>
        <td>
          <div class="btn-row">
            ${canStart ? `<button class="btn btn-primary btn-small" data-action="start" data-id="${escapeHtml(record.experiment_id)}">Start</button>` : ""}
            ${running ? `<button class="btn btn-danger btn-small" data-action="stop" data-id="${escapeHtml(record.experiment_id)}">Stop</button>` : ""}
            <button class="btn btn-ghost btn-small" data-action="open" data-id="${escapeHtml(record.experiment_id)}">Open</button>
          </div>
        </td>
      </tr>`;
    })
    .join("");
}

function selectedExperiment() {
  return state.experiments.find((record) => record.experiment_id === state.selectedExperimentId) || null;
}

function renderExperimentDetail() {
  const panel = document.getElementById("experiment-detail");
  const body = document.getElementById("experiment-detail-body");
  const record = selectedExperiment();
  if (!panel || !body) return;
  if (!record) {
    panel.hidden = true;
    return;
  }
  panel.hidden = false;
  const config = record.config || {};
  const heuristic = config.heuristic || {};
  const runtime = record.runtime;
  const liveStatus = runtime?.state || record.status;
  const running = ["running", "stopping"].includes(liveStatus);
  const counters = runtime?.counters || {};

  setText("detail-title", `${record.name} · ${statusLabel(liveStatus)}`);
  const start = document.getElementById("detail-start");
  const stop = document.getElementById("detail-stop");
  const del = document.getElementById("detail-delete");
  if (start) start.disabled = running;
  if (stop) stop.disabled = !running;
  if (del) del.disabled = running;

  const progress =
    config.duration_s && runtime
      ? Math.min(100, (Number(runtime.elapsed_s || 0) / Number(config.duration_s)) * 100)
      : null;

  body.innerHTML = `
    ${record.error ? `<div class="banner">${escapeHtml(record.error)}</div>` : ""}
    <div class="kv-grid">
      ${kv("Experiment ID", record.experiment_id)}
      ${kv("Client", record.client_id)}
      ${kv("Status", statusLabel(liveStatus))}
      ${kv("Created", formatTime(record.created_at, { withDate: true }))}
      ${kv("Started", record.started_at ? formatTime(record.started_at, { withDate: true }) : "—")}
      ${kv("Stopped", record.stopped_at ? formatTime(record.stopped_at, { withDate: true }) : "—")}
      ${kv("Payload", formatBytes(config.payload_size_bytes))}
      ${kv("Interval", formatMs(config.generation_interval_ms))}
      ${kv("Deadline", formatMs(config.deadline_ms))}
      ${kv("Duration", config.duration_s ? `${formatNumber(config.duration_s, 1)} s` : "until stopped")}
      ${kv("History M", String(heuristic.history_size ?? "—"))}
      ${kv("EWMA α", String(heuristic.ewma_alpha ?? "—"))}
      ${kv("DROP threshold", String(heuristic.drop_threshold ?? "—"))}
      ${kv("Marginal gain", String(heuristic.marginal_gain_threshold ?? "—"))}
    </div>
    ${progress !== null ? `<div class="progress"><span style="width:${progress.toFixed(1)}%"></span></div>` : ""}
    <div class="metric-grid">
      ${metricCard("Generated", formatNumber(counters.updates_generated ?? 0), "updates")}
      ${metricCard("Drop", formatNumber(counters.decisions_drop ?? 0), "decisions")}
      ${metricCard("Send", formatNumber(counters.decisions_send ?? 0), "decisions")}
      ${metricCard("Replicate", formatNumber(counters.decisions_replicate ?? 0), "decisions")}
      ${metricCard("Transmissions", formatNumber(counters.transmissions ?? 0), `${formatNumber(counters.transmissions_failed ?? 0)} failed`)}
      ${metricCard("Receptions", formatNumber(counters.receptions ?? 0), "server side")}
      ${metricCard("Elapsed", formatDuration(runtime?.elapsed_s ?? 0), runtime?.state || "—")}
      ${metricCard("Transmitted", formatBytes(counters.bytes_transmitted ?? 0), "application payload")}
    </div>
    <p class="muted small">The configuration snapshot above is stored by the local backend and sent to FRESH when the experiment starts.</p>
  `;
}

function openExperiment(experimentId) {
  state.selectedExperimentId = experimentId;
  renderExperimentDetail();
  const panel = document.getElementById("experiment-detail");
  panel?.scrollIntoView({ behavior: "smooth", block: "nearest" });
}

async function startExperiment(experimentId) {
  try {
    await api.post(`/api/experiments/${encodeURIComponent(experimentId)}/start`);
    toast("Experiment started", "success");
    state.selectedExperimentId = experimentId;
    await refreshExperiments();
  } catch (error) {
    if (error.status === 401) openAuthGate();
    reportError(error, "Starting experiment");
  }
}

async function stopExperiment(experimentId) {
  try {
    await api.post(`/api/experiments/${encodeURIComponent(experimentId)}/stop`);
    toast("Experiment stopped", "success");
    await refreshExperiments();
  } catch (error) {
    reportError(error, "Stopping experiment");
  }
}

async function deleteExperiment(experimentId) {
  if (!window.confirm("Delete this experiment's local metadata? Experimental records remain in the outbox/cloud.")) return;
  try {
    await api.del(`/api/experiments/${encodeURIComponent(experimentId)}`);
    if (state.selectedExperimentId === experimentId) state.selectedExperimentId = null;
    toast("Experiment metadata deleted", "success");
    await refreshExperiments();
  } catch (error) {
    reportError(error, "Deleting experiment");
  }
}

async function handleCreateExperiment(event) {
  event.preventDefault();
  const form = event.currentTarget;
  const errorElement = document.getElementById("form-error");
  if (errorElement) errorElement.textContent = "";
  const number = (name) => Number(form.elements[name]?.value);
  const durationRaw = form.elements["duration_s"]?.value;
  const body = {
    name: form.elements["name"].value.trim(),
    payload_size_bytes: number("payload_size_bytes"),
    generation_interval_ms: number("generation_interval_ms"),
    deadline_ms: number("deadline_ms"),
    duration_s: durationRaw ? Number(durationRaw) : null,
    heuristic: {
      history_size: number("history_size"),
      ewma_alpha: number("ewma_alpha"),
      drop_threshold: number("drop_threshold"),
      marginal_gain_threshold: number("marginal_gain_threshold"),
      min_samples: 1,
      delay_model: "exponential",
    },
  };
  try {
    const created = await api.post("/api/experiments", body);
    state.selectedExperimentId = created.experiment_id;
    toast("Experiment configuration created", "success");
    await refreshExperiments();
  } catch (error) {
    if (errorElement) errorElement.textContent = error.message;
    if (error.status === 401) openAuthGate();
    reportError(error, "Creating experiment");
  }
}

function bindExperimentEvents() {
  const form = document.getElementById("experiment-form");
  form?.addEventListener("submit", handleCreateExperiment);

  const list = document.getElementById("experiments-list");
  list?.addEventListener("click", (event) => {
    const actionButton = event.target.closest("[data-action]");
    if (actionButton) {
      event.stopPropagation();
      const { action, id } = actionButton.dataset;
      if (action === "start") startExperiment(id);
      else if (action === "stop") stopExperiment(id);
      else if (action === "open") openExperiment(id);
      return;
    }
    const row = event.target.closest("[data-experiment-id]");
    if (row) openExperiment(row.dataset.experimentId);
  });

  document.getElementById("experiments-refresh")?.addEventListener("click", () =>
    refreshExperiments().catch((error) => reportError(error, "Refreshing experiments"))
  );
  document.getElementById("detail-start")?.addEventListener("click", () => {
    if (state.selectedExperimentId) startExperiment(state.selectedExperimentId);
  });
  document.getElementById("detail-stop")?.addEventListener("click", () => {
    if (state.selectedExperimentId) stopExperiment(state.selectedExperimentId);
  });
  document.getElementById("detail-delete")?.addEventListener("click", () => {
    if (state.selectedExperimentId) deleteExperiment(state.selectedExperimentId);
  });
  document.getElementById("detail-results")?.addEventListener("click", () => {
    if (state.selectedExperimentId) {
      setView("results");
      const select = document.getElementById("results-experiment");
      if (select) select.value = state.selectedExperimentId;
      loadResults(state.selectedExperimentId).catch((error) => reportError(error, "Loading results"));
    }
  });
}

// ------------------------------------------------------------------ monitoring

async function refreshMonitoring() {
  const [statusResult, monitoringResult] = await Promise.allSettled([
    api.get("/api/status"),
    api.get("/api/monitoring?limit=60"),
  ]);
  if (statusResult.status === "fulfilled") {
    state.status = statusResult.value;
    renderTopbar();
  }
  if (monitoringResult.status === "fulfilled") {
    state.monitoring = monitoringResult.value;
  } else {
    reportError(monitoringResult.reason, "Monitoring");
  }
  renderMonitoring();
}

function renderMonitoring() {
  const monitoring = state.monitoring;
  if (!monitoring) return;
  const experiment = monitoring.experiment || {};
  const counters = experiment.counters || {};
  const upload = monitoring.upload || {};

  setText(
    "monitoring-experiment",
    experiment.experiment_id
      ? `${experiment.name || "experiment"} · ${statusLabel(experiment.state)} · ${formatDuration(experiment.elapsed_s)}`
      : "No experiment selected"
  );

  const summary = document.getElementById("monitoring-summary");
  if (summary) {
    summary.innerHTML = [
      metricCard("Generated", formatNumber(counters.updates_generated ?? 0), "updates"),
      metricCard("DROP", formatNumber(counters.decisions_drop ?? 0), "decisions"),
      metricCard("SEND", formatNumber(counters.decisions_send ?? 0), "decisions"),
      metricCard("REPLICATE", formatNumber(counters.decisions_replicate ?? 0), "decisions"),
      metricCard("Transmissions", formatNumber(counters.transmissions ?? 0), `${formatNumber(counters.transmissions_success ?? 0)} successful`),
      metricCard("Errors", formatNumber(counters.transmission_errors ?? 0), "not handed off"),
      metricCard("Receptions", formatNumber(counters.receptions ?? 0), "server side"),
      metricCard("Outbox", formatNumber(upload.pending ?? 0), "pending upload"),
    ].join("");
  }

  renderMonitoringDecisions(monitoring.decisions || []);
  renderMonitoringTransmissions(monitoring.transmissions || []);
  renderMonitoringErrors(monitoring.transmission_errors || []);
  renderMonitoringReceptions(monitoring.receptions || []);
  renderMonitoringProbes(monitoring.probes || []);
}

function renderMonitoringDecisions(events) {
  const body = document.getElementById("monitoring-decisions");
  if (!body) return;
  if (!events.length) {
    body.innerHTML = emptyRow(6, "No decisions yet");
    return;
  }
  body.innerHTML = events
    .map((event) => {
      const p = event.payload || {};
      return `<tr>
        <td class="muted small nowrap">${escapeHtml(formatTime(event.created_at))}</td>
        <td class="mono small">${escapeHtml(shortId(p.update_id, 16))}</td>
        <td>${pill(p.decision)}</td>
        <td class="mono small">${escapeHtml(decisionPaths(p).join(", ") || "—")}</td>
        <td>${formatPercent(decisionProbability(p))}</td>
        <td class="muted small"><span class="truncate" title="${escapeHtml(p.reason || "")}">${escapeHtml(p.reason || "—")}</span></td>
      </tr>`;
    })
    .join("");
}

function renderMonitoringTransmissions(events) {
  const body = document.getElementById("monitoring-transmissions");
  if (!body) return;
  if (!events.length) {
    body.innerHTML = emptyRow(6, "No transmissions yet");
    return;
  }
  body.innerHTML = events
    .map((event) => {
      const p = event.payload || {};
      return `<tr>
        <td class="muted small nowrap">${escapeHtml(formatTime(p.sent_at_utc || event.created_at))}</td>
        <td class="mono small">${escapeHtml(p.path_id || "—")}</td>
        <td class="mono small">${escapeHtml(shortId(p.update_id, 16))}</td>
        <td>${escapeHtml(p.http_status ?? "—")}</td>
        <td><span class="pill ${p.success ? "pill-ok" : "pill-error"}">${p.success ? "success" : "failed"}</span></td>
        <td>${formatMs(p.duration_ms)}</td>
      </tr>`;
    })
    .join("");
}

function renderMonitoringErrors(events) {
  const body = document.getElementById("monitoring-errors");
  if (!body) return;
  if (!events.length) {
    body.innerHTML = emptyRow(4, "No transmission errors");
    return;
  }
  body.innerHTML = events
    .map((event) => {
      const p = event.payload || {};
      return `<tr>
        <td class="muted small nowrap">${escapeHtml(formatTime(event.created_at))}</td>
        <td class="mono small">${escapeHtml(p.path_id || "—")}</td>
        <td class="mono small">${escapeHtml(shortId(p.update_id, 16))}</td>
        <td class="small"><span class="truncate" title="${escapeHtml(p.error || "")}">${escapeHtml(p.error || "—")}</span></td>
      </tr>`;
    })
    .join("");
}

function renderMonitoringReceptions(events) {
  const body = document.getElementById("monitoring-receptions");
  if (!body) return;
  if (!events.length) {
    body.innerHTML = emptyRow(5, "No server receptions yet");
    return;
  }
  body.innerHTML = events
    .map((event) => {
      const p = event.payload || {};
      const server = p.server || {};
      return `<tr>
        <td class="muted small nowrap">${escapeHtml(formatTime(p.client_sent_at_utc || event.created_at))}</td>
        <td class="mono small">${escapeHtml(p.path_id || "—")}</td>
        <td class="mono small">${escapeHtml(shortId(p.update_id, 16))}</td>
        <td class="muted small nowrap">${escapeHtml(formatTime(server.server_receive_ts_utc))}</td>
        <td>${formatBytes(p.payload_size_bytes ?? server.payload_size_bytes)}</td>
      </tr>`;
    })
    .join("");
}

function renderMonitoringProbes(events) {
  const body = document.getElementById("monitoring-probes");
  if (!body) return;
  if (!events.length) {
    body.innerHTML = emptyRow(7, "No probes yet");
    return;
  }
  body.innerHTML = events
    .map((event) => {
      const p = event.payload || {};
      return `<tr>
        <td class="muted small nowrap">${escapeHtml(formatTime(p.timestamp_utc || event.created_at))}</td>
        <td class="mono small">${escapeHtml(p.path_id || "—")}</td>
        <td><span class="pill ${p.success ? "pill-ok" : "pill-error"}">${p.success ? "success" : "failed"}</span></td>
        <td>${p.rtt_ms != null ? formatMs(p.rtt_ms) : "—"}</td>
        <td>${p.ewma_rtt_ms != null ? formatMs(p.ewma_rtt_ms) : "—"}</td>
        <td>${p.success_probability != null ? formatPercent(p.success_probability) : "—"}</td>
        <td class="muted small"><span class="truncate" title="${escapeHtml(p.error || "")}">${escapeHtml(p.error || "—")}</span></td>
      </tr>`;
    })
    .join("");
}

// ------------------------------------------------------------------ paths

async function refreshPaths() {
  const [pathsResult, probesResult, statusResult] = await Promise.allSettled([
    api.get("/api/paths"),
    api.get("/api/events?event_type=probe&limit=600"),
    api.get("/api/status"),
  ]);
  if (pathsResult.status === "fulfilled") state.paths = pathsResult.value;
  else reportError(pathsResult.reason, "Paths");
  if (probesResult.status === "fulfilled") state.probeEvents = probesResult.value || [];
  if (statusResult.status === "fulfilled") {
    state.status = statusResult.value;
    renderTopbar();
  }
  renderPaths();
}

function renderPaths() {
  const data = state.paths;
  const body = document.getElementById("paths-table-body");
  if (!body) return;
  const target = state.clientInfo?.paths?.target;
  if (target) setText("paths-target", `${target.host}:${target.port}`);

  const pathInfos = data?.paths || [];
  const measurements = new Map((data?.measurements || []).map((m) => [m.path_id, m]));
  const probes = state.probeEvents || [];

  const summary = document.getElementById("paths-summary");
  if (summary) {
    const available = pathInfos.filter((path) => path.available).length;
    const success = probes.filter((event) => event.payload?.success).length;
    const failed = probes.length - success;
    summary.innerHTML = [
      metricCard("Paths", formatNumber(pathInfos.length), "discovered"),
      metricCard("Available", formatNumber(available), "last probe succeeded"),
      metricCard("Probes OK", formatNumber(success), "recent window"),
      metricCard("Probes failed", formatNumber(failed), "kept in history"),
      metricCard("Probe interval", state.clientInfo?.paths?.probe_interval_ms ? formatMs(state.clientInfo.paths.probe_interval_ms) : "—", "configured"),
    ].join("");
  }

  if (!pathInfos.length) {
    body.innerHTML = emptyRow(10, "No paths discovered");
    return;
  }

  body.innerHTML = pathInfos
    .map((path) => {
      const m = measurements.get(path.path_id);
      return `<tr>
        <td><span class="mono">${escapeHtml(path.path_id)}</span><div class="muted small">${escapeHtml(path.name || "")}</div>${path.server_path_id ? `<div class="muted small mono">server ${escapeHtml(shortId(path.server_path_id, 12))}</div>` : ""}</td>
        <td>${escapeHtml(path.interface || "—")}</td>
        <td class="mono">${escapeHtml(path.source_ip || "default route")}</td>
        <td class="mono small">${escapeHtml(path.target_host)}:${escapeHtml(path.target_port)}</td>
        <td><span class="pill ${path.available ? "pill-ok" : "pill-error"}">${path.available ? "available" : "unavailable"}</span></td>
        <td>${m?.ewma_rtt_ms != null ? formatMs(m.ewma_rtt_ms) : "—"}</td>
        <td>${formatNumber(m?.sample_count ?? 0)}</td>
        <td>${formatNumber(m?.success_count ?? 0)} / ${formatNumber(m?.failure_count ?? 0)}</td>
        <td>${m ? formatPercent(m.success_probability) : "—"}</td>
        <td class="muted small"><span class="truncate" title="${escapeHtml(m?.last_error || path.last_error || "")}">${escapeHtml(m?.last_error || path.last_error || "—")}</span></td>
      </tr>`;
    })
    .join("");

  renderProbeChart();
}

function probeSeries() {
  const probes = [...(state.probeEvents || [])].reverse();
  const byPath = new Map();
  for (const event of probes) {
    const p = event.payload || {};
    if (!p.success || p.rtt_ms == null) continue;
    const x = parseEpoch(p.timestamp_utc || event.created_at);
    if (!x) continue;
    if (!byPath.has(p.path_id)) byPath.set(p.path_id, []);
    byPath.get(p.path_id).push({ x, y: Number(p.rtt_ms) });
  }
  return Array.from(byPath.entries())
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([pathId, points], index) => ({
      name: pathId,
      color: PALETTE[index % PALETTE.length],
      points: points.slice(-250),
    }));
}

function renderProbeChart() {
  const series = probeSeries();
  const legend = document.getElementById("paths-rtt-legend");
  if (legend) renderLegend(legend, series);
  const canvas = document.getElementById("chart-paths-rtt");
  if (canvas) {
    drawLineChart(canvas, {
      series,
      emptyMessage: "No successful probes yet",
      yFormatter: (value) => `${Math.round(value)} ms`,
      xFormatter: (value) => new Date(value).toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit", second: "2-digit" }),
    });
  }
}

// ------------------------------------------------------------------ results

async function refreshResultsView() {
  try {
    const data = await api.get("/api/experiments");
    state.experiments = data.experiments || [];
    const select = document.getElementById("results-experiment");
    if (!select) return;
    const previous = select.value || state.selectedExperimentId;
    const activeId = state.status?.experiment?.experiment_id;
    select.innerHTML = state.experiments.length
      ? state.experiments
          .map(
            (record) =>
              `<option value="${escapeHtml(record.experiment_id)}">${escapeHtml(record.name)} · ${escapeHtml(statusLabel(record.status))}</option>`
          )
          .join("")
      : `<option value="">No experiments</option>`;
    const preferred = [previous, state.selectedExperimentId, activeId].find((id) =>
      state.experiments.some((record) => record.experiment_id === id)
    );
    if (preferred) select.value = preferred;
    if (select.value) {
      await loadResults(select.value);
    } else {
      state.results = null;
      renderResults();
    }
  } catch (error) {
    reportError(error, "Loading results");
  }
}

async function loadResults(experimentId) {
  if (!experimentId || state.resultsLoading) return;
  state.resultsLoading = true;
  state.selectedExperimentId = experimentId;
  try {
    const data = await api.get(`/api/experiments/${encodeURIComponent(experimentId)}/results`);
    state.results = data;
    const csv = document.getElementById("results-export-csv");
    const json = document.getElementById("results-export-json");
    const url = `/api/experiments/${encodeURIComponent(experimentId)}/export`;
    if (csv) csv.href = `${url}?format=csv`;
    if (json) json.href = `${url}?format=json`;
    const select = document.getElementById("results-experiment");
    if (select) select.value = experimentId;
    renderResults();
  } catch (error) {
    reportError(error, "Loading results");
  } finally {
    state.resultsLoading = false;
  }
}

function groupEvents(events) {
  const groups = {
    update_generated: [],
    decision: [],
    transmission: [],
    transmission_error: [],
    reception: [],
    probe: [],
    experiment: [],
    system: [],
  };
  for (const event of events || []) {
    (groups[event.event_type] ||= []).push(event);
  }
  return groups;
}

function computeResults(events) {
  const groups = groupEvents(events);
  const updates = new Map();
  for (const event of groups.update_generated) {
    const p = event.payload || {};
    if (p.update_id) updates.set(p.update_id, p);
  }

  const decisionCounts = { DROP: 0, SEND: 0, REPLICATE: 0 };
  for (const event of groups.decision) {
    const decision = String(event.payload?.decision || "").toUpperCase();
    if (decision in decisionCounts) decisionCounts[decision] += 1;
  }

  const receptionByUpdate = new Map();
  const receptionByTransmission = new Map();
  let totalDelayMs = 0;
  let delayCount = 0;
  const offsetMs = Number(state.clientInfo?.time?.clock_offset_ms) || 0;
  for (const event of groups.reception) {
    const p = event.payload || {};
    if (p.transmission_id) receptionByTransmission.set(p.transmission_id, event);
    const update = updates.get(p.update_id);
    if (!update) continue;
    const server = p.server || {};
    const serverTs = parseEpoch(server.server_receive_ts_utc ?? server.server_receive_epoch_ms);
    const generatedTs = parseEpoch(update.generated_at_utc);
    if (!serverTs || !generatedTs) continue;
    const delay = Math.max(0, serverTs - generatedTs - offsetMs);
    totalDelayMs += delay;
    delayCount += 1;
    const previous = receptionByUpdate.get(p.update_id);
    if (!previous || delay < previous.delay) {
      receptionByUpdate.set(p.update_id, { delay, deadline: Number(update.deadline_ms) || 0 });
    }
  }

  const deliveredUpdateIds = new Set(
    groups.reception.map((event) => event.payload?.update_id).filter(Boolean)
  );
  let usefulBytes = 0;
  let deliveredUpdates = 0;
  for (const [updateId, update] of updates) {
    if (deliveredUpdateIds.has(updateId)) {
      deliveredUpdates += 1;
      usefulBytes += Number(update.payload_size_bytes) || 0;
    }
  }

  let timelyUpdates = 0;
  for (const { delay, deadline } of receptionByUpdate.values()) {
    if (delay <= deadline) timelyUpdates += 1;
  }

  const transmissions = groups.transmission.map((event) => event.payload || {});
  const successfulTransmissions = transmissions.filter((p) => p.success).length;
  const transmittedBytes = transmissions.reduce(
    (sum, p) => sum + (Number(p.payload_size_bytes) || 0),
    0
  );
  const probes = groups.probe.map((event) => event.payload || {});
  const successfulProbes = probes.filter((p) => p.success).length;
  const probeOverheadBytes = probes.reduce((sum, p) => sum + (Number(p.probe_bytes) || 0), 0);

  const nonDropDecisions = decisionCounts.SEND + decisionCounts.REPLICATE;
  const totalDecisions = nonDropDecisions + decisionCounts.DROP;
  const updateCount = updates.size;

  const pathMap = new Map();
  const pathEntry = (pathId) => {
    if (!pathMap.has(pathId)) {
      pathMap.set(pathId, {
        pathId,
        transmissions: 0,
        successful: 0,
        receptions: 0,
        probeOk: 0,
        probeFailed: 0,
        rtts: [],
        deliveredBytes: 0,
      });
    }
    return pathMap.get(pathId);
  };
  for (const p of transmissions) {
    if (!p.path_id) continue;
    const entry = pathEntry(p.path_id);
    entry.transmissions += 1;
    if (p.success) entry.successful += 1;
  }
  for (const event of groups.reception) {
    const p = event.payload || {};
    if (!p.path_id) continue;
    const entry = pathEntry(p.path_id);
    entry.receptions += 1;
    entry.deliveredBytes += Number(p.payload_size_bytes) || 0;
  }
  for (const p of probes) {
    if (!p.path_id) continue;
    const entry = pathEntry(p.path_id);
    if (p.success) {
      entry.probeOk += 1;
      if (p.rtt_ms != null) entry.rtts.push(Number(p.rtt_ms));
    } else {
      entry.probeFailed += 1;
    }
  }

  return {
    groups,
    updates,
    decisionCounts,
    receptionByTransmission,
    deliveredUpdateIds,
    updateCount,
    deliveredUpdates,
    usefulBytes,
    transmittedBytes,
    timelyUpdates,
    timelyDeliveryRatio: updateCount ? timelyUpdates / updateCount : null,
    deliveryRatio: updateCount ? deliveredUpdates / updateCount : null,
    replicationFrequency: nonDropDecisions ? decisionCounts.REPLICATE / nonDropDecisions : null,
    dropFrequency: totalDecisions ? decisionCounts.DROP / totalDecisions : null,
    meanDelayMs: delayCount ? totalDelayMs / delayCount : null,
    transmissions,
    successfulTransmissions,
    transmissionSuccessRatio: transmissions.length ? successfulTransmissions / transmissions.length : null,
    probeCount: probes.length,
    successfulProbes,
    probeFailureCount: probes.length - successfulProbes,
    probeSuccessRatio: probes.length ? successfulProbes / probes.length : null,
    probeOverheadBytes,
    pathStats: Array.from(pathMap.values()).sort((a, b) => b.transmissions - a.transmissions),
    errorCount: groups.transmission_error.length,
  };
}

function renderResults() {
  const data = state.results;
  const warning = document.getElementById("results-warning");
  const metrics = document.getElementById("results-metrics");
  if (!data) {
    if (warning) warning.hidden = true;
    if (metrics) metrics.innerHTML = "";
    setText("results-meta", "Select an experiment to load its results.");
    setText("results-record-count", "—");
    const body = document.getElementById("results-path-table");
    if (body) body.innerHTML = emptyRow(9, "No data");
    return;
  }

  if (warning) {
    warning.hidden = !data.warning;
    warning.textContent = data.warning || "";
  }
  setText(
    "results-meta",
    `${data.experiment?.name || data.experiment?.experiment_id || "Experiment"} · source: ${data.source} · ${formatNumber(data.event_count)} events · fetched ${formatTime(data.fetched_at)}`
  );
  setText("results-record-count", `${formatNumber(data.events?.length || 0)} events`);

  const result = computeResults(data.events || []);
  state.computedResults = result;

  if (metrics) {
    metrics.innerHTML = [
      metricCard("Generated updates", formatNumber(result.updateCount), "application updates"),
      metricCard("Useful delivered", formatNumber(result.deliveredUpdates), result.deliveryRatio != null ? `${formatPercent(result.deliveryRatio)} of generated` : "no updates"),
      metricCard("Useful volume", formatBytes(result.usefulBytes), "unique delivered payload"),
      metricCard("Transmitted volume", formatBytes(result.transmittedBytes), "all handed-off copies"),
      metricCard("Timely delivery", result.timelyDeliveryRatio != null ? formatPercent(result.timelyDeliveryRatio) : "—", "within deadline"),
      metricCard("Mean delivery delay", result.meanDelayMs != null ? formatMs(result.meanDelayMs) : "—", "server receive − generation"),
      metricCard("Replication rate", result.replicationFrequency != null ? formatPercent(result.replicationFrequency) : "—", "of forward decisions"),
      metricCard("DROP rate", result.dropFrequency != null ? formatPercent(result.dropFrequency) : "—", "of all decisions"),
      metricCard("Transmission success", result.transmissionSuccessRatio != null ? formatPercent(result.transmissionSuccessRatio) : "—", `${formatNumber(result.successfulTransmissions)} / ${formatNumber(result.transmissions.length)}`),
      metricCard("Probe success", result.probeSuccessRatio != null ? formatPercent(result.probeSuccessRatio) : "—", `${formatNumber(result.probeFailureCount)} failures kept`),
      metricCard("Probe overhead", formatBytes(result.probeOverheadBytes), "estimated TCP handshakes"),
      metricCard("Receptions", formatNumber(result.groups.reception.length), "server measurements"),
    ].join("");
  }

  renderResultsPathTable(result);
  renderResultsTransmissions(result);
  renderResultsCharts(result);
}

function renderResultsPathTable(result) {
  const body = document.getElementById("results-path-table");
  if (!body) return;
  if (!result.pathStats.length) {
    body.innerHTML = emptyRow(9, "No per-path records");
    return;
  }
  body.innerHTML = result.pathStats
    .map((entry) => {
      const probeTotal = entry.probeOk + entry.probeFailed;
      const meanRtt = entry.rtts.length
        ? entry.rtts.reduce((sum, value) => sum + value, 0) / entry.rtts.length
        : null;
      return `<tr>
        <td class="mono small">${escapeHtml(entry.pathId)}</td>
        <td>${formatNumber(entry.transmissions)}</td>
        <td>${formatNumber(entry.successful)}</td>
        <td>${formatNumber(entry.receptions)}</td>
        <td>${formatNumber(entry.probeOk)}</td>
        <td>${formatNumber(entry.probeFailed)}</td>
        <td>${probeTotal ? formatPercent(entry.probeOk / probeTotal) : "—"}</td>
        <td>${meanRtt != null ? formatMs(meanRtt) : "—"}</td>
        <td>${formatBytes(entry.deliveredBytes)}</td>
      </tr>`;
    })
    .join("");
}

function renderResultsTransmissions(result) {
  const body = document.getElementById("results-transmissions");
  if (!body) return;
  const transmissions = [...result.transmissions].slice(-40).reverse();
  if (!transmissions.length) {
    body.innerHTML = emptyRow(8, "No transmission records");
    return;
  }
  body.innerHTML = transmissions
    .map((p) => {
      const reception = result.receptionByTransmission.get(p.transmission_id);
      const server = reception?.payload?.server;
      return `<tr>
        <td class="muted small nowrap">${escapeHtml(formatTime(p.sent_at_utc || reception?.created_at))}</td>
        <td class="mono small">${escapeHtml(p.path_id || "—")}</td>
        <td class="mono small">${escapeHtml(shortId(p.update_id, 16))}</td>
        <td><span class="pill ${p.success ? "pill-ok" : "pill-error"}">${p.success ? "sent" : "failed"}</span></td>
        <td>${escapeHtml(p.http_status ?? "—")}</td>
        <td>${formatMs(p.duration_ms)}</td>
        <td>${formatBytes(p.payload_size_bytes)}</td>
        <td>${server?.server_receive_ts_utc ? `<span class="pill pill-ok">received</span>` : `<span class="muted">—</span>`}</td>
      </tr>`;
    })
    .join("");
}

function renderResultsCharts(result) {
  const pathLabels = result.pathStats.map((entry) => entry.pathId);
  const successful = result.pathStats.map((entry) => entry.successful);
  const failed = result.pathStats.map((entry) => Math.max(0, entry.transmissions - entry.successful));
  drawBarChart(document.getElementById("chart-paths"), {
    labels: pathLabels,
    series: [
      { name: "Successful", values: successful, color: PALETTE[2] },
      { name: "Failed", values: failed, color: PALETTE[4] },
    ],
    emptyMessage: "No transmissions recorded",
    valueFormatter: (value) => formatNumber(value),
  });

  drawBarChart(document.getElementById("chart-decisions"), {
    labels: ["SEND", "REPLICATE", "DROP"],
    series: [
      {
        name: "Decisions",
        values: [
          result.decisionCounts.SEND,
          result.decisionCounts.REPLICATE,
          result.decisionCounts.DROP,
        ],
        color: PALETTE[0],
      },
    ],
    emptyMessage: "No decisions recorded",
    valueFormatter: (value) => formatNumber(value),
  });

  const probes = [...result.groups.probe].sort(
    (a, b) => parseEpoch(a.created_at) - parseEpoch(b.created_at)
  );
  const byPath = new Map();
  for (const event of probes) {
    const p = event.payload || {};
    if (!p.success || p.rtt_ms == null) continue;
    const x = parseEpoch(p.timestamp_utc || event.created_at);
    if (!x) continue;
    if (!byPath.has(p.path_id)) byPath.set(p.path_id, []);
    byPath.get(p.path_id).push({ x, y: Number(p.rtt_ms) });
  }
  const series = Array.from(byPath.entries())
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([pathId, points], index) => ({
      name: pathId,
      color: PALETTE[index % PALETTE.length],
      points: points.slice(-300),
    }));
  const legend = document.getElementById("results-rtt-legend");
  if (legend) renderLegend(legend, series);
  drawLineChart(document.getElementById("chart-rtt"), {
    series,
    emptyMessage: "No successful probe RTTs recorded",
    yFormatter: (value) => `${Math.round(value)} ms`,
    xFormatter: (value) =>
      new Date(value).toLocaleTimeString(undefined, {
        hour: "2-digit",
        minute: "2-digit",
        second: "2-digit",
      }),
  });
}

// ------------------------------------------------------------------ paths actions

async function probeNow() {
  try {
    toast("Probing all paths…", "info", 2000);
    await api.post("/api/paths/probe");
    toast("Probe round complete", "success");
    await refreshPaths();
    await refreshDashboard().catch(() => {});
  } catch (error) {
    reportError(error, "Probing paths");
  }
}

async function rediscoverPaths() {
  try {
    await api.post("/api/paths/discover");
    toast("Paths rediscovered", "success");
    await refreshPaths();
  } catch (error) {
    reportError(error, "Rediscovering paths");
  }
}

// ------------------------------------------------------------------ client info

async function loadClientInfo() {
  try {
    state.clientInfo = await api.get("/api/client");
  } catch (error) {
    reportError(error, "Loading client configuration");
    return;
  }
  const defaults = state.clientInfo.experiment_defaults || {};
  const form = document.getElementById("experiment-form");
  if (form) {
    if (defaults.payload_size_bytes) form.elements["payload_size_bytes"].value = defaults.payload_size_bytes;
    if (defaults.generation_interval_ms) form.elements["generation_interval_ms"].value = defaults.generation_interval_ms;
    if (defaults.deadline_ms) form.elements["deadline_ms"].value = defaults.deadline_ms;
    if (defaults.duration_s) form.elements["duration_s"].value = defaults.duration_s;
  }
  const client = state.clientInfo.client || {};
  setText("auth-client", client.id || "—");
  setText("auth-server", state.clientInfo.cloud?.base_url || "—");
}

// ------------------------------------------------------------------ polling

async function poll() {
  if (state.pollBusy) return;
  state.pollBusy = true;
  try {
    if (state.view === "dashboard") {
      await refreshDashboard();
    } else if (state.view === "experiments") {
      await refreshExperiments();
    } else if (state.view === "monitoring") {
      const auto = document.getElementById("monitoring-autorefresh");
      if (!auto || auto.checked) await refreshMonitoring();
    } else if (state.view === "paths") {
      await refreshPaths();
    } else if (state.view === "results") {
      const status = await api.get("/api/status");
      state.status = status;
      renderTopbar();
    }
  } catch (error) {
    reportError(error, "Polling");
  } finally {
    state.pollBusy = false;
  }
}

// ------------------------------------------------------------------ bootstrap

function bindGlobalEvents() {
  $$(".tab").forEach((tab) =>
    tab.addEventListener("click", () => setView(tab.dataset.view))
  );
  $$("[data-goto]").forEach((button) =>
    button.addEventListener("click", () => setView(button.dataset.goto))
  );

  document.getElementById("auth-form")?.addEventListener("submit", handleAuthSubmit);
  $$(".auth-tab").forEach((tab) =>
    tab.addEventListener("click", () => setAuthMode(tab.dataset.authMode))
  );
  document.getElementById("auth-skip")?.addEventListener("click", () => {
    state.auth.dismissed = true;
    renderAuthChrome();
  });
  document.getElementById("logout-btn")?.addEventListener("click", logout);

  document.getElementById("monitoring-autorefresh")?.addEventListener("change", () => {
    if (state.view === "monitoring") refreshMonitoring().catch((error) => reportError(error));
  });

  document.getElementById("probe-now")?.addEventListener("click", probeNow);
  document.getElementById("rediscover-paths")?.addEventListener("click", rediscoverPaths);

  document.getElementById("results-experiment")?.addEventListener("change", (event) => {
    loadResults(event.target.value).catch((error) => reportError(error, "Loading results"));
  });
  document.getElementById("results-refresh")?.addEventListener("click", () => {
    const select = document.getElementById("results-experiment");
    if (select?.value) loadResults(select.value).catch((error) => reportError(error, "Refreshing results"));
  });

  document.getElementById("shutdown-btn")?.addEventListener("click", async () => {
    if (!window.confirm("Stop the FRESH client? Any running experiment will be stopped.")) return;
    try {
      await api.post("/api/system/shutdown");
      toast("Client is shutting down…", "info", 8000);
    } catch (error) {
      reportError(error, "Shutting down");
    }
  });

  bindExperimentEvents();

  let resizeTimer = null;
  window.addEventListener("resize", () => {
    window.clearTimeout(resizeTimer);
    resizeTimer = window.setTimeout(() => {
      if (state.view === "paths") renderPaths();
      else if (state.view === "results") renderResults();
      else if (state.view === "dashboard") renderDashboard();
    }, 180);
  });

  window.setInterval(poll, 3000);
}

async function bootstrap() {
  bindGlobalEvents();
  await loadClientInfo();
  await checkAuth();
  setView("dashboard");
}

bootstrap().catch((error) => {
  console.error(error);
  toast(`Initialisation failed: ${error?.message || error}`, "error", 10000);
});
