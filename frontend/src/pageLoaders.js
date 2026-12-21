// Each page is its own file, fetched when first opened. Hovering a link fetches it early.
export const PAGE_LOADERS = {
  '/dashboard': () => import('./pages/Dashboard'),
  '/ingestion-stats': () => import('./pages/EPODStatsPage'),
  '/extraction-pipelines': () => import('./pages/ServerMonitor'),
  '/server-manager': () => import('./pages/ServerManagePage'),
  '/nas-scanner': () => import('./pages/EPODNasScannerPage'),
  '/audit': () => import('./pages/AuditPage'),
  '/user-management': () => import('./pages/UserManagement'),
};

export const preloadPage = (path) => { PAGE_LOADERS[path]?.().catch(() => { /* opening the page reports it */ }); };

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
