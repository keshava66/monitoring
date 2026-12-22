import React, {
  Suspense, lazy, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore,
} from 'react';
import { useSearchParams } from 'react-router-dom';
import { useRBAC } from '../context/RBACContext';
import { useAuth } from '../context/AuthContext';
import { ApiError, downloadBlob, requestJson, streamNdjsonUrl } from '../utils/apiClient';
import { logAuditEvent } from '../utils/auditLog';
import { MANAGE_SERVERS as SERVERS } from '../navigation';
import {
  Alert, Badge, Button, Dot, EmptyState, Icon, Menu, MenuItem, Page, ProgressBar, StatusChip, Tabs, Toggle, cx, useFeedback, usePolling,
} from '../components/ui';

const loadTerminal = () => import('./Terminal');
const Terminal = lazy(loadTerminal);

const SERVICES = [
  { id: 'backend', label: 'Backend API', icon: 'server' },
  { id: 'frontend', label: 'Frontend app', icon: 'globe' },
];
const REQUEST_TIMEOUT_MS = 15_000;
const REFRESH_MS = 30_000;
const LOCAL_HISTORY = 21; // 10 minutes of 30-second polls, for managers that keep no history
const BUSY_REFRESH_MS = 3_000;
const LOG_FOLLOW_MS = 5_000;
const LOG_LINES = 500;
const CONSOLE_CAP = 2000;
const STATE = {
  running: { label: 'Running', color: '#328714', tone: 'success' },
  stopped: { label: 'Stopped', color: '#857a73', tone: 'neutral' },
  partial: { label: 'Partially running', color: '#c4a000', tone: 'warning' },
  busy: { label: 'Working…', color: '#0f68b2', tone: 'info' },
  error: { label: 'Unreachable', color: '#eb1700', tone: 'danger' },
  forbidden: { label: 'No access', color: '#eb1700', tone: 'danger' },
  loading: { label: 'Checking…', color: '#cbc4bc', tone: 'neutral' },
};
const STREAM_STALL_MS = 35_000; // three missed 10s pings
const BUSY_LABEL = { start: 'Starting…', stop: 'Stopping…', restart: 'Restarting…', 'switch directory': 'Switching…' };
const ERROR_LINE = /^(ERROR|FAILED)\b|Traceback|npm ERR!/;
// Log lines coloured by level, as colorlog does in the terminal.
const logTone = (line) => (/CRITICAL|FATAL|ERROR|Traceback|Exception|[A-Za-z]Error:|FAILED/.test(line) ? 'text-[#ff7b72]'
  : /WARN/.test(line) ? 'text-[#e3b341]' : /\[supervisor\]/.test(line) ? 'text-[#d2a8ff]' : /DEBUG/.test(line) ? 'text-[#8b949e]' : 'text-[#c9d1d9]');
const LOG_STAMP = /^\d{4}-\d{2}-\d{2}[T ][\d:.,]+(?:[+-]\d{2}:?\d{2})?/;

// Lines out of view skip layout and paint until scrolled to: thousands of
// lines cost what the visible ones cost.
const LAZY_LINE = { contentVisibility: 'auto', containIntrinsicSize: 'auto 20px' };

/** One log line: dimmed timestamp, the rest in its level's colour. */
const LogLine = React.memo(function LogLine({ line, query }) {
  const stamp = line.match(LOG_STAMP)?.[0] || '';
  return (
    <div className={cx('whitespace-pre-wrap break-words', logTone(line))} style={LAZY_LINE}>
      {stamp && <span className="text-[#8b949e]"><Highlight text={stamp} query={query} /></span>}
      <Highlight text={line.slice(stamp.length)} query={query} />
    </div>
  );
});

const LINE_TONE = { cmd: 'text-[#79c0ff] font-semibold mt-2', ok: 'text-[#7ee787]', err: 'text-[#ff7b72]', out: 'text-[#c9d1d9]' };

// Console lines render in blocks of CHUNK_LINES, grouped by line number:
// a finished block never changes, so streaming re-renders only the newest
// one, and blocks out of view skip layout and paint as a whole.
const CHUNK_LINES = 100;
const LAZY_CHUNK = { contentVisibility: 'auto', containIntrinsicSize: `auto ${CHUNK_LINES * 20}px` };
const sameChunk = (a, b) => a.query === b.query && a.lines.length === b.lines.length
  && a.lines[0]?.id === b.lines[0]?.id && a.lines[a.lines.length - 1]?.id === b.lines[b.lines.length - 1]?.id;

const ConsoleChunk = React.memo(function ConsoleChunk({ lines, query }) {
  return (
    <div style={LAZY_CHUNK}>
      {lines.map((l) => (
        <div key={l.id} className={cx('whitespace-pre-wrap break-words', LINE_TONE[l.tone])}><Highlight text={l.text} query={query} /></div>
      ))}
    </div>
  );
}, sameChunk);

const describeError = (e, target) => {
  if (e instanceof ApiError && e.status === 403) return 'This server only accepts members of its admin AD group.';
  if (e?.name === 'TimeoutError') return `${target || 'The server'} did not answer within ${REQUEST_TIMEOUT_MS / 1000} seconds.`;
  if (e instanceof TypeError) {
    return `Could not connect to ${target || 'the server'}. The manager may be stopped, may not list this site in ALLOWED_ORIGINS, `
      + 'or may use a certificate this browser does not trust (open its /health page once to check).';
  }
  return e?.message || 'Request failed';
};
const failureState = (e) => (e instanceof ApiError && e.status === 403 ? 'forbidden' : 'error');
const summarize = (overview) => {
  const up = SERVICES.filter((s) => overview.services?.[s.id]?.running).length;
  return up === SERVICES.length ? 'running' : up === 0 ? 'stopped' : 'partial';
};
const stamp = () => new Date().toLocaleString('en-US');
const fileStamp = () => new Date().toISOString().slice(0, 19).replace(/[:T]/g, '-');
const ago = (unixSeconds) => {
  const s = Math.max(0, Date.now() / 1000 - unixSeconds);
  if (s < 45) return 'just now';
  if (s < 3600) return `${Math.max(1, Math.round(s / 60))} min ago`;
  if (s < 86_400) return `${Math.round(s / 3600)} h ago`;
  return `${Math.round(s / 86_400)} d ago`;
};
const when = (unixSeconds) => new Date(unixSeconds * 1000).toLocaleString('en-US');
const pastTense = { start: 'Start', stop: 'Stop', restart: 'Restart', 'git pull': 'Git pull' };

// Managers are upgraded host by host. /health reports the API version; one
// from before /api/overview (no "api" field) is read per service instead.
const apiVersions = new Map();
const apiVersion = (url) => {
  if (!apiVersions.has(url)) {
    apiVersions.set(url, requestJson(`${url}/health`, { timeoutMs: REQUEST_TIMEOUT_MS }).then((h) => h.api || 1).catch((e) => {
      apiVersions.delete(url);
      throw e;
    }));
  }
  return apiVersions.get(url);
};
async function fetchOverview(url) {
  const opts = { timeoutMs: REQUEST_TIMEOUT_MS };
  if (await apiVersion(url) >= 2) return requestJson(`${url}/api/overview`, opts);
  const [config, ...status] = await Promise.all([
    requestJson(`${url}/api/services`, opts),
    ...SERVICES.map((svc) => requestJson(`${url}/api/status/${svc.id}`, opts)),
  ]).catch((e) => {
    // Upgraded while this page was open: look the version up again next time.
    if (e instanceof ApiError && e.status === 404) apiVersions.delete(url);
    throw e;
  });
  return {
    legacy: true,
    git: null,
    host: null,
    services: Object.fromEntries(SERVICES.map((svc, i) => [svc.id, { ...config[svc.id], ...status[i], busy: null }])),
  };
}

// ── Per-server session ───────────────────────────────────────────────────────
// Console output and the jobs this browser started live outside React, so a
// job keeps streaming and its output stays when the reader switches server or
// leaves the page and comes back. Lines are applied once per frame, so a
// chatty npm install costs one render per frame, not one per line.
const sessions = new Map();

function sessionOf(id) {
  let s = sessions.get(id);
  if (!s) {
    s = { snap: { lines: [], pending: {}, settled: 0 }, listeners: new Set(), queue: [], frame: 0, lineId: 0 };
    sessions.set(id, s);
  }
  return s;
}
const emit = (s, patch) => {
  s.snap = { ...s.snap, ...patch };
  s.listeners.forEach((listener) => listener());
};
const FLUSH_MS = 100;
const flushLines = (s) => {
  s.frame = 0;
  if (!s.queue.length) return;
  const next = s.snap.lines.concat(s.queue);
  s.queue = [];
  emit(s, { lines: next.length > CONSOLE_CAP ? next.slice(-CONSOLE_CAP) : next });
};
const appendLine = (s, text, tone = 'out') => {
  s.queue.push({ text, tone, id: ++s.lineId });
  if (s.queue.length > CONSOLE_CAP) s.queue = s.queue.slice(-CONSOLE_CAP);
  // About ten updates a second: streaming stays fluid, and a burst of
  // thousands of lines costs ten renders, not thousands.
  if (!s.frame) s.frame = setTimeout(() => flushLines(s), FLUSH_MS);
};
const clearLines = (s) => { s.queue = []; emit(s, { lines: [] }); };
const setPending = (s, key, action) => {
  emit(s, { pending: { ...s.snap.pending, [key]: action }, settled: action ? s.snap.settled : s.snap.settled + 1 });
};

/** One value of a session; the component re-renders only when that value changes. */
function useSessionValue(s, select) {
  const subscribe = useCallback((listener) => { s.listeners.add(listener); return () => s.listeners.delete(listener); }, [s]);
  return useSyncExternalStore(subscribe, () => select(s.snap));
}
const selectLines = (snap) => snap.lines;
const selectPending = (snap) => snap.pending;
const selectSettled = (snap) => snap.settled;
const selectHasLines = (snap) => snap.lines.length > 0;

function chunked(lines) {
  const out = [];
  for (const l of lines) {
    const key = Math.floor(l.id / CHUNK_LINES);
    if (out[out.length - 1]?.key !== key) out.push({ key, lines: [] });
    out[out.length - 1].lines.push(l);
  }
  return out;
}

/** The console list: the only part of the page that re-renders as output streams in. */
function ConsoleView({ session, query, filter, outRef, stickRef }) {
  const lines = useSessionValue(session, selectLines);
  const shown = useMemo(() => (query ? lines.filter((l) => l.text.toLowerCase().includes(query)) : lines), [lines, query]);
  useLayoutEffect(() => {
    const el = outRef.current;
    if (el && stickRef.current) el.scrollTop = el.scrollHeight;
  }, [shown, outRef, stickRef]);
  if (!lines.length) {
    return (
      <div className="h-full flex flex-col items-center justify-center gap-3 text-center font-johnson-text">
        <span className="flex items-center gap-2 text-[#8b949e] text-[13px]">
          <span className="w-2 h-4 bg-[#7ee787] animate-blink" aria-hidden="true" />
          Ready for commands
        </span>
        <span className="text-[#8b949e] text-xs max-w-sm">Output from start, stop, restart and git pull streams in here line by line, and stays while you switch servers.</span>
      </div>
    );
  }
  if (query && !shown.length) return <p className="font-johnson-text text-[13px] text-[#8b949e]">No lines match “{filter.trim()}”.</p>;
  return chunked(shown).map((c) => <ConsoleChunk key={c.key} lines={c.lines} query={query} />);
}

function ConsoleMatches({ session, query }) {
  const lines = useSessionValue(session, selectLines);
  const n = useMemo(() => lines.reduce((acc, l) => acc + (l.text.toLowerCase().includes(query) ? 1 : 0), 0), [lines, query]);
  return <span className="px-1 font-johnson-text text-xs text-jj-gray-06 tabular-nums" aria-live="polite">{n} match{n === 1 ? '' : 'es'}</span>;
}

/**
 * POST a streamed job and echo its output into the session console. Not tied
 * to the page: it runs to the end even if the reader leaves. Resolves to the
 * exit code, or null if the job never reported one.
 */
async function streamJob(s, url, body) {
  let rc = null;
  let started = false;
  const show = (text) => { if (text.trim()) appendLine(s, text, ERROR_LINE.test(text) ? 'err' : 'out'); };
  // Managers that ping prove a quiet stream is alive; silence past that means
  // the connection died without closing (sleep, a dropped network).
  const stall = new AbortController();
  let watchdog = 0;
  const watch = () => {
    clearTimeout(watchdog);
    watchdog = setTimeout(() => stall.abort(new Error('The output stream went silent')), STREAM_STALL_MS);
  };
  try {
    await streamNdjsonUrl(url, {
      method: 'POST',
      body,
      signal: stall.signal,
      onMessage: (m) => {
        started = true;
        if (m.type === 'ping' || watchdog) watch();
        if (m.type === 'line') show(m.text);
        else if (m.type === 'exit') rc = m.returncode;
        else if ('returncode' in m) {
          // Older managers answer with one JSON document once the job ends.
          (m.output || '').split('\n').forEach(show);
          rc = m.returncode;
        }
      },
    });
  } catch (e) {
    // The job runs on the server whatever happens to this connection.
    if (started && !(e instanceof ApiError)) e.midStream = true;
    throw e;
  } finally {
    clearTimeout(watchdog);
  }
  // Output arrived but the stream ended before the job's result (a proxy closing it, say).
  if (rc === null && started) throw Object.assign(new Error('The output stream ended before the job did'), { midStream: true });
  return rc;
}

// ── Presentation ─────────────────────────────────────────────────────────────

const spanLabel = (seconds) => (seconds >= 90 ? `${Math.round(seconds / 60)} min` : `${seconds}s`);

/** Measured values, oldest first, scaled to the busiest moment (at least 5%). */
function Trend({ values, color, label }) {
  if (!values || values.length < 2) {
    return <div className="h-7 mt-1 flex items-center font-johnson-text text-[11.5px] text-jj-gray-06">Collecting…</div>;
  }
  const top = Math.max(5, Math.max(...values) * 1.2);
  const step = 100 / (values.length - 1);
  const pts = values.map((v, i) => `${(i * step).toFixed(2)},${(38 - (v / top) * 34).toFixed(2)}`).join(' ');
  return (
    <svg viewBox="0 0 100 40" preserveAspectRatio="none" className="w-full h-7 mt-1" role="img" aria-label={label}>
      <polygon points={`0,40 ${pts} 100,40`} fill={color} opacity="0.12" />
      <polyline points={pts} fill="none" stroke={color} strokeWidth="1.6" strokeLinejoin="round" vectorEffect="non-scaling-stroke" />
    </svg>
  );
}

/** Text with every case-insensitive occurrence of query marked. */
function Highlight({ text, query }) {
  if (!query) return text;
  const lc = text.toLowerCase();
  const out = [];
  let at = 0;
  for (let i = lc.indexOf(query); i >= 0; i = lc.indexOf(query, i + query.length)) {
    if (i > at) out.push(text.slice(at, i));
    out.push(<mark key={i} className="bg-[#e3b341]/30 text-[#f2cc60] rounded-sm">{text.slice(i, i + query.length)}</mark>);
    at = i + query.length;
  }
  if (at < text.length) out.push(text.slice(at));
  return out;
}

function LastJob({ last, label }) {
  if (!last) return null;
  const ok = last.returncode === 0;
  return (
    <p className="flex items-center gap-1.5 min-w-0 font-johnson-text text-xs text-jj-gray-06" title={`${label} by ${last.by} at ${when(last.at)} (${last.seconds}s)`}>
      <Dot color={ok ? '#328714' : '#eb1700'} className="w-1.5 h-1.5 flex-shrink-0" />
      <span className="truncate">
        {pastTense[last.action] || last.action} {ok ? 'succeeded' : `failed (exit ${last.returncode})`} · {ago(last.at)} · {last.by}
      </span>
    </p>
  );
}

function ServiceCard({ svc, info, history, state, busy, canAdmin, onAction, dirOptions, onChangeDir }) {
  const span = spanLabel(Math.max(0, (history?.cpu?.length || 1) - 1) * (history?.every || 0));
  const st = busy ? { ...STATE.busy, label: BUSY_LABEL[busy.action] || STATE.busy.label } : STATE[state] || STATE.loading;
  const [menuOpen, setMenuOpen] = useState(false);
  const running = state === 'running';
  const reachable = state !== 'error' && state !== 'forbidden' && state !== 'loading';
  const rev = info.rev;
  return (
    <div className="group relative overflow-hidden surface flex flex-col transition-transform duration-500 ease-out hover:-translate-y-0.5 hover:shadow-lift">
      <div className="relative flex items-start gap-4 p-4 sm:p-5">
        <span className="relative w-12 h-12 rounded-2xl grid place-items-center flex-shrink-0 text-white"
          style={{ background: `linear-gradient(140deg, ${st.color}, color-mix(in srgb, ${st.color} 70%, #000))`, boxShadow: `0 14px 28px -14px ${st.color}` }}>
          {/* Motion means work in progress; a steady state holds still. */}
          {busy && <span className="absolute inset-0 rounded-2xl border animate-ring-tight" style={{ borderColor: st.color }} />}
          <Icon name={svc.icon} className="w-5 h-5" />
        </span>
        <div className="flex-1 min-w-0">
          <div className="flex flex-wrap items-center gap-2">
            <p className="font-johnson-display font-medium text-xl tracking-[-0.01em] text-jj-gray-08 truncate">{info.name || svc.label}</p>
            <Badge tone={st.tone}><Dot color={st.color} pulse={!!busy} className="w-1.5 h-1.5" />{st.label}</Badge>
          </div>
          {canAdmin && dirOptions.length > 0 ? (
            <Menu open={menuOpen} onOpenChange={setMenuOpen} align="left" className="w-[min(24rem,calc(100vw-1rem))] max-h-80" trigger={(
              <button type="button" onClick={() => setMenuOpen((v) => !v)} aria-haspopup="menu" aria-expanded={menuOpen}
                aria-label={`${svc.label} directory: ${info.dir || 'not set'}. Choose another`}
                className="mt-1 max-w-full flex items-center gap-1 font-mono text-xs text-jj-gray-06 hover:text-jj-gray-08 rounded focus-ring" title={info.dir}>
                <span className="truncate">{info.dir || 'No directory set'}</span>
                <Icon name="chevronDown" className="w-2.5 h-2.5" />
              </button>
            )}>
              {(running || busy) && <p className="px-3 pt-1.5 pb-2 font-johnson-text text-xs text-jj-gray-06">Stop the service to switch its directory.</p>}
              {dirOptions.map((o) => (
                <MenuItem key={o.path} active={o.path === info.dir} title={o.notes || o.path} disabled={!o.exists || running || !!busy}
                  onClick={() => { setMenuOpen(false); if (o.path !== info.dir) onChangeDir(svc, o); }}>
                  <span className="flex items-center justify-between gap-2">
                    <span className="truncate">{o.label}{!o.exists && ' (missing)'}</span>
                    {o.path === info.dir && <span className="shrink-0 text-[11px] font-medium text-jj-gray-06">Current</span>}
                  </span>
                  <span className="block font-mono text-[11px] text-jj-gray-06 truncate">{o.path}</span>
                </MenuItem>
              ))}
            </Menu>
          ) : (
            <p className="mt-1 font-mono text-xs text-jj-gray-06 truncate" title={info.dir}>{info.dir || '—'}</p>
          )}
          {rev && (
            <p className="mt-1 flex items-center gap-1.5 min-w-0 font-johnson-text text-xs text-jj-gray-06"
              title={`${rev.branch || 'detached HEAD'} @ ${rev.sha}: ${rev.subject}\nCommitted ${when(rev.at)}`}>
              {rev.branch && <span className="shrink-0 px-1.5 rounded-md bg-jj-gray-01 border border-jj-gray-02 font-mono text-[11px] text-jj-gray-07 max-w-[9rem] truncate">{rev.branch}</span>}
              <span className="shrink-0 font-mono text-[11px] text-jj-gray-07">{rev.sha}</span>
              <span className="truncate">{rev.subject}</span>
              <span className="shrink-0 text-jj-gray-06">· {ago(rev.at)}</span>
            </p>
          )}
          {busy?.by && <p className="mt-1 font-johnson-text text-xs text-jj-blue-03 truncate">{busy.action} by {busy.by}</p>}
        </div>
      </div>
      <dl className="relative grid grid-cols-3 gap-px mx-4 sm:mx-5 rounded-2xl overflow-hidden bg-jj-gray-02 border border-jj-gray-02 font-johnson-text">
        {[['Port', info.port], ['PID', info.pid], ['Uptime', info.uptime]].map(([k, v]) => (
          <div key={k} className="min-w-0 bg-[#fbfaf8] px-3.5 py-3"><dt className="text-[12px] font-medium text-jj-gray-06">{k}</dt><dd className="mt-1 font-johnson-display font-light text-xl leading-none text-jj-gray-08 tabular-nums truncate">{v || '—'}</dd></div>
        ))}
      </dl>
      <div className="relative grid grid-cols-2 gap-5 px-4 sm:px-5 mt-3 font-johnson-text text-[13px]">
        {[['CPU', info.cpu, history?.cpu, '#0f68b2'], ['Memory', info.mem, history?.mem, '#8c3bbb']].map(([k, v, values, c]) => (
          <div key={k} className="min-w-0">
            <div className="flex justify-between gap-2">
              <span className="text-jj-gray-06">{k}</span>
              <span className="tabular-nums text-jj-gray-08 font-medium">{v != null ? `${v}%` : '—'}</span>
            </div>
            <Trend values={values} color={c} label={`${svc.label} ${k} over the last ${span}, now ${v ?? 0}%`} />
          </div>
        ))}
      </div>
      {history?.cpu?.length > 1 && <p className="relative px-4 sm:px-5 mt-1 font-johnson-text text-[11px] text-jj-gray-06">Last {span}</p>}
      <div className="relative mt-auto flex flex-wrap items-center gap-2 p-4 sm:p-5">
        {canAdmin && (running ? (
          <>
            <Button size="sm" icon="sync" onClick={() => onAction(svc, 'restart')} loading={busy?.action === 'restart'} disabled={!!busy}>Restart</Button>
            <Button size="sm" variant="dangerOutline" onClick={() => onAction(svc, 'stop')} loading={busy?.action === 'stop'} disabled={!!busy}>Stop</Button>
          </>
        ) : (
          <Button size="sm" variant="primary" icon="play" onClick={() => onAction(svc, 'start')} loading={busy?.action === 'start'} disabled={!!busy || !reachable}>Start</Button>
        ))}
        <Button size="sm" variant="ghost" icon="refresh" onClick={() => onAction(svc, 'status')}>Check status</Button>
        {info.last && <div className="basis-full sm:basis-auto sm:ml-auto min-w-0"><LastJob last={info.last} label={svc.label} /></div>}
      </div>
    </div>
  );
}

/** Without `host` it holds its place with dashes until the first answer is in. */
function HostStrip({ host }) {
  const pct = (v) => (host ? `${v}%` : '—');
  const h = host || {};
  const tiles = [
    { k: 'Server CPU', v: pct(h.cpu), bar: h.cpu || 0, color: '#0f68b2', hint: host && `${h.cores} core${h.cores === 1 ? '' : 's'}` },
    { k: 'Server memory', v: pct(h.mem), bar: h.mem || 0, color: '#8c3bbb' },
    { k: 'Disk', v: pct(h.disk), bar: h.disk || 0, color: h.disk >= 90 ? '#eb1700' : '#328714', hint: h.disk_path },
    { k: 'Load', v: h.load ? h.load[0].toFixed(2) : '—', hint: h.load ? `5m ${h.load[1].toFixed(2)} · 15m ${h.load[2].toFixed(2)}` : null },
    { k: 'Server uptime', v: h.uptime || '—', hint: h.hostname },
  ];
  // 2 columns on phones (uptime spans the last row), 3 + 2 on tablets, 5 across on desktops.
  const span = ['sm:col-span-2', 'sm:col-span-2', 'sm:col-span-2', 'sm:col-span-3', 'col-span-2 sm:col-span-3'];
  return (
    <section aria-label="Server vitals" className="surface grid grid-cols-2 sm:grid-cols-6 lg:grid-cols-5 gap-px overflow-hidden bg-jj-gray-02">
      {tiles.map((t, i) => (
        <div key={t.k} className={cx('min-w-0 bg-white px-4 sm:px-5 py-3.5 lg:col-span-1', span[i])}>
          <p className="font-johnson-text text-[12px] font-medium text-jj-gray-06">{t.k}</p>
          <p className="mt-1 font-johnson-display font-light text-xl leading-none text-jj-gray-08 tabular-nums truncate">{t.v}</p>
          {t.bar != null && <ProgressBar value={t.bar} color={t.color} className="h-1 mt-2" label={`Host ${t.k}`} />}
          {(t.hint || !host) && <p className="mt-1.5 font-mono text-[11px] text-jj-gray-06 truncate" title={t.hint || undefined}>{t.hint || '\u00a0'}</p>}
        </div>
      ))}
    </section>
  );
}

// ── Panel ────────────────────────────────────────────────────────────────────

function ServerPanel({ server, tabs, onHealth }) {
  const { hasPermission } = useRBAC();
  const { user } = useAuth();
  const { toast, confirm } = useFeedback();
  const canAdmin = hasPermission(server.admin);
  const [params, setParams] = useSearchParams();
  const api = useCallback((path, opts) => requestJson(`${server.url}${path}`, { timeoutMs: REQUEST_TIMEOUT_MS, ...opts }), [server.url]);
  const session = sessionOf(server.id);
  const pending = useSessionValue(session, selectPending);
  const settled = useSessionValue(session, selectSettled);
  const hasLines = useSessionValue(session, selectHasLines);

  const [overview, setOverview] = useState(null);
  const [localHistory, setLocalHistory] = useState({});
  const [failure, setFailure] = useState(null);
  const [lastSync, setLastSync] = useState(null);
  const [activity, setActivity] = useState('console');
  const [logs, setLogs] = useState({});
  const [follow, setFollow] = useState(true);
  const [filter, setFilter] = useState('');
  const [atBottom, setAtBottom] = useState(true);
  const [repos, setRepos] = useState([]);
  const [repo, setRepo] = useState('');
  const [repoMenu, setRepoMenu] = useState(false);
  const [dirs, setDirs] = useState({ backend: [], frontend: [] });
  const outRef = useRef(null);
  const stickRef = useRef(true);
  const alive = useRef(true);
  const inflight = useRef(null);
  const again = useRef(false);
  const logLoads = useRef({});
  const logsRef = useRef(logs);
  const termOpen = canAdmin && params.get('terminal') === 'true';

  useEffect(() => {
    alive.current = true;
    return () => { alive.current = false; };
  }, []);
  useEffect(() => { logsRef.current = logs; }, [logs]);
  // Opened from a link or a reload, the terminal has no page entry under it:
  // put one there, so closing it (or Back) returns to this page. Once per mount.
  const arrivedWithTerminal = useRef(termOpen);
  useEffect(() => {
    if (!arrivedWithTerminal.current) return;
    arrivedWithTerminal.current = false;
    const page = new URLSearchParams(params);
    page.delete('terminal');
    setParams(page, { replace: true });
    const withTerminal = new URLSearchParams(page);
    withTerminal.set('terminal', 'true');
    setParams(withTerminal);
  }, [params, setParams]);

  const loadOverview = useCallback(async () => {
    try {
      const d = await fetchOverview(server.url);
      if (!alive.current) return d;
      if (d.legacy) {
        // Older managers keep no history: build it from this page's own polls.
        setLocalHistory((h) => Object.fromEntries(SERVICES.map((svc) => {
          const prev = h[svc.id] || { cpu: [], mem: [] };
          const x = d.services[svc.id] || {};
          return [svc.id, { cpu: [...prev.cpu, x.cpu || 0].slice(-LOCAL_HISTORY), mem: [...prev.mem, x.mem || 0].slice(-LOCAL_HISTORY), every: REFRESH_MS / 1000 }];
        })));
      }
      setOverview(d);
      setFailure(null);
      onHealth(server.id, summarize(d));
      return d;
    } catch (e) {
      if (alive.current) {
        setFailure({ state: failureState(e), message: describeError(e, server.target) });
        onHealth(server.id, failureState(e));
      }
      return null;
    } finally {
      if (alive.current) setLastSync(new Date());
    }
  }, [server.url, server.id, server.target, onHealth]);

  /**
   * One overview request at a time: polls and clicks that land while one is
   * out share it. fresh asks for a reading taken after the call, so a request
   * already in flight is followed by one more.
   */
  const refresh = useCallback(({ fresh = false } = {}) => {
    if (inflight.current) {
      if (fresh) again.current = true;
      return inflight.current;
    }
    const run = async () => {
      let d;
      do {
        again.current = false;
        d = await loadOverview();
      } while (again.current && alive.current);
      return d;
    };
    inflight.current = run().finally(() => { inflight.current = null; });
    return inflight.current;
  }, [loadOverview]);

  const loadLog = useCallback(async (svc, { reset = false } = {}) => {
    if (logLoads.current[svc]) return;
    logLoads.current[svc] = true;
    const known = reset ? null : logsRef.current[svc]?.stamp;
    try {
      const d = await api(`/api/logs/${svc}?lines=${LOG_LINES}${known ? `&stamp=${encodeURIComponent(known)}` : ''}`);
      if (d.unchanged) return;
      const next = d.missing ? { note: `No log file yet at ${d.missing}` } : { text: d.logs || '', stamp: d.stamp || null };
      setLogs((t) => {
        const prev = t[svc];
        if (prev && prev.text === next.text && prev.note === next.note && !prev.error) return t;
        return { ...t, [svc]: next };
      });
    } catch (e) {
      setLogs((t) => ({ ...t, [svc]: { note: `Unable to load log: ${describeError(e, server.target)}`, error: true } }));
    } finally {
      logLoads.current[svc] = false;
    }
  }, [api, server.target]);

  const svcState = (id) => (failure ? failure.state : overview ? (overview.services[id]?.running ? 'running' : 'stopped') : 'loading');
  const busyOf = (id) => (pending[id] ? { action: pending[id] } : overview?.services[id]?.busy || null);
  const gitBusy = !!pending.git || !!overview?.git;
  const anyBusy = gitBusy || SERVICES.some((s) => busyOf(s.id));
  const overall = failure ? failure.state : overview ? summarize(overview) : 'loading';

  usePolling(refresh, anyBusy ? BUSY_REFRESH_MS : REFRESH_MS);
  usePolling(() => loadLog(activity), LOG_FOLLOW_MS, { enabled: activity !== 'console' && follow, immediate: false });
  useEffect(() => { if (activity !== 'console') loadLog(activity); }, [activity, loadLog]);
  useEffect(() => {
    if (!canAdmin) return;
    api('/api/repos').then((d) => alive.current && setRepos(d.repos || [])).catch(() => {});
    api('/api/service-directories').then((d) => alive.current && setDirs({ backend: d.backend || [], frontend: d.frontend || [] })).catch(() => {});
  }, [api, canAdmin]);

  // A job of this session ended (here or while the reader was elsewhere): show the new state.
  const settledSeen = useRef(settled);
  useEffect(() => {
    if (settled === settledSeen.current) return;
    settledSeen.current = settled;
    refresh({ fresh: true });
  }, [settled, refresh]);

  // Follow the newest output unless the reader has scrolled up.
  useLayoutEffect(() => { stickRef.current = true; setAtBottom(true); }, [activity]);
  useLayoutEffect(() => {
    const el = outRef.current;
    if (el && stickRef.current) el.scrollTop = el.scrollHeight;
  }, [logs, activity, filter]);
  const onScroll = (e) => {
    const el = e.currentTarget;
    const bottom = el.scrollHeight - el.scrollTop - el.clientHeight < 32;
    stickRef.current = bottom;
    setAtBottom((b) => (b === bottom ? b : bottom));
  };
  const jumpToLatest = () => {
    const el = outRef.current;
    if (!el) return;
    stickRef.current = true;
    setAtBottom(true);
    // Instant: a smooth scroll fires scroll events mid-way that would unpin the view again.
    el.scrollTop = el.scrollHeight;
  };

  const audit = (target, details) => logAuditEvent('server_manager_action', user?.email, target, details);

  const runAction = async (svc, action) => {
    if (action === 'status') {
      const d = await refresh({ fresh: true });
      const st = d ? (d.services[svc.id]?.running ? 'running' : 'stopped') : 'error';
      toast.info(`${svc.label}: ${STATE[st].label}`);
      return;
    }
    if (action !== 'start') {
      const ok = await confirm({ title: `${action === 'stop' ? 'Stop' : 'Restart'} ${svc.label} on ${server.alias}?`,
        message: action === 'stop'
          ? 'The service will be unavailable until it is started again.'
          : `The service is prepared first${svc.id === 'frontend' ? ' (dependencies and a fresh build)' : ''}, then swapped over with only a few seconds of downtime.`,
        confirmLabel: action === 'stop' ? 'Stop service' : 'Restart service', tone: 'danger' });
      if (!ok) return;
    }
    const s = session;
    if (s.snap.pending[svc.id]) return;
    setPending(s, svc.id, action);
    setActivity('console');
    setFilter('');
    appendLine(s, `$ ${action} ${svc.id}  ·  ${stamp()}`, 'cmd');
    try {
      const rc = await streamJob(s, `${server.url}/api/${action}/${svc.id}`);
      const ok = rc === 0;
      appendLine(s, ok ? `✓ ${action} ${svc.id} finished` : `✗ ${action} ${svc.id} failed${rc == null ? '' : ` (exit ${rc})`}`, ok ? 'ok' : 'err');
      if (ok) toast.success(`${svc.label} ${action} succeeded on ${server.alias}`); else toast.error(`${svc.label} ${action} failed on ${server.alias}`);
      audit(`${server.id}:${svc.id}`, `${action} ${svc.id} on ${server.alias} ${ok ? 'succeeded' : 'failed'}`);
    } catch (e) {
      if (e.midStream) {
        appendLine(s, `Lost the connection to ${server.alias} while ${action} ran. It carries on there; the card shows when it ends.`, 'err');
        toast.info(`${svc.label} ${action} is still running on ${server.alias}; the card shows when it ends`);
      } else {
        const message = describeError(e, server.target);
        appendLine(s, message, 'err');
        toast.error(`${svc.label} ${action} failed: ${message}`);
      }
    } finally {
      setPending(s, svc.id, null);
    }
  };

  const gitPull = async () => {
    const target = repo || 'the default repository';
    const ok = await confirm({ title: 'Pull latest code?', message: `Runs git pull --ff-only in ${target} on ${server.alias}.`, confirmLabel: 'Git pull' });
    if (!ok) return;
    const s = session;
    if (s.snap.pending.git) return;
    setPending(s, 'git', 'git pull');
    setActivity('console');
    setFilter('');
    appendLine(s, `$ git pull  ·  ${repo || 'default repo'}  ·  ${stamp()}`, 'cmd');
    try {
      const rc = await streamJob(s, `${server.url}/api/gitpull`, repo ? { dir: repo } : {});
      const good = rc === 0;
      appendLine(s, good ? '✓ git pull finished' : `✗ git pull failed${rc == null ? '' : ` (exit ${rc})`}`, good ? 'ok' : 'err');
      if (good) toast.success(`Git pull succeeded on ${server.alias}`); else toast.error(`Git pull failed on ${server.alias}`);
      audit(server.id, `git pull in ${target} on ${server.alias} ${good ? 'succeeded' : 'failed'}`);
    } catch (e) {
      if (e.midStream) {
        appendLine(s, `Lost the connection to ${server.alias} during git pull. It carries on there; the Git pull button shows when it ends.`, 'err');
        toast.info(`Git pull is still running on ${server.alias}`);
      } else {
        const message = describeError(e, server.target);
        appendLine(s, message, 'err');
        toast.error(`Git pull failed: ${message}`);
      }
    } finally {
      setPending(s, 'git', null);
    }
  };

  const changeDir = async (svc, option) => {
    const details = [option.path, option.port && `port ${option.port}`, option.entry && `app ${option.entry}`].filter(Boolean).join(' · ');
    const ok = await confirm({ title: `Point ${svc.label} at ${option.label}?`,
      message: `${details}. The next start runs the service from there.`, confirmLabel: 'Switch directory' });
    if (!ok) return;
    const s = session;
    if (s.snap.pending[svc.id]) return;
    setPending(s, svc.id, 'switch directory');
    try {
      await api(`/api/service/${svc.id}/dir`, { body: { dir: option.path, port: option.port || undefined, entry: option.entry || undefined } });
      toast.success(`${svc.label} now points to ${option.label}`);
      audit(`${server.id}:${svc.id}`, `Switched ${svc.id} directory to ${option.path} on ${server.alias}`);
      if (alive.current && activity === svc.id) loadLog(svc.id, { reset: true });
    } catch (e) {
      toast.error(describeError(e, server.target));
    } finally {
      setPending(s, svc.id, null);
    }
  };

  const query = filter.trim().toLowerCase();
  const log = logs[activity];
  const logLines = useMemo(() => (log?.text ? log.text.split('\n') : null), [log?.text]);
  const logShown = useMemo(() => {
    if (!logLines || !query) return logLines;
    return logLines.filter((l) => l.toLowerCase().includes(query));
  }, [logLines, query]);
  const hasOutput = activity === 'console' ? hasLines : !!log?.text;
  const logMatches = query ? logShown?.length ?? 0 : 0;

  const download = () => {
    const text = activity === 'console' ? session.snap.lines.map((l) => l.text).join('\n') : log?.text || '';
    downloadBlob(new Blob([`${text}\n`], { type: 'text/plain' }), `${server.id}_${activity}_${fileStamp()}.log`);
  };

  // The terminal is a history entry on top of the page: Back closes it (the
  // terminal asks first when shells are open), and closing it steps back, so
  // a later Back never reopens it.
  // The terminal's code (xterm and all) loads while the page sits idle, so opening it is instant.
  useEffect(() => {
    if (!canAdmin) return undefined;
    const idle = window.requestIdleCallback || ((fn) => setTimeout(fn, 1500));
    const cancel = window.cancelIdleCallback || clearTimeout;
    const id = idle(() => { loadTerminal().catch(() => {}); });
    return () => cancel(id);
  }, [canAdmin]);
  const openTerminal = () => setParams((p) => { const n = new URLSearchParams(p); n.set('terminal', 'true'); return n; });
  const closeTerminal = ({ steps = 0 } = {}) => window.history.go(-(1 + steps));
  const gitLast = overview?.git_last;
  const gitTitle = overview?.git && !pending.git ? `git pull running (${overview.git.by})`
    : gitLast ? `Last pull ${gitLast.returncode === 0 ? 'succeeded' : 'failed'} ${ago(gitLast.at)} · ${gitLast.by}` : undefined;
  const emptyConsole = activity === 'console' && !hasLines;

  return (
    <Page dense>
      {/* One compact bar: title and sync state, the server picker centred, actions on the right. */}
      <header className="grid grid-cols-[minmax(0,1fr)] sm:grid-cols-[minmax(0,1fr)_auto] xl:grid-cols-[1fr_auto_1fr] items-center gap-x-4 gap-y-3">
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1.5 min-w-0">
          <h1 className="font-johnson-display text-[1.6rem] leading-none tracking-[-0.02em] text-jj-gray-08 whitespace-nowrap">
            Server <span className="font-light italic text-jj-red">control.</span>
          </h1>
          <StatusChip color={STATE[anyBusy ? 'busy' : overall].color} live={!!lastSync && !failure} className="h-6 px-2.5 gap-1.5 text-[9.5px] tracking-[0.14em]">
            {failure ? STATE[failure.state].label
              : lastSync ? `${anyBusy ? 'Working · ' : ''}Synced ${lastSync.toLocaleTimeString('en-US', { hour: 'numeric', minute: '2-digit', second: '2-digit' })}` : 'Syncing…'}
          </StatusChip>
        </div>
        {tabs && <div className="sm:col-span-2 row-start-2 xl:col-span-1 xl:row-start-1 xl:col-start-2 justify-self-center max-w-full">{tabs}</div>}
        <div className="flex items-center gap-2 max-sm:gap-1.5 max-sm:[&_button]:px-2.5 max-sm:[&>*]:flex-1 sm:justify-self-end sm:row-start-1 sm:col-start-2 xl:col-start-3">
          {canAdmin && <Button size="sm" icon="server" onClick={openTerminal} aria-label="Open terminal">Terminal</Button>}
          {canAdmin && (
            <div className="flex">
              <Button size="sm" variant="primary" icon="sync" onClick={gitPull} aria-label={repo ? `Git pull ${repo.split('/').pop()}` : 'Git pull'} loading={!!pending.git} disabled={gitBusy}
                title={gitTitle} className={cx('flex-1', repos.length && 'rounded-r-none')}>
                <span className="max-w-[12rem] truncate">Git pull{repo ? ` · ${repo.split('/').pop()}` : ''}</span>
              </Button>
              {repos.length > 0 && (
                <Menu open={repoMenu} onOpenChange={setRepoMenu} className="w-[min(26rem,calc(100vw-1rem))] max-h-80" trigger={(
                  <Button size="sm" variant="primary" aria-label="Choose repository" aria-haspopup="menu" aria-expanded={repoMenu} disabled={gitBusy}
                    onClick={() => setRepoMenu((v) => !v)} className="rounded-l-none border-l border-white/30 px-2.5">
                    <Icon name="chevronDown" className="w-3 h-3" />
                  </Button>
                )}>
                  <MenuItem active={!repo} onClick={() => { setRepo(''); setRepoMenu(false); }}>Default repository</MenuItem>
                  {repos.map((r) => (
                    <MenuItem key={r} active={repo === r} title={r} onClick={() => { setRepo(r); setRepoMenu(false); }}>
                      <span className="block">{r.split('/').pop()}</span>
                      <span className="block font-mono text-[11px] text-jj-gray-06 truncate">{r}</span>
                    </MenuItem>
                  ))}
                </Menu>
              )}
            </div>
          )}
          <Button size="sm" icon="refresh" onClick={() => refresh({ fresh: true })} aria-label="Refresh status" className="max-sm:!flex-none"><span className="max-sm:hidden">Refresh</span></Button>
        </div>
      </header>

      {failure && <Alert tone="error" title={`Can’t reach ${server.alias}`}>{failure.message}</Alert>}
      {!failure && overview?.legacy && (
        <Alert tone="warning" title={`${server.alias} runs an older Server Manager`}>
          Action output appears only when a job ends; server vitals and busy locks are off. Redeploy linux_manage on this host to enable them.
        </Alert>
      )}

      <div className="grid grid-cols-1 xl:grid-cols-2 gap-4 stagger">
        {SERVICES.map((svc) => (
          <ServiceCard key={svc.id} svc={svc} info={overview?.services[svc.id] || {}} history={overview?.services[svc.id]?.history || localHistory[svc.id]} state={svcState(svc.id)} busy={busyOf(svc.id)}
            canAdmin={canAdmin} onAction={runAction} dirOptions={dirs[svc.id] || []} onChangeDir={changeDir} />
        ))}
      </div>

      {(overview ? overview.host : !failure) && <HostStrip host={overview?.host} />}

      <section className="surface overflow-hidden">
        <div className="flex flex-wrap items-center justify-between gap-x-2 pl-1 pr-3 sm:px-4 border-b border-jj-gray-02">
          <Tabs label="Activity" value={activity} onChange={setActivity} className="border-b-0 min-w-0"
            tabs={[{ id: 'console', label: 'Console', }, ...SERVICES.map((s) => ({ id: s.id, label: `${s.id}.log` }))]} />
          <div className="flex flex-wrap items-center justify-end gap-1 py-1.5 ml-auto min-w-0">
            <label className="relative flex items-center">
              <span className="sr-only">Filter output</span>
              <Icon name="search" className="absolute left-2.5 w-3.5 h-3.5 text-jj-gray-06 pointer-events-none" />
              <input type="search" value={filter} onChange={(e) => setFilter(e.target.value)} placeholder="Filter"
                onKeyDown={(e) => { if (e.key === 'Escape' && filter) { e.stopPropagation(); setFilter(''); } }}
                className="h-8 w-32 sm:w-44 pl-8 pr-2 rounded-lg border border-jj-gray-02 bg-white font-johnson-text text-xs text-jj-gray-08 placeholder:text-jj-gray-06 focus:outline-none focus:border-jj-gray-04 focus-visible:ring-2 focus-visible:ring-jj-red/40" />
            </label>
            {query && hasOutput && (activity === 'console' ? <ConsoleMatches session={session} query={query} /> : (
              <span className="px-1 font-johnson-text text-xs text-jj-gray-06 tabular-nums" aria-live="polite">{logMatches} match{logMatches === 1 ? '' : 'es'}</span>
            ))}
            {activity !== 'console' && (
              <>
                <Toggle checked={follow} onChange={setFollow} label="Follow" className="mx-1.5" />
                {!follow && <Button size="sm" variant="ghost" icon="refresh" onClick={() => loadLog(activity, { reset: true })}>Reload</Button>}
              </>
            )}
            <Button size="sm" variant="ghost" icon="download" onClick={download} disabled={!hasOutput} aria-label="Download output">
              <span className="hidden sm:inline">Download</span>
            </Button>
            {activity === 'console' && <Button size="sm" variant="ghost" onClick={() => clearLines(session)} disabled={!hasLines}>Clear</Button>}
          </div>
        </div>
        <div className="relative">
          <div ref={outRef} onScroll={onScroll} tabIndex={0} role="log" aria-label="Activity output" aria-live="off"
            className={cx('overflow-auto terminal-scroll bg-terminal px-4 sm:px-5 py-4 font-mono text-xs leading-5 focus-ring-inset [&>div:first-child>div:first-child]:mt-0', emptyConsole ? 'h-36' : 'h-[min(28rem,60dvh)] min-h-64')}>
            {activity === 'console' ? (
              <ConsoleView session={session} query={query} filter={filter} outRef={outRef} stickRef={stickRef} />
            ) : log?.note ? (
              <p className={cx('font-johnson-text text-[13px]', log.error ? 'text-[#ff7b72]' : 'text-[#8b949e]')}>{log.note}</p>
            ) : logShown ? (
              logShown.length ? logShown.map((l, i) => <LogLine key={i} line={l} query={query} />)
                : <p className="font-johnson-text text-[13px] text-[#8b949e]">No lines match “{filter.trim()}”.</p>
            ) : (
              <p className="font-johnson-text text-[13px] text-[#8b949e]">{log ? '(empty)' : 'Loading…'}</p>
            )}
          </div>
          {!atBottom && hasOutput && (
            <button type="button" onClick={jumpToLatest}
              className="absolute bottom-3 right-4 sm:right-5 inline-flex items-center gap-1.5 h-8 px-3 rounded-full bg-[#21262d]/95 border border-white/15 text-[#c9d1d9] font-johnson-text text-xs shadow-overlay hover:bg-[#30363d] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-jj-red animate-fade-in">
              <Icon name="chevronDown" className="w-3 h-3" />Latest
            </button>
          )}
        </div>
      </section>

      {termOpen && (
        <Suspense fallback={null}>
          <Terminal manageUrl={server.url} title={server.alias} serverId={server.id} onClose={closeTerminal} />
        </Suspense>
      )}
    </Page>
  );
}

export default function ServerManagePage() {
  const { hasPermission } = useRBAC();
  const [params, setParams] = useSearchParams();
  const visible = SERVERS.filter((s) => hasPermission(s.permission));
  const visibleKey = visible.map((s) => s.id).join();
  const active = visible.find((s) => s.id === params.get('server')) || visible[0];
  const [health, setHealth] = useState({});
  const checking = useRef(new Set());
  const reportHealth = useCallback((id, state) => setHealth((h) => (h[id] === state ? h : { ...h, [id]: state })), []);

  // The open panel reports its own server; only the other tabs are polled here,
  // one request per server at a time.
  const check = useCallback(() => {
    visible.filter((s) => s.id !== active?.id && !checking.current.has(s.id)).forEach((s) => {
      checking.current.add(s.id);
      fetchOverview(s.url)
        .then((d) => reportHealth(s.id, summarize(d)), (e) => reportHealth(s.id, failureState(e)))
        .finally(() => checking.current.delete(s.id));
    });
  }, [visibleKey, active?.id, reportHealth]); // eslint-disable-line react-hooks/exhaustive-deps
  usePolling(check, REFRESH_MS, { enabled: visible.length > 1 });

  if (!active) {
    return (
      <Page>
        <EmptyState icon="server" title="No manage servers available"
          description="No server is configured for this deployment, or your role doesn’t include any of them. Contact your administrator." />
      </Page>
    );
  }
  const tabs = visible.length > 1 ? (
    <Tabs variant="pill" label="Server" value={active.id}
      onChange={(id) => setParams((p) => { const n = new URLSearchParams(p); n.set('server', id); n.delete('terminal'); return n; })}
      tabs={visible.map((s) => ({ id: s.id, label: s.label, dot: STATE[health[s.id] || 'loading'].color, title: `${s.alias}: ${STATE[health[s.id] || 'loading'].label}` }))} />
  ) : null;
  return <ServerPanel key={active.id} server={active} tabs={tabs} onHealth={reportHealth} />;
}
