"use strict";

const $ = (selector) => document.querySelector(selector);
const state = { session: null, bundle: null, rollback: null, rollbackRequest: null, waveRequest: null, context: null };
const notice = $("#notice");

function showError(error) {
  notice.textContent = (typeof error === "string" ? error : error?.message) || "The request failed.";
  notice.classList.remove("hidden");
}

function clearError() {
  notice.classList.add("hidden");
  notice.textContent = "";
}

async function api(path, options = {}) {
  const headers = { Accept: "application/json" };
  if (options.method === "POST") {
    headers["Content-Type"] = "application/json";
    headers["X-Console-CSRF"] = state.session.csrf;
  }
  const response = await fetch(`/console/api${path}`, {
    method: options.method || "GET",
    headers,
    credentials: "same-origin",
    body: options.method === "POST" ? JSON.stringify(options.body || {}) : undefined,
  });
  if (response.status === 204) return null;
  const data = await response.json().catch(() => null);
  if (!response.ok) {
    const detail = typeof data?.detail === "string" ? data.detail : `Request failed (${response.status}).`;
    throw new Error(detail);
  }
  return data;
}

async function perform(action) {
  clearError();
  try { await action(); } catch (error) { showError(error); }
}

function formValues(form) {
  return Object.fromEntries([...new FormData(form)].map(([key, value]) => [key, String(value).trim()]));
}

function display(target, data) {
  target.textContent = JSON.stringify(data, null, 2);
  target.classList.remove("hidden");
}

function addMessage(role, text) {
  const welcome = $(".welcome");
  if (welcome) welcome.remove();
  const card = document.createElement("article");
  card.className = `message ${role}`;
  const heading = document.createElement("strong");
  heading.textContent = role === "user" ? "You" : "Query agent";
  card.append(heading);
  if (text) {
    const body = document.createElement("p");
    body.textContent = text;
    card.append(body);
  }
  $("#messages").append(card);
  card.scrollIntoView({ block: "nearest" });
  return card;
}

const LINK_LABELS = {
  jira_tickets: "Jira reference", merge_request: "Merge request", merge_approval: "Approval",
  source_commit: "Source commit", image_publication: "Image digest", chart_build: "Chart build (context)",
  bundle: "Approved bundle", deployment: "Deployment", runtime: "Runtime observation",
};
const STATUS_LABELS = { verified: "Verified", claimed: "Claimed", unknown: "Unknown", conflicting: "Conflicting" };
const STATUS_NOTES = {
  verified: "independently corroborated", claimed: "declared, not independently verified",
  unknown: "no evidence either way", conflicting: "observations contradict the declaration",
};
const TRACE_ANCHORS = ["digest", "commit_sha", "mr_iid", "image_tag", "jira_id"];
// Selectors apply to one question only, so a later question is never silently turned into a trace.
const ONE_SHOT_TRACE_FIELDS = ["digest", "commit_sha", "mr_iid", "image_tag", "image_repository", "through"];

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined && text !== null) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function statusBadge(status) {
  const known = Object.hasOwn(STATUS_LABELS, status) ? status : "unknown";
  return element("span", STATUS_LABELS[known], `status-badge status-${known}`);
}

function formatEvidence(value) {
  if (value === null || value === undefined || value === "") return "—";
  if (Array.isArray(value)) return value.length ? value.map(formatEvidence).join(", ") : "—";
  if (typeof value === "object") {
    return Object.entries(value).map(([key, item]) => `${key}: ${formatEvidence(item)}`).join("; ");
  }
  return String(value);
}

function renderEvidence(evidence) {
  const entries = Object.entries(evidence || {});
  if (!entries.length) return null;
  const list = element("dl", null, "evidence-list");
  for (const [key, value] of entries) {
    list.append(element("dt", key.replaceAll("_", " ")), element("dd", formatEvidence(value)));
  }
  return list;
}

function renderOverall(result) {
  const overall = result.overall;
  const box = element("div", null, `trace-overall status-box-${overall.status}`);
  const title = element("div", null, "trace-overall-title");
  title.append(element("strong", "Overall"), statusBadge(overall.status));
  box.append(title);
  box.append(element("p", `Required through ${overall.through.replaceAll("_", " ")}: ${overall.required_stages.map((stage) => stage.replaceAll("_", " ")).join(" → ")}.`));
  if (overall.status === "verified") {
    box.append(element("p", "Every required link is verified."));
  } else if (overall.blocking.length) {
    const blockers = element("ul", null, "trace-blockers");
    for (const item of overall.blocking) {
      const line = element("li", `${LINK_LABELS[item.link] || item.link} is ${item.status}`);
      blockers.append(line);
    }
    box.append(element("p", "Not verified because:"), blockers);
  }
  return box;
}

function traceCandidate(candidate) {
  const form = $("#query-form");
  if (candidate.application) {
    form.elements.application.value = candidate.application;
  } else {
    TRACE_ANCHORS.forEach((name) => { form.elements[name].value = ""; });
    if (candidate.digest) form.elements.digest.value = candidate.digest;
    else if (candidate.mr_iid) form.elements.mr_iid.value = String(candidate.mr_iid);
  }
  form.elements.intent.checked = true;
  form.elements.question.value = "Trace the selected change end to end";
  form.requestSubmit();
}

function renderCandidates(result) {
  const box = element("div", null, "trace-candidates");
  box.append(element("strong", "Several matches — choose one"));
  box.append(element("p", "The selectors match more than one record. Nothing was picked for you."));
  for (const candidate of result.candidates) {
    const label = candidate.application
      ? `Environment ${candidate.application}`
      : [candidate.mr_iid ? `MR !${candidate.mr_iid}` : null,
        candidate.digest ? `${candidate.digest.slice(0, 19)}…` : null,
        candidate.image_tag || null, candidate.commit_sha ? candidate.commit_sha.slice(0, 12) : null,
      ].filter(Boolean).join(" · ");
    const button = element("button", `Trace ${label}`, "candidate");
    button.type = "button";
    button.addEventListener("click", () => traceCandidate(candidate));
    box.append(button);
  }
  return box;
}

function renderChain(result) {
  const list = element("ol", null, "trace-chain");
  for (const link of result.links) {
    const item = element("li", null, `trace-link status-line-${link.status}${link.required ? "" : " optional"}`);
    const head = element("div", null, "trace-link-head");
    head.append(element("strong", LINK_LABELS[link.link] || link.link), statusBadge(link.status));
    if (!link.required) head.append(element("span", "not required for this question", "trace-optional"));
    item.append(head);
    item.append(element("p", link.observed_at ? `Observed ${link.observed_at}` : "No observation recorded", "trace-time"));
    const evidence = renderEvidence(link.evidence);
    if (evidence) item.append(evidence);
    item.title = STATUS_NOTES[link.status] || "";
    list.append(item);
  }
  return list;
}

function renderTrace(card, answer) {
  const result = answer.result;
  const anchorValue = result.anchor.field === "application" ? result.anchor.value : String(result.anchor.value);
  card.append(element("p", `full traceability · ${result.anchor.field.replaceAll("_", " ")} ${anchorValue} · Observed ${answer.observed_at}`));
  card.append(renderOverall(result));
  const traceRisk = renderRisk(result.risk);
  if (traceRisk) card.append(traceRisk);
  if (result.outcome === "not_found") {    card.append(element("p", "Nothing indexed matches these selectors. That does not prove the change does not exist; it may not be indexed or you may lack access.", "trace-note"));
  }
  if (result.outcome === "ambiguous") card.append(renderCandidates(result));
  if (result.links.length) card.append(renderChain(result));
}

function renderLists(card, answer) {
  for (const [label, items] of [["Evidence", answer.evidence], ["Limitations", answer.limitations]]) {
    if (!Array.isArray(items) || !items.length) continue;
    const heading = document.createElement("strong");
    heading.textContent = label;
    card.append(heading);
    const list = document.createElement("ul");
    for (const item of items) {
      const line = document.createElement("li");
      try {
        const url = new URL(item);
        if (url.protocol === "https:") {
          const link = document.createElement("a");
          link.href = url.href;
          link.rel = "noopener noreferrer";
          link.target = "_blank";
          link.textContent = item;
          line.append(link);
        } else line.textContent = item;
      } catch {
        line.textContent = item;
      }
      list.append(line);
    }
    card.append(list);
  }
}

function triageSection(title, items, empty, build) {
  const box = element("div", null, "triage-section");
  box.append(element("strong", title));
  if (!items.length) {
    box.append(element("p", empty, "triage-empty"));
    return box;
  }
  const list = element("ul", null, "triage-list");
  for (const item of items) {
    const line = element("li");
    build(line, item);
    list.append(line);
  }
  box.append(list);
  return box;
}

const SIGNAL_LABELS = {
  image_not_found: "Image not found", image_pull_unauthorized: "Registry refused the image pull",
  image_pull_backoff: "Image pull backing off", container_crash_loop: "Container crash loop",
  container_oom_killed: "Container killed for memory", probe_failed: "Probe failing",
  scheduling_failed: "Pod cannot be scheduled", volume_mount_failed: "Volume mount failed",
  container_config_missing: "Referenced ConfigMap or Secret missing", quota_exceeded: "Namespace quota exceeded",
  log_connection_refused: "Logs: connection refused", log_permission_denied: "Logs: permission denied",
  log_dns_failure: "Logs: name resolution failed", log_out_of_memory: "Logs: out of memory",
  log_exception: "Logs: exception or panic",
};

const TRIAGE_STATES = {
  healthy: "Healthy", out_of_sync: "Out of sync", degraded: "Degraded",
  progressing: "Progressing", missing: "Resources missing", unknown: "Unknown",
};

function renderTriage(card, answer) {
  const incident = answer.result;
  card.append(element("p", `deployment triage · ${incident.application} · Observed ${answer.observed_at}`));
  const head = element("div", null, "triage-head");
  const state = Object.hasOwn(TRIAGE_STATES, incident.state) ? incident.state : "unknown";
  head.append(element("strong", "State"), element("span", TRIAGE_STATES[state], `triage-state triage-state-${state}`));
  card.append(head);
  const incidentRisk = renderRisk(incident.risk);
  if (incidentRisk) card.append(incidentRisk);
  card.append(element("p", `sync ${incident.sync_status || "unknown"} · health ${incident.health_status || "unknown"} · revision ${incident.revision || "unknown"}`, "trace-time"));
  card.append(triageSection("Evidence", incident.evidence, "No evidence was collected.", (line, item) => {
    line.append(element("span", item.status, `triage-chip triage-chip-${item.status}`), element("span", ` ${item.kind.replaceAll("_", " ")}: ${item.detail}`));
    if (item.observed_at) line.append(element("span", ` (${item.observed_at})`, "trace-time"));
  }));
  if (Array.isArray(incident.signals) && incident.signals.length) {
    card.append(triageSection("Signals from Kubernetes (symptoms, not proof)", incident.signals, "", (line, item) => {
      const label = SIGNAL_LABELS[item.code] || item.code.replaceAll("_", " ");
      line.append(element("strong", label), element("span", ` — ${item.object}, ${item.count} ${item.source === "logs" ? "matching log line(s)" : "event(s)"}`, "trace-time"));
    }));
  }
  card.append(triageSection("Confirmed causes", incident.confirmed_causes, "None confirmed. Argo CD alone rarely proves a cause.", (line, item) => {
    line.append(element("strong", item.summary), element("span", ` — ${item.basis}`, "trace-time"));
  }));
  card.append(triageSection("Possible causes (not confirmed)", incident.possible_causes, "No possible cause was identified from the available evidence.", (line, item) => {
    line.append(element("strong", item.summary), element("span", ` — based on ${item.basis}`, "trace-time"));
  }));
  card.append(triageSection("Recommended actions", incident.recommended_actions, "No action is needed.", (line, item) => {
    line.append(element("span", item.summary));
  }));
  card.append(triageSection("Unknowns", incident.unknowns, "None recorded.", (line, item) => {
    line.append(element("span", item));
  }));
}

function renderRisk(risk) {
  if (!risk) return null;
  const level = ["low", "medium", "high", "unknown"].includes(risk.level) ? risk.level : "unknown";
  const box = element("div", null, "risk-box");
  const head = element("div", null, "trace-overall-title");
  head.append(element("strong", "Rollout risk"), element("span", level, `risk-badge risk-${level}`));
  box.append(head);
  const lines = [...risk.factors.map((item) => `${item.summary} (+${item.points})`), ...risk.unknown_inputs];
  if (lines.length) {
    const list = element("ul", null, "triage-list");
    lines.forEach((line) => list.append(element("li", line)));
    box.append(list);
  }
  box.append(element("p", `${risk.note} Rubric v${risk.rubric_version}, score ${risk.score}.`, "trace-time"));
  if (risk.inputs) {
    const parts = [`environment ${risk.inputs.environment}`];
    if (risk.inputs.age) parts.push(`evidence ${risk.inputs.age}`);
    if (risk.inputs.history) parts.push(`recent deployments ${risk.inputs.history}`);
    box.append(element("p", `Inputs: ${parts.join(" · ")}`, "trace-time"));
  }
  return box;
}

function renderAdvisory(advisory) {
  if (!advisory) return null;
  const box = element("div", null, "advisory-box");
  box.append(element("strong", "Model commentary"), element("p", advisory.label, "trace-time"));
  box.append(element("p", advisory.summary), element("p", `Based on: ${advisory.cites.join(", ")}`, "trace-time"));
  const list = element("ul", null, "triage-list");
  advisory.recommendations.forEach((item) => {
    const line = element("li", item.text);
    line.append(element("span", ` (${item.cites.join(", ")})`, "trace-time"));
    list.append(line);
  });
  box.append(list);
  return box;
}

function renderClarification(card, answer, request) {
  card.append(element("strong", "Which did you mean?"));
  card.append(element("p", `${answer.result.reason}. Nothing was looked up and nothing was guessed.`));
  const box = element("div", null, "trace-candidates");
  for (const option of answer.result.options) {
    const button = element("button", option.label, "candidate");
    button.type = "button";
    button.addEventListener("click", () => {
      addMessage("user", option.label);
      askQuery({ ...request, intent: option.intent });
    });
    box.append(button);
  }
  card.append(box);
}

// What the answer was about, echoed back so a follow-up like "and its bundle?" can reuse it visibly.
function contextFrom(answer) {
  const result = answer.result;
  if (answer.intent === "full_traceability" && result.outcome === "resolved") {
    const context = {};
    const { field, value } = result.anchor;
    if (["mr_iid", "digest", "commit_sha"].includes(field)) context[field] = value;
    const application = field === "application" ? value : result.filters && result.filters.application;
    if (application) context.application = application;
    return Object.keys(context).length ? context : null;
  }
  if (["deployment_triage", "deployed_version"].includes(answer.intent) && result.application) {
    return { application: result.application };
  }
  return null;
}

function renderAlternatives(answer, request) {
  if (!answer.alternatives || !answer.alternatives.length) return null;
  const box = element("div", null, "alternatives");
  box.append(element("span", "Not what you meant? ", "trace-time"));
  for (const option of answer.alternatives) {
    const button = element("button", option.label, "alternative");
    button.type = "button";
    button.addEventListener("click", () => {
      const next = { ...request, intent: option.intent };
      if (option.intent !== "full_traceability") {
        ONE_SHOT_TRACE_FIELDS.forEach((name) => { delete next[name]; });
      }
      addMessage("user", option.label);
      askQuery(next);
    });
    box.append(button);
  }
  return box;
}

function renderAnswer(card, answer, request) {
  if (answer.interpretation) card.append(element("p", answer.interpretation, "interpretation"));
  if (answer.assumption) card.append(element("p", answer.assumption, "interpretation assumption"));
  if (answer.intent === "clarification") {
    renderClarification(card, answer, request);
    renderLists(card, answer);
    card.scrollIntoView({ block: "nearest" });
    return;
  }
  state.context = contextFrom(answer);
  const alternatives = renderAlternatives(answer, request);
  if (alternatives) card.append(alternatives);
  if (answer.intent === "full_traceability") {
    renderTrace(card, answer);
  } else if (answer.intent === "deployment_triage") {
    renderTriage(card, answer);
  } else {
    const title = document.createElement("p");
    title.textContent = `${answer.intent.replaceAll("_", " ")} · Observed ${answer.observed_at}`;
    card.append(title);
    const result = document.createElement("pre");
    result.textContent = JSON.stringify(answer.result, null, 2);
    card.append(result);
  }
  const commentary = renderAdvisory(answer.advisory);
  if (commentary) card.append(commentary);
  renderLists(card, answer);
  card.scrollIntoView({ block: "nearest" });
}

async function askQuery(payload) {
  try {
    renderAnswer(addMessage("assistant"), await api("/query", { method: "POST", body: payload }), payload);
  } catch (error) {
    addMessage("assistant", error.message);
  }
}

function setBundle(bundle) {
  state.bundle = bundle;
  $("#bundle-id").value = bundle.fingerprint;
  display($("#bundle-result"), bundle);
  $("#bundle-approve").disabled = !state.session.can_approve || bundle.status !== "draft";
  loadPrecheck(bundle.fingerprint);
}

// Advisory only: shown beside the approval control, never blocks it and never fails the page.
async function loadPrecheck(fingerprint) {
  const box = $("#bundle-precheck");
  box.replaceChildren(element("p", "Assessing the change this bundle carries…", "trace-time"));
  box.classList.remove("hidden");
  try {
    const check = await api(`/bundles/${encodeURIComponent(fingerprint)}/precheck`);
    if (!state.bundle || state.bundle.fingerprint !== fingerprint) return;
    renderPrecheck(box, check);
  } catch (error) {
    box.replaceChildren(element("p", `The pre-promotion check is unavailable: ${error.message}`, "trace-time"));
  }
}

function renderPrecheck(box, check) {
  const level = ["low", "medium", "high", "unknown"].includes(check.level) ? check.level : "unknown";
  const head = element("div", null, "trace-overall-title");
  head.append(element("strong", "Pre-promotion check"), element("span", level, `risk-badge risk-${level}`),
    element("span", `approval ${check.approval}`, "trace-time"));
  const wrapper = element("div", null, "risk-box");
  wrapper.append(head);
  for (const item of check.items) {
    const line = element("div", null, "precheck-item");
    const where = `${item.application}${item.mr_iid ? ` · MR !${item.mr_iid}` : ""}${item.image_digest ? ` · ${item.image_digest.slice(0, 19)}…` : ""}`;
    line.append(element("strong", where));
    if (item.status !== "assessed") {
      line.append(element("p", `Not assessed: ${item.reason}`, "trace-time"));
    } else {
      const risk = item.risk;
      const lines = [...risk.factors.map((factor) => `${factor.summary} (+${factor.points})`), ...risk.unknown_inputs];
      const itemLevel = ["low", "medium", "high", "unknown"].includes(risk.level) ? risk.level : "unknown";
      line.append(element("span", itemLevel, `risk-badge risk-${itemLevel}`));
      const list = element("ul", null, "triage-list");
      lines.forEach((text) => list.append(element("li", text)));
      line.append(list);
    }
    wrapper.append(line);
  }
  wrapper.append(element("p", check.limitations.join(" "), "trace-time"));
  box.replaceChildren(wrapper);
}

function setRollback(plan, preview) {
  state.rollback = plan;
  $("#rollback-id").value = plan.id;
  display($("#rollback-result"), { plan, preview });
  $("#rollback-approve").disabled = plan.status !== "draft" || !state.session.can_approve;
  $("#rollback-execute").disabled = plan.status !== "approved" || !state.session.can_approve || !state.session.write_enabled;
}

async function loadRollback(id) {
  state.rollback = null;
  $("#rollback-approve").disabled = true;
  $("#rollback-execute").disabled = true;
  const plan = await api(`/rollbacks/${encodeURIComponent(id)}`);
  const preview = await api(`/rollbacks/${encodeURIComponent(id)}/preview`);
  setRollback(plan, preview);
}

document.querySelectorAll(".nav-item").forEach((item) => item.addEventListener("click", () => {
  document.querySelectorAll(".nav-item").forEach((button) => button.classList.remove("active"));
  document.querySelectorAll(".panel").forEach((panel) => panel.classList.add("hidden"));
  item.classList.add("active");
  document.getElementById(item.dataset.panel).classList.remove("hidden");
  clearError();
}));

document.querySelectorAll("[data-example]").forEach((button) => button.addEventListener("click", () => {
  $("#question").value = button.dataset.example;
  $("#question").focus();
}));

document.querySelectorAll("[data-open-trace]").forEach((button) => button.addEventListener("click", () => {
  $("#trace-options").open = true;
  $("#trace-intent").checked = true;
  $("#query-form").elements.digest.focus();
}));

$("#query-form").addEventListener("submit", (event) => {
  event.preventDefault();
  perform(async () => {
    const form = event.currentTarget;
    const values = formValues(form);
    const payload = Object.fromEntries(Object.entries(values).filter(([, value]) => value));
    const traceRequested = payload.intent === "full_traceability"
      || ["digest", "commit_sha", "mr_iid", "image_tag"].some((name) => payload[name]);
    if (!payload.question) {
      if (!traceRequested) throw new Error("Enter a question or name a trace selector.");
      payload.question = "Trace the selected change end to end";
    }
    if (payload.mr_iid) {
      payload.mr_iid = Number(payload.mr_iid);
      if (!Number.isInteger(payload.mr_iid) || payload.mr_iid < 1) {
        throw new Error("The merge request number must be a positive whole number.");
      }
    }
    const submit = form.querySelector('button[type="submit"]');
    if (state.context) payload.context = state.context;
    addMessage("user", payload.question);
    form.elements.question.value = "";
    ONE_SHOT_TRACE_FIELDS.forEach((name) => { form.elements[name].value = ""; });
    form.elements.intent.checked = false;
    submit.disabled = true;
    try {
      const answer = await api("/query", { method: "POST", body: payload });
      renderAnswer(addMessage("assistant"), answer, payload);
    } catch (error) {
      addMessage("assistant", error.message);
    } finally {
      submit.disabled = !state.session.query_enabled;
    }
  });
});

$("#bundle-id").addEventListener("input", () => {
  state.bundle = null;
  $("#bundle-approve").disabled = true;
});
$("#bundle-load").addEventListener("submit", (event) => {
  event.preventDefault();
  perform(async () => setBundle(await api(`/bundles/${encodeURIComponent($("#bundle-id").value.trim())}`)));
});
$("#bundle-create").addEventListener("submit", (event) => {
  event.preventDefault();
  perform(async () => {
    const data = formValues(event.currentTarget);
    data.job_id = Number(data.job_id);
    setBundle(await api("/bundles", { method: "POST", body: data }));
  });
});
$("#bundle-approve").addEventListener("click", () => perform(async () => {
  if (!state.bundle || state.bundle.fingerprint !== $("#bundle-id").value.trim()) throw new Error("Load and review a bundle first.");
  if (!window.confirm("Approve this bundle? This records approval but does not deploy.")) return;
  setBundle(await api(`/bundles/${encodeURIComponent(state.bundle.fingerprint)}/approval`, { method: "POST" }));
}));
$("#drift-form").addEventListener("submit", (event) => {
  event.preventDefault();
  perform(async () => {
    if (!state.bundle || state.bundle.fingerprint !== $("#bundle-id").value.trim()) throw new Error("Load a bundle first.");
    const application = formValues(event.currentTarget).application;
    display($("#drift-result"), await api(`/bundles/${encodeURIComponent(state.bundle.fingerprint)}/drift/${encodeURIComponent(application)}`));
  });
});

$("#rollback-id").addEventListener("input", () => {
  state.rollback = null;
  $("#rollback-approve").disabled = true;
  $("#rollback-execute").disabled = true;
});
$("#rollback-create").addEventListener("input", () => { state.rollbackRequest = null; });
$("#rollback-create").addEventListener("submit", (event) => {
  event.preventDefault();
  perform(async () => {
    const data = formValues(event.currentTarget);
    state.rollbackRequest ||= crypto.randomUUID();
    data.request_id = state.rollbackRequest;
    const plan = await api("/rollbacks", { method: "POST", body: data });
    state.rollbackRequest = null;
    $("#rollback-id").value = plan.id;
    await loadRollback(plan.id);
  });
});
$("#rollback-load").addEventListener("submit", (event) => {
  event.preventDefault();
  perform(async () => loadRollback($("#rollback-id").value.trim()));
});
$("#rollback-approve").addEventListener("click", () => perform(async () => {
  const plan = state.rollback;
  if (!plan || plan.id !== $("#rollback-id").value.trim()) throw new Error("Load and review a plan first.");
  if (!window.confirm("Approve the displayed rollback plan and fingerprint?")) return;
  await api(`/rollbacks/${encodeURIComponent(plan.id)}/approval`, { method: "POST", body: { fingerprint: plan.fingerprint } });
  await loadRollback(plan.id);
}));
$("#rollback-execute").addEventListener("click", () => perform(async () => {
  const plan = state.rollback;
  if (!plan || plan.id !== $("#rollback-id").value.trim()) throw new Error("Load and review a plan first.");
  if (!window.confirm("Create a GitLab branch and draft merge request for this approved rollback?")) return;
  const result = await api(`/rollbacks/${encodeURIComponent(plan.id)}/execute`, { method: "POST" });
  state.rollback = result;
  display($("#rollback-result"), { plan: result });
  $("#rollback-approve").disabled = true;
  $("#rollback-execute").disabled = true;
}));

$("#wave-form").addEventListener("input", () => { state.waveRequest = null; });
$("#wave-form").addEventListener("submit", (event) => {
  event.preventDefault();
  perform(async () => {
    if (!window.confirm("Record this wave approval? No deployment will be triggered.")) return;
    const data = formValues(event.currentTarget);
    data.project_id = Number(data.project_id);
    state.waveRequest ||= crypto.randomUUID();
    data.request_id = state.waveRequest;
    const result = await api("/wave-approvals", { method: "POST", body: data });
    state.waveRequest = null;
    $("#wave-status").elements.event_id.value = result.event_id;
    display($("#wave-result"), result);
  });
});
$("#wave-status").addEventListener("submit", (event) => {
  event.preventDefault();
  perform(async () => display($("#wave-result"), await api(`/wave-approvals/${encodeURIComponent(formValues(event.currentTarget).event_id)}`)));
});
$("#logout").addEventListener("click", () => perform(async () => {
  await api("/logout", { method: "POST" });
  window.location.assign("/console");
}));

perform(async () => {
  try {
    state.session = await api("/session");
  } catch (error) {
    if (error.message !== "Sign in to continue" && error.message !== "Session expired or access revoked") throw error;
    $("#signin").classList.remove("hidden");
    return;
  }
  $("#identity").textContent = `Entra ID · ${state.session.actor}`;
  $("#login-link").classList.add("hidden");
  $("#logout").classList.remove("hidden");
  $("#workspace").classList.remove("hidden");
  document.querySelectorAll("[data-approver]").forEach((button) => { button.disabled = !state.session.can_approve; });
  if (!state.session.query_enabled) {
    $("#query-form button[type=submit]").disabled = true;
    showError("Query service is disabled. Configure it before asking questions.");
  } else if (!state.session.can_approve) {
    showError("Signed in with read-only access. Approval actions require an authorized approver.");
  }
});
