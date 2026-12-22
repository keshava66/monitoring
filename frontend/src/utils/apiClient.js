import { GRAPH_BASE } from '../msalConfig';

// Environment (Vite):
//   VITE_API_BASE_URL            monitoring backend origin, e.g. https://host:8501
//   VITE_MANAGE_API_{DEV,QA,PROD,POC}_URL   manage.py panels (VITE_MANAGE_API_URL = fallback)
//   VITE_MSAL_CLIENT_ID / VITE_MSAL_TENANT_ID   Entra app registration
export const API_BASE_URL = (import.meta.env.VITE_API_BASE_URL || '').replace(/\/$/, '');

const DEFAULT_TIMEOUT_MS = 30_000;

let tokenGetter = null;
let unauthorizedHandler = null;

export function registerTokenGetter(fn) {
  tokenGetter = fn;
}

export function registerUnauthorizedHandler(fn) {
  unauthorizedHandler = fn;
}

export class ApiError extends Error {
  constructor(message, status, body) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.body = body;
  }
}

const currentToken = async () => (tokenGetter ? (await tokenGetter()) || null : null);

function withTimeout(signal, timeoutMs) {
  if (!timeoutMs) return { signal, cleanup: () => {} };
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(new DOMException('Request timed out', 'TimeoutError')), timeoutMs);
  const onAbort = () => controller.abort(signal.reason);
  if (signal) {
    if (signal.aborted) controller.abort(signal.reason);
    else signal.addEventListener('abort', onAbort, { once: true });
  }
  // The caller's own abort stays wired up after the headers arrive, so a
  // superseded request can't finish reading its body and overwrite newer data.
  return { signal: controller.signal, cleanup: () => clearTimeout(timer) };
}

/**
 * fetch() against an absolute URL with the user's bearer token attached. A 401
 * means the token was refused before anything ran, so the request is sent once
 * more with a freshly issued one before the caller hears about it.
 */
export async function absoluteApiFetch(url, { timeoutMs = DEFAULT_TIMEOUT_MS, signal, headers, ...options } = {}) {
  const { signal: merged, cleanup } = withTimeout(signal, timeoutMs);
  try {
    const send = (token) => fetch(url, {
      ...options, headers: { ...headers, ...(token ? { Authorization: `Bearer ${token}` } : {}) }, signal: merged,
    });
    const token = await currentToken();
    const res = await send(token);
    if (res.status !== 401 || !unauthorizedHandler) return res;
    unauthorizedHandler();
    const fresh = await currentToken().catch(() => null);
    return fresh && fresh !== token ? await send(fresh) : res;
  } finally {
    cleanup();
  }
}

/** What went wrong on the way to the backend, in words a person can act on. */
function readable(err) {
  if (err?.name === 'TimeoutError') return new ApiError('The server took too long to answer. Please retry.', 0);
  if (err instanceof TypeError) {
    return new ApiError(navigator.onLine === false ? 'You are offline. This retries once you are back.' : 'Can’t reach the monitoring server. Check your connection and retry.', 0);
  }
  return err;
}

/** fetch() against the monitoring backend. Returns the raw Response. */
export async function apiFetch(path, options) {
  try {
    return await absoluteApiFetch(`${API_BASE_URL}${path}`, options);
  } catch (err) {
    throw readable(err);
  }
}

export async function errorMessage(res) {
  const body = await res.json().catch(() => null);
  const detail = body?.detail;
  if (typeof detail === 'string') return detail;
  if (Array.isArray(detail) && detail[0]?.msg) return detail[0].msg;
  if (res.status === 403) return 'You do not have permission to do that.';
  if (res.status === 401) return 'Your session has expired. Please sign in again.';
  if (res.status >= 500) return `Server error (${res.status}). Please retry.`;
  return `Request failed (${res.status})`;
}

const jsonRequest = (body, method = body !== undefined ? 'POST' : 'GET', { headers, ...options } = {}) => ({
  method,
  ...options,
  headers: body !== undefined ? { 'Content-Type': 'application/json', ...headers } : headers,
  body: body !== undefined ? JSON.stringify(body) : undefined,
});

async function readJson(res) {
  if (!res.ok) throw new ApiError(await errorMessage(res), res.status);
  return res.status === 204 ? null : res.json();
}

/** JSON request to an absolute URL: throws ApiError with the server's message on failure. */
export async function requestJson(url, { body, method, ...options } = {}) {
  return readJson(await absoluteApiFetch(url, jsonRequest(body, method, options)));
}

async function fetchJson(path, { body, method, ...options } = {}) {
  const res = await apiFetch(path, jsonRequest(body, method, options));
  try {
    return await readJson(res);
  } catch (err) {
    throw readable(err);
  }
}

// Answers asked for a moment early, while the pointer rests on a link, go to the
// page that asks for them next, so it shows its figures without waiting. Only
// for a few seconds: after that the page asks again.
const EARLY_MS = 5_000;
const early = new Map();

/** Starts a GET whose answer the next apiJson() for the same path takes over. */
export function fetchEarly(path) {
  const seen = early.get(path);
  if (seen && Date.now() - seen.at < EARLY_MS) return;
  const answer = fetchJson(path, { timeoutMs: 120_000 });
  answer.catch(() => { /* the page that takes it reports it */ });
  early.set(path, { at: Date.now(), answer });
}

function takeEarly(path, signal) {
  const seen = early.get(path);
  if (!seen) return null;
  early.delete(path);
  if (Date.now() - seen.at > EARLY_MS) return null;
  if (!signal) return seen.answer;
  return new Promise((resolve, reject) => {
    const stop = () => reject(new DOMException('The request was cancelled.', 'AbortError'));
    if (signal.aborted) { stop(); return; }
    signal.addEventListener('abort', stop, { once: true });
    seen.answer.then(resolve, reject);
  });
}

/** JSON request to the monitoring backend. */
export function apiJson(path, { body, method, ...options } = {}) {
  if (body === undefined && (!method || method === 'GET')) {
    const ready = takeEarly(path, options.signal);
    if (ready) return ready;
  }
  return fetchJson(path, { body, method, ...options });
}

/** True when we cancelled the request ourselves: nothing to tell the user. */
export const isAbort = (err) => err?.name === 'AbortError';

async function* readLines(res) {
  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buffer = '';
  let finished = false;
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) { finished = true; break; }
      buffer += decoder.decode(value, { stream: true });
      let nl;
      while ((nl = buffer.indexOf('\n')) >= 0) {
        const line = buffer.slice(0, nl).replace(/\r$/, '');
        buffer = buffer.slice(nl + 1);
        yield line;
      }
    }
    buffer += decoder.decode();
    if (buffer) yield buffer;
  } finally {
    // A fully read body needs nothing; releasing it would make the browser
    // log the request as aborted. Stop the download only if we quit early.
    if (!finished) reader.cancel().catch(() => {});
  }
}

/** Stream newline-delimited JSON from an absolute URL; `body` makes it a JSON POST. */
export async function streamNdjsonUrl(url, { signal, onMessage, body, method = body !== undefined ? 'POST' : 'GET' }) {
  const res = await absoluteApiFetch(url, {
    method,
    signal,
    timeoutMs: 0,
    cache: 'no-store',
    headers: { Accept: 'application/x-ndjson', ...(body !== undefined ? { 'Content-Type': 'application/json' } : {}) },
    body: body !== undefined ? JSON.stringify(body) : undefined,
  });
  if (!res.ok) throw new ApiError(await errorMessage(res), res.status);
  for await (const line of readLines(res)) {
    if (line.trim()) onMessage(JSON.parse(line));
  }
}

/** Stream newline-delimited JSON from the backend. */
export async function streamNdjson(path, options) {
  try {
    await streamNdjsonUrl(`${API_BASE_URL}${path}`, options);
  } catch (err) {
    throw readable(err);
  }
}

/**
 * Server-sent events over fetch (so the bearer token stays in a header).
 * onEvent(data, { event, id, hasData }) fires per event block; blocks that
 * only carry an `id:` still fire so callers can track the resume point.
 */
export async function streamSse(path, { signal, onOpen, onEvent }) {
  const res = await apiFetch(path, { signal, timeoutMs: 0, headers: { Accept: 'text/event-stream' }, cache: 'no-store' });
  if (!res.ok) throw new ApiError(await errorMessage(res), res.status);
  onOpen?.();
  let data = [];
  let event = 'message';
  let id = null;
  const flush = () => {
    if (data.length || id !== null || event !== 'message') onEvent(data.join('\n'), { event, id, hasData: data.length > 0 });
    data = [];
    event = 'message';
    id = null;
  };
  for await (const line of readLines(res)) {
    if (line === '') flush();
    else if (line.startsWith('data:')) data.push(line.slice(line.startsWith('data: ') ? 6 : 5));
    else if (line.startsWith('event:')) event = line.slice(6).trim();
    else if (line.startsWith('id:')) id = line.slice(3).trim();
  }
  flush();
}

export function downloadBlob(blob, filename) {
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

// ── Microsoft Graph (directory lookups for names / photos / groups) ──────────

const graphCache = new Map();

export async function graphJson(path, token, { signal } = {}) {
  const res = await fetch(path.startsWith('http') ? path : `${GRAPH_BASE}${path}`, {
    headers: { Authorization: `Bearer ${token}` },
    signal,
  });
  if (!res.ok) {
    const body = await res.json().catch(() => null);
    throw new ApiError(body?.error?.message || `Directory request failed (${res.status})`, res.status);
  }
  return res.json();
}

/** Cached profile photo object URL for a user id or UPN; null when none. */
export async function graphPhoto(idOrUpn, token) {
  const key = `photo:${idOrUpn.toLowerCase()}`;
  if (graphCache.has(key)) return graphCache.get(key);
  const pending = fetch(`${GRAPH_BASE}/users/${encodeURIComponent(idOrUpn)}/photos/64x64/$value`, { headers: { Authorization: `Bearer ${token}` } })
    .then(async (res) => (res.ok ? URL.createObjectURL(await res.blob()) : null))
    .catch(() => null);
  graphCache.set(key, pending);
  return pending;
}

/** Directory names carry suffixes like "[JNJ]"; strip them for display. */
export const cleanDisplayName = (name) => (name || '').replace(/\s*\[.*?\]\s*/g, ' ').replace(/\s+/g, ' ').trim();

/** Cached displayName lookup by email/UPN; null when not found. */
export async function graphDisplayName(upn, token) {
  const key = `name:${upn.toLowerCase()}`;
  if (graphCache.has(key)) return graphCache.get(key);
  const pending = graphJson(`/users/${encodeURIComponent(upn)}?$select=displayName`, token)
    .then((d) => cleanDisplayName(d.displayName) || null)
    .catch(() => null);
  graphCache.set(key, pending);
  return pending;
}

/** OData string literal escaping for $filter expressions. */
export const odata = (s) => String(s).replace(/'/g, "''");

/** Runs async tasks with bounded concurrency. */
export async function mapLimit(items, limit, fn) {
  const out = new Array(items.length);
  let i = 0;
  const workers = Array.from({ length: Math.min(limit, items.length) }, async () => {
    while (i < items.length) {
      const idx = i++;
      out[idx] = await fn(items[idx], idx);
    }
  });
  await Promise.all(workers);
  return out;
}
