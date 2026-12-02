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
