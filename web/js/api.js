/**
 * Typed REST client for /api/v1 endpoints (M7-web).
 */

function enc(value) {
  return encodeURIComponent(String(value));
}

function buildLlmHeaders(ephemeral = {}) {
  const headers = {};
  if (ephemeral && ephemeral.provider) {
    headers["X-LLM-Provider"] = String(ephemeral.provider);
  }
  if (ephemeral && ephemeral.apiKey) {
    headers["X-LLM-Api-Key"] = String(ephemeral.apiKey);
  }
  if (ephemeral && ephemeral.model) {
    headers["X-LLM-Model"] = String(ephemeral.model);
  }
  return headers;
}

export async function apiRequest(path, options = {}) {
  const response = await fetch(path, options);
  if (response.status === 204) {
    return null;
  }
  const contentType = response.headers.get("content-type") || "";
  const isJson = contentType.includes("application/json");
  const payload = isJson ? await response.json() : await response.text();
  if (!response.ok) {
    let message = `HTTP ${response.status}`;
    let code = "HTTP_ERROR";
    if (isJson && payload && payload.error && payload.error.message) {
      message = payload.error.message;
      code = payload.error.code || code;
    } else if (isJson && payload && typeof payload.detail === "string") {
      message = payload.detail;
    } else if (isJson && payload && Array.isArray(payload.detail) && payload.detail[0]?.msg) {
      message = payload.detail[0].msg;
    }
    const err = new Error(message);
    err.status = response.status;
    err.code = code;
    err.payload = payload;
    throw err;
  }
  return payload;
}

function jsonRequest(path, method, body, extraHeaders = {}) {
  return apiRequest(path, {
    method,
    headers: {
      "Content-Type": "application/json",
      ...extraHeaders,
    },
    body: JSON.stringify(body),
  });
}

export async function fetchHealth() {
  return apiRequest("/api/v1/health");
}

/* Profiles */
export async function listProfiles() {
  return apiRequest("/api/v1/profiles");
}

export async function createProfile(payload) {
  return jsonRequest("/api/v1/profiles", "POST", payload);
}

export async function getProfile(profileId) {
  return apiRequest(`/api/v1/profiles/${enc(profileId)}`);
}

export async function updateProfile(profileId, payload) {
  return jsonRequest(`/api/v1/profiles/${enc(profileId)}`, "PATCH", payload);
}

/* Settings */
export async function getSettings(profileId) {
  return apiRequest(`/api/v1/profiles/${enc(profileId)}/settings`);
}

export async function updateSettings(profileId, payload) {
  return jsonRequest(`/api/v1/profiles/${enc(profileId)}/settings`, "PUT", payload);
}

/* Audio */
export async function uploadAudio(profileId, blobOrFile, filename = "recording.webm", durationMs = null) {
  const form = new FormData();
  form.append("profile_id", String(profileId));
  form.append("file", blobOrFile, filename);
  if (typeof durationMs === "number" && Number.isFinite(durationMs)) {
    form.append("duration_ms", String(Math.max(0, Math.round(durationMs))));
  }
  return apiRequest("/api/v1/audio", {
    method: "POST",
    body: form,
  });
}

export async function getAudioMeta(audioId) {
  return apiRequest(`/api/v1/audio/${enc(audioId)}/meta`);
}

export function getAudioStreamUrl(audioId) {
  return `/api/v1/audio/${enc(audioId)}`;
}

/* Memory */
export async function listMemories(profileId, filters = {}) {
  const params = new URLSearchParams();
  if (filters.itemType) {
    params.set("item_type", filters.itemType);
  }
  if (filters.status) {
    params.set("status", filters.status);
  }
  const qs = params.toString();
  const suffix = qs ? `?${qs}` : "";
  return apiRequest(`/api/v1/profiles/${enc(profileId)}/memory${suffix}`);
}

export async function createMemory(profileId, payload) {
  return jsonRequest(`/api/v1/profiles/${enc(profileId)}/memory`, "POST", payload);
}

export async function updateMemory(profileId, itemId, payload) {
  return jsonRequest(`/api/v1/profiles/${enc(profileId)}/memory/${enc(itemId)}`, "PATCH", payload);
}

export async function deleteMemory(profileId, itemId) {
  return apiRequest(`/api/v1/profiles/${enc(profileId)}/memory/${enc(itemId)}`, {
    method: "DELETE",
  });
}

export async function getNextSessionPreview(profileId) {
  return apiRequest(`/api/v1/profiles/${enc(profileId)}/next-session-preview`);
}

/* Sessions & Turns */
export async function listSessions(profileId) {
  return apiRequest(`/api/v1/profiles/${enc(profileId)}/sessions`);
}

export async function createSession(profileId, payload = {}) {
  return jsonRequest(`/api/v1/profiles/${enc(profileId)}/sessions`, "POST", payload);
}

export async function getSessionDetail(sessionId) {
  return apiRequest(`/api/v1/sessions/${enc(sessionId)}`);
}

export async function submitTurn(sessionId, payload, ephemeralHeaders = {}) {
  return jsonRequest(
    `/api/v1/sessions/${enc(sessionId)}/turns`,
    "POST",
    payload,
    buildLlmHeaders(ephemeralHeaders)
  );
}

export async function pauseSession(sessionId, payload = {}) {
  if (!sessionId) {
    throw new Error("sessionId is required to pause a session.");
  }
  return jsonRequest(`/api/v1/sessions/${enc(sessionId)}/pause`, "POST", payload);
}

export async function resumeSession(sessionId, payload = {}) {
  if (!sessionId) {
    throw new Error("sessionId is required to resume a session.");
  }
  return jsonRequest(`/api/v1/sessions/${enc(sessionId)}/resume`, "POST", payload);
}

export function buildLiveWsUrl(sessionId, baseOrigin = null) {
  if (!sessionId) {
    throw new Error("sessionId is required to build live WebSocket URL.");
  }
  let proto;
  let host;
  if (baseOrigin) {
    const parsed = new URL(String(baseOrigin));
    proto = parsed.protocol === "https:" ? "wss:" : "ws:";
    host = parsed.host;
  } else {
    proto = location.protocol === "https:" ? "wss:" : "ws:";
    host = location.host;
  }
  return `${proto}//${host}/api/v1/sessions/${enc(sessionId)}/live`;
}

/* Book, Timeline, FTS5 Search, Annotations & Revisions */
export async function compileBook(profileId, payload = {}) {
  return jsonRequest(`/api/v1/profiles/${enc(profileId)}/book/compile`, "POST", payload);
}

export async function getTimeline(profileId, filters = {}) {
  const params = new URLSearchParams();
  if (filters.era) {
    params.set("era", filters.era);
  }
  if (filters.topic) {
    params.set("topic", filters.topic);
  }
  const qs = params.toString();
  const suffix = qs ? `?${qs}` : "";
  return apiRequest(`/api/v1/profiles/${enc(profileId)}/timeline${suffix}`);
}

export async function searchStories(profileId, query) {
  const params = new URLSearchParams({ q: String(query) });
  return apiRequest(`/api/v1/profiles/${enc(profileId)}/search?${params.toString()}`);
}

export async function listChapters(profileId) {
  return apiRequest(`/api/v1/profiles/${enc(profileId)}/chapters`);
}

export async function getChapterDetail(chapterId) {
  return apiRequest(`/api/v1/chapters/${enc(chapterId)}`);
}

export async function listRevisions(chapterId) {
  return apiRequest(`/api/v1/chapters/${enc(chapterId)}/revisions`);
}

export async function diffRevisions(chapterId, fromVersion, toVersion) {
  const params = new URLSearchParams({
    from_version: String(fromVersion),
    to_version: String(toVersion),
  });
  return apiRequest(`/api/v1/chapters/${enc(chapterId)}/revisions/diff?${params.toString()}`);
}

export async function createAnnotation(chapterId, payload) {
  return jsonRequest(`/api/v1/chapters/${enc(chapterId)}/annotations`, "POST", payload);
}

export async function updateAnnotation(annotationId, payload) {
  return jsonRequest(`/api/v1/annotations/${enc(annotationId)}`, "PATCH", payload);
}

export async function expandChapter(chapterId, payload = {}, ephemeralHeaders = {}) {
  return jsonRequest(
    `/api/v1/chapters/${enc(chapterId)}/expand`,
    "POST",
    payload,
    buildLlmHeaders(ephemeralHeaders)
  );
}

export async function restoreRevision(chapterId, version, payload = {}) {
  return jsonRequest(
    `/api/v1/chapters/${enc(chapterId)}/revisions/${enc(version)}/restore`,
    "POST",
    payload
  );
}

export async function exportBook(profileId, format = "markdown") {
  const params = new URLSearchParams({ format: String(format) });
  return apiRequest(`/api/v1/profiles/${enc(profileId)}/book/export?${params.toString()}`);
}

/* Transcript Logs & Provenance */
function buildTranscriptLogQuery(filters = {}) {
  const opts = filters || {};
  const params = new URLSearchParams();
  const sessionId = opts.session_id ?? opts.sessionId;
  if (sessionId !== undefined && sessionId !== null && String(sessionId).trim() !== "") {
    params.set("session_id", String(sessionId));
  }
  const chapterId = opts.chapter_id ?? opts.chapterId;
  if (chapterId !== undefined && chapterId !== null && String(chapterId).trim() !== "") {
    params.set("chapter_id", String(chapterId));
  }
  if (opts.speaker !== undefined && opts.speaker !== null && String(opts.speaker).trim() !== "") {
    params.set("speaker", String(opts.speaker));
  }
  if (opts.source !== undefined && opts.source !== null && String(opts.source).trim() !== "") {
    params.set("source", String(opts.source));
  }
  const eventType = opts.event_type ?? opts.eventType;
  if (eventType !== undefined && eventType !== null && String(eventType).trim() !== "") {
    params.set("event_type", String(eventType));
  }
  const includeInterim = opts.include_interim ?? opts.includeInterim;
  if (typeof includeInterim === "boolean") {
    params.set("include_interim", includeInterim ? "true" : "false");
  }
  if (opts.q !== undefined && opts.q !== null && String(opts.q) !== "") {
    params.set("q", String(opts.q));
  }
  if (typeof opts.limit === "number" && Number.isFinite(opts.limit)) {
    params.set("limit", String(Math.trunc(opts.limit)));
  }
  if (typeof opts.offset === "number" && Number.isFinite(opts.offset)) {
    params.set("offset", String(Math.trunc(opts.offset)));
  }
  return params;
}

export async function listProfileTranscriptLogs(profileId, filters = {}) {
  const params = buildTranscriptLogQuery(filters);
  const qs = params.toString();
  const suffix = qs ? `?${qs}` : "";
  return apiRequest(`/api/v1/profiles/${enc(profileId)}/transcript-logs${suffix}`);
}

export async function listSessionTranscriptLogs(sessionId, filters = {}) {
  const opts = filters || {};
  const params = buildTranscriptLogQuery(opts);
  const profileId = opts.profile_id ?? opts.profileId;
  if (profileId !== undefined && profileId !== null && String(profileId).trim() !== "") {
    params.set("profile_id", String(profileId));
  }
  const qs = params.toString();
  const suffix = qs ? `?${qs}` : "";
  return apiRequest(`/api/v1/sessions/${enc(sessionId)}/transcript-logs${suffix}`);
}

export function getTranscriptLogsExportUrl(profileId, options = {}) {
  const opts = options || {};
  const params = new URLSearchParams();
  params.set("format", opts.format ? String(opts.format) : "jsonl");
  const includeInterim = opts.include_interim ?? opts.includeInterim;
  params.set(
    "include_interim",
    includeInterim === undefined ? "true" : includeInterim ? "true" : "false"
  );
  const sessionId = opts.session_id ?? opts.sessionId;
  if (sessionId !== undefined && sessionId !== null && String(sessionId).trim() !== "") {
    params.set("session_id", String(sessionId));
  }
  return `/api/v1/profiles/${enc(profileId)}/transcript-logs/export?${params.toString()}`;
}

export async function getMemoryProvenance(profileId, itemId) {
  return apiRequest(
    `/api/v1/profiles/${enc(profileId)}/memory/${enc(itemId)}/provenance`
  );
}

export async function getChapterProvenance(chapterId, options = {}) {
  const opts = options || {};
  const params = new URLSearchParams();
  if (typeof opts.version === "number" && Number.isFinite(opts.version)) {
    params.set("version", String(Math.trunc(opts.version)));
  }
  const profileId = opts.profile_id ?? opts.profileId;
  if (profileId !== undefined && profileId !== null && String(profileId).trim() !== "") {
    params.set("profile_id", String(profileId));
  }
  const qs = params.toString();
  const suffix = qs ? `?${qs}` : "";
  return apiRequest(`/api/v1/chapters/${enc(chapterId)}/provenance${suffix}`);
}

export async function getProfileProvenance(profileId) {
  return apiRequest(`/api/v1/profiles/${enc(profileId)}/provenance`);
}

