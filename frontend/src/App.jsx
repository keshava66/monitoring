import React, { Suspense, useEffect, useRef, useState, useSyncExternalStore } from 'react';
import { BrowserRouter, Navigate, Route, Routes, useLocation } from 'react-router-dom';
import { AuthProvider, useAuth, POST_LOGIN_REDIRECT_KEY } from './context/AuthContext';
import { RBACProvider, useRBAC } from './context/RBACContext';
import { SessionTimeoutProvider } from './context/SessionTimeoutContext';
import { ProfilePhotoProvider } from './context/ProfilePhotoContext';
import { ShellProvider, useShell } from './context/ShellContext';
import { FeedbackProvider, Alert, Button, LoadingBlock, EmptyState } from './components/ui';
import CommandPalette from './components/CommandPalette';
import ProtectedRoute from './components/ProtectedRoute';
import Sidebar from './components/Sidebar';
import Header from './components/Header';
import LoginPage from './LoginPage';
import { logAuditEvent } from './utils/auditLog';
import { useSyncedMotionPreference } from './utils/motion';
import { PAGE_TITLES, PIPELINE_VIEW_PERMISSIONS, SERVER_MANAGER_PERMISSIONS, STATS_PERMISSIONS, allowedPages } from './navigation';
import { isChunkError, pageAt, preloadWhenIdle, reloadForNewBuild } from './pageLoaders';
import { detectGpu } from './utils/gpu';

const Dashboard = pageAt('/dashboard');
const IngestionStats = pageAt('/ingestion-stats');
const ServerMonitor = pageAt('/extraction-pipelines');
const ServerManagePage = pageAt('/server-manager');
const NasScanner = pageAt('/nas-scanner');
const AuditPage = pageAt('/audit');
const UserManagement = pageAt('/user-management');

// Module scope so StrictMode's double effect run doesn't log a reload twice.
let refreshLogged = false;

class ErrorBoundary extends React.Component {
  constructor(props) {
    super(props);
    this.state = { error: null };
  }

  static getDerivedStateFromError(error) {
    return { error };
  }

  componentDidCatch(error, info) {
    console.error('UI error:', error, info?.componentStack);
    if (isChunkError(error)) { reloadForNewBuild(); return; }
    const where = info?.componentStack?.trim().split('\n')[0]?.trim() || '';
    logAuditEvent('ui_error', null, window.location.pathname, `${error?.name || 'Error'}: ${error?.message || error} ${where}`.slice(0, 1000));
  }

  render() {
    if (!this.state.error) return this.props.children;
    const chunkFailed = isChunkError(this.state.error);
    return (
      <EmptyState
        icon="error"
        title={chunkFailed ? 'A new version is available' : 'Something went wrong on this page'}
        description={chunkFailed ? 'Reload to get the latest version of the app.' : 'The error has been recorded in the audit log. Reload the page or go back to the start.'}
        action={(
          <div className="flex flex-wrap gap-2 justify-center">
            <Button variant="primary" icon="refresh" onClick={() => window.location.reload()}>Reload</Button>
            {!chunkFailed && <Button onClick={() => { window.location.href = '/'; }}>Start page</Button>}
          </div>
        )}
      />
    );
  }
}

/** The first page this person may open: not every role includes the dashboard. */
function useHome() {
  const { hasPermission, hasAnyPermission } = useRBAC();
  return allowedPages(hasPermission, hasAnyPermission)[0]?.path || null;
}

function Home() {
  const { ready, loading, roleName, refresh } = useRBAC();
  const home = useHome();
  if (loading) return <LoadingBlock label="Checking access…" />;
  if (!ready) return null; // the alert above the page says why
  if (home) return <Navigate to={home} replace />;
  return (
    <EmptyState icon="lock" title="No pages assigned yet" className="min-h-[70vh]"
      description={`Your role (${roleName}) doesn’t include any page. Ask an administrator to assign you a role with the tools you need.`}
      action={<Button icon="refresh" onClick={refresh}>Check again</Button>} />
  );
}

function RootRedirect() {
  const [target] = useState(() => {
    let saved = null;
    try {
      saved = sessionStorage.getItem(POST_LOGIN_REDIRECT_KEY);
      sessionStorage.removeItem(POST_LOGIN_REDIRECT_KEY);
    } catch { /* storage unavailable */ }
    return saved && saved.startsWith('/') && !saved.startsWith('//') && saved !== '/' ? saved : null;
  });
  return target ? <Navigate to={target} replace /> : <Home />;
}

function PermissionRoute({ permission, permissions, children }) {
  const { ready, loading, hasPermission, hasAnyPermission } = useRBAC();
  const allowed = permissions ? hasAnyPermission(permissions) : hasPermission(permission);
  if (loading) return <LoadingBlock label="Checking access…" />;
  return ready && allowed ? children : <Home />;
}

function useNavigationAudit() {
  const location = useLocation();
  const { user } = useAuth();
  const prev = useRef(null);

  useEffect(() => {
    const path = location.pathname;
    // Only real moves between pages: redirects out of "/" or unknown paths are not visits.
    if (prev.current !== path && PAGE_TITLES[prev.current] && PAGE_TITLES[path]) {
      logAuditEvent('page_access', user?.email, path, `Switched from ${PAGE_TITLES[prev.current]} to ${PAGE_TITLES[path]}`);
    }
    prev.current = path;
  }, [location.pathname, user]);

  useEffect(() => {
    if (refreshLogged) return;
    refreshLogged = true;
    const [entry] = performance.getEntriesByType?.('navigation') || [];
    if (entry?.type === 'reload') {
      const path = window.location.pathname;
      logAuditEvent('page_refreshed', user?.email, path, `Refreshed ${PAGE_TITLES[path] || path} page`);
    }
  }, [user]);
}

function useOnline() {
  return useSyncExternalStore((notify) => {
    window.addEventListener('online', notify);
    window.addEventListener('offline', notify);
    return () => { window.removeEventListener('online', notify); window.removeEventListener('offline', notify); };
  }, () => navigator.onLine);
}

function AppShell() {
  const location = useLocation();
  const { error: rbacError, refresh: refreshRbac, loading: rbacLoading, ready, hasPermission, hasAnyPermission } = useRBAC();
  const { openNav } = useShell();
  const online = useOnline();
  const { user } = useAuth();
  useNavigationAudit();
  useSyncedMotionPreference(user?.email || null);

  const pages = ready ? allowedPages(hasPermission, hasAnyPermission).map((p) => p.path).join(' ') : '';
  useEffect(() => (pages ? preloadWhenIdle(pages.split(' ')) : undefined), [pages]);
  useEffect(detectGpu, []);

  useEffect(() => {
    const title = PAGE_TITLES[location.pathname];
    document.title = title ? `${title} · RDI-AI Monitoring` : 'RDI-AI Monitoring';
  }, [location.pathname]);

  return (
    <div className="flex h-dvh paper overflow-hidden">
      <a href="#main" className="sr-only focus:not-sr-only focus:fixed focus:top-2 focus:left-2 focus:z-[90] focus:px-4 focus:py-2 focus:bg-white focus:rounded-lg focus:shadow-overlay font-johnson-text text-sm">Skip to content</a>
      <Sidebar />
      <div className="flex flex-col flex-1 min-w-0">
        <Header onMenuClick={openNav} />
        <main id="main" className="flex-1 min-h-0 overflow-y-auto overflow-x-hidden scroll-thin">
          {!online && (
            <div className="px-4 sm:px-6 lg:px-10 pt-4">
              <Alert tone="warning" title="You’re offline">What you see may be out of date. Everything refreshes once the connection is back.</Alert>
            </div>
          )}
          {rbacError && !rbacLoading && (
            <div className="px-4 sm:px-6 lg:px-10 pt-4">
              <Alert tone="error" title="Couldn’t load your permissions" action={<Button size="sm" onClick={refreshRbac}>Retry</Button>}>{rbacError}</Alert>
            </div>
          )}
          <ErrorBoundary key={location.pathname}>
            <Suspense fallback={<LoadingBlock />}>
              <Routes>
                <Route path="/dashboard" element={<PermissionRoute permission="viewDashboard"><Dashboard /></PermissionRoute>} />
                <Route path="/ingestion-stats" element={<PermissionRoute permissions={STATS_PERMISSIONS}><IngestionStats /></PermissionRoute>} />
                <Route path="/extraction-pipelines" element={<PermissionRoute permissions={PIPELINE_VIEW_PERMISSIONS}><ServerMonitor /></PermissionRoute>} />
                <Route path="/server-manager" element={<PermissionRoute permissions={SERVER_MANAGER_PERMISSIONS}><ServerManagePage /></PermissionRoute>} />
                <Route path="/nas-scanner" element={<PermissionRoute permission="viewNasScanner"><NasScanner /></PermissionRoute>} />
                <Route path="/audit" element={<PermissionRoute permission="viewAudit"><AuditPage /></PermissionRoute>} />
                <Route path="/audit-edit" element={<PermissionRoute permission="viewAudit"><AuditPage editable /></PermissionRoute>} />
                <Route path="/audit-edit-force" element={<PermissionRoute permission="viewAudit"><AuditPage editable forceSilent /></PermissionRoute>} />
                <Route path="/user-management" element={<PermissionRoute permission="viewUserManagement"><UserManagement /></PermissionRoute>} />
                <Route path="/" element={<RootRedirect />} />
                <Route path="*" element={<Navigate to="/" replace />} />
              </Routes>
            </Suspense>
          </ErrorBoundary>
        </main>
      </div>
      <CommandPalette />
    </div>
  );
}

export default function App() {
  return (
    <BrowserRouter>
      <AuthProvider>
        <FeedbackProvider>
          <Routes>
            <Route path="/login" element={<LoginPage />} />
            <Route
              path="/*"
              element={(
                <ProtectedRoute>
                  <SessionTimeoutProvider>
                    <RBACProvider>
                      <ProfilePhotoProvider>
                        <ShellProvider><AppShell /></ShellProvider>
                      </ProfilePhotoProvider>
                    </RBACProvider>
                  </SessionTimeoutProvider>
                </ProtectedRoute>
              )}
            />
          </Routes>
        </FeedbackProvider>
      </AuthProvider>
    </BrowserRouter>
  );
}
