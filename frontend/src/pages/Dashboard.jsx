import React, { memo, startTransition, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Link, useNavigate } from 'react-router-dom';
import { useAuth } from '../context/AuthContext';
import { useRBAC } from '../context/RBACContext';
import { SEARCH_KEYS, useShell } from '../context/ShellContext';
import { apiJson, requestJson } from '../utils/apiClient';
import { useKept } from '../hooks/useKept';
import {
  Button, EmptyState, FitText, HeroGrid, Icon, Page, Section, Skeleton, StatusChip, cx, fmtCompact, fmtNum, inkOf, plural, relativeTime, usePolling,
} from '../components/ui';
import { ToolOrbit } from '../components/HeroArt';
import { MANAGE_SERVERS, PIPELINES, allowedTools } from '../navigation';
import { preloadPage } from '../pageLoaders';

const GOOD = '#328714';
const WARN = '#e8a317';
const BAD = '#eb1700';
const REFRESH_MS = 60_000;
const GATHER_MS = 80; // answers this close together are drawn once, not one by one

const greeting = (d) => (d.getHours() < 12 ? 'Good morning' : d.getHours() < 18 ? 'Good afternoon' : 'Good evening');
const settle = (p) => p.then((v) => v, () => null);
const unread = (label) => ({ value: '—', label, failed: true });

// ── Readings: one per tool ───────────────────────────────────────────────────
// Each returns the card's figure and `issues`: what needs a person, with a
// link to exactly where to deal with it.

async function readStats(opts, can) {
  const [rimdocs, epod] = await Promise.all([
    can('viewEPODStatsRIMDOCS') ? settle(apiJson('/api/rimdocs/dashboard', opts)) : null,
    can('viewEPODStatsEPOD') ? settle(apiJson('/api/epod/dashboard', opts)) : null,
  ]);
  const found = [['rimdocs', rimdocs], ['epod', epod]].filter(([, d]) => d);
  if (!found.length) return unread('documents ingested');
  const sum = (key) => found.reduce((a, [, d]) => a + (d.kpis?.[key] || 0), 0);
  const total = sum('total_docs');
  const issues = found.flatMap(([id, d]) => [
    ...(d.stalls || []).map((s) => ({ tone: WARN, text: `${s.label} ingestion looks stalled`, detail: `${plural(s.running, 'file')} marked running, nothing updated for ${s.duration_str}`, to: `/ingestion-stats?statsTab=${id}` })),
    ...(d.tables || []).filter((t) => t.status === 'error').map((t) => ({ tone: BAD, text: `${t.label} can’t be read`, detail: t.error, to: `/ingestion-stats?statsTab=${id}` })),
  ]);
  return {
    value: total ? `${((sum('success') / total) * 100).toFixed(1)}%` : '0%',
    label: `of ${fmtCompact(total)} documents ingested`,
    note: issues.length ? plural(issues.length, 'table needs a look', 'tables need a look') : sum('running') ? `${fmtNum(sum('running'))} in flight` : 'no stalls',
    color: issues.some((i) => i.tone === BAD) ? BAD : issues.length ? WARN : GOOD,
    issues,
  };
}

const pipelineName = (a) => {
  const p = PIPELINES.find((x) => x.id === a.id);
  const place = p ? `${p.product.toUpperCase()} ${p.label}` : a.id;
  return a.name ? `${a.name} (${place})` : place;
};

async function readPipelines(opts) {
  const d = await settle(apiJson('/api/agents/status', opts));
  if (!d) return unread('pipelines running');
  if (!d.agents.length) return { value: '0', label: 'agents configured' };
  const running = d.agents.filter((a) => a.state === 'running').length;
  const issues = d.agents.flatMap((a) => {
    const to = `/extraction-pipelines?tab=${a.id}`;
    if (a.state === 'unreachable') return [{ tone: BAD, text: `${pipelineName(a)} is unreachable`, detail: 'The agent on that host is not answering', to }];
    const end = a.state === 'stopped' && a.last_exit;
    if (end && end.code !== 0 && !end.stopped) return [{ tone: BAD, text: `${pipelineName(a)} crashed`, detail: `Exit code ${end.code}, ${relativeTime(end.at)}`, to: `${to}&view=terminal` }];
    return [];
  });
  return {
    value: `${running}/${d.agents.length}`, label: 'pipelines running',
    note: issues.length ? plural(issues.length, 'needs a look', 'need a look') : 'all agents reachable',
    color: issues.length ? BAD : GOOD, issues,
  };
}

async function readServers(opts, servers) {
  if (!servers.length) return { value: '0', label: 'servers configured' };
  const up = await Promise.all(servers.map((x) => settle(requestJson(`${x.url}/health`, opts))));
  const down = servers.filter((_, i) => !up[i]);
  return {
    value: `${servers.length - down.length}/${servers.length}`, label: 'servers reachable',
    note: down.length ? `${down.length} unreachable` : 'all managers online',
    color: !down.length ? GOOD : down.length === servers.length ? BAD : WARN,
    issues: down.map((s) => ({ tone: BAD, text: `${s.alias} is unreachable`, detail: 'Its Server Manager is not answering', to: `/server-manager?server=${s.id}` })),
  };
}

async function readNas(opts) {
  const d = await settle(apiJson('/api/nas/overview?top_n=1', opts));
  return d?.kpis ? { value: d.kpis.total_size || '—', label: `across ${plural(d.kpis.segments, 'segment')}`, note: `${fmtCompact(d.kpis.total_files)} files` } : unread('archive size');
}

async function readAudit(opts) {
  const d = await settle(apiJson('/api/audit/stats', opts));
  return d ? { value: fmtNum(d.today), label: 'events today', note: `${plural(d.unique_users, 'person', 'people')} so far` } : unread('events today');
}

async function readRoles(opts) {
  const cfg = (await settle(apiJson('/api/rbac/config', opts)))?.config;
  return cfg ? { value: String(Object.keys(cfg.roles).length), label: 'roles', note: plural(Object.keys(cfg.user_role_overrides).length, 'manual assignment') } : unread('roles');
}

/** All readings in parallel, once a minute while the tab is open. The last ones stay up while new ones load. */
function useReadings(paths, servers, can) {
  const [readings, setReadings] = useKept('dashboard.readings', {});
  const [at, setAt] = useKept('dashboard.at', null);
  const [busy, setBusy] = useState(false);
  const ctrl = useRef(null);
  const key = `${paths.join('|')}#${servers.map((s) => s.id).join('|')}`;

  const load = useCallback(async () => {
    ctrl.current?.abort();
    const c = new AbortController();
    ctrl.current = c;
    setBusy(true);
    const opts = { signal: c.signal, timeoutMs: 30_000 };
    const read = {
      '/ingestion-stats': () => readStats(opts, can), '/extraction-pipelines': () => readPipelines(opts), '/server-manager': () => readServers(opts, servers),
      '/nas-scanner': () => readNas(opts), '/audit': () => readAudit(opts), '/user-management': () => readRoles(opts),
    };
    let fresh = {};
    let timer = null;
    const show = () => {
      clearTimeout(timer);
      timer = null;
      const batch = fresh;
      fresh = {};
      if (c.signal.aborted || !Object.keys(batch).length) return;
      startTransition(() => setReadings((r) => {
        const changed = Object.entries(batch).filter(([path, value]) => JSON.stringify(value) !== JSON.stringify(r[path]));
        return changed.length ? { ...r, ...Object.fromEntries(changed) } : r;
      }));
    };
    await Promise.all(paths.map(async (path) => {
      fresh[path] = await read[path]();
      timer ??= setTimeout(show, GATHER_MS);
    }));
    show();
    if (!c.signal.aborted) { setAt(new Date()); setBusy(false); }
  }, [key]); // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => { load(); return () => ctrl.current?.abort(); }, [load]);
  usePolling(load, REFRESH_MS, { immediate: false });
  return { readings, at, busy, reload: load };
}

// ── Sections ─────────────────────────────────────────────────────────────────

function Attention({ issues, at, busy, checking, onRefresh }) {
  const [all, setAll] = useState(false);
  const shown = all ? issues : issues.slice(0, 4);
  return (
    <section aria-label="Needs attention" className="surface overflow-hidden">
      <div className="flex items-center gap-3 px-4 sm:px-6 py-3.5">
        <span className="shrink-0 w-9 h-9 rounded-full grid place-items-center" style={{ background: `${checking ? '#857a73' : issues.length ? BAD : GOOD}14`, color: checking ? '#857a73' : issues.length ? BAD : GOOD }}>
          <Icon name={issues.length ? 'alert' : checking ? 'time' : 'check'} className="w-4 h-4" />
        </span>
        <div className="flex-1 min-w-0" role="status">
          <h2 className="font-johnson-display text-lg leading-tight text-jj-gray-08">
            {issues.length ? plural(issues.length, 'thing needs attention', 'things need attention') : checking ? 'Checking everything…' : 'All clear'}
          </h2>
          <p className="font-johnson-text text-xs text-jj-gray-06 truncate">
            {at ? `Checked ${at.toLocaleTimeString('en-US', { hour: 'numeric', minute: '2-digit' })} · every minute` : 'Pipelines, ingestion and servers'}
          </p>
        </div>
        <Button size="sm" variant="ghost" icon="refresh" onClick={onRefresh} loading={busy} aria-label="Check again"><span className="hidden sm:inline">Check again</span></Button>
      </div>
      {issues.length > 0 && (
        <ul className="border-t border-jj-gray-02 divide-y divide-jj-gray-02">
          {shown.map((i) => (
            <li key={`${i.to} ${i.text}`}>
              <Link to={i.to} className="group flex items-center gap-3 sm:gap-4 px-4 sm:px-6 py-3 hover:bg-jj-gray-01 transition-colors focus-ring-inset">
                <span className="shrink-0 w-2 h-2 rounded-full" style={{ background: i.tone }} aria-hidden="true" />
                <span className="flex-1 min-w-0 sm:flex sm:items-baseline sm:gap-3">
                  <span className="block font-johnson-text text-sm font-medium text-jj-gray-08 break-words">{i.text}</span>
                  <span className="block font-johnson-text text-xs sm:text-[13px] text-jj-gray-06 break-words">{i.detail}</span>
                </span>
                <Icon name="chevronRight" className="w-3 h-3 text-jj-gray-06 transition-transform group-hover:translate-x-1" />
              </Link>
            </li>
          ))}
        </ul>
      )}
      {issues.length > 4 && (
        <button type="button" onClick={() => setAll((v) => !v)} aria-expanded={all}
          className="w-full h-11 border-t border-jj-gray-02 font-johnson-text text-sm text-jj-gray-07 hover:bg-jj-gray-01 focus-ring-inset">
          {all ? 'Show fewer' : `Show ${issues.length - 4} more`}
        </button>
      )}
    </section>
  );
}

const ToolCard = memo(function ToolCard({ tool, reading, index }) {
  const attention = reading?.color && reading.color !== GOOD;
  return (
    <li className="animate-rise min-w-0" style={{ animationDelay: `${0.1 + index * 0.05}s` }}>
      <Link to={tool.path} onPointerEnter={() => preloadPage(tool.path)} style={{ '--c': tool.color }}
        className={cx('group flex flex-col h-full rounded-3xl bg-white border p-5 sm:p-6 shadow-soft transition-[transform,box-shadow] duration-300 ease-out hover:-translate-y-1 hover:shadow-lift focus-ring', attention ? 'border-jj-gray-04' : 'border-jj-gray-02')}>
        <span className="flex items-center gap-3.5">
          <span className="shrink-0 w-11 h-11 rounded-2xl grid place-items-center text-white transition-transform duration-300 ease-out group-hover:scale-105"
            style={{ background: `linear-gradient(140deg, ${tool.color}, color-mix(in srgb, ${tool.color} 70%, #000))` }}>
            <Icon name={tool.icon} className="w-5 h-5" />
          </span>
          <span className="flex-1 min-w-0 font-johnson-display font-medium text-xl leading-tight text-jj-gray-08 tracking-[-0.01em]">{tool.label}</span>
          <span className="shrink-0 w-8 h-8 rounded-full border border-jj-gray-02 grid place-items-center text-jj-gray-06 transition-[background-color,border-color,color] duration-300 group-hover:text-white group-hover:border-transparent group-hover:bg-[color:var(--c)]">
            <Icon name="chevronRight" className="w-3 h-3" />
          </span>
        </span>
        <span className="block mt-3.5 mb-5 font-johnson-text font-light text-sm leading-relaxed text-jj-gray-07 text-pretty">{tool.description}</span>
        <span className="block mt-auto pt-4 border-t border-jj-gray-02">
          {reading ? (
            <span className="flex items-end justify-between gap-4">
              <span className="flex-1 min-w-0">
                <span className="block font-johnson-display leading-none tracking-[-0.03em] text-jj-gray-08 tabular-nums"><FitText max="2rem">{reading.value}</FitText></span>
                <span className="block mt-1.5 font-johnson-text text-[13px] text-jj-gray-06 truncate">{reading.failed ? 'Couldn’t be read just now' : reading.label}</span>
              </span>
              {reading.note && (
                <span className="shrink-0 flex items-center gap-1.5 font-johnson-text font-medium text-[13px]" style={{ color: reading.color ? inkOf(reading.color, '#ffffff') : '#6e6259' }}>
                  {reading.color && <span className="w-2 h-2 rounded-full" style={{ background: reading.color }} aria-hidden="true" />}
                  {reading.note}
                </span>
              )}
            </span>
          ) : <><Skeleton className="h-8 w-20" /><Skeleton className="h-3 w-28 mt-2" /></>}
        </span>
      </Link>
    </li>
  );
});

export default function Dashboard() {
  const { user } = useAuth();
  const { hasPermission, hasAnyPermission, roleName, roleColor } = useRBAC();
  const { openPalette } = useShell();
  const navigate = useNavigate();
  const [now] = useState(() => new Date());

  const tools = useMemo(() => allowedTools(hasPermission, hasAnyPermission), [hasPermission, hasAnyPermission]);
  const servers = useMemo(() => MANAGE_SERVERS.filter((x) => hasPermission(x.permission)), [hasPermission]);
  const { readings, at, busy, reload } = useReadings(tools.map((t) => t.path), servers, hasPermission);
  const checking = tools.some((t) => !readings[t.path]);
  const issues = useMemo(() => tools.flatMap((t) => {
    const r = readings[t.path];
    if (r?.failed) return [{ tone: BAD, text: `${t.label} can’t be read`, detail: 'The monitoring server or its database did not answer', to: t.path }];
    return r?.issues || [];
  }).sort((a, b) => (a.tone === BAD ? 0 : 1) - (b.tone === BAD ? 0 : 1)), [tools, readings]);
  const launch = useCallback((t) => navigate(t.path), [navigate]);
  const firstName = (user?.name || '').split(/[\s,]+/).filter(Boolean)[0] || 'there';

  return (
    <Page>
      <header className="relative isolate -z-10 grid items-center gap-x-10 gap-y-6 md:grid-cols-[minmax(0,1.1fr)_minmax(0,1fr)]">
        <HeroGrid className="-inset-x-10 -top-10 -bottom-4" />
        <div aria-hidden="true" className="pointer-events-none absolute -z-10 -top-32 right-[-6rem] w-[46rem] max-w-[120%] aspect-square rounded-full animate-halo"
          style={{ background: 'radial-gradient(circle, rgba(235,23,0,0.12) 0%, rgba(140,59,187,0.09) 40%, rgba(255,255,255,0) 70%)' }} />
        <div className="min-w-0">
          <div className="flex flex-wrap gap-2 mb-4 animate-rise">
            <StatusChip color={roleColor}>{roleName}</StatusChip>
          </div>
          <h1 className="font-johnson-display font-bold text-[2.1rem] sm:text-[2.6rem] xl:text-[2.9rem] 2xl:text-[3.25rem] leading-[1.02] tracking-[-0.035em] text-jj-gray-08 text-balance break-words">
            <span className="inline-block animate-word-in">{greeting(now)},</span>{' '}
            <span className="inline-block max-w-full animate-word-in [animation-delay:0.08s]">{firstName}.</span>
            <span className="block mt-1 font-light italic text-jj-red">
              {['What', 'are', 'we', 'watching?'].map((w, i) => (
                <React.Fragment key={w}><span className="inline-block animate-word-in" style={{ animationDelay: `${0.3 + i * 0.07}s` }}>{w}</span>{' '}</React.Fragment>
              ))}
            </span>
          </h1>
          <p className="mt-3 max-w-lg font-johnson-text font-light text-[15px] sm:text-base leading-relaxed text-jj-gray-07 text-pretty animate-rise [animation-delay:0.25s]">
            Ingestion runs, extraction pipelines, servers and the archive, live from the platform.
          </p>
          {tools.length > 0 && (
            <button type="button" onClick={openPalette}
              className="mt-5 w-full max-w-lg flex items-center gap-3 h-12 pl-4 pr-2.5 rounded-2xl bg-white border border-jj-gray-07/15 text-left shadow-soft hover:border-jj-gray-04 transition-colors focus-ring animate-rise [animation-delay:0.35s]">
              <Icon name="search" className="w-4 h-4 text-jj-red" />
              <span className="flex-1 min-w-0 truncate font-johnson-text text-[15px] text-jj-gray-06">Go to a page, pipeline or server…</span>
              <span className="kbd hidden sm:inline-flex">{SEARCH_KEYS}</span>
            </button>
          )}
        </div>
        {tools.length > 1 && (
          <div className="hidden md:block">
            <ToolOrbit tools={tools} status={readings} onLaunch={launch} />
          </div>
        )}
      </header>

      {tools.length > 0 && <Attention issues={issues} at={at} busy={busy} checking={checking} onRefresh={reload} />}

      <Section title="Your" accent="toolkit." description={tools.length ? `${plural(tools.length, 'tool')} for the ${roleName} role, with a live reading from each.` : `Nothing is assigned to the ${roleName} role yet.`}>
        {tools.length === 0 ? (
          <div className="surface">
            <EmptyState icon="lock" title="No tools assigned yet"
              description="Your role only includes the dashboard. Ask an administrator to assign you a role with access to the tools you need." />
          </div>
        ) : (
          <ul className="grid grid-cols-[minmax(0,1fr)] md:grid-cols-2 xl:grid-cols-3 gap-4 sm:gap-5">
            {tools.map((tool, i) => <ToolCard key={tool.path} tool={tool} reading={readings[tool.path]} index={i} />)}
          </ul>
        )}
      </Section>

      <footer className="pt-4 flex flex-wrap items-center justify-between gap-2 font-johnson-text text-xs text-jj-gray-06">
        <span>Confidential · Internal use only</span>
        <span>© {now.getFullYear()} Regulatory Data &amp; Insights · Johnson &amp; Johnson</span>
      </footer>
    </Page>
  );
}
