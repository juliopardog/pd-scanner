// API client. Same origin, session cookie. GET responses are remembered so the
// app can show the last data it had when the network is gone.
const CACHE_PREFIX = "pd:cache:";
export const net = { offlineSince: null, lastDataAt: null };

// The API sits one folder above the app: "" when the app is served at /app/, or a
// proxy prefix such as "/scanner" when it is served at /scanner/app/. Taken from
// where this file was loaded, so nothing is hard-coded.
export const BASE = new URL("../../", import.meta.url).pathname.replace(/\/+$/, "");
/** Full same-origin URL for an API path like "/auth/me" (under the proxy prefix, if any). */
export const apiUrl = (path) => (path.startsWith("/") && !path.startsWith("//") ? BASE + path : path);

export class AuthError extends Error {}
export class ApiError extends Error {
  constructor(status, message) { super(message); this.status = status; }
}

function remember(path, data) {
  try { localStorage.setItem(CACHE_PREFIX + path, JSON.stringify({ t: Date.now(), data })); } catch { /* full or blocked */ }
}
function recall(path) {
  try { return JSON.parse(localStorage.getItem(CACHE_PREFIX + path) || "null"); } catch { return null; }
}
export function forgetAll() {
  try {
    Object.keys(localStorage).filter((k) => k.startsWith(CACHE_PREFIX)).forEach((k) => localStorage.removeItem(k));
  } catch { /* ignore */ }
}

function emit(name, detail) { window.dispatchEvent(new CustomEvent(name, { detail })); }

export function qs(params) {
  const sp = new URLSearchParams();
  for (const [k, v] of Object.entries(params || {})) {
    if (v === undefined || v === null || v === "" || v === false) continue;
    if (Array.isArray(v)) v.forEach((x) => sp.append(k, x));
    else sp.append(k, v === true ? "true" : v);
  }
  const s = sp.toString();
  return s ? `?${s}` : "";
}

export async function api(path, { method = "GET", body, cache = true } = {}) {
  let resp;
  try {
    resp = await fetch(apiUrl(path), {
      method,
      credentials: "same-origin",
      headers: body !== undefined ? { "Content-Type": "application/json" } : {},
      body: body !== undefined ? JSON.stringify(body) : undefined,
    });
  } catch (err) {
    if (method === "GET" && cache) {
      const hit = recall(path);
      if (hit) {
        net.offlineSince = net.offlineSince || Date.now();
        net.lastDataAt = Math.min(net.lastDataAt || hit.t, hit.t);
        emit("pd:offline", { at: net.lastDataAt });
        return hit.data;
      }
    }
    emit("pd:offline", { at: null });
    throw new ApiError(0, "You're offline and this page hasn't been loaded before.");
  }
  if (net.offlineSince) { net.offlineSince = null; net.lastDataAt = null; emit("pd:online"); }
  if (resp.status === 401 && !path.startsWith("/auth/")) { emit("pd:auth"); throw new AuthError("Please sign in."); }
  let data = null;
  try { data = await resp.json(); } catch { /* empty */ }
  if (!resp.ok) {
    let msg = data && data.detail;
    if (Array.isArray(msg)) msg = msg.map((d) => d.msg).join("; ");
    throw new ApiError(resp.status, msg || `Request failed (${resp.status})`);
  }
  if (method === "GET" && cache) remember(path, data);
  return data;
}

export const get = (path, params) => api(path + qs(params));
export const post = (path, body) => api(path, { method: "POST", body: body ?? {} });
export const patch = (path, body) => api(path, { method: "PATCH", body });
export const put = (path, body) => api(path, { method: "PUT", body });
export const del = (path) => api(path, { method: "DELETE" });
