/**
 * Typed REST client for /api/v1 endpoints (M7-web).
 */

export async function apiRequest(path, options = {}) {
  /* [A-TEAM-STUB:M7-web] */
  const response = await fetch(path, options);
  const contentType = response.headers.get("content-type") || "";
  const isJson = contentType.includes("application/json");
  const payload = isJson ? await response.json() : await response.text();
  if (!response.ok) {
    const message =
      isJson && payload && payload.error && payload.error.message
        ? payload.error.message
        : `HTTP ${response.status}`;
    const err = new Error(message);
    err.status = response.status;
    err.payload = payload;
    throw err;
  }
  return payload;
}

export async function fetchHealth() {
  /* [A-TEAM-STUB:M7-web] */
  return apiRequest("/api/v1/health");
}
