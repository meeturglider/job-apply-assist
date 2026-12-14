const state = {
  currentId: null,
  timer: null,
  mode: "analysis",
  detail: null,
  resumeDraft: null,
  resumeDraftBase: "",
  lastRestoredDraft: "",
  portalMode: false,
  allowRegistration: false,
  oauthProviders: [],
  jobsEnabled: false,
  jobScores: {},
  profileReady: false,
  revalidating: false,
  csrf: "",
  accountEmail: "",
  needsRecoveryCode: false,
  sessionDialogSource: "history",
  view: "analyze",
};

const $ = (id) => document.getElementById(id);

const OAUTH_PROVIDER_LABELS = {
  google: "Google",
  linkedin: "LinkedIn",
  github: "GitHub",
  microsoft: "Microsoft",
};
const PROVIDER_SESSION_KEY = "job-assist:provider-session";
const PROVIDER_PENDING_KEY = "job-assist:pending-provider";

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = String(text);
  return node;
}

function clear(node) {
  while (node.firstChild) node.removeChild(node.firstChild);
}

const RESUME_DRAFT_PREFIX = "job-assist:resume-draft:";

function resumeDraftKey(applicationId) {
  return `${RESUME_DRAFT_PREFIX}${applicationId}`;
}

function resumeFingerprint(value) {
  const text = JSON.stringify(value || {});
  let hash = 2166136261;
  for (let index = 0; index < text.length; index += 1) {
    hash ^= text.charCodeAt(index);
    hash = Math.imul(hash, 16777619);
  }
  return (hash >>> 0).toString(16);
}

function loadResumeDraft(applicationId) {
  try {
    const raw = localStorage.getItem(resumeDraftKey(applicationId));
    if (!raw) return null;
    const parsed = JSON.parse(raw);
    if (!parsed || parsed.version !== 1 || parsed.applicationId !== applicationId) return null;
    if (!parsed.resume || typeof parsed.resume !== "object") return null;
    return parsed;
  } catch (_) {
    return null;
  }
}

function clearResumeDraft(applicationId) {
  if (!applicationId) return;
  try {
    localStorage.removeItem(resumeDraftKey(applicationId));
  } catch (_) {
    return;
  }
}

function clearAllResumeDrafts() {
  try {
    Object.keys(localStorage)
      .filter((key) => key.startsWith(RESUME_DRAFT_PREFIX))
      .forEach((key) => localStorage.removeItem(key));
  } catch (_) {
    return;
  }
}

function pruneResumeDrafts(validIds) {
  const valid = new Set(validIds);
  try {
    Object.keys(localStorage)
      .filter((key) => key.startsWith(RESUME_DRAFT_PREFIX))
      .filter((key) => !valid.has(key.slice(RESUME_DRAFT_PREFIX.length)))
      .forEach((key) => localStorage.removeItem(key));
  } catch (_) {
    return;
  }
}

function persistResumeDraft() {
  const applicationId = state.currentId;
  if (!applicationId || !state.resumeDraft || !state.detail) return;
  if (resumeFingerprint(state.resumeDraft) === state.resumeDraftBase) {
    clearResumeDraft(applicationId);
    return;
  }
  try {
    localStorage.setItem(
      resumeDraftKey(applicationId),
      JSON.stringify({
        version: 1,
        applicationId,
        baseFingerprint: state.resumeDraftBase,
        resume: state.resumeDraft,
        savedAt: new Date().toISOString(),
      }),
    );
  } catch (_) {
    return;
  }
}

async function api(path, options = {}) {
  const method = (options.method || "GET").toUpperCase();
  const headers = { "Content-Type": "application/json", ...(options.headers || {}) };
  if (state.csrf && !["GET", "HEAD"].includes(method)) {
    headers["X-CSRF-Token"] = state.csrf;
  }
  const response = await fetch(path, { headers, ...options });
  if (response.status === 401 && state.portalMode && !path.startsWith("/api/auth/")) {
    showAuthPanel("Your session ended. Sign in again to continue.");
  }
  if (!response.ok) {
    let detail = `Request failed (${response.status})`;
    try {
      const body = await response.json();
      const payload = body.detail;
      if (typeof payload === "string") {
        detail = payload;
      } else if (payload && typeof payload === "object") {
        detail = payload.message || detail;
        if (Array.isArray(payload.errors) && payload.errors.length) {
          const first = payload.errors[0];
          if (first && first.msg) {
            const field = Array.isArray(first.loc) ? first.loc[first.loc.length - 1] : "";
            detail += ` ${field ? `${field}: ` : ""}${first.msg}`;
          }
        }
      }
      if (body.request_id) {
        detail += ` (request ${body.request_id})`;
      }
    } catch (_) {
      // Keep the status message.
    }
    const error = new Error(detail);
    error.status = response.status;
    throw error;
  }
  return response.json();
}

function showNotice(message, type = "warning") {
  const notice = $("notice");
  notice.hidden = false;
  notice.className = `notice ${type}`;
  notice.textContent = message;
}

function hideNotice() {
  $("notice").hidden = true;
}

const VIEWS = ["analyze", "session", "history", "tracker", "jobscout", "fresh", "resume", "account"];

function showView(name) {
  const view = VIEWS.includes(name) ? name : "analyze";
  state.view = view;
  document.querySelectorAll("[data-view-panel]").forEach((panel) => {
    panel.hidden = panel.dataset.viewPanel !== view;
  });
  document.querySelectorAll(".nav-item[data-view]").forEach((item) => {
    if (item.dataset.view === view) item.setAttribute("aria-current", "page");
    else item.removeAttribute("aria-current");
  });
  window.scrollTo({ top: 0 });
}

function setSessionNav(record) {
  const label = record
    ? record.role || record.company || "Current job"
    : "Current job";
  $("nav-session-label").textContent = label;
  $("nav-session").hidden = false;
}

function setCount(id, value) {
  const node = $(id);
  node.hidden = !value;
  node.textContent = value ? String(value) : "";
}

function setProgressDial(value) {
  const pct = Math.max(0, Math.min(100, Number(value) || 0));
  const dial = $("progress-dial");
  dial.style.setProperty("--progress", `${pct}%`);
  dial.setAttribute("aria-valuenow", String(pct));
  $("progress-percent").textContent = `${pct}%`;
}

function showProgress(mode, message = "Working...") {
  state.mode = mode;
  if (!state.detail || state.detail.record?.id !== state.currentId) setSessionNav(null);
  else setSessionNav(state.detail.record);
  showView("session");
  $("result").hidden = true;
  $("progress-card").hidden = false;
  $("progress-message").textContent = message;
  setProgressDial(0);
  const steps = $("progress-steps");
  clear(steps);
  const labels =
    mode === "generation"
      ? ["Load analysis", "Build tailored resume", "Truthfulness check", "Render files"]
      : mode === "revalidation"
        ? ["Apply notes", "Score evidence", "Refresh suggestions", "Finish"]
        : [
            "Fetch job description",
            "Extract candidates",
            "Review with the model",
            "Load profile and match",
            "Finish",
          ];
  labels.forEach((label) => steps.appendChild(el("li", "", label)));
}

function setProgress(record) {
  $("progress-card").hidden = false;
  $("progress-message").textContent = record.message || "Working...";
  $("progress-stage").textContent = (record.stage || "working").replaceAll("_", " ");
  setProgressDial(record.progress_pct);
  const steps = [...$("progress-steps").children];
  const stageMaps = {
    analysis: {
      queued: 0,
      fetching: 0,
      manual_paste: 0,
      extracting: 1,
      reviewing: 2,
      matching: 3,
      scoring: 3,
      suggestions: 4,
      analyzing: 4,
      done: 4,
      error: 0,
    },
    generation: {
      tailoring: 1,
      rendering: 3,
      done: 3,
      error: 0,
    },
    revalidation: {
      notes: 0,
      scoring: 1,
      suggestions: 2,
      done: 3,
      error: 0,
    },
  };
  const active = (stageMaps[state.mode] ?? stageMaps.analysis)[record.stage] ?? 0;
  steps.forEach((step, index) => {
    step.classList.toggle("done", index < active);
    step.classList.toggle("active", index === active);
  });
}

function stopPolling() {
  if (state.timer) {
    clearTimeout(state.timer);
    state.timer = null;
  }
}

function setUploadLocked(locked) {
  $("upload-area").classList.toggle("locked", locked);
  $("upload-area").setAttribute("aria-disabled", String(locked));
  $("resume-file").disabled = locked;
  $("upload-resume").disabled = locked;
  $("resume-unlock").hidden = !locked;
}

function updateProfileStatus(profile) {
  const ps = $("profile-status");
  const uploaded = Boolean(profile.uploaded_resume);
  const hasMaster = Boolean(profile.default_resume_exists);
  const usingMaster = !uploaded && hasMaster && Boolean(profile.master_resume_exists);
  state.profileReady = uploaded || Boolean(profile.master_resume_exists);
  ps.textContent = uploaded
    ? "Uploaded resume active"
    : usingMaster
      ? "Master resume active"
      : "Awaiting resume upload";
  ps.className = `pill ${state.profileReady ? "success" : "warning"}`;
  const source = uploaded ? "Your uploaded resume" : usingMaster ? "Master resume" : "No resume yet";
  $("nav-resume-source").textContent = source;
  $("resume-summary-source").textContent = source;
  $("resume-summary").classList.toggle("missing", !state.profileReady);
  $("master-card").hidden = !usingMaster;
  $("upload-title").textContent = usingMaster
    ? "Upload a different resume"
    : uploaded
      ? "Replace your resume"
      : "Upload a resume";
  $("upload-note").textContent = usingMaster
    ? "Uploading a file switches this account from the master resume to that file. You can switch back at any time."
    : "PDF, Word, Markdown or text, up to 5 MB. Scanned PDFs need a text version.";
  setUploadLocked(usingMaster);
  $("reset-resume").hidden = !(hasMaster && uploaded);
  $("clear-resume").hidden = hasMaster || !uploaded || !state.portalMode;
}

async function refreshHealth() {
  try {
    const health = await api("/api/health");
    const llm = $("llm-status");
    llm.textContent = health.llm_available
      ? `${health.llm_model} ready`
      : "Deterministic mode";
    llm.className = `pill ${health.llm_available ? "success" : "warning"}`;
    const profile =
      state.portalMode && state.accountEmail
        ? await api("/api/profile/status")
        : health.profile;
    updateProfileStatus(profile);
  } catch (error) {
    $("llm-status").textContent = "Health check failed";
    $("llm-status").className = "pill warning";
  }
}

async function refreshProfile() {
  const button = $("refresh-profile");
  button.disabled = true;
  button.textContent = "Refreshing...";
  try {
    const profile = await api("/api/profile/refresh", { method: "POST", body: "{}" });
    showNotice(
      `Profile refreshed: ${profile.experience_count} roles, ${profile.project_count} projects, ${profile.skill_count} skills.`,
      "success",
    );
    await refreshHealth();
  } catch (error) {
    showNotice(error.message, "error");
  } finally {
    button.disabled = false;
    button.textContent = "Refresh profile";
  }
}

const RESUME_FILE_PATTERN = /\.(pdf|docx|md|markdown|txt)$/i;
const MAX_RESUME_FILE_BYTES = 5_000_000;

function validateResumeFile(file) {
  if (!file) {
    return { message: "Choose a resume file first.", type: "warning" };
  }
  if (/\.doc$/i.test(file.name)) {
    return { message: "Old .doc files are not supported. Save it as .docx or PDF.", type: "error" };
  }
  if (!RESUME_FILE_PATTERN.test(file.name)) {
    return { message: "Upload a PDF, Word (.docx), Markdown or text resume.", type: "error" };
  }
  if (file.size > MAX_RESUME_FILE_BYTES) {
    return { message: "The resume file must be 5 MB or smaller.", type: "error" };
  }
  return null;
}

function bytesToBase64(buffer) {
  // Chunked so large files do not overflow the argument limit of String.fromCharCode.
  const bytes = new Uint8Array(buffer);
  let binary = "";
  for (let i = 0; i < bytes.length; i += 0x8000) {
    binary += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  }
  return btoa(binary);
}

async function uploadResumeText(file) {
  // The server extracts the text, so PDF and Word files work as well as Markdown.
  const data = bytesToBase64(await file.arrayBuffer());
  return api("/api/profile/resume/file", {
    method: "POST",
    body: JSON.stringify({ filename: file.name, data_base64: data }),
  });
}

async function uploadResume() {
  const input = $("resume-file");
  const file = input.files && input.files[0];
  const invalid = validateResumeFile(file);
  if (invalid) {
    showNotice(invalid.message, invalid.type);
    return;
  }
  const button = $("upload-resume");
  button.disabled = true;
  button.textContent = "Uploading...";
  try {
    const profile = await uploadResumeText(file);
    showNotice(
      `Resume uploaded: ${profile.experience_count} roles, ${profile.skill_count} skills.`,
      "success",
    );
    if (profile.status) updateProfileStatus(profile.status);
    await refreshHealth();
  } catch (error) {
    showNotice(error.message, "error");
  } finally {
    button.disabled = false;
    button.textContent = "Upload resume";
  }
}

async function resetResume() {
  const button = $("reset-resume");
  button.disabled = true;
  button.textContent = "Switching...";
  try {
    const profile = await api("/api/profile/resume/reset", { method: "POST", body: "{}" });
    $("resume-file").value = "";
    showNotice(
      `Master resume active: ${profile.experience_count} roles, ${profile.skill_count} skills.`,
      "success",
    );
    await refreshHealth();
  } catch (error) {
    showNotice(error.message, "error");
  } finally {
    button.disabled = false;
    button.textContent = "Use master resume";
  }
}

function profileUrls() {
  return $("profile-urls")
    .value.split("\n")
    .map((value) => value.trim())
    .filter(Boolean);
}

const EXTERNAL_SOURCE_LABELS = { jobscout: "JobScout" };

function externalTag(record) {
  const external = record.external;
  if (!external) return "";
  const source = EXTERNAL_SOURCE_LABELS[external.source] || external.source;
  return external.verification === "unverified" ? source : `${source}: ${external.verification}`;
}

function historyButton(record, onSelect, onEdit) {
  const item = el("div", "history-item");
  item.classList.toggle("active", record.id === state.currentId);
  const select = el("button", "history-select");
  select.type = "button";
  const left = el("div");
  left.appendChild(el("div", "history-title", record.role || record.company || "Untitled role"));
  const tag = externalTag(record);
  left.appendChild(
    el(
      "div",
      "history-sub",
      `${record.company || "Unknown company"} · ${record.status}${tag ? ` · ${tag}` : ""}`,
    ),
  );
  select.appendChild(left);
  if (record.score) {
    select.appendChild(el("div", "history-score", `${Math.round(record.score)}%`));
  }
  select.addEventListener("click", () => onSelect(record));
  const edit = el("button", "history-edit", "Edit");
  edit.type = "button";
  edit.addEventListener("click", () => onEdit(record));
  item.appendChild(select);
  item.appendChild(edit);
  return item;
}

const TRACKER_LABELS = {
  draft: "Draft",
  analyzed: "Analyzed",
  email_drafted: "Email drafted",
  prefilled: "Prefilled",
  submitted: "Applied",
  interviewing: "Interviewing",
  offer: "Offer",
  rejected: "Rejected",
  withdrawn: "Withdrawn",
};

const TRACKER_COLUMNS = [
  { title: "Preparing", statuses: ["analyzed", "email_drafted", "prefilled"] },
  { title: "Applied", statuses: ["submitted"] },
  { title: "Interviewing", statuses: ["interviewing"] },
  { title: "Offer", statuses: ["offer"] },
  { title: "Closed", statuses: ["rejected", "withdrawn"] },
];

function trackerStatus(record) {
  // A job that was analysed but never moved on still counts as being prepared.
  if (record.tracker_status === "draft" && ["analyzed", "generated"].includes(record.status)) {
    return "analyzed";
  }
  return record.tracker_status || "draft";
}

function trackerSince(record) {
  const events = record.tracker_history || [];
  const latest = [...events].reverse().find((event) => event.status === record.tracker_status);
  return new Date((latest && latest.at) || record.updated_at);
}

function shortDate(date) {
  return date.toLocaleDateString(undefined, { day: "numeric", month: "short" });
}

function trackerCard(record) {
  const status = trackerStatus(record);
  const card = el("article", "tracker-card");
  card.classList.toggle("active", record.id === state.currentId);
  card.appendChild(el("div", "history-title", record.role || "Untitled role"));
  card.appendChild(el("div", "history-sub", record.company || "Unknown company"));
  const since = trackerSince(record);
  const days = Math.floor((Date.now() - since.getTime()) / 86400000);
  let when = `${TRACKER_LABELS[status]} ${shortDate(since)}`;
  if (status === "submitted") when += days >= 1 ? ` · ${days} day${days === 1 ? "" : "s"} ago` : " · today";
  const meta = el("div", "tracker-meta", when);
  if (record.score) meta.textContent += ` · ${Math.round(record.score)}% match`;
  card.appendChild(meta);
  const row = el("div", "tracker-actions");
  const select = document.createElement("select");
  select.setAttribute("aria-label", `Status for ${record.role || record.company || "this job"}`);
  Object.entries(TRACKER_LABELS).forEach(([value, label]) => {
    if (value === "draft") return;
    const option = el("option", "", label);
    option.value = value;
    select.appendChild(option);
  });
  select.value = status;
  select.addEventListener("change", () => changeTrackerStatus(record.id, select.value));
  row.appendChild(select);
  const open = el("button", "ghost-button", "Open");
  open.type = "button";
  open.addEventListener("click", () => openApplication(record.id, record.status));
  row.appendChild(open);
  if (record.source_url) {
    const link = el("a", "link-button", "Posting");
    link.href = record.source_url;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    row.appendChild(link);
  }
  card.appendChild(row);
  return card;
}

function renderTracker(applications) {
  const tracked = applications.filter((record) => trackerStatus(record) !== "draft");
  const active = tracked.filter((record) =>
    ["submitted", "interviewing", "offer"].includes(trackerStatus(record)),
  );
  setCount("nav-tracker-count", active.length);
  const summary = $("tracker-summary");
  const board = $("tracker-board");
  clear(summary);
  clear(board);
  if (!tracked.length) {
    board.appendChild(el("div", "muted", "No tracked jobs yet. Analyze a job to start tracking it."));
    return;
  }
  TRACKER_COLUMNS.forEach((column) => {
    const records = tracked
      .filter((record) => column.statuses.includes(trackerStatus(record)))
      .sort((a, b) => trackerSince(b) - trackerSince(a));
    const stat = el("div", "tracker-stat");
    stat.appendChild(el("strong", "", String(records.length)));
    stat.appendChild(el("span", "micro", column.title));
    summary.appendChild(stat);
    const section = el("section", "tracker-column");
    section.appendChild(el("h2", "", `${column.title} (${records.length})`));
    if (!records.length) section.appendChild(el("div", "micro", "Nothing here yet."));
    records.forEach((record) => section.appendChild(trackerCard(record)));
    board.appendChild(section);
  });
}

async function changeTrackerStatus(applicationId, value) {
  try {
    const data = await api(`/api/applications/${applicationId}/tracker`, {
      method: "PATCH",
      body: JSON.stringify({ status: value }),
    });
    if (state.detail && state.currentId === applicationId) {
      state.detail.record = data.application;
      renderApplyWorkflow(state.detail);
    }
    showNotice(`Marked as ${TRACKER_LABELS[value] || readable(value)}.`, "success");
    refreshHistory();
  } catch (error) {
    showNotice(error.message, "error");
    refreshHistory();
  }
}

async function refreshHistory(history = null) {
  try {
    const data = history || (await api("/api/applications?limit=500"));
    renderTracker(data.applications);
    pruneResumeDrafts(data.applications.map((record) => record.id));
    const list = $("history");
    clear(list);
    setCount("nav-history-count", data.applications.length);
    if (!data.applications.length) {
      list.appendChild(el("div", "muted", "No applications yet."));
      return;
    }
    data.applications.forEach((record) => {
      list.appendChild(
        historyButton(
          record,
          (item) => openApplication(item.id, item.status),
          (item) => openSessionDialog(item, "history"),
        ),
      );
    });
  } catch (error) {
    console.error(error);
  }
}

function openSessionDialog(record = null, source = "history") {
  state.sessionDialogSource = source;
  $("session-id").value = record?.id || "";
  $("session-company").value = record?.company || "";
  $("session-role").value = record?.role || "";
  $("session-source-url").value = record?.source_url || "";
  $("session-dialog-title").textContent = record ? "Edit session details" : "Add session";
  $("session-save").textContent = record ? "Save details" : "Add session";
  $("session-error").hidden = true;
  $("session-error").textContent = "";
  const dialog = $("session-dialog");
  if (typeof dialog.showModal === "function") {
    dialog.showModal();
  } else {
    dialog.setAttribute("open", "");
  }
}

async function saveSessionDetails(event) {
  event.preventDefault();
  const applicationId = $("session-id").value.trim();
  const payload = {
    company: $("session-company").value.trim(),
    role: $("session-role").value.trim(),
    source_url: $("session-source-url").value.trim(),
  };
  if (!payload.company && !payload.role && !payload.source_url) {
    $("session-error").hidden = false;
    $("session-error").textContent = "Enter a company, role, or source URL.";
    return;
  }
  const button = $("session-save");
  const label = button.textContent;
  button.disabled = true;
  button.textContent = "Saving...";
  try {
    const data = await api(
      applicationId ? `/api/applications/${applicationId}/details` : "/api/applications/manual",
      { method: applicationId ? "PATCH" : "POST", body: JSON.stringify(payload) },
    );
    $("session-dialog").close();
    showNotice(applicationId ? "Session details saved." : "Draft session added.", "success");
    const history = await api("/api/applications?limit=500");
    refreshHistory(history);
    if (applicationId && applicationId === state.currentId) {
      if (data.application.status === "generating") {
        state.mode = "generation";
        showProgress("generation", "Refreshing documents...");
        poll();
      } else if (state.detail) {
        state.detail.record = data.application;
        renderDetail(state.detail);
      }
    }
  } catch (error) {
    $("session-error").hidden = false;
    $("session-error").textContent = error.message;
  } finally {
    button.disabled = false;
    button.textContent = label;
  }
}

async function openApplication(applicationId, status) {
  stopPolling();
  state.currentId = applicationId;
  hideNotice();
  showView("session");
  try {
    if (status && ["queued", "analyzing", "generating"].includes(status)) {
      state.mode = status === "generating" ? "generation" : "analysis";
      showProgress(state.mode, "Resuming the latest run...");
      poll();
      return;
    }
    const detail = await api(`/api/applications/${applicationId}`);
    renderDetail(detail);
  } catch (error) {
    if (error.status === 404) {
      clearResumeDraft(applicationId);
      state.currentId = null;
      state.detail = null;
    }
    showNotice(error.message, "error");
  }
  refreshHistory();
}

const ORIGIN_LABELS = {
  resume: "Default resume",
  uploaded_resume: "Uploaded resume",
  portfolio: "Portfolio",
  additional_url: "Additional URL",
  user_note: "User note",
  derived: "Derived",
};

function originLabel(origin) {
  return ORIGIN_LABELS[origin] || "Derived";
}

function evidenceOrigin(match) {
  const first = (match.evidence || [])[0];
  return first?.origin || "derived";
}

function currentNotes() {
  return state.detail?.record?.notes || [];
}

function notesPending(record) {
  return Boolean(record.notes_revision && record.notes_revision !== record.notes_validated_revision);
}

async function saveApplicationNotes(entries) {
  const data = await api(`/api/applications/${state.currentId}/notes`, {
    method: "PUT",
    body: JSON.stringify({ notes: entries }),
  });
  state.detail.record = data.application;
  renderAnalysis(state.detail);
  showNotice("Evidence notes saved. Reanalyze when you're ready.", "success");
}

// Notes are linked to a requirement by its wording. Earlier versions cut saved targets to
// 120 characters, so a note saved then still belongs to the requirement it starts.
const LEGACY_NOTE_TARGET_LENGTH = 120;

function sameNoteTarget(noteTarget, target) {
  const saved = String(noteTarget || "").split(/\s+/).join(" ").trim();
  const wanted = String(target || "").split(/\s+/).join(" ").trim();
  if (saved === wanted) return true;
  return saved.length === LEGACY_NOTE_TARGET_LENGTH && wanted.startsWith(saved);
}

function noteEditor(target) {
  const wrapper = document.createElement("details");
  wrapper.className = "note-editor";
  wrapper.appendChild(el("summary", "", "Add evidence note"));
  const body = el("div", "note-editor-body");
  const existing = currentNotes().find((note) => sameNoteTarget(note.target, target));
  const textarea = document.createElement("textarea");
  textarea.className = "note-input";
  textarea.rows = 3;
  textarea.placeholder = `What evidence supports "${target}" for this application?`;
  textarea.value = existing?.text || "";
  body.appendChild(textarea);

  const status = el("div", "micro note-status");
  if (existing) {
    status.textContent = `Status: ${existing.status}${existing.reason ? ` · ${existing.reason}` : ""}`;
  } else {
    status.textContent = "Notes are saved for this application only.";
  }
  body.appendChild(status);

  const save = el("button", "ghost-button", "Save evidence note");
  save.type = "button";
  save.addEventListener("click", async () => {
    const text = textarea.value.trim();
    if (text.length < 10) {
      status.textContent = "Add at least 10 characters.";
      return;
    }
    save.disabled = true;
    try {
      const entries = currentNotes()
        .filter((note) => !sameNoteTarget(note.target, target))
        .map((note) => ({ target: note.target, text: note.text }));
      entries.push({ target, text });
      await saveApplicationNotes(entries);
    } catch (error) {
      status.textContent = error.message;
      save.disabled = false;
    }
  });
  body.appendChild(save);

  if (existing) {
    const remove = el("button", "ghost-button", "Remove note");
    remove.type = "button";
    remove.addEventListener("click", async () => {
      remove.disabled = true;
      try {
        const entries = currentNotes()
          .filter((note) => !sameNoteTarget(note.target, target))
          .map((note) => ({ target: note.target, text: note.text }));
        await saveApplicationNotes(entries);
      } catch (error) {
        status.textContent = error.message;
        remove.disabled = false;
      }
    });
    body.appendChild(remove);
  }
  wrapper.appendChild(body);
  return wrapper;
}

async function refreshResumeEvidence() {
  if (!state.currentId || state.revalidating) return;
  state.revalidating = true;
  const button = $("refresh-resume-button");
  button.disabled = true;
  button.textContent = "Reading your resume...";
  try {
    await api(`/api/applications/${state.currentId}/refresh-profile`, {
      method: "POST",
      body: "{}",
    });
    showProgress("revalidation", "Rescoring with your latest resume...");
    stopPolling();
    poll();
  } catch (error) {
    state.revalidating = false;
    showNotice(error.message, "error");
    button.disabled = false;
    button.textContent = "Use my latest resume";
  }
}

async function revalidateNotes() {
  if (!state.currentId || state.revalidating) return;
  state.revalidating = true;
  const button = $("revalidate-button");
  button.disabled = true;
  button.textContent = "Revalidating...";
  try {
    await api(`/api/applications/${state.currentId}/revalidate`, {
      method: "POST",
      body: "{}",
    });
    showProgress("revalidation", "Reanalyzing evidence notes...");
    stopPolling();
    poll();
  } catch (error) {
    state.revalidating = false;
    showNotice(error.message, "error");
    button.disabled = false;
    button.textContent = "Reanalyze notes";
  }
}

function renderProvenance(detail) {
  const analysis = detail.analysis || {};
  const profile = detail.profile || {};
  const provenance = analysis.provenance || profile.provenance || {};
  const counts = provenance.evidence_counts || {};
  const chips = $("provenance-chips");
  clear(chips);
  Object.entries(counts)
    .sort((a, b) => b[1] - a[1])
    .forEach(([origin, count]) => {
      chips.appendChild(el("span", `chip origin-${origin}`, `${originLabel(origin)}: ${count}`));
    });
  if (!chips.children.length) chips.appendChild(el("span", "micro", "No source breakdown available."));

  const resume = provenance.resume_name || "resume";
  const portfolio = provenance.portfolio_cached ? "portfolio loaded" : "portfolio unavailable";
  $("provenance-summary").textContent = `${resume} · ${portfolio}`;

  const details = $("provenance-detail-list");
  clear(details);
  const list = document.createElement("ul");
  list.className = "recommendations";
  Object.entries(counts)
    .sort((a, b) => b[1] - a[1])
    .forEach(([origin, count]) => {
      list.appendChild(el("li", "", `${originLabel(origin)}: ${count} evidence item(s)`));
    });
  if (provenance.portfolio_url) {
    list.appendChild(el("li", "", `Portfolio source: ${provenance.portfolio_url}`));
  }
  (provenance.extra_urls || []).forEach((url) => list.appendChild(el("li", "", `Additional source: ${url}`)));
  details.appendChild(list);

  const keywordSources = analysis.keyword_sources || {};
  const keywordDetails = document.createElement("details");
  keywordDetails.className = "evidence";
  keywordDetails.appendChild(el("summary", "", "Per-keyword evidence support"));
  const keywordList = document.createElement("ul");
  keywordList.className = "recommendations";
  Object.entries(keywordSources)
    .slice(0, 40)
    .forEach(([keyword, sources]) => {
      const value = Array.isArray(sources) && sources.length ? sources.join("; ") : "No evidence found";
      keywordList.appendChild(el("li", "", `${keyword}: ${value}`));
    });
  keywordDetails.appendChild(keywordList);
  details.appendChild(keywordDetails);
}

function renderDetail(detail) {
  state.detail = detail;
  const record = detail.record;
  const role = [record.role, record.company].filter(Boolean).join(" at ") || "This job";
  if (record.status === "draft") {
    loadJobIntoForm(record, `${role} is ready in the Analyze form. Click Analyze match to start.`);
    return;
  }
  if (record.status === "needs_paste" || (record.status === "error" && !detail.analysis)) {
    const reason = record.message || "The last run could not read this job.";
    loadJobIntoForm(
      record,
      `${role}: ${reason} Click Analyze match to try again, or paste the description first.`,
      "warning",
    );
    return;
  }
  if (record.status === "error") {
    showNotice(record.message || "The run failed.", "error");
    $("progress-card").hidden = true;
    $("result").hidden = true;
    showView("analyze");
    return;
  }
  if (!detail.analysis || !detail.job) {
    showNotice("The analysis is not ready yet.", "warning");
    return;
  }
  hideNotice();
  setSessionNav(record);
  $("progress-card").hidden = true;
  $("result").hidden = false;
  renderAnalysis(detail);
  renderGenerated(detail);
  refreshHistory();
}

function renderAnalysis(detail) {
  const analysis = detail.analysis;
  const job = detail.job;
  const record = detail.record;

  $("result-company").textContent = [job.company, job.location].filter(Boolean).join(" · ") || "Target role";
  $("result-title").textContent = job.title || "Target role";
  $("result-summary").textContent = job.summary || "";

  const finalScore = detail.score || null;
  const scoreStatus = finalScore?.status || "pending";
  const hasScore = finalScore && ["current", "provisional", "legacy"].includes(scoreStatus);
  const score = hasScore ? Math.round(finalScore.value) : 0;
  const ring = $("score-ring");
  const color = score >= 85 ? "#34d399" : score >= 70 ? "#60a5fa" : score >= 55 ? "#fbbf24" : "#f87171";
  ring.style.background = hasScore
    ? `conic-gradient(${color} ${score}%, #1e293b ${score}%)`
    : "#1e293b";
  $("score-value").textContent = hasScore ? `${score}%` : "—";
  $("score-label").textContent = hasScore
    ? scoreStatus === "provisional"
      ? "Provisional match"
      : scoreStatus === "legacy"
        ? "Legacy match"
        : "Final resume match"
    : "Match pending";
  $("score-label").style.color = hasScore ? color : "var(--muted)";
  $("score-basis").textContent =
    finalScore?.summary || detail.record?.score_summary || "Generate a resume to calculate the final match.";

  const chips = $("top-chips");
  clear(chips);
  const musts = analysis.matches.filter(
    (item) =>
      item.importance === "must_have" &&
      !["Education", "Experience", "Responsibility", "Certification"].includes(item.category),
  );
  musts.slice(0, 12).forEach((match) => {
    chips.appendChild(el("span", `chip ${match.status}`, match.skill));
  });
  if (!musts.length) chips.appendChild(el("span", "chip", "No must-have skills detected"));

  renderBreakdown(analysis);
  renderScoreAudit(hasScore ? finalScore : null);
  renderSkillLists(analysis);
  renderEvidence(analysis);
  renderProvenance(detail);
  renderApplyWorkflow(detail);
  renderRecommendations(analysis, job);
  renderKeywords(analysis);
  renderWarnings([...(analysis.warnings || []), ...(job.warnings || [])]);

  const pending = notesPending(record);
  const button = $("generate-button");
  button.disabled = pending;
  button.textContent = pending
    ? "Reanalyze notes to generate"
    : record.status === "generated"
      ? "Regenerate tailored resume"
      : "Generate tailored resume";
  const revalidate = $("revalidate-button");
  revalidate.hidden = !pending;
  revalidate.disabled = false;
  revalidate.textContent = "Reanalyze notes";
  const refresh = $("refresh-resume-button");
  refresh.hidden = !["analyzed", "generated"].includes(record.status);
  refresh.disabled = false;
  refresh.textContent = "Use my latest resume";
}

function renderApplyWorkflow(detail) {
  const record = detail.record || {};
  const tracker = $("tracker-status");
  if (tracker) tracker.value = record.tracker_status || "draft";
  const contacts = $("contact-list");
  if (contacts) {
    clear(contacts);
    (record.contacts || []).forEach((contact) => {
      const label = `${contact.email}${contact.name ? ` · ${contact.name}` : ""}`;
      contacts.appendChild(el("span", "chip", label));
    });
    if (!(record.contacts || []).length) {
      contacts.appendChild(el("span", "micro", "No public contact found; add one manually."));
    }
  }
  const draft = record.email_draft;
  if ($("email-draft")) $("email-draft").value = draft ? draft.body : "";
  $("email-actions").hidden = !draft;
  const hint = $("email-hint");
  hint.hidden = !draft;
  if (draft) {
    $("mailto-link").href = `mailto:${encodeURIComponent(draft.to)}?subject=${encodeURIComponent(draft.subject)}&body=${encodeURIComponent(draft.body)}`;
    $("eml-link").href = `/api/applications/${record.id}/email.eml`;
    const hasResume = (record.artifacts || []).some((item) =>
      ["resume.pdf", "resume.docx"].includes(item.filename),
    );
    hint.textContent = hasResume
      ? "Nothing is sent from here. The downloaded email already has your resume (and cover letter, if written) attached: open it in Outlook, or in Apple Mail use Message > Send Again. \"Open in email client\" can't carry attachments, so attach the resume yourself there."
      : "Nothing is sent from here. Generate the resume first if you want it attached to the downloaded email.";
  }
  renderCoverLetter(record);
  renderPrefillAvailability();
}

function extensionInstalled() {
  return document.documentElement.dataset.jobAssistExtension === "1";
}

function renderPrefillAvailability() {
  const installed = extensionInstalled();
  $("prefill-form").hidden = !installed;
  $("prefill-hint").hidden = installed;
}

function renderCoverLetter(record) {
  const letter = record.cover_letter;
  const writing = letter && letter.status === "writing";
  const ready = letter && letter.status === "ready";
  const button = $("write-cover-letter");
  button.disabled = Boolean(writing) || !["analyzed", "generated"].includes(record.status);
  button.textContent = writing ? "Writing..." : ready ? "Rewrite cover letter" : "Write cover letter";
  const status = $("cover-letter-status");
  if (writing) status.textContent = "Writing from your evidence. This can take a minute or two.";
  else if (letter && letter.status === "error") status.textContent = letter.message;
  else if (ready) status.textContent = letter.message || "Every sentence passed the truthfulness checks.";
  else status.textContent = "Written only from your resume evidence";
  const text = $("cover-letter-text");
  if (text.dataset.appId !== record.id) {
    text.dataset.appId = record.id || "";
    text.dataset.dirty = "";
    text.value = "";
  }
  if (ready && document.activeElement !== text && text.dataset.dirty !== "1") {
    text.value = letter.text;
  }
  text.hidden = !ready;
  for (const id of ["save-cover-letter", "copy-cover-letter", "cover-letter-docx", "cover-letter-txt"]) {
    $(id).hidden = !ready;
  }
  if (ready) {
    $("cover-letter-docx").href = `/api/applications/${record.id}/cover-letter.docx`;
    $("cover-letter-txt").href = `/api/applications/${record.id}/cover-letter.txt`;
  }
  const removed = (ready && letter.removed) || [];
  $("cover-letter-removed").hidden = !removed.length;
  const list = $("cover-letter-removed-list");
  clear(list);
  removed.forEach((sentence) => list.appendChild(el("li", "micro", sentence)));
  if (writing) scheduleCoverLetterPoll(record.id);
}

let coverLetterTimer = null;

function scheduleCoverLetterPoll(applicationId) {
  if (coverLetterTimer) return;
  coverLetterTimer = setTimeout(async () => {
    coverLetterTimer = null;
    if (state.currentId !== applicationId) return;
    try {
      const detail = await api(`/api/applications/${applicationId}`);
      if (state.currentId !== applicationId) return;
      state.detail = detail;
      renderCoverLetter(detail.record || {});
      const letter = (detail.record || {}).cover_letter;
      if (letter && letter.status === "ready") showNotice("Cover letter ready. Review it before using it.", "success");
      if (letter && letter.status === "error") showNotice(letter.message, "error");
    } catch (error) {
      showNotice(error.message, "error");
    }
  }, 2500);
}

async function writeCoverLetter() {
  if (!state.currentId) return;
  try {
    const data = await api(`/api/applications/${state.currentId}/cover-letter`, {
      method: "POST",
      body: "{}",
    });
    $("cover-letter-text").dataset.dirty = "";
    state.detail.record = data.application;
    renderCoverLetter(data.application);
  } catch (error) {
    showNotice(error.message, "error");
  }
}

async function saveCoverLetter() {
  if (!state.currentId) return;
  try {
    const data = await api(`/api/applications/${state.currentId}/cover-letter`, {
      method: "PUT",
      body: JSON.stringify({ text: $("cover-letter-text").value }),
    });
    $("cover-letter-text").dataset.dirty = "";
    state.detail.record = data.application;
    renderCoverLetter(data.application);
    showNotice("Cover letter edits saved.", "success");
  } catch (error) {
    showNotice(error.message, "error");
  }
}

async function copyCoverLetter() {
  try {
    await navigator.clipboard.writeText($("cover-letter-text").value);
    showNotice("Cover letter copied.", "success");
  } catch {
    $("cover-letter-text").select();
    showNotice("Select-all done; press Cmd+C to copy.", "warning");
  }
}

function renderBreakdown(analysis) {
  const container = $("breakdown");
  clear(container);
  const report = analysis.score_report;
  let definitions;
  if (report && report.candidate_suitability) {
    definitions = [
      ["Candidate fit", report.candidate_suitability],
      ["Evidence coverage", report.evidence_coverage],
      ["Profile keywords", report.keyword_coverage],
    ];
  } else {
    const score = analysis.score;
    definitions = [
      ["Must-have", { value: score.must_have, max: 50 }],
      ["Nice-to-have", { value: score.nice_to_have, max: 15 }],
      ["Role fit", { value: score.responsibilities, max: 15 }],
      ["Certs", { value: score.certifications, max: 5 }],
      ["Seniority", { value: score.seniority, max: 5 }],
    ];
  }
  definitions.forEach(([label, metric]) => {
    const maximum = metric.maximum ?? metric.max ?? 100;
    const value = Math.max(0, Math.min(Number(metric.value) || 0, maximum));
    const card = el("div", "breakdown-card");
    card.appendChild(el("span", "", label));
    card.appendChild(el("strong", "", value.toFixed(1)));
    const track = el("div", "breakdown-track");
    const fill = el("div", "breakdown-fill");
    fill.style.width = `${maximum ? (value / maximum) * 100 : 0}%`;
    track.appendChild(fill);
    card.appendChild(track);
    if (metric.explanation) {
      const note = el("span", "breakdown-note", metric.explanation);
      note.title = metric.explanation;
      card.appendChild(note);
    }
    container.appendChild(card);
  });
  if (report && report.components) {
    Object.entries(report.components).forEach(([key, metric]) => {
      const card = el("div", "breakdown-card component-card");
      card.appendChild(el("span", "", key.replaceAll("_", " ")));
      card.appendChild(el("strong", "", Number(metric.value || 0).toFixed(1)));
      const track = el("div", "breakdown-track");
      const fill = el("div", "breakdown-fill");
      const maximum = metric.maximum || 100;
      fill.style.width = `${Math.min(100, (Number(metric.value || 0) / maximum) * 100)}%`;
      track.appendChild(fill);
      card.appendChild(track);
      if (metric.explanation) {
        const note = el("span", "breakdown-note", metric.explanation);
        note.title = metric.explanation;
        card.appendChild(note);
      }
      container.appendChild(card);
    });
  }
}

const SCORE_COMPONENTS = [
  ["must_have", "Must-have"],
  ["nice_to_have", "Nice-to-have"],
  ["responsibilities", "Responsibilities"],
  ["experience", "Experience"],
  ["education", "Education"],
  ["seniority", "Seniority"],
  ["certifications", "Certifications"],
];

const AUDIT_CLASSES = {
  strong: { label: "Strong", dot: "matched" },
  partial: { label: "Partial", dot: "partial" },
  unsupported: { label: "Unsupported", dot: "missing" },
  contradicted: { label: "Contradicted", dot: "missing" },
};

// Same thresholds as the final score's own counts (final_score._counts).
function auditClass(item) {
  const credit = Number(item.credit) || 0;
  if (item.evidence_class === "contradicted" || credit < 0) return "contradicted";
  if (credit >= 1) return "strong";
  if (credit > 0) return "partial";
  return "unsupported";
}

// Placeholder rows for a part of the job with no requirements: they hold neutral credit,
// and are not requirements to check.
function isNeutralAuditItem(item) {
  return /no explicit .* requirement|no certification requirement/i.test(item.explanation || "");
}

function auditLine(item) {
  const kind = auditClass(item);
  const line = el("div", `skill-line audit-line ${AUDIT_CLASSES[kind].dot}`);
  line.appendChild(el("span", "skill-dot"));
  const body = el("div", "audit-body");
  const head = el("div", "audit-head");
  head.appendChild(el("span", "audit-requirement", item.requirement));
  head.appendChild(el("span", `audit-tag ${kind}`, AUDIT_CLASSES[kind].label));
  head.appendChild(el("span", "audit-points", `${(Number(item.points) || 0).toFixed(1)} pts`));
  body.appendChild(head);
  if (item.explanation) body.appendChild(el("span", "skill-note", item.explanation));
  const evidence = (item.evidence || []).find((entry) => entry.text);
  if (evidence) {
    const source = evidence.source ? `${evidence.source}: ` : "";
    body.appendChild(el("span", "skill-note audit-evidence", `Resume: ${source}${evidence.text}`));
  }
  line.appendChild(body);
  return line;
}

function renderScoreAudit(finalScore) {
  const panel = $("score-audit-panel");
  const container = $("score-audit");
  if (!panel || !container) return;
  clear(container);
  const items = (finalScore?.audit || []).filter((item) => !isNeutralAuditItem(item));
  panel.hidden = !items.length;
  if (!items.length) return;
  const totals = { strong: 0, partial: 0, unsupported: 0, contradicted: 0 };
  items.forEach((item) => {
    totals[auditClass(item)] += 1;
  });
  const parts = [`${totals.strong} strong`, `${totals.partial} partial`, `${totals.unsupported} unsupported`];
  if (totals.contradicted) parts.push(`${totals.contradicted} contradicted`);
  $("score-audit-summary").textContent = parts.join(" · ");

  const known = new Set(SCORE_COMPONENTS.map(([key]) => key));
  const groups = [...SCORE_COMPONENTS, ["", "Other requirements"]];
  groups.forEach(([key, label]) => {
    const members = items.filter((item) =>
      key ? item.component === key : !known.has(item.component || ""),
    );
    if (!members.length) return;
    const order = { contradicted: 0, unsupported: 1, partial: 2, strong: 3 };
    members.sort((a, b) => order[auditClass(a)] - order[auditClass(b)]);
    const group = el("div", "audit-group");
    const heading = el("div", "audit-group-heading");
    heading.appendChild(el("span", "", label));
    const earned = members.reduce((sum, item) => sum + (Number(item.points) || 0), 0);
    heading.appendChild(el("span", "micro", `${earned.toFixed(1)} pts`));
    group.appendChild(heading);
    members.forEach((item) => group.appendChild(auditLine(item)));
    container.appendChild(group);
  });
}

function skillLine(match) {
  const line = el("div", `skill-line ${match.status}`);
  line.appendChild(el("span", "skill-dot"));
  const body = el("div");
  body.appendChild(el("span", "", match.skill));
  const explanation = match.explanation || match.note;
  if (explanation) body.appendChild(el("span", "skill-note", explanation));
  line.appendChild(body);
  return line;
}

const MATCH_RANK = { matched: 2, partial: 1, missing: 0 };

// A job can list the same requirement twice, for example as a must-have and as a
// responsibility. Show it once, with its best result.
function uniqueMatches(matches) {
  const best = new Map();
  matches.forEach((match) => {
    const key = String(match.skill || "").split(/\s+/).join(" ").trim().toLowerCase();
    const current = best.get(key);
    if (!current || (MATCH_RANK[match.status] ?? 0) > (MATCH_RANK[current.status] ?? 0)) {
      best.set(key, match);
    }
  });
  return [...best.values()];
}

function renderSkillLists(analysis) {
  const unique = uniqueMatches(analysis.matches);
  const matched = unique.filter((item) => item.status === "matched");
  const gaps = unique.filter((item) => item.status !== "matched");
  $("matched-count").textContent = `${matched.length} matched`;
  $("missing-count").textContent = `${gaps.length} gaps`;
  const matchedList = $("matched-list");
  const gapList = $("gap-list");
  clear(matchedList);
  clear(gapList);
  if (!matched.length) matchedList.appendChild(el("div", "muted", "No direct matches found."));
  matched.forEach((match) => matchedList.appendChild(skillLine(match)));
  if (!gaps.length) gapList.appendChild(el("div", "muted", "No gaps detected."));
  gaps.forEach((match) => {
    // The note belongs to this requirement: keep it under the requirement's own text,
    // inside the item, so the divider falls after the note and not before it.
    const item = el("div", "gap-item");
    const line = skillLine(match);
    const body = line.lastElementChild;
    const note = currentNotes().find((entry) => sameNoteTarget(entry.target, match.skill));
    if (note) body.appendChild(el("div", "micro note-status", `${note.status}: ${note.reason}`));
    body.appendChild(noteEditor(match.skill));
    item.appendChild(line);
    gapList.appendChild(item);
  });
}

function renderEvidence(analysis) {
  const container = $("evidence-list");
  clear(container);
  analysis.matches.forEach((match) => {
    if (!match.evidence || !match.evidence.length) return;
    const details = document.createElement("details");
    details.className = "evidence";
    const summary = document.createElement("summary");
    summary.appendChild(el("span", "", match.skill));
    summary.appendChild(el("span", `chip ${match.status}`, match.evidence_class || match.status));
    summary.appendChild(
      el("span", `origin-badge origin-${evidenceOrigin(match)}`, originLabel(evidenceOrigin(match))),
    );
    details.appendChild(summary);
    const body = el("div", "evidence-body");
    match.evidence.forEach((evidence) => {
      body.appendChild(el("div", "evidence-source", evidence.source));
      body.appendChild(el("div", "evidence-text", evidence.text));
    });
    details.appendChild(body);
    container.appendChild(details);
  });
  if (!container.children.length) {
    container.appendChild(el("div", "muted", "No supporting evidence was found for the job requirements."));
  }
}

function renderRecommendations(analysis, job) {
  const list = $("recommendations");
  clear(list);
  const items = [...(analysis.recommendations || [])];
  if (job.role_family) items.push(`Detected role family: ${job.role_family.replaceAll("_", " ")}.`);
  if (job.seniority) items.push(`Detected seniority: ${job.seniority}.`);
  items.forEach((item) => list.appendChild(el("li", "", item)));
}

function renderKeywords(analysis) {
  const wrap = $("keyword-wrap");
  clear(wrap);
  const entries = Object.entries(analysis.keyword_coverage || {});
  const covered = entries.filter(([, present]) => present).length;
  const pct = entries.length ? Math.round((covered / entries.length) * 1000) / 10 : 100;
  $("keyword-pct").textContent = `${covered} of ${entries.length} keywords (${pct.toFixed(1)}%)`;
  entries
    .sort((a, b) => Number(a[1]) - Number(b[1]))
    .forEach(([keyword, present]) => {
      const sources = (analysis.keyword_sources || {})[keyword] || [];
      const origins = (analysis.keyword_origins || {})[keyword] || [];
      const chip = el(
        "span",
        `keyword ${present ? "present" : ""} ${origins.length ? `origin-${origins[0]}` : ""}`,
        keyword,
      );
      chip.title = sources.length
        ? `Supported by: ${sources.join("; ")}`
        : "No evidence found in your profile or portfolio.";
      wrap.appendChild(chip);
    });
  if (!entries.length) wrap.appendChild(el("div", "muted", "No keywords detected."));

  const suggestions = $("keyword-suggestions");
  clear(suggestions);
  (analysis.keyword_suggestions || []).forEach((item) => {
    const box = el("div", "suggestion");
    box.appendChild(el("strong", "", item.keyword));
    if (item.origin === "semantic") box.appendChild(el("span", "suggestion-badge", "Possible profile edit"));
    box.appendChild(el("div", "", item.suggestion));
    if (item.evidence) box.appendChild(el("span", "micro", `Evidence: ${item.evidence}`));
    else if (item.source) box.appendChild(el("span", "micro", `Based on ${item.source}`));
    box.appendChild(el("div", "micro", "No supporting evidence found; this is not proof the skill is absent."));
    box.appendChild(noteEditor(item.keyword));
    suggestions.appendChild(box);
  });
}

function renderWarnings(warnings) {
  const unique = [...new Set((warnings || []).filter(Boolean))];
  const panel = $("warning-panel");
  const list = $("warnings");
  clear(list);
  panel.hidden = unique.length === 0;
  unique.forEach((warning) => list.appendChild(el("li", "", warning)));
}

function renderGenerated(detail) {
  const record = detail.record;
  const generated = $("generated");
  const artifacts = record.artifacts || [];
  const hasArtifacts = artifacts.length > 0 && record.status === "generated";
  generated.hidden = !hasArtifacts;
  $("resume-editor").hidden = true;
  state.resumeDraft = null;
  if (!hasArtifacts) return;

  const metadata = detail.metadata || {};
  const rawMethod = String(metadata.method || "");
  const usedLlm = rawMethod.startsWith("llm");
  const method =
    rawMethod === "manual-edit" ? "Manually edited" : usedLlm ? "LLM-tailored" : "Deterministic";
  const model = metadata.model && usedLlm ? ` · ${metadata.model}` : "";
  const sourceCounts = metadata.evidence_sources?.evidence_counts || {};
  const sourceMix = Object.entries(sourceCounts)
    .sort((a, b) => b[1] - a[1])
    .map(([origin, count]) => `${originLabel(origin)} ${count}`)
    .join(" · ");
  $("generation-method").textContent = `${method}${model}${sourceMix ? ` · ${sourceMix}` : ""}`;
  const downloads = $("downloads");
  clear(downloads);
  const labels = { pdf: "Download PDF", docx: "Download DOCX", markdown: "Markdown", html: "HTML" };
  artifacts.forEach((artifact) => {
    const link = document.createElement("a");
    link.className = "download-button";
    link.href = `/api/applications/${record.id}/artifacts/${artifact.filename}?download=1`;
    link.textContent = labels[artifact.kind] || artifact.filename;
    link.target = "_self";
    link.setAttribute("download", artifact.filename);
    downloads.appendChild(link);
  });

  const preview = $("resume-preview");
  preview.onload = openPreviewLinksInNewTab;
  const htmlArtifact = artifacts.find((artifact) => artifact.kind === "html");
  if (htmlArtifact) {
    preview.src = `/api/applications/${record.id}/artifacts/${htmlArtifact.filename}?v=${Date.now()}`;
  }

  renderAts(detail.ats_report);
  renderValidation(detail.validation);
  restoreResumeDraft(detail);
}

// Sites such as GitHub refuse to load inside a frame, and those that do would replace the
// preview, so web links in the resume preview always open in a new tab. Older resumes were
// generated without target="_blank", so this is applied when the preview loads.
function openPreviewLinksInNewTab() {
  let doc = null;
  try {
    doc = $("resume-preview").contentDocument;
  } catch (_) {
    return;
  }
  if (!doc) return;
  doc.querySelectorAll('a[href^="http"]').forEach((link) => {
    link.target = "_blank";
    link.rel = "noopener noreferrer";
  });
}

function restoreResumeDraft(detail) {
  const applicationId = detail.record.id;
  const saved = loadResumeDraft(applicationId);
  if (!saved) return;
  if (saved.baseFingerprint !== resumeFingerprint(detail.resume)) {
    clearResumeDraft(applicationId);
    return;
  }
  state.currentId = applicationId;
  state.detail = detail;
  state.resumeDraft = cloneResume(saved.resume);
  state.resumeDraftBase = saved.baseFingerprint;
  renderResumeEditor();
  $("resume-editor").hidden = false;
  if (state.lastRestoredDraft !== applicationId) {
    state.lastRestoredDraft = applicationId;
    showNotice("Restored your unsaved resume edits.", "success");
  }
}

function cloneResume(resume) {
  return JSON.parse(JSON.stringify(resume));
}

function parseLineList(value) {
  return String(value || "")
    .split("\n")
    .map((line) => line.trim().replace(/^[-*•]\s*/, ""))
    .filter(Boolean);
}

function parseInlineList(value) {
  return String(value || "")
    .split(/[,;]/)
    .map((item) => item.trim())
    .filter(Boolean);
}

function resumeDateRank(value) {
  const text = String(value || "").trim();
  if (text.toLowerCase() === "present") return 999912;
  const match = /^([A-Za-z]{3})\s+(\d{4})$/.exec(text);
  if (!match) return 0;
  const months = {
    jan: 1,
    feb: 2,
    mar: 3,
    apr: 4,
    may: 5,
    jun: 6,
    jul: 7,
    aug: 8,
    sep: 9,
    oct: 10,
    nov: 11,
    dec: 12,
  };
  return Number(match[2]) * 100 + (months[match[1].slice(0, 3).toLowerCase()] || 0);
}

function roleListFor(entry) {
  const roles = entry.roles?.length
    ? entry.roles
    : [{ role: entry.role || "", start: entry.start || "", end: entry.end || "" }];
  return roles.map((role) => ({
    role: role.role || "",
    start: role.start || "",
    end: role.end || "",
  }));
}

function applyDataset(node, values) {
  Object.entries(values || {}).forEach(([key, value]) => {
    node.dataset[key] = String(value);
  });
}

function editorInput(parent, label, value, dataset) {
  const wrapper = el("label", "editor-field", label);
  const input = el("input", "note-input");
  input.type = "text";
  input.value = value || "";
  applyDataset(input, dataset);
  wrapper.appendChild(input);
  parent.appendChild(wrapper);
  return input;
}

function editorTextarea(parent, label, value, dataset) {
  const wrapper = el("label", "editor-field", label);
  const textarea = el("textarea", "note-input");
  textarea.value = value || "";
  applyDataset(textarea, dataset);
  wrapper.appendChild(textarea);
  parent.appendChild(wrapper);
  return textarea;
}

function addButton(label, handler) {
  const button = el("button", "icon-button", "+");
  button.type = "button";
  button.title = label;
  button.setAttribute("aria-label", label);
  button.addEventListener("click", handler);
  return button;
}

function removeButton(label, handler) {
  const button = el("button", "icon-button danger", "×");
  button.type = "button";
  button.title = label;
  button.setAttribute("aria-label", label);
  button.addEventListener("click", handler);
  return button;
}

function editorSection(title, addHandler) {
  const section = el("div", "resume-editor-section");
  const head = el("div", "resume-editor-section-head");
  head.appendChild(el("h4", "", title));
  if (addHandler) head.appendChild(addButton(`Add ${title.toLowerCase()}`, addHandler));
  section.appendChild(head);
  const body = el("div", "resume-editor-section-body");
  section.appendChild(body);
  return { section, body };
}

function editorItem(parent, title, removeHandler) {
  const item = el("div", "editor-item");
  const head = el("div", "editor-item-head");
  head.appendChild(el("span", "editor-item-title", title));
  head.appendChild(removeButton(`Remove ${title}`, removeHandler));
  item.appendChild(head);
  const body = el("div", "editor-fields");
  item.appendChild(body);
  parent.appendChild(item);
  return body;
}

function syncResumeDraftFromEditor() {
  const draft = state.resumeDraft;
  if (!draft) return;
  const editor = $("resume-editor");
  const summary = editor.querySelector('[data-resume-field="summary"]');
  if (summary) draft.summary = summary.value.trim();

  editor.querySelectorAll("[data-skill-field]").forEach((node) => {
    const group = draft.skills?.[Number(node.dataset.skillIndex)];
    if (!group) return;
    const field = node.dataset.skillField;
    group[field] = field === "items" ? parseInlineList(node.value) : node.value.trim();
  });

  editor.querySelectorAll("[data-experience-field]").forEach((node) => {
    const entry = draft.experience?.[Number(node.dataset.experienceIndex)];
    if (!entry) return;
    const field = node.dataset.experienceField;
    entry[field] = field === "bullets" ? parseLineList(node.value) : node.value.trim();
  });

  editor.querySelectorAll("[data-role-field]").forEach((node) => {
    const entry = draft.experience?.[Number(node.dataset.experienceIndex)];
    if (!entry) return;
    if (!entry.roles?.length) entry.roles = roleListFor(entry);
    const index = Number(node.dataset.roleIndex);
    while (entry.roles.length <= index) {
      entry.roles.push({ role: "", start: "", end: "" });
    }
    entry.roles[index][node.dataset.roleField] = node.value.trim();
  });

  (draft.experience || []).forEach((entry) => {
    if (!entry.roles?.length) return;
    const starts = entry.roles.map((role) => role.start).filter(Boolean);
    const ends = entry.roles.map((role) => role.end).filter(Boolean);
    entry.role = entry.roles[0].role || entry.role;
    entry.start = starts.sort((a, b) => resumeDateRank(a) - resumeDateRank(b))[0] || "";
    entry.end = entry.roles.some((role) => role.end.toLowerCase() === "present")
      ? "Present"
      : ends.sort((a, b) => resumeDateRank(a) - resumeDateRank(b))[ends.length - 1] || "";
  });

  editor.querySelectorAll("[data-project-field]").forEach((node) => {
    const project = draft.projects?.[Number(node.dataset.projectIndex)];
    if (!project) return;
    const field = node.dataset.projectField;
    project[field] = field === "bullets" ? parseLineList(node.value) : node.value.trim();
  });
  persistResumeDraft();
}

function renderResumeEditor() {
  const editor = $("resume-editor");
  const draft = state.resumeDraft;
  clear(editor);
  if (!draft) {
    editor.appendChild(el("p", "muted", "Resume content is unavailable."));
    return;
  }
  draft.skills = draft.skills || [];
  draft.experience = draft.experience || [];
  draft.projects = draft.projects || [];
  const sections = el("div", "resume-editor-sections");

  const summary = editorSection("Career Summary");
  editorTextarea(summary.body, "Targeted summary", draft.summary || "", {
    resumeField: "summary",
  });
  sections.appendChild(summary.section);

  const skills = editorSection("Skills", () => {
    syncResumeDraftFromEditor();
    draft.skills.push({ category: "New category", items: [] });
    renderResumeEditor();
  });
  draft.skills.forEach((group, index) => {
    const body = editorItem(skills.body, group.category || `Skill group ${index + 1}`, () => {
      syncResumeDraftFromEditor();
      draft.skills.splice(index, 1);
      renderResumeEditor();
    });
    editorInput(body, "Category", group.category || "", {
      skillIndex: index,
      skillField: "category",
    });
    editorTextarea(body, "Items (comma or line separated)", (group.items || []).join(", "), {
      skillIndex: index,
      skillField: "items",
    });
  });
  sections.appendChild(skills.section);

  const experience = editorSection("Professional Experience", () => {
    syncResumeDraftFromEditor();
    draft.experience.push({ company: "", role: "", location: "", bullets: [""], roles: [] });
    renderResumeEditor();
  });
  draft.experience.forEach((entry, index) => {
    const roles = roleListFor(entry);
    const roleNames = roles.map((role) => role.role).filter(Boolean).join(" / ");
    const title = `${entry.company || "Company"} — ${roleNames || "Role"}`;
    const body = editorItem(experience.body, title, () => {
      syncResumeDraftFromEditor();
      draft.experience.splice(index, 1);
      renderResumeEditor();
    });
    editorInput(body, "Company", entry.company || "", {
      experienceIndex: index,
      experienceField: "company",
    });
    editorInput(body, "Location", entry.location || "", {
      experienceIndex: index,
      experienceField: "location",
    });

    const rolesWrap = el("div", "editor-roles");
    rolesWrap.appendChild(el("span", "editor-subtitle", "Roles"));
    roles.forEach((role, roleIndex) => {
      const roleBody = editorItem(
        rolesWrap,
        role.role || `Role ${roleIndex + 1}`,
        () => {
          syncResumeDraftFromEditor();
          entry.roles = roleListFor(entry);
          entry.roles.splice(roleIndex, 1);
          renderResumeEditor();
        },
      );
      editorInput(roleBody, "Role", role.role || "", {
        experienceIndex: index,
        roleIndex,
        roleField: "role",
      });
      editorInput(roleBody, "Start", role.start || "", {
        experienceIndex: index,
        roleIndex,
        roleField: "start",
      });
      editorInput(roleBody, "End", role.end || "", {
        experienceIndex: index,
        roleIndex,
        roleField: "end",
      });
    });
    const roleActions = el("div", "editor-role-actions");
    roleActions.appendChild(
      addButton("Add role", () => {
        syncResumeDraftFromEditor();
        entry.roles = roleListFor(entry);
        entry.roles.push({ role: "", start: "", end: "" });
        renderResumeEditor();
      }),
    );
    roleActions.appendChild(el("span", "muted", "Add role"));
    body.appendChild(roleActions);
    body.appendChild(rolesWrap);

    editorTextarea(body, "Bullets (one per line)", (entry.bullets || []).join("\n"), {
      experienceIndex: index,
      experienceField: "bullets",
    });
    const bulletActions = el("div", "editor-role-actions");
    bulletActions.appendChild(
      addButton("Add bullet", () => {
        syncResumeDraftFromEditor();
        entry.bullets = entry.bullets || [];
        entry.bullets.push("");
        renderResumeEditor();
      }),
    );
    bulletActions.appendChild(el("span", "muted", "Add bullet"));
    body.appendChild(bulletActions);
  });
  sections.appendChild(experience.section);

  const projects = editorSection("Projects", () => {
    syncResumeDraftFromEditor();
    draft.projects.push({ name: "", context: "", period: "", bullets: [""] });
    renderResumeEditor();
  });
  draft.projects.forEach((project, index) => {
    const title = project.name || `Project ${index + 1}`;
    const body = editorItem(projects.body, title, () => {
      syncResumeDraftFromEditor();
      draft.projects.splice(index, 1);
      renderResumeEditor();
    });
    editorInput(body, "Name", project.name || "", {
      projectIndex: index,
      projectField: "name",
    });
    editorInput(body, "Context", project.context || "", {
      projectIndex: index,
      projectField: "context",
    });
    editorInput(body, "Period", project.period || "", {
      projectIndex: index,
      projectField: "period",
    });
    editorTextarea(body, "Bullets (one per line)", (project.bullets || []).join("\n"), {
      projectIndex: index,
      projectField: "bullets",
    });
    const bulletActions = el("div", "editor-role-actions");
    bulletActions.appendChild(
      addButton("Add project bullet", () => {
        syncResumeDraftFromEditor();
        project.bullets = project.bullets || [];
        project.bullets.push("");
        renderResumeEditor();
      }),
    );
    bulletActions.appendChild(el("span", "muted", "Add bullet"));
    body.appendChild(bulletActions);
  });
  sections.appendChild(projects.section);

  editor.appendChild(sections);

  const actions = el("div", "resume-editor-actions");
  const save = el("button", "primary-button", "Save resume edits");
  save.id = "save-resume-edits";
  save.type = "button";
  save.addEventListener("click", saveResumeEdits);
  const cancel = el("button", "ghost-button", "Cancel");
  cancel.type = "button";
  cancel.addEventListener("click", () => {
    clearResumeDraft(state.currentId);
    editor.hidden = true;
    state.resumeDraft = null;
    state.resumeDraftBase = "";
    state.lastRestoredDraft = "";
  });
  actions.appendChild(save);
  actions.appendChild(cancel);
  editor.appendChild(actions);
}

function toggleResumeEditor() {
  const editor = $("resume-editor");
  if (!editor.hidden) {
    syncResumeDraftFromEditor();
    editor.hidden = true;
    state.resumeDraft = null;
    state.resumeDraftBase = "";
    return;
  }
  if (!state.detail?.resume || !state.currentId) return;
  const saved = loadResumeDraft(state.currentId);
  if (saved && saved.baseFingerprint === resumeFingerprint(state.detail.resume)) {
    state.resumeDraft = cloneResume(saved.resume);
    state.resumeDraftBase = saved.baseFingerprint;
  } else {
    clearResumeDraft(state.currentId);
    state.resumeDraft = cloneResume(state.detail.resume);
    state.resumeDraftBase = resumeFingerprint(state.detail.resume);
  }
  renderResumeEditor();
  editor.hidden = false;
}

async function saveResumeEdits() {
  if (!state.currentId || !state.resumeDraft) return;
  syncResumeDraftFromEditor();
  const resume = cloneResume(state.resumeDraft);
  const button = $("save-resume-edits");
  button.disabled = true;
  button.textContent = "Saving edits...";
  try {
    const savedId = state.currentId;
    const detail = await api(`/api/applications/${savedId}/resume`, {
      method: "PUT",
      body: JSON.stringify(resume),
    });
    clearResumeDraft(savedId);
    state.resumeDraft = null;
    state.resumeDraftBase = "";
    state.lastRestoredDraft = "";
    renderDetail(detail);
    showNotice("Resume edits applied. Preview and downloads refreshed.", "success");
  } catch (error) {
    showNotice(error.message || "Could not save resume edits.", "error");
    button.disabled = false;
    button.textContent = "Save resume edits";
  }
}

function renderAts(report) {
  const container = $("ats-checks");
  clear(container);
  if (!report || !report.checks) {
    container.appendChild(el("div", "muted", "ATS report unavailable."));
    return;
  }
  report.checks.forEach((check) => {
    const item = el("div", `check-item ${check.passed ? "passed" : "failed"}`);
    item.appendChild(el("span", "check-icon", check.passed ? "✓" : "!"));
    const body = el("div");
    body.appendChild(el("span", "check-title", check.name));
    body.appendChild(el("span", "check-detail", check.detail));
    item.appendChild(body);
    container.appendChild(item);
  });
}

function renderValidation(validation) {
  const container = $("validation-checks");
  clear(container);
  if (!validation) {
    container.appendChild(el("div", "muted", "Validation report unavailable."));
    return;
  }
  const issues = validation.issues || [];
  const reviewItems = validation.review_items || [];
  if (validation.valid && !issues.length && !reviewItems.length) {
    const item = el("div", "check-item passed");
    item.appendChild(el("span", "check-icon", "✓"));
    const body = el("div");
    body.appendChild(el("span", "check-title", "No unsupported claims detected"));
    body.appendChild(el("span", "check-detail", "Every generated fact passed the evidence check."));
    item.appendChild(body);
    container.appendChild(item);
    return;
  }
  if (reviewItems.length) {
    const item = el("div", "check-item warning");
    item.appendChild(el("span", "check-icon", "!"));
    const body = el("div");
    body.appendChild(el("span", "check-title", "Human review required"));
    body.appendChild(
      el(
        "span",
        "check-detail",
        `${validation.checked_claims || 0} claims checked, ${validation.supported_claims || 0} supported. Review the items below before downloading.`,
      ),
    );
    item.appendChild(body);
    container.appendChild(item);
  }
  issues.forEach((issue) => {
    const warning = issue.severity === "warning";
    const item = el("div", `check-item ${warning ? "warning" : "failed"}`);
    item.appendChild(el("span", "check-icon", warning ? "!" : "×"));
    const body = el("div");
    body.appendChild(el("span", "check-title", issue.location));
    body.appendChild(el("span", "check-detail", issue.message));
    item.appendChild(body);
    container.appendChild(item);
  });
  reviewItems.forEach((review) => {
    const item = el("div", "check-item warning");
    item.appendChild(el("span", "check-icon", "?"));
    const body = el("div");
    body.appendChild(el("span", "check-title", `${review.location}: ${review.claim}`));
    const detail = review.source
      ? `${review.reason} Closest source: ${review.source}`
      : review.reason;
    body.appendChild(el("span", "check-detail", detail));
    item.appendChild(body);
    container.appendChild(item);
  });
}

function setFormError(message) {
  const error = $("form-error");
  error.hidden = !message;
  error.textContent = message || "";
}

const RETRYABLE_STATUSES = ["draft", "needs_paste", "error"];

function retryableApplicationId() {
  const record = state.detail?.record;
  if (!record || !RETRYABLE_STATUSES.includes(record.status) || state.detail?.analysis) return "";
  return record.id;
}

function loadJobIntoForm(record, message, type = "success") {
  // Not yet analysed: put the job in the Analyze form and make the next step obvious.
  $("job-url").value = record.source_url || "";
  $("job-company").value = record.company || "";
  $("job-role").value = record.role || "";
  setFormError("");
  $("progress-card").hidden = true;
  $("result").hidden = true;
  $("nav-session").hidden = true;
  showView("analyze");
  showNotice(message, type);
  const button = $("analyze-button");
  button.focus({ preventScroll: true });
  button.classList.add("attention");
  window.setTimeout(() => button.classList.remove("attention"), 2400);
}

async function submitAnalysis(event) {
  event.preventDefault();
  setFormError("");
  hideNotice();
  const url = $("job-url").value.trim();
  const text = $("job-text").value.trim();
  if (!url && !text) {
    setFormError("Provide a job URL or paste the job description.");
    return;
  }
  if (state.portalMode && !state.profileReady) {
    setFormError("Upload a resume before analyzing a job.");
    return;
  }
  const button = $("analyze-button");
  button.disabled = true;
  button.textContent = "Starting...";
  try {
    const data = await api("/api/analyze", {
      method: "POST",
      body: JSON.stringify({
        url,
        text,
        company: $("job-company").value.trim(),
        role: $("job-role").value.trim(),
        profile_urls: profileUrls(),
        application_id: retryableApplicationId(),
      }),
    });
    state.currentId = data.application.id;
    state.mode = "analysis";
    button.textContent = "Analyzing...";
    showProgress("analysis", "Analyzing job...");
    poll();
  } catch (error) {
    setFormError(error.message);
    button.disabled = false;
    button.textContent = "Analyze match";
  }
}

async function generateResume() {
  if (!state.currentId) return;
  hideNotice();
  const button = $("generate-button");
  button.disabled = true;
  button.textContent = "Starting...";
  try {
    await api(`/api/applications/${state.currentId}/generate`, {
      method: "POST",
      body: "{}",
    });
    showProgress("generation", "Starting resume generation...");
    poll();
  } catch (error) {
    showNotice(error.message, "error");
    button.disabled = false;
    button.textContent = "Generate tailored resume";
  }
}

async function poll() {
  if (!state.currentId) return;
  try {
    const data = await api(`/api/applications/${state.currentId}/status`);
    const record = data.application;
    setProgress(record);
    const terminal = ["analyzed", "generated", "error", "needs_paste"].includes(record.status);
    if (!terminal) {
      state.timer = setTimeout(poll, 1400);
      return;
    }
    stopPolling();
    state.revalidating = false;
    $("analyze-button").disabled = false;
    $("analyze-button").textContent = "Analyze match";
    const detail = await api(`/api/applications/${state.currentId}`);
    $("progress-card").hidden = true;
    renderDetail(detail);
    if (record.status === "generated") {
      showNotice("Tailored resume generated. Review the preview and download the format you need.", "success");
    }
    refreshHistory();
  } catch (error) {
    stopPolling();
    state.revalidating = false;
    showNotice(error.message, "error");
    $("analyze-button").disabled = false;
    $("analyze-button").textContent = "Analyze match";
  }
}

async function reloadDetail() {
  if (!state.currentId) return;
  renderDetail(await api(`/api/applications/${state.currentId}`));
}

async function setTrackerStatus() {
  if (!state.currentId) return;
  try {
    const value = $("tracker-status").value;
    const data = await api(`/api/applications/${state.currentId}/tracker`, {
      method: "PATCH",
      body: JSON.stringify({ status: value }),
    });
    state.detail.record = data.application;
    renderApplyWorkflow(state.detail);
    showNotice(`Tracker status: ${TRACKER_LABELS[value] || readable(value)}.`, "success");
    refreshHistory();
  } catch (error) {
    showNotice(error.message, "error");
  }
}

async function saveContact() {
  if (!state.currentId) return;
  const email = $("contact-email").value.trim();
  if (!email) {
    showNotice("Enter a recruiter email first.", "warning");
    return;
  }
  try {
    const data = await api(`/api/applications/${state.currentId}/contacts`, {
      method: "POST",
      body: JSON.stringify({ email, name: $("contact-name").value.trim() }),
    });
    state.detail.record = data.application;
    renderApplyWorkflow(state.detail);
    showNotice("Contact saved for this application.", "success");
  } catch (error) {
    showNotice(error.message, "error");
  }
}

async function createOutreach() {
  if (!state.currentId) return;
  try {
    const data = await api(`/api/applications/${state.currentId}/outreach`, {
      method: "POST",
      body: JSON.stringify({
        contact_email: $("contact-email").value.trim(),
        user_note: $("outreach-note").value.trim(),
      }),
    });
    const detail = await api(`/api/applications/${state.currentId}`);
    renderDetail(detail);
    if (data.mailto) $("mailto-link").href = data.mailto;
    showNotice("Email drafted. Review it before sending.", "success");
  } catch (error) {
    showNotice(error.message, "error");
  }
}

async function sendPrefill() {
  if (!state.currentId) return;
  try {
    const payload = await api(`/api/applications/${state.currentId}/prefill`, {
      method: "POST",
      body: "{}",
    });
    window.postMessage({ type: "JOB_ASSIST_PREFILL", payload }, window.location.origin);
    await reloadDetail();
    showNotice(
      "Fill payload sent. Review every field in the open application before submitting.",
      "success",
    );
  } catch (error) {
    showNotice(error.message, "error");
  }
}

async function clearResume() {
  try {
    await api("/api/profile/resume/reset", { method: "POST", body: "{}" });
    $("resume-file").value = "";
    showNotice("Session resume cleared.", "success");
    await refreshHealth();
  } catch (error) {
    showNotice(error.message, "error");
  }
}

const NO_PROVIDER_NOTE = "No sign-in provider is set up yet; ask the workspace owner.";

function setProviderNote(message = "") {
  const text =
    message || (state.portalMode && !state.oauthProviders.length ? NO_PROVIDER_NOTE : "");
  $("social-note").textContent = text;
}

function showConfiguredProviders() {
  // Buttons start hidden in index.html; only providers with server credentials are shown.
  document.querySelectorAll("[data-oauth-provider]").forEach((button) => {
    button.hidden = !state.oauthProviders.includes(button.dataset.oauthProvider);
  });
  setProviderNote();
}

function rememberProviderSession(provider) {
  const payload = JSON.stringify({ provider, at: Date.now() });
  for (const storage of [sessionStorage, localStorage]) {
    try {
      storage.setItem(PROVIDER_SESSION_KEY, payload);
    } catch (_) {
      continue;
    }
  }
}

function readPendingProvider() {
  try {
    const raw = sessionStorage.getItem(PROVIDER_PENDING_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw);
    return parsed && OAUTH_PROVIDER_LABELS[parsed.provider] ? parsed.provider : null;
  } catch (_) {
    return null;
  }
}

function unavailableProviderMessage(label) {
  const others = state.oauthProviders.map((name) => OAUTH_PROVIDER_LABELS[name]).filter(Boolean);
  const fallback = others.length
    ? `Continue with ${others.join(" or ")} instead.`
    : "No other sign-in provider is set up yet; ask the workspace owner.";
  return `${label} sign-in isn't set up on this server yet. ${fallback}`;
}

async function connectProvider(provider) {
  const label = OAUTH_PROVIDER_LABELS[provider];
  if (!label) return;
  sessionStorage.setItem(
    PROVIDER_PENDING_KEY,
    JSON.stringify({
      provider,
      oauth_route: `/api/auth/oauth/${provider}/start`,
      at: Date.now(),
    }),
  );
  if (!state.oauthProviders.includes(provider)) {
    setProviderNote(unavailableProviderMessage(label));
    return;
  }
  rememberProviderSession(provider);
  setProviderNote(`Opening ${label}...`);
  window.location.assign(`/api/auth/oauth/${provider}/start`);
}

function setFreshJobsVisible(visible) {
  const shown = Boolean(visible && state.jobsEnabled);
  $("fresh-jobs").hidden = !shown;
  $("nav-fresh").hidden = !shown;
  if (!shown && state.view === "fresh") showView("analyze");
}

function renderFreshJobs(jobs) {
  const results = $("fresh-jobs-results");
  clear(results);
  if (!jobs.length) {
    results.append(el("p", "muted", "No jobs posted in the last 7 days."));
    return;
  }
  for (const job of jobs) {
    const item = el("article", "fresh-job");
    const main = el("div", "fresh-job-main");
    const title = el("a", "fresh-job-title", job.title || job.url);
    title.href = job.url;
    title.target = "_blank";
    title.rel = "noopener noreferrer";
    const meta = [
      job.company,
      job.location,
      job.source,
      job.published_text || job.posted_at,
      job.employment_type,
      job.category,
      job.salary,
    ]
      .filter(Boolean)
      .join(" · ");
    main.append(title, el("div", "fresh-job-meta", meta));
    if (job.snippet) {
      const snippet = job.snippet.length > 260 ? `${job.snippet.slice(0, 260)}...` : job.snippet;
      main.append(el("p", "fresh-job-snippet", snippet));
    }
    const actions = el("div", "fresh-job-actions");
    const analyze = el("button", "ghost-button", "Analyze");
    analyze.type = "button";
    analyze.addEventListener("click", () => {
      $("job-url").value = job.url;
      $("job-text").value = "";
      $("job-company").value = job.company || "";
      $("job-role").value = job.title || "";
      $("analyze-form").scrollIntoView({ behavior: "smooth", block: "center" });
      $("analyze-form").requestSubmit();
    });
    actions.append(analyze);
    main.append(actions);

    const scoreBox = el("div", "fresh-job-score");
    const scored = state.jobScores[job.url];
    if (scored && typeof scored.score === "number") {
      scoreBox.append(el("strong", "", `${Math.round(scored.score)}%`));
      scoreBox.append(el("span", "", scored.label || "evidence fit"));
      scoreBox.title = (scored.warnings || []).join(" ");
    } else if (scored && scored.error) {
      scoreBox.append(el("span", "", "unscored"));
      scoreBox.title = scored.error;
    } else {
      scoreBox.append(el("span", "", "scoring..."));
    }
    item.append(main, scoreBox);
    results.append(item);
  }
}

async function scoreFreshJobs(jobs) {
  await Promise.all(
    jobs.slice(0, 8).map(async (job) => {
      try {
        const data = await api("/api/jobs/score", {
          method: "POST",
          body: JSON.stringify({
            url: job.url || "",
            text: job.snippet || "",
            company: job.company || "",
            role: job.title || "",
          }),
        });
        state.jobScores[job.url] = {
          score: Number(data.score),
          label: data.label || "evidence fit",
          warnings: Array.isArray(data.warnings) ? data.warnings : [],
        };
      } catch (error) {
        state.jobScores[job.url] = { error: error.message };
      }
      renderFreshJobs(jobs);
    }),
  );
}

async function searchFreshJobs() {
  const query = $("fresh-job-query").value.trim();
  const location = $("fresh-job-location").value.trim();
  const note = $("fresh-jobs-note");
  const button = $("fresh-jobs-search");
  if (!query) {
    note.textContent = "Enter a role or keyword to search.";
    return;
  }
  const params = new URLSearchParams({ q: query });
  if (location) params.set("location", location);
  state.jobScores = {};
  button.disabled = true;
  button.textContent = "Searching...";
  note.textContent = "Finding jobs posted in the last 7 days...";
  try {
    const data = await api(`/api/jobs/recent?${params.toString()}`);
    const jobs = Array.isArray(data.jobs) ? data.jobs : [];
    renderFreshJobs(jobs);
    note.textContent = jobs.length
      ? `${jobs.length} recent jobs found. Evidence-fit scores use your active resume.`
      : "No jobs posted in the last 7 days.";
    void scoreFreshJobs(jobs);
  } catch (error) {
    renderFreshJobs([]);
    note.textContent = error.message;
    showNotice(error.message, "error");
  } finally {
    button.disabled = false;
    button.textContent = "Find recent jobs";
  }
}

function showRecoveryDialog(code, message) {
  $("recovery-dialog-value").textContent = code;
  $("recovery-dialog-message").textContent = message;
  const dialog = $("recovery-dialog");
  if (typeof dialog.showModal === "function") {
    dialog.showModal();
  } else {
    dialog.setAttribute("open", "");
  }
}

async function createRecoveryCode() {
  try {
    const data = await api("/api/account/recovery-code", { method: "POST", body: "{}" });
    state.needsRecoveryCode = false;
    showRecoveryDialog(
      data.recovery_code,
      "A new recovery code was generated. The previous code no longer works.",
    );
    showNotice("Recovery code generated.", "success");
  } catch (error) {
    showNotice(error.message, "error");
  }
}

function initPreviewCarousel() {
  const track = $("preview-track");
  const slides = Array.from(track.querySelectorAll(".preview-slide"));
  const dots = Array.from(track.parentElement.querySelectorAll(".preview-dot-button"));
  const count = $("preview-count");
  let index = 0;

  function update(nextIndex) {
    index = Math.max(0, Math.min(nextIndex, slides.length - 1));
    count.textContent = `${index + 1} / ${slides.length}`;
    dots.forEach((dot, dotIndex) => dot.classList.toggle("active", dotIndex === index));
    return index;
  }

  function show(nextIndex) {
    update(nextIndex);
    track.scrollTo({ left: slides[index].offsetLeft - track.offsetLeft, behavior: "smooth" });
  }

  $("preview-prev").addEventListener("click", () => show(index - 1));
  $("preview-next").addEventListener("click", () => show(index + 1));
  dots.forEach((dot, dotIndex) => dot.addEventListener("click", () => show(dotIndex)));
  track.addEventListener("keydown", (event) => {
    if (event.key === "ArrowRight") {
      event.preventDefault();
      show(index + 1);
    } else if (event.key === "ArrowLeft") {
      event.preventDefault();
      show(index - 1);
    }
  });

  let scrollTimer = null;
  track.addEventListener("scroll", () => {
    clearTimeout(scrollTimer);
    scrollTimer = setTimeout(() => {
      const center = track.scrollLeft + track.clientWidth / 2;
      let closest = 0;
      let closestDistance = Infinity;
      slides.forEach((slide, slideIndex) => {
        const slideCenter = slide.offsetLeft - track.offsetLeft + slide.clientWidth / 2;
        const distance = Math.abs(slideCenter - center);
        if (distance < closestDistance) {
          closest = slideIndex;
          closestDistance = distance;
        }
      });
      update(closest);
    }, 80);
  });

  update(0);
}

function openHashDetails() {
  const id = window.location.hash.slice(1);
  if (!id) return;
  const section = document.getElementById(id);
  if (section && section.tagName === "DETAILS") section.open = true;
}

function setLandingChrome(visible) {
  document.body.classList.toggle("landing-mode", visible);
  $("topbar-nav").hidden = !visible;
}

function showAuthPanel(message = "") {
  setLandingChrome(true);
  $("auth-panel").hidden = false;
  $("workspace").hidden = true;
  $("status-strip").hidden = true;
  setProviderNote(message);
}

function startNewSession() {
  stopPolling();
  state.currentId = null;
  state.detail = null;
  state.resumeDraft = null;
  state.resumeDraftBase = "";
  state.lastRestoredDraft = "";
  $("result").hidden = true;
  $("progress-card").hidden = true;
  $("nav-session").hidden = true;
  hideNotice();
  showView("analyze");
}

async function applySession(data) {
  setLandingChrome(false);
  state.csrf = data.csrf_token || "";
  state.accountEmail = data.account?.email || "";
  state.needsRecoveryCode = Boolean(data.needs_recovery_code);
  $("auth-panel").hidden = true;
  $("workspace").hidden = false;
  setFreshJobsVisible(true);
  $("status-strip").hidden = false;
  const email = $("account-email");
  email.hidden = !state.accountEmail;
  email.textContent = state.accountEmail;
  $("recovery-code-button").hidden = !state.accountEmail;
  $("model-button").hidden = !state.accountEmail;
  $("api-tokens-button").hidden = !state.accountEmail;
  $("logout-button").hidden = !state.accountEmail;
  $("delete-account-button").hidden = !state.accountEmail;
  $("nav-account").hidden = !state.accountEmail;
  $("account-signed-in").textContent = state.accountEmail ? `Signed in as ${state.accountEmail}` : "";
  startNewSession();
  if (state.needsRecoveryCode) {
    showNotice(
      "Create a recovery code under Account so you can reset your password later.",
      "warning",
    );
  }
  refreshHealth();
  const link = takeDeepLink();
  try {
    const history = await api("/api/applications?limit=500");
    refreshHistory(history);
    refreshIntegration();
    if (link) await applyDeepLink(link);
  } catch (error) {
    console.error(error);
  }
}

const DEEP_LINK_KEY = "job-assist:deep-link";
const APPLICATION_ID_PATTERN = /^[A-Za-z0-9_-]{1,120}$/;

function isHttpUrl(value) {
  try {
    const url = new URL(value);
    return url.protocol === "http:" || url.protocol === "https:";
  } catch (_) {
    return false;
  }
}

// Links from tools such as JobScout: ?application=<id> opens a saved job, ?job=<url> fills in
// the job URL. Neither starts an analysis. Kept in sessionStorage so it survives sign-in.
function stashDeepLink(params) {
  const application = (params.get("application") || "").trim();
  const job = (params.get("job") || "").trim();
  let link = null;
  if (APPLICATION_ID_PATTERN.test(application)) link = { application };
  else if (job.length <= 2048 && isHttpUrl(job)) link = { job };
  if (!link) return;
  try {
    sessionStorage.setItem(DEEP_LINK_KEY, JSON.stringify(link));
  } catch (_) {
    // Storage unavailable: the link is dropped and the app opens normally.
  }
}

function takeDeepLink() {
  try {
    const raw = sessionStorage.getItem(DEEP_LINK_KEY);
    sessionStorage.removeItem(DEEP_LINK_KEY);
    return raw ? JSON.parse(raw) : null;
  } catch (_) {
    return null;
  }
}

async function applyDeepLink(link) {
  if (link.application && APPLICATION_ID_PATTERN.test(link.application)) {
    await openApplication(link.application);
  } else if (link.job && isHttpUrl(link.job)) {
    $("job-url").value = link.job;
    $("job-url").focus();
    showNotice("Job link filled in. Review it, then click Analyze.", "success");
  }
}

function showDialog(dialog) {
  if (typeof dialog.showModal === "function") dialog.showModal();
  else dialog.setAttribute("open", "");
}

async function renderTokens() {
  const list = $("token-list");
  clear(list);
  try {
    const data = await api("/api/account/tokens");
    if (!data.tokens.length) {
      list.appendChild(el("div", "muted", "No tokens yet."));
      return;
    }
    data.tokens.forEach((token) => {
      const item = el("div", "history-item");
      const left = el("div");
      left.appendChild(el("div", "history-title", token.name));
      const used = token.last_used_at ? `last used ${token.last_used_at.slice(0, 10)}` : "never used";
      left.appendChild(
        el("div", "history-sub", `…${token.hint} · created ${token.created_at.slice(0, 10)} · ${used}`),
      );
      const revoke = el("button", "history-edit", "Revoke");
      revoke.type = "button";
      revoke.addEventListener("click", () => revokeToken(token));
      item.appendChild(left);
      item.appendChild(revoke);
      list.appendChild(item);
    });
  } catch (error) {
    list.appendChild(el("div", "muted", error.message));
  }
}

async function openTokenDialog() {
  $("token-created").hidden = true;
  $("token-value").textContent = "";
  showDialog($("token-dialog"));
  await renderTokens();
}

async function createToken(event) {
  event.preventDefault();
  const name = $("token-name").value.trim();
  if (!name) {
    showNotice("Name the token, for example JobScout.", "warning");
    return;
  }
  const button = $("token-create");
  button.disabled = true;
  try {
    const data = await api("/api/account/tokens", {
      method: "POST",
      body: JSON.stringify({ name }),
    });
    $("token-name").value = "";
    $("token-value").textContent = data.token;
    $("token-copy").textContent = "Copy token";
    $("token-created").hidden = false;
    await renderTokens();
  } catch (error) {
    showNotice(error.message, "error");
  } finally {
    button.disabled = false;
  }
}

async function revokeToken(token) {
  if (!window.confirm(`Revoke "${token.name}"? Tools using it will stop working.`)) return;
  try {
    await api(`/api/account/tokens/${encodeURIComponent(token.id)}`, { method: "DELETE" });
    showNotice(`Token "${token.name}" revoked.`, "success");
    await renderTokens();
  } catch (error) {
    showNotice(error.message, "error");
  }
}

function modelLabel(model) {
  if (!model) return "deterministic mode (no model)";
  return model.provider === "anthropic" ? `Claude (${model.model})` : model.model;
}

async function renderModel() {
  const data = await api("/api/account/model");
  const own = data.own_key;
  const usingOwn = Boolean(own && own.readable);
  $("model-current").textContent = usingOwn
    ? `Analyses run on ${modelLabel(data.active)} with your own key.`
    : `Analyses run on ${modelLabel(data.default)}, the server default.`;
  $("model-own").hidden = !own;
  if (own) {
    $("model-own-detail").textContent = own.readable
      ? `…${own.hint} · saved ${own.created_at.slice(0, 10)}`
      : `…${own.hint} · cannot be read on this server any more; save it again or remove it`;
  }
  const form = $("model-form");
  form.hidden = !data.own_key_supported;
  $("model-key-label").textContent = own ? "Replace with a new key" : "Anthropic API key";
  if (!data.own_key_supported && data.own_key_note) {
    $("model-current").textContent += ` ${data.own_key_note}`;
  }
}

async function openModelDialog() {
  $("model-key").value = "";
  $("model-current").textContent = "Checking…";
  showDialog($("model-dialog"));
  try {
    await renderModel();
  } catch (error) {
    $("model-current").textContent = error.message;
  }
}

async function saveModelKey(event) {
  event.preventDefault();
  const input = $("model-key");
  const apiKey = input.value.trim();
  if (!apiKey) {
    showNotice("Paste your Anthropic API key first.", "warning");
    return;
  }
  const button = $("model-save");
  button.disabled = true;
  button.textContent = "Checking…";
  try {
    await api("/api/account/model-key", {
      method: "PUT",
      body: JSON.stringify({ api_key: apiKey }),
    });
    input.value = "";
    showNotice("Key saved. New analyses run on Claude.", "success");
    await renderModel();
    refreshHealth();
  } catch (error) {
    showNotice(error.message, "error");
  } finally {
    button.disabled = false;
    button.textContent = "Check and save";
  }
}

async function removeModelKey() {
  if (!window.confirm("Remove your API key? Analyses go back to the server default.")) return;
  try {
    await api("/api/account/model-key", { method: "DELETE" });
    showNotice("API key removed.", "success");
    await renderModel();
    refreshHealth();
  } catch (error) {
    showNotice(error.message, "error");
  }
}

function formatWhen(iso) {
  if (!iso) return "";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  return date.toLocaleString(undefined, {
    day: "numeric",
    month: "short",
    hour: "2-digit",
    minute: "2-digit",
  });
}

function readable(value) {
  return String(value || "").replace(/_/g, " ");
}

function integrationJobItem(job) {
  const item = el("div", "history-item");
  const select = el("button", "history-select");
  select.type = "button";
  const left = el("div");
  left.appendChild(el("div", "history-title", job.role || job.company || "Untitled role"));
  const facts = [
    job.company || "Unknown company",
    readable(job.verification),
    readable(job.tracker_status),
    job.posted_at ? `posted ${job.posted_at}` : "",
  ].filter(Boolean);
  left.appendChild(el("div", "history-sub", facts.join(" · ")));
  const quick = job.quick_fit;
  if (quick && quick.missing_must_have.length) {
    const gaps = quick.missing_must_have.slice(0, 3).join(", ");
    const more = quick.missing_must_have.length > 3 ? ` +${quick.missing_must_have.length - 3}` : "";
    left.appendChild(el("div", "history-sub", `No resume evidence for: ${gaps}${more}`));
  }
  if (job.fit_notes) {
    const notes = job.fit_notes.length > 140 ? `${job.fit_notes.slice(0, 137)}...` : job.fit_notes;
    left.appendChild(el("div", "history-sub", notes));
  }
  select.appendChild(left);
  // A full analysis score wins; otherwise show the quick (no-LLM) fit, labelled as such.
  if (job.score) {
    select.appendChild(el("div", "history-score", `${Math.round(job.score)}%`));
  } else if (quick) {
    const badge = el("div", "history-score", `${Math.round(quick.score)}%`);
    badge.title = `Quick fit (${quick.label}), scored ${formatWhen(quick.scored_at)}. Analyze for the full score.`;
    select.appendChild(badge);
    left.appendChild(el("div", "history-sub", "Quick fit, not a full analysis"));
  }
  select.title = `Shared ${formatWhen(job.last_seen_at)}`;
  select.addEventListener("click", () => openApplication(job.id, job.status));
  item.appendChild(select);
  const remove = el("button", "history-edit", "Remove");
  remove.type = "button";
  remove.title = "Remove this job. JobScout will not add it again.";
  remove.addEventListener("click", () => dismissIntegrationJob(job));
  item.appendChild(remove);
  return item;
}

async function dismissIntegrationJob(job) {
  const name = [job.role, job.company].filter(Boolean).join(" at ") || "this job";
  const worked = Boolean(job.score) || !["draft", "needs_paste", "error"].includes(job.status);
  const note = worked ? " Your analysis stays in your history." : "";
  if (!window.confirm(`Remove ${name}? JobScout will not add it again.${note}`)) return;
  try {
    await api(`/api/applications/${job.id}/dismiss`, {
      method: "POST",
      body: JSON.stringify({ dismissed: true }),
    });
    if (state.currentId === job.id && !worked) startNewSession();
    showNotice(`Removed ${name}.`, "success");
    await Promise.all([refreshIntegration(), refreshHistory()]);
  } catch (error) {
    showNotice(error.message, "error");
  }
}

// JobScout calls this app; the app cannot call JobScout. The panel re-reads what it shared.
const INTEGRATION_POLL_MS = 60_000;

async function refreshIntegrationNow() {
  const button = $("integration-refresh");
  button.disabled = true;
  button.textContent = "Refreshing...";
  await refreshIntegration();
  button.disabled = false;
  button.textContent = "Refresh";
}

function integrationPanelVisible() {
  return !document.hidden && !$("nav-jobscout").hidden && Boolean(state.accountEmail);
}

async function refreshIntegration() {
  const panel = $("integration-panel");
  if (!state.portalMode || !state.accountEmail) {
    panel.hidden = true;
    $("nav-jobscout").hidden = true;
    return;
  }
  panel.hidden = false;
  $("nav-jobscout").hidden = false;
  const status = $("integration-status");
  const summary = $("integration-summary");
  const list = $("integration-jobs");
  try {
    const data = await api("/api/account/integrations");
    $("integration-checked").textContent = `Checked ${formatWhen(new Date().toISOString())}`;
    clear(list);
    setCount("nav-jobscout-count", data.jobs_total);
    if (!data.token_count) {
      status.textContent = "Not connected";
      status.className = "pill warning";
      summary.textContent = "Create a token under API tokens and give it to JobScout.";
      return;
    }
    if (data.last_used_at) {
      status.textContent = `Connected · last call ${formatWhen(data.last_used_at)}`;
      status.className = "pill success";
    } else {
      status.textContent = "Waiting for first call";
      status.className = "pill warning";
    }
    const removed = data.dismissed_total ? ` · ${data.dismissed_total} removed` : "";
    summary.textContent = data.jobs_total
      ? `${data.jobs_total} job${data.jobs_total === 1 ? "" : "s"} shared ` +
        `(${data.verified_total} verified)${removed} · last shared ${formatWhen(data.last_shared_at)}`
      : `No jobs to review${removed}. New ones appear here after JobScout's next scan.`;
    data.recent.forEach((job) => list.appendChild(integrationJobItem(job)));
  } catch (error) {
    status.textContent = "Status unavailable";
    status.className = "pill warning";
    summary.textContent = error.message;
  }
}

async function deleteAccount() {
  const typed = window.prompt(
    "This permanently deletes your account, resumes, applications and generated files. " +
      "Type your account email to confirm.",
  );
  if (typed === null) {
    return;
  }
  try {
    await api("/api/account", {
      method: "DELETE",
      body: JSON.stringify({ confirm_email: typed }),
    });
  } catch (error) {
    showNotice(error.message, "error");
    return;
  }
  await logout({ skipRequest: true });
  showNotice("Your account and data were deleted.", "success");
}

async function logout({ skipRequest = false } = {}) {
  if (!skipRequest) {
    try {
      await api("/api/auth/logout", { method: "POST", body: "{}" });
    } catch (_) {
      state.csrf = "";
    }
  }
  state.csrf = "";
  state.accountEmail = "";
  state.needsRecoveryCode = false;
  $("recovery-code-button").hidden = true;
  $("api-tokens-button").hidden = true;
  $("model-button").hidden = true;
  $("delete-account-button").hidden = true;
  $("nav-account").hidden = true;
  $("nav-jobscout").hidden = true;
  $("integration-panel").hidden = true;
  state.currentId = null;
  state.detail = null;
  state.resumeDraft = null;
  state.resumeDraftBase = "";
  state.lastRestoredDraft = "";
  clearAllResumeDrafts();
  stopPolling();
  setFreshJobsVisible(false);
  showAuthPanel();
}

function renderContact(email) {
  if (!email) return;
  const text = $("contact-text");
  clear(text);
  text.appendChild(document.createTextNode("Email "));
  const link = el("a", "", email);
  link.href = `mailto:${email}`;
  text.appendChild(link);
  text.appendChild(document.createTextNode(" with questions, invites or feedback."));
}

async function boot() {
  const config = await api("/api/auth/config");
  const params = new URLSearchParams(window.location.search);
  state.portalMode = Boolean(config.portal_mode);
  state.allowRegistration = Boolean(config.allow_registration);
  state.oauthProviders = Array.isArray(config.oauth_providers) ? config.oauth_providers : [];
  showConfiguredProviders();
  state.jobsEnabled = Boolean(config.jobs_enabled);
  renderContact(config.contact_email);
  $("reset-resume").hidden = state.portalMode;
  $("clear-resume").hidden = !state.portalMode;
  $("history-scope").textContent = state.portalMode ? "Your workspace" : "Local only";
  stashDeepLink(params);
  if (["oauth_error", "oauth", "application", "job"].some((key) => params.has(key))) {
    window.history.replaceState({}, "", window.location.pathname);
  }
  if (!state.portalMode) {
    $("status-strip").hidden = false;
    refreshHealth();
    refreshHistory();
    const link = takeDeepLink();
    if (link) applyDeepLink(link);
    return;
  }
  const oauthError = params.get("oauth_error");
  if (oauthError) {
    showAuthPanel(oauthError);
    showNotice(oauthError, "error");
    return;
  }
  try {
    await applySession(await api("/api/auth/me"));
    if (params.get("oauth") === "success") {
      const provider = readPendingProvider();
      if (provider) {
        rememberProviderSession(provider);
        showNotice(`Signed in with ${OAUTH_PROVIDER_LABELS[provider]}.`, "success");
      }
      sessionStorage.removeItem(PROVIDER_PENDING_KEY);
    }
  } catch (_) {
    showAuthPanel();
  }
}

$("analyze-form").addEventListener("submit", submitAnalysis);
$("generate-button").addEventListener("click", generateResume);
$("edit-resume-button").addEventListener("click", toggleResumeEditor);
$("resume-editor").addEventListener("input", syncResumeDraftFromEditor);
$("revalidate-button").addEventListener("click", revalidateNotes);
$("refresh-resume-button").addEventListener("click", refreshResumeEvidence);
$("refresh-profile").addEventListener("click", refreshProfile);
$("upload-resume").addEventListener("click", uploadResume);
$("resume-file").addEventListener("change", () => {
  if ($("resume-file").files && $("resume-file").files.length) uploadResume();
});
$("reset-resume").addEventListener("click", resetResume);
$("clear-resume").addEventListener("click", clearResume);
$("tracker-status").addEventListener("change", setTrackerStatus);
$("add-contact").addEventListener("click", saveContact);
$("draft-outreach").addEventListener("click", createOutreach);
$("prefill-form").addEventListener("click", sendPrefill);
$("write-cover-letter").addEventListener("click", writeCoverLetter);
$("save-cover-letter").addEventListener("click", saveCoverLetter);
$("copy-cover-letter").addEventListener("click", copyCoverLetter);
$("cover-letter-text").addEventListener("input", () => {
  $("cover-letter-text").dataset.dirty = "1";
});
// The Chrome extension marks the page when its content script loads, which can be after this
// script runs; it also posts a ready message so the fill button appears without a reload.
window.addEventListener("message", (event) => {
  if (event.source !== window || event.origin !== window.location.origin) return;
  if (event.data && event.data.type === "JOB_ASSIST_EXTENSION_READY") renderPrefillAvailability();
});
renderPrefillAvailability();
document.querySelectorAll("[data-oauth-provider]").forEach((button) => {
  button.addEventListener("click", () => connectProvider(button.dataset.oauthProvider));
});
$("fresh-jobs-form").addEventListener("submit", (event) => {
  event.preventDefault();
  searchFreshJobs();
});
$("recovery-code-button").addEventListener("click", createRecoveryCode);
$("api-tokens-button").addEventListener("click", openTokenDialog);
$("model-button").addEventListener("click", openModelDialog);
$("model-dialog-close").addEventListener("click", () => {
  $("model-key").value = "";
  $("model-dialog").close();
});
$("model-form").addEventListener("submit", saveModelKey);
$("model-remove").addEventListener("click", removeModelKey);
$("token-dialog-close").addEventListener("click", () => {
  $("token-dialog").close();
  refreshIntegration();
});
$("integration-refresh").addEventListener("click", refreshIntegrationNow);
window.setInterval(() => {
  if (integrationPanelVisible()) refreshIntegration();
}, INTEGRATION_POLL_MS);
document.addEventListener("visibilitychange", () => {
  if (integrationPanelVisible()) refreshIntegration();
});
$("token-form").addEventListener("submit", createToken);
$("token-copy").addEventListener("click", async () => {
  try {
    await navigator.clipboard.writeText($("token-value").textContent);
    $("token-copy").textContent = "Copied";
  } catch (_) {
    $("token-copy").textContent = "Copy failed";
  }
});
$("recovery-dialog-close").addEventListener("click", () => $("recovery-dialog").close());
$("recovery-copy").addEventListener("click", async () => {
  const code = $("recovery-dialog-value").textContent;
  try {
    await navigator.clipboard.writeText(code);
    $("recovery-copy").textContent = "Copied";
  } catch (_) {
    $("recovery-copy").textContent = "Copy failed";
  }
});
$("logout-button").addEventListener("click", () => logout());
$("delete-account-button").addEventListener("click", deleteAccount);
$("history-add-button").addEventListener("click", () => openSessionDialog(null, "history"));
document.querySelectorAll(".nav-item[data-view]").forEach((item) => {
  item.addEventListener("click", () => {
    showView(item.dataset.view);
    if (item.dataset.view === "jobscout") refreshIntegration();
  });
});
document.querySelectorAll("[data-view-link]").forEach((link) => {
  link.addEventListener("click", () => showView(link.dataset.viewLink));
});
$("account-email").addEventListener("click", () => showView("account"));
$("resume-unlock").addEventListener("click", () => {
  setUploadLocked(false);
  $("resume-file").focus();
});
$("session-dialog-close").addEventListener("click", () => $("session-dialog").close());
$("session-form").addEventListener("submit", saveSessionDetails);
initPreviewCarousel();
window.addEventListener("hashchange", openHashDetails);
openHashDetails();

boot();
