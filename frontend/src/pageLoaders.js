import React, { lazy, useState } from 'react';
import { fetchEarly } from './utils/apiClient';

// Each page is its own file. The one being opened is fetched first; the rest
// follow while the browser is idle, so moving around never waits for a download.
const FILES = {
  '/dashboard': () => import('./pages/Dashboard'),
  '/ingestion-stats': () => import('./pages/EPODStatsPage'),
  '/extraction-pipelines': () => import('./pages/ServerMonitor'),
  '/server-manager': () => import('./pages/ServerManagePage'),
  '/nas-scanner': () => import('./pages/EPODNasScannerPage'),
  '/audit': () => import('./pages/AuditPage'),
  '/user-management': () => import('./pages/UserManagement'),
};

const ready = {};
const pending = {};

export function loadPage(path) {
  pending[path] ??= FILES[path]().then((m) => { ready[path] = m.default; return m; }, (err) => { delete pending[path]; throw err; });
  return pending[path];
}

export const preloadPage = (path) => { if (FILES[path]) loadPage(path).catch(() => { /* opening the page reports it */ }); };

// What each page asks for first, exactly as it asks. A page whose first requests
// depend on the person (which product they see) isn't listed: it just waits.
const FIRST_DATA = {
  '/audit': ['/api/audit/logs?page=1&page_size=25', '/api/audit/stats', '/api/audit/actions', '/api/audit/unique-users', '/api/audit/active-users'],
  '/nas-scanner': ['/api/nas/overview?top_n=500', '/api/nas/largest-pdfs', '/api/nas/trends'],
  '/user-management': ['/api/rbac/config'],
  '/extraction-pipelines': ['/api/agents', '/api/agents/status'],
};

const fetchFirstData = (path) => {
  if (window.location.pathname !== path) FIRST_DATA[path]?.forEach(fetchEarly);
};

// A pointer only passing over a link on its way elsewhere asks for no data.
const INTENT_MS = 80;
let intent = null;

/**
 * For a link to `path`: the page's code loads as soon as the pointer or focus
 * reaches it, its first data once the pointer stays a moment. Opening it then
 * hardly waits.
 */
export const visitHints = (path) => ({
  onPointerEnter: () => {
    preloadPage(path);
    clearTimeout(intent);
    intent = setTimeout(() => fetchFirstData(path), INTENT_MS);
  },
  onPointerLeave: () => clearTimeout(intent),
  onFocus: () => { preloadPage(path); fetchFirstData(path); },
});

/**
 * A page that renders at once when its file is already here. React's lazy()
 * alone shows the loading screen even then, and holds it for 300 ms.
 */
export function pageAt(path) {
  const Lazy = lazy(() => loadPage(path));
  return function PageAt(props) {
    const [Page] = useState(() => ready[path] || Lazy);
    return React.createElement(Page, props);
  };
}

/** Fetches the given pages one by one, only in moments when nothing else is going on. */
export function preloadWhenIdle(paths) {
  const idle = window.requestIdleCallback || ((fn) => setTimeout(fn, 200));
  const cancel = window.cancelIdleCallback || clearTimeout;
  const queue = paths.filter((p) => FILES[p] && !ready[p]);
  let id = null;
  const next = () => {
    const path = queue.shift();
    if (path) id = idle(() => loadPage(path).catch(() => {}).then(() => { if (id !== null) next(); }));
  };
  const timer = setTimeout(next, 1500);
  return () => { clearTimeout(timer); if (id !== null) cancel(id); id = null; };
}

const RELOAD_KEY = 'rdi-monitoring:chunk-reload';
export const isChunkError = (err) => /dynamically imported module|Importing a module script failed|Loading (CSS )?chunk|Unable to preload/i.test(String(err?.message || err));

/**
 * A release went out while this tab was open, so the file it wants is gone:
 * reload to pick up the new build. At most once a minute, so a file that is
 * really missing can't cause a loop.
 */
export function reloadForNewBuild() {
  try {
    if (Date.now() - Number(sessionStorage.getItem(RELOAD_KEY) || 0) < 60_000) return false;
    sessionStorage.setItem(RELOAD_KEY, String(Date.now()));
  } catch { return false; }
  window.location.reload();
  return true;
}
