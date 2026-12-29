import React, { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { Terminal as XTerm } from '@xterm/xterm';
import { FitAddon } from '@xterm/addon-fit';
import { SearchAddon } from '@xterm/addon-search';
import { WebLinksAddon } from '@xterm/addon-web-links';
import { Unicode11Addon } from '@xterm/addon-unicode11';
import '@xterm/xterm/css/xterm.css';
import { downloadBlob, requestJson } from '../utils/apiClient';
import { logAuditEvent } from '../utils/auditLog';
import { Dot, Icon, cx, useDialogBehaviour } from '../components/ui';

// An interactive login shell on the server (manage.py /ws/pty), driven by
// xterm.js: what PuTTY gives over SSH, in the browser. Keyboard input goes up
// as binary frames, terminal output comes back as binary frames, and JSON
// text frames carry resize / ready / exit.

const TERMINAL_API = 3;
const KEPT_SHELLS_API = 5;
const REQUEST_TIMEOUT_MS = 15_000;
// Long enough to ride out a manager restart (start.sh reinstalls its requirements first).
const RETRY_DELAYS = [1000, 2000, 4000, 8000, 15_000];
const SEND_CHUNK = 32 * 1024;
const CLOSE_REASONS = {
  4401: 'Not authorised', 4408: 'Closed after being idle', 4409: 'Opened in another window', 4429: 'Too many terminal sessions on this server',
  1009: 'Input too large',
};
const FINAL_CODES = new Set([1000, 1009, 4401, 4408, 4409, 4429]);
const FONT_MIN = 9;
const FONT_MAX = 24;
const PREFS_KEY = 'terminal-prefs';
const DEFAULT_PREFS = { fontSize: 14, copyOnSelect: true, rightClickPaste: true, theme: 'auto' };

// Two palettes, picked in the options (or following the system). Search
// colours have to be #rrggbb for xterm.
// The app is JohnsonText throughout, but a shell needs equal-width letters to
// line up and J&J has no such font, so the shell text alone uses the system's
// code font (Cascadia Mono on Windows).
const TERM_FONT = '"Cascadia Mono", Consolas, "SF Mono", Menlo, "DejaVu Sans Mono", "Liberation Mono", monospace';
const THEMES = {
  dark: {
    background: '#070a0f', foreground: '#d6dee8', cursor: '#38bdf8', cursorAccent: '#070a0f',
    selectionBackground: '#1e4a6e', selectionInactiveBackground: '#1e4a6e80',
    scrollbarSliderBackground: '#ffffff1f', scrollbarSliderHoverBackground: '#ffffff33', scrollbarSliderActiveBackground: '#ffffff4d',
    black: '#3b4352', red: '#f87171', green: '#34d399', yellow: '#fbbf24', blue: '#60a5fa', magenta: '#c084fc', cyan: '#22d3ee', white: '#c3ccd8',
    brightBlack: '#6b7689', brightRed: '#fca5a5', brightGreen: '#6ee7b7', brightYellow: '#fcd34d', brightBlue: '#93c5fd',
    brightMagenta: '#d8b4fe', brightCyan: '#67e8f9', brightWhite: '#f8fafc',
  },
  light: {
    background: '#fcfdff', foreground: '#1e293b', cursor: '#0284c7', cursorAccent: '#fcfdff',
    selectionBackground: '#bae6fd', selectionInactiveBackground: '#bae6fd99',
    scrollbarSliderBackground: '#0f172a1f', scrollbarSliderHoverBackground: '#0f172a33', scrollbarSliderActiveBackground: '#0f172a4d',
    black: '#1e293b', red: '#c81e1e', green: '#047857', yellow: '#a15c07', blue: '#1d4ed8', magenta: '#7e22ce', cyan: '#0e7490', white: '#64748b',
    brightBlack: '#475569', brightRed: '#e02424', brightGreen: '#059669', brightYellow: '#b45309', brightBlue: '#2563eb',
    brightMagenta: '#9333ea', brightCyan: '#0891b2', brightWhite: '#0f172a',
  },
};
const SEARCH_DECORATIONS = {
  dark: {
    matchBackground: '#a1620766', matchBorder: '#fbbf2466', matchOverviewRuler: '#fbbf24',
    activeMatchBackground: '#fbbf24', activeMatchBorder: '#fde68a', activeMatchColorOverviewRuler: '#fde68a',
  },
  light: {
    matchBackground: '#fde68a99', matchBorder: '#d9770666', matchOverviewRuler: '#d97706',
    activeMatchBackground: '#f59e0b', activeMatchBorder: '#b45309', activeMatchColorOverviewRuler: '#b45309',
  },
};
const systemTheme = () => (typeof window !== 'undefined' && window.matchMedia?.('(prefers-color-scheme: light)').matches ? 'light' : 'dark');
/** The palette in use: the one chosen, or the system's. */
function useResolvedTheme(choice) {
  const [system, setSystem] = useState(systemTheme);
  useEffect(() => {
    const mq = window.matchMedia?.('(prefers-color-scheme: light)');
    if (!mq) return undefined;
    const on = () => setSystem(mq.matches ? 'light' : 'dark');
    mq.addEventListener('change', on);
    return () => mq.removeEventListener('change', on);
  }, []);
  return choice === 'light' || choice === 'dark' ? choice : system;
}

// What the window looked like when it was closed (tabs, splits, each pane's
// shell and folder), per server. Shells outlive the window on the server, so
// opening it again picks them up; ones that have ended start again where they were.
const LAYOUT_VERSION = 1;
const SNAPSHOT_LINES = 300;
const layoutKey = (server) => `terminal-layout:${server}`;
const loadLayout = (server) => {
  try {
    const saved = JSON.parse(localStorage.getItem(layoutKey(server)) || 'null');
    return saved && saved.v === LAYOUT_VERSION && Array.isArray(saved.tabs) && saved.tabs.length ? saved : null;
  } catch { return null; }
};
const saveLayout = (server, layout) => {
  try {
    if (layout) localStorage.setItem(layoutKey(server), JSON.stringify({ ...layout, v: LAYOUT_VERSION, savedAt: Date.now() }));
    else localStorage.removeItem(layoutKey(server));
  } catch { /* storage full or blocked: the window just starts fresh next time */ }
};
// The Server Manager's API version, asked once per server per visit.
const apiVersions = new Map();
const PING_MS = 4000;

// Ready-made commands. Picking one types it at the prompt without pressing
// Enter, so it can be checked first and never lands inside a running program.
const PALETTE = [
  { id: 'system', label: 'System', cmds: [
    ['Disk usage', 'df -h'], ['Memory', 'free -h'], ['Uptime / load', 'uptime'], ['CPU info', 'lscpu | head -20'],
    ['OS release', 'cat /etc/os-release'], ['Who / when / host', 'whoami && date && hostname'], ['Kernel', 'uname -r'],
  ] },
  { id: 'process', label: 'Processes', cmds: [
    ['Live view (top)', 'top'], ['Top by CPU', 'ps aux --sort=-%cpu | head -20'], ['Top by memory', 'ps aux --sort=-%mem | head -20'],
    ['Python processes', 'pgrep -af python'], ['Uvicorn', 'pgrep -af uvicorn'], ['Listening ports', 'ss -tlnp'],
  ] },
  { id: 'files', label: 'Files', cmds: [
    ['List', 'ls -lah'], ['Sizes', 'du -sh * 2>/dev/null | sort -rh | head -20'], ['Large files (>10M)', 'find . -size +10M -type f | head -20'],
    ['Log files', 'find . -maxdepth 3 -name "*.log" | head -20'],
  ] },
  { id: 'logs', label: 'Logs (this folder)', cmds: [
    ['Follow backend log', 'tail -n 100 -F logs/backend.log | colorlog'], ['Follow frontend log', 'tail -n 100 -F logs/frontend.log | colorlog'],
    ['Errors', 'grep -iE "error|exception|traceback" logs/*.log *.log 2>/dev/null | tail -n 30 | colorlog'],
    ['System journal', 'journalctl -n 50 --no-pager'],
  ] },
  { id: 'git', label: 'Git', cmds: [
    ['Status', 'git status'], ['Log (15)', 'git log --oneline -15'], ['Branches', 'git branch -a'],
    ['Diff stats', 'git diff --stat'], ['Remotes', 'git remote -v'],
  ] },
  { id: 'network', label: 'Network', cmds: [['IP addresses', 'ip -brief addr'], ['Routes', 'ip route'], ['DNS', 'cat /etc/resolv.conf']] },
];

// Keys a phone keyboard lacks. Arrows follow the terminal's cursor-key mode
// so they work in full-screen programs too.
const MOBILE_KEYS = [
  { label: 'Esc', seq: '\x1b' }, { label: 'Tab', seq: '\t' }, { label: 'Ctrl', ctrl: true },
  { label: '↑', arrow: 'A' }, { label: '↓', arrow: 'B' }, { label: '←', arrow: 'D' }, { label: '→', arrow: 'C' },
  { label: '|', seq: '|' }, { label: '~', seq: '~' }, { label: '/', seq: '/' }, { label: '-', seq: '-' },
];

const loadPrefs = () => {
  try {
    const saved = JSON.parse(localStorage.getItem(PREFS_KEY) || '{}');
    const prefs = { ...DEFAULT_PREFS, ...(saved && typeof saved === 'object' ? saved : {}) };
    prefs.fontSize = Math.min(FONT_MAX, Math.max(FONT_MIN, Number(prefs.fontSize) || DEFAULT_PREFS.fontSize));
    return prefs;
  } catch { return { ...DEFAULT_PREFS }; }
};
const savePrefs = (prefs) => {
  try { localStorage.setItem(PREFS_KEY, JSON.stringify(prefs)); } catch { /* storage blocked: settings last this visit */ }
};
const isMac = typeof navigator !== 'undefined' && /Mac|iPhone|iPad/.test(navigator.platform || navigator.userAgent);
const coarsePointer = () => typeof window !== 'undefined' && window.matchMedia('(pointer: coarse)').matches;
const dim = (text) => `\r\n\x1b[90m[${text}]\x1b[0m\r\n`;
const ENDED_NOTE = 'previous shell has ended · new shell';
// Also matches the longer note older versions wrote into saved screens.
const ENDED_LINE = /^\[(previous|that) shell has ended/;
// Undo what the previous session's programs left switched on, so a new shell
// starts clean: soft reset (colours, cursor keys, keypad, scroll region,
// insert mode), cursor shown, mouse reporting and bracketed paste off.
// Scrollback is kept. Leaving the alternate screen (vim, less) is added only
// when it is showing: that sequence also restores a saved cursor position.
const LEAVE_ALT_SCREEN = '\x1b[?1049l';
const RESET_FOR_NEW_SESSION = '\x1b[!p\x1b[?25h\x1b[?1000l\x1b[?1002l\x1b[?1003l\x1b[?1006l\x1b[?2004l';

// Readline keys (emacs mode, the default) the editor below drives the shell with.
const RL = { left: '\x1b[D', right: '\x1b[C', home: '\x01', end: '\x05', wordLeft: '\x1bb', wordRight: '\x1bf', backspace: '\x7f' };
const MODIFIER_KEYS = new Set(['Shift', 'Control', 'Alt', 'Meta', 'CapsLock']);

/**
 * Text-editor selection on the command being typed: Shift+arrows (with Ctrl,
 * by word), Shift+Home/End, Ctrl+A for the whole command; typing, Backspace,
 * Delete, Ctrl+X and paste replace the selection. It acts only at a shell
 * prompt, known from the OSC 133 marks the server's bash prints around it;
 * in full-screen programs, while a command runs, or in shells without the
 * marks, every key reaches the program untouched.
 */
function attachLineEditor(term, send, copy, onPrompt) {
  const st = { atPrompt: false, start: null, anchor: null, ours: false };
  const buf = () => term.buffer.active;
  const cursor = () => (buf().baseY + buf().cursorY) * term.cols + Math.min(buf().cursorX, term.cols - 1);
  const inputStart = () => (st.start && !st.start.marker.isDisposed && st.start.marker.line >= 0 ? st.start.marker.line * term.cols + st.start.col : null);
  const active = () => st.atPrompt && buf().type === 'normal' && inputStart() != null;
  const range = () => {
    const c = cursor();
    return [Math.max(inputStart() ?? 0, Math.min(st.anchor, c)), Math.max(st.anchor, c), c];
  };
  const withOwnSelection = (fn) => { st.ours = true; try { fn(); } finally { st.ours = false; } };
  const clear = () => {
    if (st.anchor == null) return;
    st.anchor = null;
    withOwnSelection(() => term.clearSelection());
  };
  const paint = () => {
    if (st.anchor == null) return;
    const [from, to] = range();
    withOwnSelection(() => (to > from ? term.select(from % term.cols, Math.floor(from / term.cols), to - from) : term.clearSelection()));
  };
  // Characters, not cells: a wide character fills two cells but is one keystroke.
  const charsBetween = (from, to) => {
    let n = 0;
    for (let o = from; o < to; o += 1) {
      const cell = buf().getLine(Math.floor(o / term.cols))?.getCell(o % term.cols);
      if (!cell || cell.getWidth() !== 0) n += 1;
    }
    return n;
  };
  /** Remove the selected text from the command line; true if there was any. */
  const deleteSelection = () => {
    if (st.anchor == null || !active()) { clear(); return false; }
    const [from, to, c] = range();
    clear();
    const n = charsBetween(from, to);
    if (!n) return false;
    // From the selection's end, backspace over it (Delete has no binding everywhere; Ctrl+D would end the shell).
    const forward = c <= from ? charsBetween(c, to) : 0;
    send(RL.right.repeat(forward) + RL.backspace.repeat(n));
    return true;
  };

  const marks = term.parser.registerOscHandler(133, (data) => {
    const kind = data.charAt(0);
    if (kind === 'B') {
      st.start?.marker.dispose();
      st.start = { marker: term.registerMarker(0), col: buf().cursorX };
      st.atPrompt = true;
      onPrompt?.(true);
    } else if (kind === 'A' || kind === 'C') {
      st.atPrompt = false;
      if (kind === 'C') onPrompt?.(false);
    }
    clear();
    return true;
  });
  const moves = term.onCursorMove(paint);
  const resizes = term.onResize(clear);
  // A selection made with the mouse is the reader's own: stop tracking ours.
  const selections = term.onSelectionChange(() => { if (!st.ours) st.anchor = null; });

  const onKey = (e) => {
    if (!active()) { clear(); return true; }
    const key = e.key;
    const lower = key.toLowerCase();
    const ctrl = e.ctrlKey || e.metaKey;
    if (e.shiftKey && !e.altKey && (key === 'ArrowLeft' || key === 'ArrowRight' || key === 'Home' || key === 'End')) {
      if (st.anchor == null) st.anchor = cursor();
      if (key === 'ArrowLeft') send(ctrl ? RL.wordLeft : RL.left);
      else if (key === 'ArrowRight') send(ctrl ? RL.wordRight : RL.right);
      else send(key === 'Home' ? RL.home : RL.end);
      return false;
    }
    if (ctrl && !e.shiftKey && !e.altKey && lower === 'a') {
      st.anchor = inputStart();
      send(RL.end);
      paint();
      return false;
    }
    if (st.anchor == null || MODIFIER_KEYS.has(key)) return true;
    if (ctrl && !e.altKey && lower === 'x') { copy(); deleteSelection(); return false; }
    if (key === 'Backspace' || key === 'Delete') { deleteSelection(); return false; }
    if (key === 'Escape') { clear(); return false; }
    if (!ctrl && !e.altKey && key.length === 1) { deleteSelection(); return true; }
    clear();
    return true;
  };

  return {
    onKey,
    deleteSelection,
    clear,
    isOwnSelection: () => st.ours || st.anchor != null,
    dispose: () => { marks.dispose(); moves.dispose(); resizes.dispose(); selections.dispose(); st.start?.marker.dispose(); },
  };
}

// Every pane is a shell session on the server: the cap is on panes, across all tabs.
const MAX_PANES = 12;
// Alt+Shift+key. Chrome keeps Ctrl+T, Ctrl+W and Ctrl+Tab for its own tabs.
const SHIFT_KEYS = {
  KeyT: 'new', KeyD: 'duplicate', KeyW: 'close', ArrowLeft: 'prev', ArrowRight: 'next',
  Equal: 'split-right', Minus: 'split-down', KeyZ: 'zoom',
};
// Alt+arrow moves between panes (only when a tab has several; otherwise the key reaches the shell).
const PANE_KEYS = { ArrowLeft: 'focus-left', ArrowRight: 'focus-right', ArrowUp: 'focus-up', ArrowDown: 'focus-down' };

/** file://host/path (OSC 7) to a path; null when it is not one. */
const pathFromOsc7 = (data) => {
  const m = /^file:\/\/[^/]*(\/.*)$/.exec(data);
  return m ? m[1] : null;
};

/** One shell session: the xterm instance, its addons and the WebSocket.
 * The shell lives on the server: a dropped connection picks it up again with
 * only the missed output, a window opened later with all output kept. */
function useShell(manageUrl, { onReady, startDir, session, snapshot, onSession, onInput, onExit }) {
  const termRef = useRef(null);
  const fitRef = useRef(null);
  const searchRef = useRef(null);
  const wsRef = useRef(null);
  const cwdRef = useRef(startDir || '');
  const sessionRef = useRef(session || '');
  const offsetRef = useRef(null);   // output bytes of this shell shown here; null: none yet (a fresh screen)
  const snapshotRef = useRef(snapshot || null);   // what the pane showed before, for when its shell is gone
  const generation = useRef(0);
  const retries = useRef(0);
  const sessions = useRef(0);
  const retryTimer = useRef(0);
  const pingTimer = useRef(0);
  const statusRef = useRef('connecting');
  const ctrlArmed = useRef(false);
  const onReadyRef = useRef(onReady);
  const onInputRef = useRef(onInput);
  const onExitRef = useRef(onExit);
  const onSessionRef = useRef(onSession);
  const connectRef = useRef(null);
  const replaying = useRef(false);   // drawing kept output at its own width: size changes stay here
  const [status, setStatusState] = useState('connecting');
  const [reason, setReason] = useState('');
  const [info, setInfo] = useState(null);
  const [title, setTitle] = useState('');
  const [cwd, setCwd] = useState(startDir || '');
  const [bell, setBell] = useState(0);
  const [ctrl, setCtrl] = useState(false);
  const [results, setResults] = useState(null);
  const [latency, setLatency] = useState(null);
  const [resumed, setResumed] = useState(false);
  useEffect(() => { onReadyRef.current = onReady; }, [onReady]);
  useEffect(() => { onInputRef.current = onInput; }, [onInput]);
  useEffect(() => { onExitRef.current = onExit; }, [onExit]);
  useEffect(() => { onSessionRef.current = onSession; }, [onSession]);

  const setStatus = useCallback((s) => { statusRef.current = s; setStatusState(s); }, []);
  const encoder = useMemo(() => new TextEncoder(), []);
  const setSession = useCallback((id) => {
    sessionRef.current = id || '';
    offsetRef.current = null;
    onSessionRef.current?.(id || '');
  }, []);

  const sendBytes = useCallback((bytes) => {
    const ws = wsRef.current;
    if (ws?.readyState !== WebSocket.OPEN) return;
    for (let i = 0; i < bytes.length; i += SEND_CHUNK) ws.send(bytes.subarray(i, i + SEND_CHUNK));
  }, []);
  const sendText = useCallback((data) => sendBytes(encoder.encode(data)), [sendBytes, encoder]);

  /** Open (or pick up again) this pane's shell. fresh: drop the one it had and start a new one. */
  const connect = useCallback(async ({ manual = true, fresh = false } = {}) => {
    const term = termRef.current;
    if (!term) return;
    const gen = ++generation.current;
    clearTimeout(retryTimer.current);
    clearInterval(pingTimer.current);
    if (manual) retries.current = 0;
    const prev = wsRef.current;
    wsRef.current = null;
    if (fresh && prev?.readyState === WebSocket.OPEN) prev.send(JSON.stringify({ type: 'close' }));
    prev?.close(1000);
    if (fresh) setSession('');
    replaying.current = false;
    setStatus('connecting');
    setReason('');
    setLatency(null);
    const retry = () => {
      if (retries.current >= RETRY_DELAYS.length) return false;
      retryTimer.current = setTimeout(() => connectRef.current?.({ manual: false }), RETRY_DELAYS[retries.current++]);
      return true;
    };
    const fail = (message, transient) => {
      if (gen !== generation.current) return;
      if (transient && !manual && retry()) return;
      retries.current = 0;
      setStatus('closed');
      setReason(message);
    };
    let ticket;
    try {
      // The version check and the ticket go out together: one round trip, not two.
      const known = apiVersions.get(manageUrl);
      const [health, issued] = await Promise.all([
        known ? Promise.resolve({ api: known }) : requestJson(`${manageUrl}/health`, { timeoutMs: REQUEST_TIMEOUT_MS }),
        requestJson(`${manageUrl}/api/terminal/ticket`, { method: 'POST', timeoutMs: REQUEST_TIMEOUT_MS }),
      ]);
      if (gen !== generation.current) return;
      apiVersions.set(manageUrl, health.api || 1);
      if ((health.api || 1) < TERMINAL_API) {
        fail('This server runs an older Server Manager without the interactive terminal. Redeploy linux_manage on it.', false);
        return;
      }
      ({ ticket } = issued);
    } catch (e) {
      const denied = e.status === 401 || e.status === 403;
      fail(e.status === 403 ? 'Admin group membership required on this server'
        : e instanceof TypeError ? 'Server unreachable' : e.name === 'TimeoutError' ? 'Server did not answer' : e.message, !denied);
      return;
    }
    if (gen !== generation.current) return;
    const q = new URLSearchParams({ ticket, cols: term.cols, rows: term.rows });
    if (sessionRef.current) {
      q.set('session', sessionRef.current);
      if (offsetRef.current != null) q.set('offset', offsetRef.current);
    }
    // A shell that has to start again opens where the last one was.
    if (cwdRef.current) q.set('cwd', cwdRef.current);
    const ws = new WebSocket(`${manageUrl.replace(/^http/, 'ws')}/ws/pty?${q}`);
    ws.binaryType = 'arraybuffer';
    wsRef.current = ws;
    let exited = false;
    ws.onmessage = ({ data }) => {
      if (typeof data !== 'string') {
        offsetRef.current = (offsetRef.current || 0) + data.byteLength;
        term.write(new Uint8Array(data));
        return;
      }
      let m;
      try { m = JSON.parse(data); } catch { return; }
      if (m.type === 'ready') {
        const hadShell = !!sessionRef.current;
        if (m.resumed) {
          // The same shell: what it printed meanwhile follows. Only a fresh screen gets all of it.
          if (m.replay === 'full') {
            // Kept output comes in stretches, each at the size it was drawn at (size … replayed).
            term.reset();
            replaying.current = true;
          }
          offsetRef.current = m.offset;
          snapshotRef.current = null;
        } else {
          // Only a shell we really had and lost gets its old screen and a note. A
          // server without kept shells (older manage.py) just starts clean each time.
          if (hadShell && m.session) {
            const altScreen = term.buffer.active.type === 'alternate' ? LEAVE_ALT_SCREEN : '';
            const lines = snapshotRef.current;
            if (lines?.length) term.write(`\x1b[90m${lines.join('\r\n')}\x1b[0m`);
            term.write(altScreen + RESET_FOR_NEW_SESSION + dim(`${ENDED_NOTE}${m.cwd ? ` in ${m.cwd}` : ''}`));
          } else if (sessions.current > 0) {
            term.write(RESET_FOR_NEW_SESSION + dim('new shell'));
          }
          snapshotRef.current = null;
          offsetRef.current = m.offset;
        }
        if (m.session !== sessionRef.current) { sessionRef.current = m.session; onSessionRef.current?.(m.session); }
        if (m.cwd) { cwdRef.current = m.cwd; setCwd(m.cwd); }
        sessions.current += 1;
        retries.current = 0;
        setResumed(!!m.resumed);
        setStatus('open');
        setInfo({ user: m.user, host: m.host, shell: m.shell, home: m.home, keep: m.keep });
        if (!m.resumed) onReadyRef.current?.(m);
        // Round trips, measured: what typing feels like on this connection.
        const ping = () => { if (ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify({ type: 'ping', t: performance.now() })); };
        ping();
        pingTimer.current = setInterval(ping, PING_MS);
      } else if (m.type === 'size') {
        // After what is already queued: writes are parsed in order, a resize happens at once.
        term.write('', () => { try { term.resize(m.cols, m.rows); } catch { /* closing */ } });
      } else if (m.type === 'replayed') {
        term.write('', () => { replaying.current = false; try { fitRef.current?.fit(); } catch { /* closing */ } });
      } else if (m.type === 'pong') {
        if (typeof m.t === 'number') setLatency(Math.max(0, Math.round(performance.now() - m.t)));
      } else if (m.type === 'gone') {
        // The shell asked for exited by itself (`exit`) after the window closed: as then, its pane goes.
        exited = true;
        setSession('');
        if (onExitRef.current) onExitRef.current({});
      } else if (m.type === 'exit') {
        exited = true;
        setSession('');
        // The shell ended by itself (`exit`, Ctrl+D): its pane closes, as in PuTTY.
        // Killed by a signal, the pane stays so the reason can be read.
        if (!m.signal && onExitRef.current) { onExitRef.current(m); return; }
        term.write(dim(m.signal
          ? `shell killed by ${m.signal}${m.code != null ? ` (code ${m.code})` : ''} · press Enter to start a new session`
          : `process exited${m.code != null ? ` with code ${m.code}` : ''} · press Enter to start a new session`));
      }
    };
    ws.onclose = (ev) => {
      if (wsRef.current !== ws) return;
      wsRef.current = null;
      clearInterval(pingTimer.current);
      setLatency(null);
      if (exited) {
        setStatus('exited');
        setReason('Session ended');
        return;
      }
      if (ev.code === 4408) setSession('');
      // Nothing is written into the screen while the same shell is being picked up again:
      // its output carries on exactly where it stopped.
      if (!FINAL_CODES.has(ev.code) && retry()) { setStatus('connecting'); return; }
      retries.current = 0;
      setStatus('closed');
      const why = ev.reason || CLOSE_REASONS[ev.code] || 'Connection closed';
      setReason(why);
      term.write(dim(ev.code === 4409 ? `${why} · press Enter to use it here`
        : `${why} · press Enter to ${sessionRef.current ? 'reconnect' : 'start a new session'}`));
    };
  }, [manageUrl, setStatus, setSession]);
  useEffect(() => { connectRef.current = connect; }, [connect]);

  /** End this pane's shell for good (its pane is being closed). */
  const end = useCallback(() => {
    generation.current += 1;
    clearTimeout(retryTimer.current);
    clearInterval(pingTimer.current);
    const ws = wsRef.current;
    wsRef.current = null;
    if (ws?.readyState === WebSocket.OPEN) ws.send(JSON.stringify({ type: 'close' }));
    ws?.close(1000);
    setSession('');
  }, [setSession]);

  /** Create the terminal once, inside host. */
  const mount = useCallback((host, prefs, theme) => {
    const term = new XTerm({
      fontFamily: TERM_FONT, fontWeight: 400, fontWeightBold: 700,
      fontSize: prefs.fontSize, lineHeight: 1.2, cursorBlink: true, cursorStyle: 'bar', cursorWidth: 2, cursorInactiveStyle: 'outline',
      scrollback: 10_000, theme: THEMES[theme] || THEMES.dark, allowProposedApi: true, macOptionIsMeta: true, rightClickSelectsWord: false,
      drawBoldTextInBrightColors: true, minimumContrastRatio: 1, smoothScrollDuration: 0, scrollOnUserInput: true,
    });
    const fit = new FitAddon();
    const search = new SearchAddon();
    term.loadAddon(fit);
    term.loadAddon(search);
    term.loadAddon(new WebLinksAddon((event, uri) => { if (event.ctrlKey || event.metaKey || !coarsePointer()) window.open(uri, '_blank', 'noopener,noreferrer'); }));
    const unicode = new Unicode11Addon();
    term.loadAddon(unicode);
    term.unicode.activeVersion = '11';
    term.open(host);
    fit.fit();
    search.onDidChangeResults((r) => setResults(r.resultCount ? { index: r.resultIndex, count: r.resultCount } : { index: -1, count: 0 }));
    term.parser.registerOscHandler(7, (data) => {
      const path = pathFromOsc7(data);
      if (path) { cwdRef.current = path; setCwd(path); }
      return true;
    });

    term.onData((data) => {
      const st = statusRef.current;
      if (st === 'exited' || st === 'closed') {
        if (data === '\r') connect();
        return;
      }
      if (ctrlArmed.current && data.length === 1) {
        ctrlArmed.current = false;
        setCtrl(false);
        const code = data.toUpperCase().charCodeAt(0);
        if (code >= 64 && code <= 95) { const ctrlKey = String.fromCharCode(code - 64); sendText(ctrlKey); onInputRef.current?.(ctrlKey); return; }
      }
      sendText(data);
      onInputRef.current?.(data);
    });
    term.onBinary((data) => sendBytes(Uint8Array.from(data, (c) => c.charCodeAt(0) & 0xff)));
    term.onResize(({ cols, rows }) => {
      const ws = wsRef.current;
      if (!replaying.current && ws?.readyState === WebSocket.OPEN) ws.send(JSON.stringify({ type: 'resize', cols, rows }));
    });
    term.onTitleChange((t) => setTitle(t));
    term.onBell(() => setBell((n) => n + 1));
    termRef.current = term;
    fitRef.current = fit;
    searchRef.current = search;
    return term;
  }, [connect, sendBytes, sendText]);

  /** The window is closing: the connection goes, the shell stays on the server. */
  const unmount = useCallback(() => {
    generation.current += 1;
    clearTimeout(retryTimer.current);
    clearInterval(pingTimer.current);
    const ws = wsRef.current;
    wsRef.current = null;
    ws?.close(1000);
    termRef.current?.dispose();
    termRef.current = null;
  }, []);

  const armCtrl = useCallback(() => { ctrlArmed.current = !ctrlArmed.current; setCtrl(ctrlArmed.current); }, []);

  return {
    termRef, fitRef, searchRef, cwdRef, replaying, status, reason, info, title, cwd, bell, ctrl, results, setResults, latency, resumed,
    connect, end, mount, unmount, sendText, armCtrl,
  };
}

/**
 * One pane: a shell session drawn where the tab's layout puts it. Every pane
 * of every tab stays mounted in one flat list (splitting, closing or moving
 * panes never restarts a shell; hidden tabs keep running and keep their
 * scrollback); the window works on the focused one through its api.
 */
function ShellPane({ pane, visible, focused, framed, broadcasting, rect, manageUrl, fontSize, theme, prefsRef, onState, onApi, onShortcut, onFocusPane, onInput, onExit, onSession, flash, audit }) {
  const onReady = useCallback((m) => audit(`opened a shell as ${m.user}@${m.host}`), [audit]);
  const {
    termRef, fitRef, searchRef, cwdRef, replaying, status, reason, info, title, cwd, bell, ctrl, results, setResults, latency, resumed,
    connect, end, mount, unmount, sendText, armCtrl,
  } = useShell(manageUrl, {
    onReady,
    startDir: pane.startDir,
    session: pane.session,
    snapshot: pane.snapshot,
    onSession: useCallback((id) => onSession(pane.id, id), [onSession, pane.id]),
    onInput: useCallback((data) => onInput(pane.id, data), [onInput, pane.id]),
    onExit: useCallback(() => onExit(pane.id), [onExit, pane.id]),
  });
  const hostRef = useRef(null);
  const editorRef = useRef(null);
  const activeRef = useRef(focused);
  const visibleRef = useRef(visible);
  const shortcutRef = useRef(onShortcut);
  const focusPaneRef = useRef(onFocusPane);
  const [busy, setBusy] = useState(false);
  const [unread, setUnread] = useState(false);
  const [size, setSize] = useState('');
  const themeRef = useRef(theme);
  const statusNow = useRef(status);
  useEffect(() => { statusNow.current = status; }, [status]);
  useEffect(() => { shortcutRef.current = onShortcut; }, [onShortcut]);
  useEffect(() => { focusPaneRef.current = onFocusPane; }, [onFocusPane]);

  const copySelection = useCallback(() => {
    const text = termRef.current?.getSelection();
    if (!text) return false;
    navigator.clipboard?.writeText(text).then(() => flash('Copied'), () => flash('Copy blocked by the browser'));
    return true;
  }, [termRef, flash]);
  const pasteClipboard = useCallback(() => {
    if (!navigator.clipboard?.readText) { flash('Paste with Ctrl+V'); return; }
    navigator.clipboard.readText().then((text) => {
      if (!text) return;
      editorRef.current?.deleteSelection();
      termRef.current?.paste(text);
    }, () => flash('Clipboard access denied: paste with Ctrl+V'));
  }, [termRef, flash]);

  // Create the terminal and connect once; tear both down when the tab closes.
  useEffect(() => {
    const host = hostRef.current;
    const term = mount(host, prefsRef.current, themeRef.current);
    const sized = term.onResize(({ cols, rows }) => setSize(`${cols}×${rows}`));
    setSize(`${term.cols}×${term.rows}`);
    const editor = attachLineEditor(term, sendText, copySelection, (atPrompt) => setBusy(!atPrompt));
    editorRef.current = editor;
    term.attachCustomKeyEventHandler((e) => {
      if (e.type !== 'keydown') return true;
      // Tab shortcuts: Alt+Shift+T / D / W / arrows, Alt+1..9. (Chrome keeps
      // Ctrl+T, Ctrl+W and Ctrl+Tab for its own tabs.)
      const action = e.altKey && !e.ctrlKey && !e.metaKey && (e.shiftKey ? SHIFT_KEYS[e.code]
        : PANE_KEYS[e.code] || (/^Digit[1-9]$/.test(e.code) ? `goto:${e.code.slice(5)}` : null));
      // The window says whether it used the key (Alt+arrows with a single pane go to the shell).
      if (action && shortcutRef.current(action) !== false) { e.preventDefault(); return false; }
      const key = e.key.toLowerCase();
      // Copy when text is selected, as Windows Terminal does; otherwise Ctrl+C reaches the shell.
      if (e.ctrlKey && !e.shiftKey && !e.altKey && key === 'c' && term.hasSelection()) {
        copySelection();
        editor.clear();
        term.clearSelection();
        return false;
      }
      if (e.ctrlKey && e.shiftKey && key === 'c') { copySelection(); return false; }
      // Ctrl+Shift+V and Shift+Insert are the browser's own paste: clear a command
      // selection and let that paste through (calling the clipboard API too pasted twice).
      if ((e.ctrlKey && e.shiftKey && key === 'v') || (e.shiftKey && key === 'insert')) { editor.deleteSelection(); return false; }
      // Plain Ctrl+V pastes too, except in full-screen programs (vim uses it for block selection).
      if (e.ctrlKey && !e.shiftKey && !e.altKey && key === 'v' && term.buffer.active.type === 'normal') { editor.deleteSelection(); return false; }
      if (e.ctrlKey && e.shiftKey && key === 'f') { shortcutRef.current('search'); return false; }
      if (e.ctrlKey && e.shiftKey && key === 'a') { editor.clear(); term.selectAll(); return false; }
      return editor.onKey(e);
    });
    const onContextMenu = (e) => {
      if (!prefsRef.current.rightClickPaste) return;
      e.preventDefault();
      // As PuTTY: selecting copies, right-click pastes, selection or not. With
      // copy on select off it copies instead, as Windows Terminal does.
      if (!term.hasSelection() || editor.isOwnSelection()) { pasteClipboard(); return; }
      if (!prefsRef.current.copyOnSelect) { copySelection(); term.clearSelection(); return; }
      const text = term.getSelection();
      term.clearSelection();
      term.paste(text);
    };
    host.addEventListener('contextmenu', onContextMenu);
    const onFocusIn = () => focusPaneRef.current(pane.id);
    host.addEventListener('focusin', onFocusIn);
    // Copy on select is for text picked out with the mouse or Ctrl+Shift+A, not
    // a command-line selection being edited (it would overwrite the clipboard
    // about to be pasted over it).
    const selection = term.onSelectionChange(() => {
      if (prefsRef.current.copyOnSelect && term.hasSelection() && !editor.isOwnSelection()) {
        navigator.clipboard?.writeText(term.getSelection()).catch(() => {});
      }
    });
    // Output in a tab nobody is looking at marks the tab.
    const written = term.onWriteParsed(() => { if (!visibleRef.current) setUnread(true); });
    let frame = 0;
    const observer = new ResizeObserver(() => {
      cancelAnimationFrame(frame);
      // While kept output is drawn at its own size, the pane's size waits (it's applied when that's done).
      frame = requestAnimationFrame(() => { if (!replaying.current) try { fitRef.current?.fit(); } catch { /* hidden while closing */ } });
    });
    observer.observe(host);
    connect();
    return () => {
      cancelAnimationFrame(frame);
      observer.disconnect();
      selection.dispose();
      written.dispose();
      sized.dispose();
      editor.dispose();
      editorRef.current = null;
      host.removeEventListener('contextmenu', onContextMenu);
      host.removeEventListener('focusin', onFocusIn);
      unmount();
    };
  }, [mount, unmount, connect, fitRef, replaying, copySelection, pasteClipboard, sendText, prefsRef, pane.id]);

  useEffect(() => {
    themeRef.current = theme;
    const term = termRef.current;
    if (term) term.options.theme = THEMES[theme] || THEMES.dark;
  }, [theme, termRef]);

  useEffect(() => {
    const term = termRef.current;
    if (term && term.options.fontSize !== fontSize) {
      term.options.fontSize = fontSize;
      fitRef.current?.fit();
    }
  }, [fontSize, termRef, fitRef]);

  useEffect(() => {
    visibleRef.current = visible;
    if (visible) setUnread(false);
  }, [visible]);
  useEffect(() => {
    activeRef.current = focused;
    if (!focused) return undefined;
    const frame = requestAnimationFrame(() => {
      try { fitRef.current?.fit(); } catch { /* not laid out yet */ }
      termRef.current?.focus();
    });
    return () => cancelAnimationFrame(frame);
  }, [focused, termRef, fitRef]);
  // The session ended: no command is running any more.
  useEffect(() => { if (status !== 'open') setBusy(false); }, [status]);
  // A (re)connected session in the tab being looked at takes the keyboard.
  useEffect(() => { if (status === 'open' && activeRef.current) termRef.current?.focus(); }, [status, termRef]);

  useEffect(() => {
    onState(pane.id, { status, reason, info, title, cwd, bell, ctrl, results, busy, unread, latency, resumed, size });
  }, [onState, pane.id, status, reason, info, title, cwd, bell, ctrl, results, busy, unread, latency, resumed, size]);

  useEffect(() => {
    onApi(pane.id, {
      sendInput: (data) => { if (status === 'open') sendText(data); },
      focus: () => termRef.current?.focus(),
      cwd: () => cwdRef.current,
      restart: () => connect({ fresh: statusNow.current === 'open' }),
      reconnect: () => connect(),
      end,
      snapshot: () => {
        const buf = termRef.current?.buffer.normal;
        if (!buf) return [];
        const lines = [];
        // Whole lines, with wrapped rows joined, so they wrap afresh at whatever width shows them.
        for (let i = Math.max(0, buf.length - SNAPSHOT_LINES); i < buf.length; i += 1) {
          const line = buf.getLine(i);
          // A row that runs on into the next keeps its trailing spaces.
          const text = line?.translateToString(!buf.getLine(i + 1)?.isWrapped) ?? '';
          if (line?.isWrapped && lines.length) lines[lines.length - 1] += text;
          else lines.push(text);
        }
        while (lines.length && !lines[lines.length - 1]) lines.pop();
        // Keep only this shell's screen, not old ones shown above it, so they never pile up.
        const last = lines.findLastIndex((l) => ENDED_LINE.test(l));
        return last >= 0 ? lines.slice(last + 1) : lines;
      },
      paste: pasteClipboard,
      insert: (cmd) => { const t = termRef.current; if (t) { t.paste(cmd); t.focus(); } },
      selectAll: () => { editorRef.current?.clear(); termRef.current?.selectAll(); termRef.current?.focus(); },
      clear: () => { termRef.current?.clear(); termRef.current?.focus(); },
      lines: () => {
        const buf = termRef.current?.buffer.active;
        if (!buf) return [];
        const lines = [];
        for (let i = 0; i < buf.length; i += 1) lines.push(buf.getLine(i)?.translateToString(true) ?? '');
        while (lines.length && !lines[lines.length - 1]) lines.pop();
        return lines;
      },
      find: (query, opts, direction) => {
        const search = searchRef.current;
        if (!search) return;
        if (!query) { search.clearDecorations(); setResults(null); return; }
        if (direction === 'prev') search.findPrevious(query, opts); else search.findNext(query, opts);
      },
      clearSearch: () => { searchRef.current?.clearDecorations(); setResults(null); },
      pressKey: (k) => {
        const t = termRef.current;
        if (!t) return;
        if (k.ctrl) armCtrl();
        else if (k.arrow) sendText(`\x1b${t.modes.applicationCursorKeysMode ? 'O' : '['}${k.arrow}`);
        else sendText(k.seq);
        t.focus();
      },
    });
    return () => onApi(pane.id, null);
  }, [onApi, pane.id, termRef, cwdRef, searchRef, connect, end, pasteClipboard, setResults, armCtrl, sendText, status]);

  return (
    <div role="group" aria-label={`Shell${title ? `: ${title}` : ''}`} style={rect}
      className={cx('absolute', !visible && 'invisible pointer-events-none')}>
      {framed && (
        <span aria-hidden="true" className={cx('absolute inset-0 z-[1] pointer-events-none rounded-md border transition-colors duration-150',
          broadcasting ? (focused ? 'border-term-warn' : 'border-term-warn/40')
            : focused ? 'border-term-accent/70' : 'border-term-fg/[0.07]')} />
      )}
      <div ref={hostRef} className="absolute inset-0 pl-2 sm:pl-3 pt-2 pb-1" />
      {status === 'connecting' && (
        <div role="status" className="absolute top-3 right-4 z-[2] flex items-center gap-2 pl-2.5 pr-3 h-7 rounded-full bg-term-raised border border-term-fg/10 font-mono text-[11px] text-term-muted pointer-events-none animate-fade-in">
          <span className="w-3 h-3 rounded-full border-2 border-term-accent border-t-transparent animate-spin" aria-hidden="true" />
          {pane.session || resumed ? 'Picking up the session…' : 'Starting a shell…'}
        </div>
      )}
    </div>
  );
}

/** The folder the shell is in, home shown as ~. */
const paneLabel = (st) => {
  const cwd = st?.cwd;
  if (!cwd) return 'Shell';
  const home = st.info?.home?.replace(/\/+$/, '');
  if (home && home !== '/' && (cwd === home || cwd.startsWith(`${home}/`))) return `~${cwd.slice(home.length)}`;
  return cwd;
};

// ── Layout: a tab is a tree of panes split side by side ('row') or stacked ('col').
let modelSeq = 0;
const newPane = (startDir = '', session = '') => ({ type: 'pane', id: `p${++modelSeq}`, startDir, session });
const newTabModel = (startDir = '', session = '') => {
  const pane = newPane(startDir, session);
  return { id: `t${++modelSeq}`, name: '', root: pane, focus: pane.id, zoom: false, broadcast: false };
};
// Stands in while the saved layout or the server's list of running shells is read.
const NO_TAB = { id: '', name: '', root: { type: 'pane', id: '' }, focus: '', zoom: false, broadcast: false };
/** Tabs as they were saved, each pane with its shell, folder and last screen. */
const restoreTabs = (saved) => {
  const ids = JSON.stringify(saved.tabs).match(/"[pt](\d+)"/g) || [];
  modelSeq = Math.max(modelSeq, ...ids.map((x) => Number(x.slice(2, -1))));
  const node = (n) => {
    if (n?.type === 'pane' && typeof n.id === 'string') {
      const p = saved.panes?.[n.id] || {};
      return { type: 'pane', id: n.id, startDir: p.cwd || n.startDir || '', session: p.session || '', snapshot: Array.isArray(p.lines) ? p.lines : null };
    }
    if (n?.type === 'split' && (n.dir === 'row' || n.dir === 'col')) {
      const a = node(n.a);
      const b = node(n.b);
      if (!a || !b) return a || b;
      return { type: 'split', dir: n.dir, ratio: Math.min(0.9, Math.max(0.1, Number(n.ratio) || 0.5)), a, b };
    }
    return null;
  };
  return saved.tabs.map((t) => {
    const root = node(t.root);
    if (!root || typeof t.id !== 'string') return null;
    const focus = panesOf(root).some((p) => p.id === t.focus) ? t.focus : firstPane(root).id;
    return { id: t.id, name: String(t.name || '').slice(0, 60), root, focus, zoom: !!t.zoom && root.type === 'split', broadcast: !!t.broadcast };
  }).filter(Boolean).slice(0, MAX_PANES);
};
/** The layout without what only matters while it's open. */
const plainNode = (n) => (n.type === 'pane' ? { type: 'pane', id: n.id } : { type: 'split', dir: n.dir, ratio: n.ratio, a: plainNode(n.a), b: plainNode(n.b) });
const panesOf = (node) => (node.type === 'pane' ? [node] : [...panesOf(node.a), ...panesOf(node.b)]);
const firstPane = (node) => (node.type === 'pane' ? node : firstPane(node.a));
const splitAt = (node, id, dir, fresh) => {
  if (node.type === 'pane') return node.id === id ? { type: 'split', dir, ratio: 0.5, a: node, b: fresh } : node;
  return { ...node, a: splitAt(node.a, id, dir, fresh), b: splitAt(node.b, id, dir, fresh) };
};
/** The subtree that takes a pane's place when it closes. */
const siblingOf = (node, id) => {
  if (node.type === 'pane') return null;
  if (node.a.type === 'pane' && node.a.id === id) return node.b;
  if (node.b.type === 'pane' && node.b.id === id) return node.a;
  return siblingOf(node.a, id) || siblingOf(node.b, id);
};
const without = (node, id) => {
  if (node.type === 'pane') return node.id === id ? null : node;
  const a = without(node.a, id);
  const b = without(node.b, id);
  if (!a) return b;
  if (!b) return a;
  return a === node.a && b === node.b ? node : { ...node, a, b };
};
const setRatioAt = (node, path, ratio) => (path === '' ? { ...node, ratio } : { ...node, [path[0]]: setRatioAt(node[path[0]], path.slice(1), ratio) });
/** Pane rectangles and divider positions, in percent of the terminal area. */
const layoutOf = (node, rect = { x: 0, y: 0, w: 100, h: 100 }, path = '', out = { panes: {}, dividers: [] }) => {
  if (node.type === 'pane') { out.panes[node.id] = rect; return out; }
  if (node.dir === 'row') {
    const wa = rect.w * node.ratio;
    layoutOf(node.a, { ...rect, w: wa }, `${path}a`, out);
    layoutOf(node.b, { ...rect, x: rect.x + wa, w: rect.w - wa }, `${path}b`, out);
    out.dividers.push({ path, dir: 'row', rect, ratio: node.ratio, at: rect.x + wa });
  } else {
    const ha = rect.h * node.ratio;
    layoutOf(node.a, { ...rect, h: ha }, `${path}a`, out);
    layoutOf(node.b, { ...rect, y: rect.y + ha, h: rect.h - ha }, `${path}b`, out);
    out.dividers.push({ path, dir: 'col', rect, ratio: node.ratio, at: rect.y + ha });
  }
  return out;
};
const GUTTER = 3; // px each pane keeps clear of a divider
const EDGE = 0.001;
const paneStyle = (r) => {
  const l = r.x > EDGE ? GUTTER : 0;
  const rr = r.x + r.w < 100 - EDGE ? GUTTER : 0;
  const t = r.y > EDGE ? GUTTER : 0;
  const b = r.y + r.h < 100 - EDGE ? GUTTER : 0;
  return { left: `calc(${r.x}% + ${l}px)`, top: `calc(${r.y}% + ${t}px)`, width: `calc(${r.w}% - ${l + rr}px)`, height: `calc(${r.h}% - ${t + b}px)` };
};
const FULL = { left: 0, top: 0, width: '100%', height: '100%' };
/** The pane next to `from` in a direction, preferring the one most in line with it. */
const neighbour = (rects, from, dir) => {
  const r = rects[from];
  const cx = r.x + r.w / 2;
  const cy = r.y + r.h / 2;
  let best = null;
  let bestD = Infinity;
  Object.entries(rects).forEach(([id, q]) => {
    if (id === from) return;
    const overlapsY = q.y < r.y + r.h - EDGE && q.y + q.h > r.y + EDGE;
    const overlapsX = q.x < r.x + r.w - EDGE && q.x + q.w > r.x + EDGE;
    const touches = {
      left: overlapsY && Math.abs(q.x + q.w - r.x) < 0.01, right: overlapsY && Math.abs(r.x + r.w - q.x) < 0.01,
      up: overlapsX && Math.abs(q.y + q.h - r.y) < 0.01, down: overlapsX && Math.abs(r.y + r.h - q.y) < 0.01,
    }[dir];
    if (!touches) return;
    const d = dir === 'left' || dir === 'right' ? Math.abs(q.y + q.h / 2 - cy) : Math.abs(q.x + q.w / 2 - cx);
    if (d < bestD) { best = id; bestD = d; }
  });
  return best;
};

const THEME_LABELS = { auto: 'Auto', dark: 'Dark', light: 'Light' };
const THEME_ORDER = ['auto', 'dark', 'light'];
const ThemeIcon = ({ mode }) => (
  <svg viewBox="0 0 16 16" className="w-3.5 h-3.5" aria-hidden="true" fill="none" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round">
    {mode === 'light' ? (
      <><circle cx="8" cy="8" r="3" /><path d="M8 1.5v1.5M8 13v1.5M1.5 8H3M13 8h1.5M3.4 3.4l1 1M11.6 11.6l1 1M3.4 12.6l1-1M11.6 4.4l1-1" /></>
    ) : mode === 'dark' ? (
      <path d="M13.5 9.6A5.5 5.5 0 0 1 6.4 2.5a5.5 5.5 0 1 0 7.1 7.1Z" />
    ) : (
      <><circle cx="8" cy="8" r="5.75" /><path d="M8 2.25v11.5A5.75 5.75 0 0 0 8 2.25Z" fill="currentColor" stroke="none" /></>
    )}
  </svg>
);

const SplitIcon = ({ dir }) => (
  <svg viewBox="0 0 16 16" className="w-3.5 h-3.5" aria-hidden="true" fill="none" stroke="currentColor" strokeWidth="1.4">
    <rect x="1.75" y="2.25" width="12.5" height="11.5" rx="1.75" />
    {dir === 'row' ? <path d="M8 2.5v11" /> : <path d="M2 8h12" />}
  </svg>
);

export default function Terminal({ manageUrl, title: serverTitle, serverId, onClose }) {
  const [prefs, setPrefs] = useState(loadPrefs);
  const prefsRef = useRef(prefs);
  const theme = useResolvedTheme(prefs.theme);
  const serverKey = serverId || manageUrl;
  const audit = useCallback((details) => logAuditEvent('server_manager_terminal', null, serverId || serverTitle, `${serverTitle}: ${details}`), [serverId, serverTitle]);
  // Back where it was: the saved layout, else whatever shells of this person still run on the server.
  const [saved] = useState(() => {
    const layout = loadLayout(serverKey);
    return layout && restoreTabs(layout).length ? layout : null;
  });
  const [tabs, setTabs] = useState(() => (saved ? restoreTabs(saved) : []));
  const [activeId, setActiveId] = useState(() => (tabs.some((t) => t.id === saved?.activeId) ? saved.activeId : tabs[0]?.id || ''));
  const sessionIds = useRef(Object.fromEntries(Object.entries(saved?.panes || {}).map(([id, p]) => [id, p?.session || ''])));
  const snapshots = useRef({});
  const ended = useRef(false);
  const [paneState, setPaneState] = useState({});
  const tabsRef = useRef(tabs);
  const apis = useRef({});
  const dialogRef = useRef(null);
  const areaRef = useRef(null);
  const searchInput = useRef(null);
  const tabRefs = useRef({});
  const [searching, setSearching] = useState(false);
  const [query, setQuery] = useState('');
  const [caseSensitive, setCaseSensitive] = useState(false);
  const [paletteOpen, setPaletteOpen] = useState(() => typeof window !== 'undefined' && window.innerWidth >= 1280);
  // Below 1280px the commands panel lies over the shell, so it shuts when the window narrows.
  useEffect(() => {
    const wide = window.matchMedia('(min-width: 1280px)');
    const onChange = () => { if (!wide.matches) setPaletteOpen(false); };
    wide.addEventListener('change', onChange);
    return () => wide.removeEventListener('change', onChange);
  }, []);
  const [openCat, setOpenCat] = useState('services');
  const [menuOpen, setMenuOpen] = useState(false);
  const [tabMenu, setTabMenu] = useState(null); // { id, x, y }
  const [renaming, setRenaming] = useState(null);
  const [dragging, setDragging] = useState(null);
  const [resizing, setResizing] = useState(null); // divider being dragged: 'row' | 'col'
  const [confirm, setConfirm] = useState(null); // { panes, message, label } (panes null: the whole terminal)
  const [notice, setNotice] = useState('');
  const [scripts, setScripts] = useState({ scripts: [], services: [] });
  const [touch] = useState(coarsePointer);
  useEffect(() => { tabsRef.current = tabs; }, [tabs]);

  // Closing, by any route. steps: history entries the guard below added, which the page steps back over.
  const closing = useRef(false);
  const guarded = useRef(false);
  const finish = useCallback(() => {
    if (closing.current) return;
    closing.current = true;
    onClose({ steps: guarded.current ? 1 : 0 });
  }, [onClose]);

  const activeTab = tabs.find((t) => t.id === activeId) || tabs[0] || NO_TAB;
  const activePaneId = activeTab.focus;
  const active = paneState[activePaneId] || {};
  const api = () => apis.current[activePaneId];
  const status = active.status || 'connecting';
  const connected = status === 'open';
  const allPanes = useMemo(() => tabs.flatMap((t) => panesOf(t.root).map((p) => ({ pane: p, tab: t }))), [tabs]);
  const paneCount = allPanes.length;
  const anyConnected = allPanes.some(({ pane }) => paneState[pane.id]?.status === 'open');
  const activeLayout = useMemo(() => layoutOf(activeTab.root), [activeTab.root]);
  const activePanes = Object.keys(activeLayout.panes).length;

  // No Escape-to-close: Escape belongs to the shell (vim, less, readline).
  useDialogBehaviour(true, undefined, dialogRef);

  const noticeTimer = useRef(0);
  const flash = useCallback((text) => {
    setNotice(text);
    clearTimeout(noticeTimer.current);
    noticeTimer.current = setTimeout(() => setNotice(''), 2500);
  }, []);
  useEffect(() => () => clearTimeout(noticeTimer.current), []);

  const onState = useCallback((id, patch) => setPaneState((s) => ({ ...s, [id]: patch })), []);
  const onApi = useCallback((id, value) => {
    if (value) apis.current[id] = value; else delete apis.current[id];
  }, []);
  const tabOfPane = useCallback((id) => tabsRef.current.find((t) => panesOf(t.root).some((p) => p.id === id)), []);

  // ── remembering where it was ───────────────────────────────────────────────
  const paneStateRef = useRef(paneState);
  useEffect(() => { paneStateRef.current = paneState; }, [paneState]);
  const activeIdRef = useRef(activeId);
  useEffect(() => { activeIdRef.current = activeId; }, [activeId]);
  /** Write the layout now. withScreens: also each pane's last lines, for shells that end before it's opened again. */
  const remember = useCallback((withScreens = false) => {
    if (ended.current || !tabsRef.current.length) return;
    const panes = {};
    tabsRef.current.forEach((t) => panesOf(t.root).forEach((p) => {
      if (withScreens) {
        const lines = apis.current[p.id]?.snapshot();
        if (lines?.length) snapshots.current[p.id] = lines;
      }
      const cwd = paneStateRef.current[p.id]?.cwd || apis.current[p.id]?.cwd() || p.startDir || '';
      panes[p.id] = { session: sessionIds.current[p.id] || '', cwd, lines: snapshots.current[p.id] || p.snapshot || null };
    }));
    saveLayout(serverKey, {
      activeId: activeIdRef.current, panes,
      tabs: tabsRef.current.map((t) => ({ id: t.id, name: t.name, root: plainNode(t.root), focus: t.focus, zoom: t.zoom, broadcast: t.broadcast })),
    });
  }, [serverKey]);
  const saveTimer = useRef(0);
  const rememberSoon = useCallback(() => {
    clearTimeout(saveTimer.current);
    saveTimer.current = setTimeout(() => remember(false), 300);
  }, [remember]);
  const onSession = useCallback((paneId, id) => {
    if (sessionIds.current[paneId] === id) return;
    sessionIds.current[paneId] = id;
    rememberSoon();
  }, [rememberSoon]);
  const cwds = Object.entries(paneState).map(([id, st]) => `${id}:${st.cwd || ''}`).join('|');
  useEffect(() => { rememberSoon(); }, [tabs, activeId, cwds, rememberSoon]);
  // The tab or the browser going away: keep the screens too.
  useEffect(() => {
    const keep = () => remember(true);
    const hidden = () => { if (document.visibilityState === 'hidden') remember(true); };
    window.addEventListener('pagehide', keep);
    document.addEventListener('visibilitychange', hidden);
    return () => {
      window.removeEventListener('pagehide', keep);
      document.removeEventListener('visibilitychange', hidden);
      clearTimeout(saveTimer.current);
      remember(true);
    };
  }, [remember]);
  /** Close the window and end every shell in it: next time it starts empty. */
  const endAll = useCallback(() => {
    tabsRef.current.forEach((t) => panesOf(t.root).forEach((p) => apis.current[p.id]?.end()));
    ended.current = true;
    clearTimeout(saveTimer.current);
    saveLayout(serverKey, null);
    finish();
  }, [serverKey, finish]);
  /** Close the window; the shells keep running and are there when it opens again. */
  const keepAndClose = useCallback(() => {
    remember(true);
    finish();
  }, [remember, finish]);

  // No saved layout here: pick up this person's shells still running on the server, else one new shell.
  const [restoring, setRestoring] = useState(!saved);
  useEffect(() => {
    if (saved) return undefined;
    let alive = true;
    // Only managers that keep shells (api 5+) have the list; older ones just get a new shell.
    const known = apiVersions.get(manageUrl);
    (known ? Promise.resolve({ api: known }) : requestJson(`${manageUrl}/health`, { timeoutMs: 3000 }))
      .then((h) => { if (h?.api) apiVersions.set(manageUrl, h.api); return (h?.api || 1) >= KEPT_SHELLS_API; })
      .then((kept) => (kept ? requestJson(`${manageUrl}/api/terminal/sessions`, { timeoutMs: 3000 }) : {}))
      .then((d) => (Array.isArray(d?.sessions) ? d.sessions : []).slice(0, MAX_PANES), () => [])
      .then((list) => {
        if (!alive) return;
        const made = list.length ? list.map((x) => newTabModel(x.cwd || '', x.id)) : [newTabModel()];
        made.forEach((t) => { const p = firstPane(t.root); sessionIds.current[p.id] = p.session; });
        setTabs(made);
        setActiveId(made[0].id);
        setRestoring(false);
        if (list.length) flash(`Picked up ${list.length} running session${list.length > 1 ? 's' : ''}`);
      });
    return () => { alive = false; };
  }, [saved, manageUrl]); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    prefsRef.current = prefs;
    savePrefs(prefs);
  }, [prefs]);

  // Closing a menu hands the keyboard back to the terminal, unless the menu
  // moved it somewhere on purpose (rename box, search, confirmation).
  const menusOpen = menuOpen || !!tabMenu;
  const wasOpen = useRef(false);
  useEffect(() => {
    if (wasOpen.current && !menusOpen) {
      requestAnimationFrame(() => {
        const el = document.activeElement;
        if (!el || el === document.body || el.closest('[aria-label="Terminal options"]') || el.closest('[role="menu"]')) apis.current[activePaneId]?.focus();
      });
    }
    wasOpen.current = menusOpen;
  }, [menusOpen, activePaneId]);

  // Search highlights belong to the pane they were found in.
  const searchedPane = useRef(activePaneId);
  useEffect(() => {
    if (searchedPane.current !== activePaneId) apis.current[searchedPane.current]?.clearSearch();
    searchedPane.current = activePaneId;
  }, [activePaneId]);

  // The bell (BEL) in the pane being looked at briefly tints the title bar.
  const [ringing, setRinging] = useState(false);
  useEffect(() => {
    if (!active.bell) return undefined;
    setRinging(true);
    const t = setTimeout(() => setRinging(false), 350);
    return () => clearTimeout(t);
  }, [active.bell]);

  // Back (browser button, mouse side button, trackpad swipe) closes the window,
  // not the page under it. A same-address history entry catches it. The
  // shells keep running, so nothing needs asking. Attached once: re-attaching
  // inside a popstate dispatch would miss that event.
  const keepAndCloseRef = useRef(keepAndClose);
  useEffect(() => { keepAndCloseRef.current = keepAndClose; }, [keepAndClose]);
  useEffect(() => {
    const mark = () => window.history.pushState({ ...(window.history.state || {}), terminalGuard: true }, '', window.location.href);
    if (!window.history.state?.terminalGuard) mark();
    guarded.current = true;
    const onPop = () => {
      if (closing.current) return;
      guarded.current = false;
      keepAndCloseRef.current();
    };
    window.addEventListener('popstate', onPop);
    return () => window.removeEventListener('popstate', onPop);
  }, []);

  useEffect(() => {
    if (!anyConnected) return;
    requestJson(`${manageUrl}/api/scripts`, { timeoutMs: REQUEST_TIMEOUT_MS })
      .then((d) => setScripts({ scripts: d.scripts || [], services: d.services || [] }))
      .catch(() => {});
  }, [anyConnected, manageUrl]);

  // ── tabs and panes ─────────────────────────────────────────────────────────
  const updateTab = useCallback((id, fn) => setTabs((list) => list.map((t) => (t.id === id ? fn(t) : t))), []);
  const roomFor = useCallback(() => {
    if (paneCount < MAX_PANES) return true;
    flash(`At most ${MAX_PANES} shells at once: close a tab or pane first`);
    return false;
  }, [paneCount, flash]);
  const activate = useCallback((id) => setActiveId(id), []);
  const openTab = useCallback((startDir = '', afterId = null) => {
    if (!roomFor()) return;
    const tab = newTabModel(startDir);
    const at = afterId ? tabs.findIndex((t) => t.id === afterId) + 1 : tabs.length;
    setTabs([...tabs.slice(0, at), tab, ...tabs.slice(at)]);
    setActiveId(tab.id);
  }, [tabs, roomFor]);
  const duplicateTab = useCallback((tabId) => {
    const tab = tabs.find((t) => t.id === tabId);
    openTab(apis.current[tab?.focus]?.cwd() || '', tabId);
  }, [tabs, openTab]);
  /** Split a tab's focused pane; the new pane opens in the same folder and takes the focus. */
  const split = useCallback((tabId, dir) => {
    if (!roomFor()) return;
    const tab = tabs.find((t) => t.id === tabId);
    if (!tab) return;
    const fresh = newPane(apis.current[tab.focus]?.cwd() || '');
    updateTab(tabId, (t) => ({ ...t, root: splitAt(t.root, t.focus, dir, fresh), focus: fresh.id, zoom: false }));
    setActiveId(tabId);
  }, [tabs, roomFor, updateTab]);
  const onFocusPane = useCallback((paneId) => {
    const tab = tabOfPane(paneId);
    if (tab && tab.focus !== paneId) updateTab(tab.id, (t) => ({ ...t, focus: paneId }));
  }, [updateTab, tabOfPane]);
  const onInput = useCallback((paneId, data) => {
    const tab = tabOfPane(paneId);
    if (!tab?.broadcast) return;
    panesOf(tab.root).forEach((p) => { if (p.id !== paneId) apis.current[p.id]?.sendInput(data); });
  }, [tabOfPane]);

  const removePanes = useCallback((ids) => {
    const drop = new Set(ids);
    ids.forEach((id) => {
      if (paneState[id]?.status === 'open') audit('closed a shell');
      apis.current[id]?.end();
      delete sessionIds.current[id];
      delete snapshots.current[id];
    });
    const next = tabs.map((t) => {
      let root = t.root;
      let { focus } = t;
      panesOf(t.root).filter((p) => drop.has(p.id)).forEach((p) => {
        // The focus moves into the pane that takes the closed one's place.
        if (focus === p.id) { const sib = siblingOf(root, p.id); focus = sib ? firstPane(sib).id : null; }
        root = root && without(root, p.id);
      });
      if (!root) return null;
      if (!focus || drop.has(focus)) focus = firstPane(root).id;
      return { ...t, root, focus, zoom: t.zoom && root.type === 'split' };
    });
    const left = next.filter(Boolean);
    // Closing (or exiting) the last pane of the last tab closes the terminal, as Windows
    // Terminal does, and next time it starts with a plain new shell.
    if (!left.length) { endAll(); return; }
    if (!next[tabs.findIndex((t) => t.id === activeId)]) {
      // As browsers do: the tab to the right of the one closed, else the one to its left.
      const at = tabs.findIndex((t) => t.id === activeId);
      const after = next.slice(at + 1).find(Boolean) || next.slice(0, at).reverse().find(Boolean);
      setActiveId(after.id);
    }
    setTabs(left);
    setPaneState((s) => {
      const n = { ...s };
      ids.forEach((id) => delete n[id]);
      return n;
    });
  }, [tabs, paneState, activeId, endAll, audit]);
  // Shells that exit by themselves close their panes. Exits arriving together
  // (`exit` typed into every pane at once) are closed in one go.
  const removePanesRef = useRef(removePanes);
  useEffect(() => { removePanesRef.current = removePanes; }, [removePanes]);
  const exited = useRef({ ids: [], timer: 0 });
  const onExit = useCallback((paneId) => {
    const q = exited.current;
    q.ids.push(paneId);
    if (!q.timer) {
      q.timer = setTimeout(() => {
        const ids = q.ids;
        exited.current = { ids: [], timer: 0 };
        removePanesRef.current(ids);
      }, 50);
    }
  }, []);
  useEffect(() => () => clearTimeout(exited.current.timer), []);

  /** Close panes; ask first when a command is still running in any of them. */
  const closePanes = useCallback((ids, { force = false, label } = {}) => {
    if (!ids.length) return;
    const running = ids.filter((id) => paneState[id]?.busy);
    if (!force && running.length) {
      const names = running.map((id) => `“${paneLabel(paneState[id])}”`).join(', ');
      setConfirm({ panes: ids, label: label || (ids.length > 1 ? `Close ${ids.length} shells` : 'Close'),
        message: `A command is still running in ${names}. Closing stops it (nohup jobs keep going).` });
      return;
    }
    removePanes(ids);
  }, [paneState, removePanes, setConfirm]);
  const panesOfTabs = (ids) => tabs.filter((t) => ids.includes(t.id)).flatMap((t) => panesOf(t.root).map((p) => p.id));
  const closeTabs = (ids) => closePanes(panesOfTabs(ids), { label: ids.length > 1 ? `Close ${ids.length} tabs` : 'Close tab' });
  const otherTabs = (id) => tabs.filter((t) => t.id !== id).map((t) => t.id);
  const tabsRightOf = (id) => tabs.slice(tabs.findIndex((t) => t.id === id) + 1).map((t) => t.id);
  const step = useCallback((delta) => {
    const at = tabs.findIndex((t) => t.id === activeId);
    activate(tabs[(at + delta + tabs.length) % tabs.length].id);
  }, [tabs, activeId, activate]);
  const toggleZoom = useCallback((tabId) => {
    const tab = tabs.find((t) => t.id === tabId);
    if (!tab || tab.root.type === 'pane') return;
    updateTab(tabId, (t) => ({ ...t, zoom: !t.zoom }));
  }, [tabs, updateTab]);
  const toggleBroadcast = useCallback((tabId) => {
    const tab = tabs.find((t) => t.id === tabId);
    if (!tab) return;
    flash(tab.broadcast ? 'Broadcast off' : 'Typing now goes to every pane in this tab');
    updateTab(tabId, (t) => ({ ...t, broadcast: !t.broadcast }));
  }, [tabs, updateTab, flash]);

  /** Shortcuts from the focused pane. Returns false when the key is not used here. */
  const onShortcut = useCallback((action) => {
    if (action === 'new') openTab();
    else if (action === 'duplicate') duplicateTab(activeId);
    else if (action === 'close') closePanes([activePaneId], { label: activePanes > 1 ? 'Close pane' : 'Close tab' });
    else if (action === 'prev') step(-1);
    else if (action === 'next') step(1);
    else if (action === 'search') setSearching(true);
    else if (action === 'split-right') split(activeId, 'row');
    else if (action === 'split-down') split(activeId, 'col');
    else if (action === 'zoom') { if (activePanes < 2) return false; toggleZoom(activeId); }
    else if (action.startsWith('focus-')) {
      if (activePanes < 2 || activeTab.zoom) return false;
      const to = neighbour(activeLayout.panes, activePaneId, action.slice(6));
      if (to) updateTab(activeId, (t) => ({ ...t, focus: to }));
    } else if (action.startsWith('goto:')) {
      const n = Number(action.slice(5));
      const target = n === 9 ? tabs[tabs.length - 1] : tabs[n - 1];
      if (target) activate(target.id);
    }
    return true;
  }, [openTab, duplicateTab, closePanes, step, split, toggleZoom, updateTab, activeId, activePaneId, activePanes, activeTab.zoom, activeLayout, tabs, activate, setSearching]);

  const moveTab = (fromId, toId) => {
    if (fromId === toId) return;
    setTabs((list) => {
      const from = list.findIndex((t) => t.id === fromId);
      const to = list.findIndex((t) => t.id === toId);
      const next = [...list];
      const [moved] = next.splice(from, 1);
      next.splice(to, 0, moved);
      return next;
    });
  };
  const rename = (id, name) => {
    updateTab(id, (t) => ({ ...t, name: name.trim().slice(0, 60) }));
    setRenaming(null);
    requestAnimationFrame(() => apis.current[tabs.find((t) => t.id === id)?.focus]?.focus());
  };
  const onTabKeyDown = (e, id) => {
    const at = tabs.findIndex((t) => t.id === id);
    let target = null;
    if (e.key === 'ArrowRight') target = tabs[(at + 1) % tabs.length];
    else if (e.key === 'ArrowLeft') target = tabs[(at - 1 + tabs.length) % tabs.length];
    else if (e.key === 'Home') target = tabs[0];
    else if (e.key === 'End') target = tabs[tabs.length - 1];
    else if (e.key === 'Delete') { e.preventDefault(); closeTabs([id]); return; }
    else if (e.key === 'F2') { e.preventDefault(); setRenaming(id); return; }
    else if (e.key === 'ContextMenu' || (e.shiftKey && e.key === 'F10')) {
      e.preventDefault();
      const r = e.currentTarget.getBoundingClientRect();
      setTabMenu({ id, x: r.left, y: r.bottom + 4 });
      return;
    }
    if (target) {
      e.preventDefault();
      setActiveId(target.id);
      tabRefs.current[target.id]?.focus();
    }
  };

  // ── dividers ───────────────────────────────────────────────────────────────
  const setRatio = (path, ratio) => updateTab(activeId, (t) => ({ ...t, root: setRatioAt(t.root, path, Math.min(0.9, Math.max(0.1, ratio))) }));
  const startResize = (e, d) => {
    e.preventDefault();
    const box = areaRef.current.getBoundingClientRect();
    const el = e.currentTarget;
    el.setPointerCapture(e.pointerId);
    setResizing(d.dir);
    let frame = 0;
    const move = (ev) => {
      cancelAnimationFrame(frame);
      frame = requestAnimationFrame(() => {
        const pct = d.dir === 'row' ? ((ev.clientX - box.left) / box.width) * 100 : ((ev.clientY - box.top) / box.height) * 100;
        setRatio(d.path, d.dir === 'row' ? (pct - d.rect.x) / d.rect.w : (pct - d.rect.y) / d.rect.h);
      });
    };
    const end = () => {
      cancelAnimationFrame(frame);
      el.removeEventListener('pointermove', move);
      el.removeEventListener('pointerup', end);
      el.removeEventListener('pointercancel', end);
      setResizing(null);
      api()?.focus();
    };
    el.addEventListener('pointermove', move);
    el.addEventListener('pointerup', end);
    el.addEventListener('pointercancel', end);
  };
  const onDividerKey = (e, d) => {
    const grow = d.dir === 'row' ? { ArrowLeft: -0.05, ArrowRight: 0.05 } : { ArrowUp: -0.05, ArrowDown: 0.05 };
    if (grow[e.key] !== undefined) { e.preventDefault(); setRatio(d.path, d.ratio + grow[e.key]); }
    else if (e.key === 'Home') { e.preventDefault(); setRatio(d.path, 0.1); }
    else if (e.key === 'End') { e.preventDefault(); setRatio(d.path, 0.9); }
    else if (e.key === 'Enter') { e.preventDefault(); setRatio(d.path, 0.5); }
  };

  // ── search, palette, options (all on the focused pane) ─────────────────────
  const find = useCallback((direction) => {
    apis.current[activePaneId]?.find(query, { caseSensitive, decorations: SEARCH_DECORATIONS[theme], incremental: direction === 'live' }, direction);
  }, [query, caseSensitive, activePaneId, theme]);
  useEffect(() => { if (searching) find('live'); }, [query, caseSensitive, searching, find]);
  useEffect(() => { if (searching) searchInput.current?.focus(); }, [searching]);
  const closeSearch = () => {
    setSearching(false);
    setQuery('');
    api()?.clearSearch();
    api()?.focus();
  };

  const palette = useMemo(() => [
    ...(scripts.services.length ? [{ id: 'services', label: 'Services', cmds: scripts.services.map((s) => [s.name, s.cmd]) }] : []),
    ...PALETTE,
    ...(scripts.scripts.length ? [{ id: 'scripts', label: 'Scripts', cmds: scripts.scripts.map((s) => [s.name.replace(/\.sh$/, ''), s.cmd]) }] : []),
  ], [scripts]);
  const shownCat = openCat === null || palette.some((c) => c.id === openCat) ? openCat : palette[0]?.id;

  const insert = (cmd) => {
    if (!connected) return;
    api()?.insert(cmd);
    if (window.innerWidth < 1280) setPaletteOpen(false);
  };
  const saveTranscript = () => {
    const lines = api()?.lines() || [];
    const name = (active.info?.host || serverTitle).replace(/\W+/g, '-');
    downloadBlob(new Blob([`${lines.join('\n')}\n`], { type: 'text/plain' }), `terminal_${name}_${new Date().toISOString().slice(0, 19).replace(/[:T]/g, '-')}.txt`);
    setMenuOpen(false);
  };
  const cycleTheme = () => setPrefs((p) => ({ ...p, theme: THEME_ORDER[(THEME_ORDER.indexOf(p.theme) + 1) % THEME_ORDER.length] }));
  const zoomText = (delta) => setPrefs((p) => ({ ...p, fontSize: Math.min(FONT_MAX, Math.max(FONT_MIN, p.fontSize + delta)) }));

  // Closing keeps every shell running for a while (TERMINAL_KEEP_SECONDS); ending them is its own choice.
  const requestEndAll = () => {
    const open = allPanes.filter(({ pane }) => paneState[pane.id]?.status === 'open').length;
    if (!open) { endAll(); return; }
    setConfirm({ panes: null, label: open > 1 ? `End ${open} sessions` : 'End session',
      message: `End ${open > 1 ? `all ${open} sessions` : 'the session'} on ${active.info?.host || serverTitle} and close? Programs still running in them are stopped (nohup jobs keep going).` });
  };
  const confirmNow = () => {
    const { panes } = confirm;
    setConfirm(null);
    if (panes) { closePanes(panes, { force: true }); return; }
    allPanes.forEach(({ pane }) => { if (paneState[pane.id]?.status === 'open') audit('closed a shell'); });
    endAll();
  };
  const keepFor = active.info?.keep;
  const keepText = keepFor ? (keepFor >= 3600 ? `${Math.round(keepFor / 360) / 10} h` : `${Math.round(keepFor / 60)} min`) : '';

  const chip = 'inline-flex items-center justify-center gap-1.5 h-8 px-2.5 rounded-md font-johnson-text text-xs text-term-text bg-term-fg/5 border border-term-fg/10 hover:bg-term-fg/10 disabled:opacity-40 disabled:cursor-not-allowed focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-jj-red';
  const iconBtn = 'shrink-0 w-8 h-8 flex items-center justify-center rounded-md text-term-muted hover:text-term-strong hover:bg-term-fg/10 disabled:opacity-40 disabled:hover:bg-transparent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-jj-red';
  const statusText = connected ? 'Live' : status === 'connecting' ? 'Connecting…' : active.reason || 'Disconnected';
  const statusColor = connected ? 'rgb(var(--t-ok))' : status === 'connecting' ? 'rgb(var(--t-warn))' : 'rgb(var(--t-bad))';
  const mod = isMac ? '⌘' : 'Ctrl';
  const results = active.results;
  const full = paneCount >= MAX_PANES;

  const paletteList = (
    <nav aria-label="Command palette" className="flex-1 overflow-y-auto terminal-scroll py-2">
      <p className="px-4 pb-2 font-johnson-text text-[11px] leading-4 text-term-muted">
        Picks are typed at the prompt; press Enter to run. Pipe any log through <code className="font-mono text-term-muted">colorlog</code> to colour it.
      </p>
      {palette.map((cat) => (
        <div key={cat.id}>
          <button type="button" onClick={() => setOpenCat(shownCat === cat.id ? null : cat.id)} aria-expanded={shownCat === cat.id}
            className="w-full flex items-center justify-between px-4 h-9 font-johnson-text text-xs font-semibold text-term-muted hover:text-term-strong focus-visible:outline-none focus-visible:bg-term-fg/5">
            {cat.label}
            <Icon name="chevronRight" className={cx('w-3 h-3 transition-transform', shownCat === cat.id && 'rotate-90')} />
          </button>
          {shownCat === cat.id && cat.cmds.map(([label, cmd]) => (
            <button key={label} type="button" title={cmd} disabled={!connected} onClick={() => insert(cmd)}
              className="w-full flex flex-col items-start px-5 py-1.5 text-left hover:bg-term-fg/5 disabled:opacity-40 disabled:cursor-not-allowed focus-visible:outline-none focus-visible:bg-term-fg/10">
              <span className="font-johnson-text text-xs text-term-text">{label}</span>
              <span className="font-mono text-[10px] text-term-muted truncate max-w-full">{cmd}</span>
            </button>
          ))}
        </div>
      ))}
    </nav>
  );

  const menuItem = 'w-full flex items-center justify-between gap-4 px-3 h-9 rounded-md text-left font-johnson-text text-xs text-term-text hover:bg-term-fg/10 focus-visible:outline-none focus-visible:bg-term-fg/10 disabled:opacity-40 disabled:hover:bg-transparent';
  const toggle = (on) => (
    <span className={cx('relative inline-flex h-4 w-7 flex-shrink-0 rounded-full transition-colors', on ? 'bg-term-ok' : 'bg-term-fg/20')}>
      <span className={cx('absolute top-0.5 left-0.5 h-3 w-3 rounded-full bg-white transition-transform', on && 'translate-x-3')} />
    </span>
  );
  const menuTab = tabMenu && tabs.find((t) => t.id === tabMenu.id);
  const menuTabPanes = menuTab ? panesOf(menuTab.root).length : 0;

  return createPortal(
    // No blur and no shadow around it: either one is redrawn with every key typed.
    <div className={cx('term-ui fixed inset-0 z-[75] flex sm:p-3 animate-fade-in', theme === 'light' ? 'bg-slate-900/40' : 'bg-black/70')} data-theme={theme}>
      <div ref={dialogRef} tabIndex={-1} role="dialog" aria-modal="true" aria-label={`Terminal on ${serverTitle}`}
        className="relative flex flex-col w-full h-full bg-term-bg text-term-text sm:rounded-2xl overflow-hidden border border-term-fg/10 animate-dialog-in outline-none pt-[env(safe-area-inset-top)] pb-[env(safe-area-inset-bottom)]">
        <header className={cx('flex items-center gap-1.5 sm:gap-2 h-12 px-2 sm:px-3 border-b border-term-fg/10 flex-shrink-0 transition-colors duration-300', ringing ? 'bg-term-warn/20' : 'bg-term-surface')}>
          <button type="button" onClick={() => setPaletteOpen((v) => !v)} className={cx(chip, 'shrink-0', paletteOpen && 'bg-term-fg/15')} aria-expanded={paletteOpen}
            aria-label="Command list" title="Command list">
            <Icon name="menu" className="w-3.5 h-3.5" /><span className="hidden lg:inline">Commands</span>
          </button>

          <div className="min-w-0 flex-1 flex items-end self-stretch">
            <div role="tablist" aria-label="Terminal tabs" className="min-w-0 flex items-end gap-0.5 h-full overflow-x-auto scroll-none">
              {tabs.map((tab, i) => {
                const on = tab.id === activeId;
                const panes = panesOf(tab.root);
                const st = paneState[tab.focus] || {};
                const label = tab.name || paneLabel(st);
                const busy = panes.some((p) => paneState[p.id]?.busy);
                const unread = !on && panes.some((p) => paneState[p.id]?.unread);
                const dot = st.status === 'open' ? (busy ? 'rgb(var(--t-busy))' : 'rgb(var(--t-ok))') : st.status === 'connecting' || !st.status ? 'rgb(var(--t-warn))' : 'rgb(var(--t-bad))';
                return (
                  <div key={tab.id} draggable={renaming !== tab.id}
                    onDragStart={(e) => { setDragging(tab.id); e.dataTransfer.effectAllowed = 'move'; e.dataTransfer.setData('text/plain', tab.id); }}
                    onDragOver={(e) => { if (dragging) { e.preventDefault(); e.dataTransfer.dropEffect = 'move'; } }}
                    onDrop={(e) => { e.preventDefault(); if (dragging) moveTab(dragging, tab.id); setDragging(null); }}
                    onDragEnd={() => setDragging(null)}
                    className={cx('group relative flex items-center shrink-0 h-9 mt-auto rounded-t-lg border border-b-0 transition-colors',
                      on ? 'bg-term-bg border-term-fg/10 text-term-strong' : 'border-transparent text-term-muted hover:bg-term-fg/5 hover:text-term-text',
                      dragging === tab.id && 'opacity-50')}>
                    {on && <span className={cx('absolute inset-x-2 top-0 h-0.5 rounded-full', tab.broadcast ? 'bg-term-warn' : 'bg-term-accent')} aria-hidden="true" />}
                    {renaming === tab.id ? (
                      <input autoFocus defaultValue={tab.name || label} aria-label="Tab name" maxLength={60}
                        onFocus={(e) => e.currentTarget.select()}
                        onBlur={(e) => rename(tab.id, e.currentTarget.value)}
                        onKeyDown={(e) => {
                          e.stopPropagation();
                          if (e.key === 'Enter') rename(tab.id, e.currentTarget.value);
                          if (e.key === 'Escape') { setRenaming(null); apis.current[tab.focus]?.focus(); }
                        }}
                        className="w-40 mx-2 px-1.5 h-6 rounded bg-term-bg border border-term-accent outline-none font-mono text-xs text-term-strong" />
                    ) : (
                      <button type="button" role="tab" id={`terminal-tab-${tab.id}`} aria-selected={on}
                        tabIndex={on ? 0 : -1} ref={(el) => { tabRefs.current[tab.id] = el; }}
                        title={[st.cwd || label, st.title && st.title !== label ? st.title : '', panes.length > 1 ? `${panes.length} panes` : '', tab.broadcast ? 'broadcasting input' : '', i < 9 ? `Alt+${i + 1}` : ''].filter(Boolean).join('\n')}
                        onClick={() => activate(tab.id)}
                        onDoubleClick={() => setRenaming(tab.id)}
                        onAuxClick={(e) => { if (e.button === 1) { e.preventDefault(); closeTabs([tab.id]); } }}
                        onMouseDown={(e) => { if (e.button === 1) e.preventDefault(); }}
                        onContextMenu={(e) => { e.preventDefault(); setTabMenu({ id: tab.id, x: e.clientX, y: e.clientY }); }}
                        onKeyDown={(e) => onTabKeyDown(e, tab.id)}
                        className="flex items-center gap-2 h-full pl-3 pr-1 max-w-[13rem] sm:max-w-[15rem] font-mono text-xs focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-jj-red rounded-t-lg">
                        <span className="relative flex-shrink-0 w-1.5 h-1.5" aria-hidden="true">
                          <span className="absolute inset-0 rounded-full" style={{ background: dot }} />
                        </span>
                        {/* Long paths clip at the start so the current folder stays in view. */}
                        <span className="truncate" dir="rtl"><bdi dir="ltr">{label}</bdi></span>
                        {panes.length > 1 && <span className="flex-shrink-0 px-1 rounded bg-term-fg/10 text-[10px] text-term-muted tabular-nums" aria-label={`${panes.length} panes`}>{panes.length}</span>}
                        {unread && <span className="flex-shrink-0 w-1.5 h-1.5 rounded-full bg-term-busy" aria-label="new output" />}
                      </button>
                    )}
                    {renaming !== tab.id && (
                      <button type="button" tabIndex={-1} onClick={() => closeTabs([tab.id])} aria-label={`Close ${label}`} title="Close tab"
                        className={cx('w-6 h-6 mr-1 flex-shrink-0 flex items-center justify-center rounded text-term-muted hover:text-term-strong hover:bg-term-fg/10',
                          on ? 'opacity-100' : 'opacity-0 group-hover:opacity-100 focus:opacity-100', touch && 'opacity-100')}>
                        <Icon name="close" className="w-2.5 h-2.5" />
                      </button>
                    )}
                  </div>
                );
              })}
            </div>
            <button type="button" onClick={() => openTab()} disabled={full} aria-label="New tab" title="New tab (Alt+Shift+T)" className={cx(iconBtn, 'self-center ml-1')}>
              <Icon name="add" className="w-3.5 h-3.5" />
            </button>
            <button type="button" onClick={() => split(activeId, 'row')} disabled={full} aria-label="Split right" title="Split right (Alt+Shift++)" className={cx(iconBtn, 'self-center hidden sm:flex')}>
              <SplitIcon dir="row" />
            </button>
            <button type="button" onClick={() => split(activeId, 'col')} disabled={full} aria-label="Split down" title="Split down (Alt+Shift+-)" className={cx(iconBtn, 'self-center hidden sm:flex')}>
              <SplitIcon dir="col" />
            </button>
          </div>

          {activeTab.broadcast && (
            <button type="button" onClick={() => toggleBroadcast(activeId)} title="Typing goes to every pane in this tab: click to stop"
              className="shrink-0 h-6 px-2 rounded-full border border-term-warn/60 bg-term-warn/15 font-johnson-text text-[10px] font-semibold tracking-[0.12em] text-term-warn hover:bg-term-warn/25">BROADCAST</button>
          )}
          {activeTab.zoom && (
            <button type="button" onClick={() => toggleZoom(activeId)} title="One pane fills the tab: click to show all (Alt+Shift+Z)"
              className="shrink-0 h-6 px-2 rounded-full border border-term-accent/60 bg-term-accent/15 font-johnson-text text-[10px] font-semibold tracking-[0.12em] text-term-busy hover:bg-term-accent/25">ZOOMED</button>
          )}
          <span className="hidden xl:inline shrink-0 px-1.5 rounded bg-term-fg/5 border border-term-fg/10 font-johnson-text text-[11px] text-term-muted">{serverTitle}</span>
          {notice && <span className="hidden sm:inline shrink-0 font-johnson-text text-xs text-term-muted animate-fade-in" role="status">{notice}</span>}
          {(status === 'closed' || status === 'exited') && (
            <button type="button" className={cx(chip, 'shrink-0 text-white bg-term-ok border-term-ok hover:brightness-110')} onClick={() => api()?.restart()}>
              {status === 'exited' ? 'New session' : 'Reconnect'}
            </button>
          )}
          <button type="button" className={cx(chip, 'shrink-0 px-2')} onClick={cycleTheme}
            aria-label={`Colours: ${THEME_LABELS[prefs.theme]}`} title={`Colours: ${THEME_LABELS[prefs.theme]} (click to change)`}>
            <ThemeIcon mode={prefs.theme} />
          </button>
          <div className="hidden md:flex shrink-0">
            <button type="button" className={cx(chip, 'rounded-r-none')} onClick={() => zoomText(-1)} disabled={prefs.fontSize <= FONT_MIN} aria-label="Smaller text" title="Smaller text">A−</button>
            <button type="button" className={cx(chip, 'rounded-l-none border-l-0')} onClick={() => zoomText(1)} disabled={prefs.fontSize >= FONT_MAX} aria-label="Larger text" title="Larger text">A+</button>
          </div>
          <button type="button" className={cx(chip, 'shrink-0 px-2', searching && 'bg-term-fg/15')} onClick={() => (searching ? closeSearch() : setSearching(true))}
            aria-pressed={searching} aria-label="Search output" title={`Search output (${mod}+Shift+F)`}>
            <Icon name="search" className="w-3.5 h-3.5" />
          </button>
          {/* Escape closes the menu whether the keyboard is on the button or in the menu. */}
          <div className="relative shrink-0" onKeyDown={(e) => { if (e.key === 'Escape' && menuOpen) { e.stopPropagation(); setMenuOpen(false); } }}>
            <button type="button" className={cx(chip, 'px-2', menuOpen && 'bg-term-fg/15')} onClick={() => setMenuOpen((v) => !v)}
              aria-haspopup="menu" aria-expanded={menuOpen} aria-label="Terminal options" title="Options">
              <Icon name="gear" className="w-3.5 h-3.5" />
            </button>
            {menuOpen && (
              <>
                <div className="fixed inset-0 z-20" onClick={() => setMenuOpen(false)} aria-hidden="true" />
                <div role="menu" className="absolute right-0 top-10 z-30 w-[min(18rem,calc(100vw-1rem))] max-h-[calc(100dvh-5rem)] overflow-y-auto terminal-scroll p-1.5 rounded-xl border border-term-fg/10 bg-term-raised animate-fade-in">
                  <div className="md:hidden flex items-center justify-between px-3 h-9 font-johnson-text text-xs text-term-text">
                    Text size
                    <span className="flex">
                      <button type="button" className={cx(chip, 'h-7 rounded-r-none')} onClick={() => zoomText(-1)} disabled={prefs.fontSize <= FONT_MIN} aria-label="Smaller text">A−</button>
                      <button type="button" className={cx(chip, 'h-7 rounded-l-none border-l-0')} onClick={() => zoomText(1)} disabled={prefs.fontSize >= FONT_MAX} aria-label="Larger text">A+</button>
                    </span>
                  </div>
                  <div className="flex items-center justify-between gap-3 px-3 h-10 font-johnson-text text-xs text-term-text">
                    Colours
                    <span role="radiogroup" aria-label="Colours" className="flex p-0.5 rounded-lg bg-term-fg/5 border border-term-fg/10">
                      {Object.entries(THEME_LABELS).map(([k, label]) => (
                        <button key={k} type="button" role="radio" aria-checked={prefs.theme === k} onClick={() => setPrefs((p) => ({ ...p, theme: k }))}
                          className={cx('h-6 px-2 rounded-md text-[11px] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-term-accent',
                            prefs.theme === k ? 'bg-term-raised text-term-strong shadow-sm' : 'text-term-muted hover:text-term-text')}>{label}</button>
                      ))}
                    </span>
                  </div>
                  <button type="button" role="menuitemcheckbox" aria-checked={prefs.copyOnSelect} className={menuItem}
                    onClick={() => setPrefs((p) => ({ ...p, copyOnSelect: !p.copyOnSelect }))}>Copy on select{toggle(prefs.copyOnSelect)}</button>
                  <button type="button" role="menuitemcheckbox" aria-checked={prefs.rightClickPaste} className={menuItem}
                    onClick={() => setPrefs((p) => ({ ...p, rightClickPaste: !p.rightClickPaste }))}>Right-click pastes{toggle(prefs.rightClickPaste)}</button>
                  <div className="my-1 h-px bg-term-fg/10" />
                  <button type="button" role="menuitem" className={menuItem} onClick={() => { setMenuOpen(false); openTab(); }} disabled={full}>
                    New tab<span className="text-term-muted">Alt+Shift+T</span>
                  </button>
                  <button type="button" role="menuitem" className={menuItem} onClick={() => { setMenuOpen(false); duplicateTab(activeId); }} disabled={full}>
                    Duplicate tab<span className="text-term-muted">Alt+Shift+D</span>
                  </button>
                  <button type="button" role="menuitem" className={menuItem} onClick={() => { setMenuOpen(false); split(activeId, 'row'); }} disabled={full}>
                    Split right<span className="text-term-muted">Alt+Shift++</span>
                  </button>
                  <button type="button" role="menuitem" className={menuItem} onClick={() => { setMenuOpen(false); split(activeId, 'col'); }} disabled={full}>
                    Split down<span className="text-term-muted">Alt+Shift+-</span>
                  </button>
                  <button type="button" role="menuitemcheckbox" aria-checked={activeTab.zoom} className={menuItem} disabled={activePanes < 2}
                    onClick={() => { setMenuOpen(false); toggleZoom(activeId); }}>Zoom pane<span className="text-term-muted">Alt+Shift+Z</span></button>
                  <button type="button" role="menuitemcheckbox" aria-checked={activeTab.broadcast} className={menuItem} disabled={activePanes < 2 && !activeTab.broadcast}
                    onClick={() => toggleBroadcast(activeId)}>Type into all panes{toggle(activeTab.broadcast)}</button>
                  <button type="button" role="menuitem" className={menuItem} onClick={() => { setMenuOpen(false); closePanes([activePaneId], { label: activePanes > 1 ? 'Close pane' : 'Close tab' }); }}>
                    {activePanes > 1 ? 'Close pane' : 'Close tab'}<span className="text-term-muted">Alt+Shift+W</span>
                  </button>
                  <div className="my-1 h-px bg-term-fg/10" />
                  <button type="button" role="menuitem" className={menuItem} onClick={() => { setMenuOpen(false); api()?.paste(); }} disabled={!connected}>
                    Paste<span className="text-term-muted">{mod}+Shift+V</span>
                  </button>
                  <button type="button" role="menuitem" className={menuItem} onClick={() => { setMenuOpen(false); api()?.selectAll(); }}>
                    Select all<span className="text-term-muted">{mod}+Shift+A</span>
                  </button>
                  <button type="button" role="menuitem" className={menuItem} onClick={saveTranscript}>Save transcript</button>
                  <button type="button" role="menuitem" className={menuItem} onClick={() => { setMenuOpen(false); api()?.clear(); }}>Clear screen and scrollback</button>
                  <button type="button" role="menuitem" className={menuItem} onClick={() => { setMenuOpen(false); api()?.restart(); }}>
                    {connected ? 'Restart session' : 'Reconnect'}
                  </button>
                  <button type="button" role="menuitem" className={cx(menuItem, 'text-term-bad')} onClick={() => { setMenuOpen(false); requestEndAll(); }}>
                    End all sessions and close
                  </button>
                  <p className="px-3 py-1.5 font-johnson-text text-[11px] leading-4 text-term-muted">
                    Closing the window keeps every shell running{keepText ? ` for ${keepText}` : ''}: open it again, even after a reload, and you are back where you were.
                    Typing exit ends a shell for good.
                  </p>
                  <div className="my-1 h-px bg-term-fg/10" />
                  <p className="px-3 py-1.5 font-johnson-text text-[11px] leading-4 text-term-muted">
                    Tabs: Alt+Shift+T new · Alt+Shift+D duplicate · Alt+Shift+←/→ switch · Alt+1…9 go to · right-click a tab for more · drag to reorder · double-click to rename.
                  </p>
                  <p className="px-3 pb-1.5 font-johnson-text text-[11px] leading-4 text-term-muted">
                    Panes: Alt+Shift++ split right · Alt+Shift+- split down · Alt+arrows move between panes · drag a divider to resize (double-click resets) ·
                    Alt+Shift+Z zoom · Alt+Shift+W close.
                  </p>
                  <p className="px-3 pb-1.5 font-johnson-text text-[11px] leading-4 text-term-muted">
                    At the prompt: Shift+arrows, Shift+Home/End and {mod}+A select the command; typing or Backspace replaces it; {mod}+X cuts.
                    Home and End move. Select with the mouse to copy · right-click pastes · {mod}+C with a selection copies, without one interrupts ·
                    {mod}+Shift+A selects everything · {mod}+Shift+F search
                  </p>
                </div>
              </>
            )}
          </div>
          <button type="button" onClick={keepAndClose} aria-label="Close terminal"
            title={`Close (the shells keep running${keepText ? ` for ${keepText}` : ''}; open again to pick them up)`}
            className="w-8 h-8 flex-shrink-0 flex items-center justify-center rounded-md text-term-text hover:bg-term-fg/10 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-jj-red">
            <Icon name="close" className="w-3.5 h-3.5" />
          </button>
        </header>

        {confirm && (
          <div role="alertdialog" aria-label={confirm.label} className="flex flex-wrap items-center gap-2 px-3 py-2 border-b border-term-bad/30 bg-term-bad/10 animate-fade-in"
            onKeyDown={(e) => { if (e.key === 'Escape') { e.stopPropagation(); setConfirm(null); api()?.focus(); } }}>
            <p className="flex-1 min-w-[12rem] font-johnson-text text-xs text-term-bad">{confirm.message}</p>
            <button type="button" autoFocus className={cx(chip, 'text-white bg-term-bad border-term-bad hover:brightness-110')} onClick={confirmNow}>{confirm.label}</button>
            <button type="button" className={chip} onClick={() => { setConfirm(null); api()?.focus(); }}>Cancel</button>
          </div>
        )}

        {searching && (
          <div className="flex items-center gap-2 px-3 h-11 border-b border-term-fg/10 bg-term-fg/5 flex-shrink-0">
            <Icon name="search" className="w-3.5 h-3.5 text-term-muted flex-shrink-0" />
            <input ref={searchInput} value={query} onChange={(e) => setQuery(e.target.value)} placeholder="Search output" aria-label="Search output"
              onKeyDown={(e) => {
                if (e.key === 'Enter') { e.preventDefault(); find(e.shiftKey ? 'prev' : 'next'); }
                if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); closeSearch(); }
              }}
              className="flex-1 min-w-0 bg-transparent outline-none font-mono text-xs text-term-strong placeholder:text-term-muted" />
            {query && (
              <span className="shrink-0 font-johnson-text text-xs text-term-muted tabular-nums" aria-live="polite">
                {!results ? '' : results.count ? `${results.index + 1} of ${results.count}${results.count >= 1000 ? '+' : ''}` : 'No matches'}
              </span>
            )}
            <button type="button" className={cx(chip, 'h-7 px-2', caseSensitive && 'bg-term-fg/15 text-term-strong')} onClick={() => setCaseSensitive((v) => !v)}
              aria-pressed={caseSensitive} title="Match case">Aa</button>
            <button type="button" className={cx(chip, 'h-7 px-2')} onClick={() => find('prev')} disabled={!query} aria-label="Previous match" title="Previous (Shift+Enter)">
              <Icon name="chevronDown" className="w-3 h-3 rotate-180" />
            </button>
            <button type="button" className={cx(chip, 'h-7 px-2')} onClick={() => find('next')} disabled={!query} aria-label="Next match" title="Next (Enter)">
              <Icon name="chevronDown" className="w-3 h-3" />
            </button>
            <button type="button" className={cx(chip, 'h-7 px-2')} onClick={closeSearch} aria-label="Close search"><Icon name="close" className="w-3 h-3" /></button>
          </div>
        )}

        <div className="relative flex flex-1 min-h-0">
          {paletteOpen && (
            <aside className="absolute xl:static inset-y-0 left-0 z-10 w-[min(18rem,85vw)] xl:w-64 flex-shrink-0 flex flex-col border-r border-term-fg/10 bg-term-surface xl:bg-transparent  animate-fade-in">
              {paletteList}
            </aside>
          )}
          <div ref={areaRef} role="tabpanel" aria-labelledby={`terminal-tab-${activeTab.id}`} className="relative flex-1 min-w-0 min-h-0 bg-term-bg"
            onPointerDown={() => { if (paletteOpen && window.innerWidth < 1280) setPaletteOpen(false); }}>
            {restoring && (
              <div className="absolute inset-0 flex items-center justify-center" role="status">
                <span className="flex items-center gap-2.5 font-mono text-xs text-term-muted animate-fade-in">
                  <span className="w-3.5 h-3.5 rounded-full border-2 border-term-accent border-t-transparent animate-spin" aria-hidden="true" />
                  Looking for your sessions on {serverTitle}…
                </span>
              </div>
            )}
            {allPanes.map(({ pane, tab }) => {
              const visibleTab = tab.id === activeId;
              const focusedInTab = tab.focus === pane.id;
              const shown = visibleTab && (!tab.zoom || focusedInTab);
              const rect = tab.zoom && focusedInTab ? FULL : paneStyle((visibleTab ? activeLayout : layoutOf(tab.root)).panes[pane.id]);
              return (
                <ShellPane key={pane.id} pane={pane} visible={shown} focused={visibleTab && focusedInTab} rect={rect}
                  framed={tab.root.type === 'split' && !tab.zoom} broadcasting={tab.broadcast}
                  manageUrl={manageUrl} fontSize={prefs.fontSize} theme={theme} prefsRef={prefsRef} onSession={onSession}
                  onState={onState} onApi={onApi} onShortcut={onShortcut} onFocusPane={onFocusPane} onInput={onInput} onExit={onExit} flash={flash} audit={audit} />
              );
            })}
            {!activeTab.zoom && activeLayout.dividers.map((d) => (
              <div key={d.path || 'root'} role="separator" tabIndex={0}
                aria-orientation={d.dir === 'row' ? 'vertical' : 'horizontal'} aria-valuemin={10} aria-valuemax={90} aria-valuenow={Math.round(d.ratio * 100)}
                aria-label={d.dir === 'row' ? 'Resize the panes side by side' : 'Resize the stacked panes'}
                title="Drag to resize · double-click to make equal"
                onPointerDown={(e) => startResize(e, d)} onDoubleClick={() => setRatio(d.path, 0.5)} onKeyDown={(e) => onDividerKey(e, d)}
                style={d.dir === 'row'
                  ? { left: `calc(${d.at}% - 4px)`, top: `${d.rect.y}%`, width: 8, height: `${d.rect.h}%` }
                  : { top: `calc(${d.at}% - 4px)`, left: `${d.rect.x}%`, height: 8, width: `${d.rect.w}%` }}
                className={cx('group absolute z-[2] flex items-center justify-center touch-none focus-visible:outline-none',
                  d.dir === 'row' ? 'cursor-col-resize' : 'cursor-row-resize')}>
                <span className={cx('rounded-full transition-colors group-hover:bg-term-accent group-focus-visible:bg-term-accent group-active:bg-term-accent',
                  d.dir === 'row' ? 'w-px h-full' : 'h-px w-full', resizing ? 'bg-term-accent' : 'bg-term-fg/10')} />
              </div>
            ))}
            {/* While a divider is dragged, nothing underneath grabs the pointer (xterm would start a selection). */}
            {resizing && <div className={cx('absolute inset-0 z-[1]', resizing === 'row' ? 'cursor-col-resize' : 'cursor-row-resize')} />}
          </div>
        </div>

        <footer className="flex items-center gap-3 h-7 px-3 border-t border-term-fg/10 bg-term-surface font-mono text-[11px] text-term-muted flex-shrink-0 overflow-hidden whitespace-nowrap"
          aria-label="Session">
          <span className="flex items-center gap-1.5 shrink-0" style={{ color: statusColor }} role="status" title={statusText}>
            <Dot color={statusColor} pulse={status === 'connecting'} className="w-1.5 h-1.5" />{restoring ? 'Restoring…' : statusText}
          </span>
          {connected && active.latency != null && (
            <span className="shrink-0 tabular-nums" title="Round trip to the server: how long a key takes to echo"
              style={{ color: active.latency < 60 ? 'rgb(var(--t-ok))' : active.latency < 200 ? 'rgb(var(--t-warn))' : 'rgb(var(--t-bad))' }}>
              {active.latency} ms
            </span>
          )}
          {connected && active.resumed && <span className="shrink-0 px-1.5 rounded bg-term-accent/15 text-term-accent" title="The same shell as before: nothing was lost">resumed</span>}
          {active.info && <span className="hidden sm:inline shrink-0">{active.info.user}@{active.info.host}</span>}
          {active.cwd && <span className="min-w-0 truncate text-term-text" dir="rtl" title={active.cwd}><bdi dir="ltr">{active.cwd}</bdi></span>}
          <span className="ml-auto" />
          {active.size && <span className="hidden sm:inline shrink-0 tabular-nums">{active.size}</span>}
          {active.info?.shell && <span className="hidden md:inline shrink-0">{active.info.shell.split('/').pop()}</span>}
          {keepText && <span className="hidden lg:inline shrink-0" title="Closing the window leaves the shells running for this long">kept {keepText} on close</span>}
        </footer>

        {touch && (
          <div className="flex gap-1 px-2 py-1.5 overflow-x-auto scroll-none border-t border-term-fg/10 bg-term-surface flex-shrink-0" aria-label="Extra keys">
            {MOBILE_KEYS.map((k) => (
              <button key={k.label} type="button" disabled={!connected} onPointerDown={(e) => e.preventDefault()} onClick={() => api()?.pressKey(k)}
                aria-pressed={k.ctrl ? !!active.ctrl : undefined}
                className={cx('min-w-[2.75rem] h-9 px-2.5 rounded-md font-mono text-sm text-term-text bg-term-fg/5 border border-term-fg/10 active:bg-term-fg/20 disabled:opacity-40',
                  k.ctrl && active.ctrl && 'bg-term-accent border-term-accent text-white')}>
                {k.label}
              </button>
            ))}
          </div>
        )}

        {menuTab && (
          <>
            <div className="fixed inset-0 z-[90]" onMouseDown={() => setTabMenu(null)} onContextMenu={(e) => { e.preventDefault(); setTabMenu(null); }} aria-hidden="true" />
            <TabMenu x={tabMenu.x} y={tabMenu.y} onClose={() => { setTabMenu(null); tabRefs.current[menuTab.id]?.focus(); }}
              items={[
                { label: 'Duplicate tab', hint: 'Alt+Shift+D', disabled: full, run: () => duplicateTab(menuTab.id) },
                { label: 'Split right', hint: 'Alt+Shift++', disabled: full, run: () => split(menuTab.id, 'row') },
                { label: 'Split down', hint: 'Alt+Shift+-', disabled: full, run: () => split(menuTab.id, 'col') },
                ...(menuTabPanes > 1 ? [
                  { label: menuTab.zoom ? 'Show all panes' : 'Zoom pane', hint: 'Alt+Shift+Z', run: () => { activate(menuTab.id); toggleZoom(menuTab.id); } },
                  { label: menuTab.broadcast ? 'Stop typing into all panes' : 'Type into all panes', run: () => toggleBroadcast(menuTab.id) },
                ] : []),
                null,
                { label: 'New tab', hint: 'Alt+Shift+T', disabled: full, run: () => openTab('', menuTab.id) },
                { label: 'Rename tab', hint: 'F2', run: () => setRenaming(menuTab.id) },
                ...(menuTab.name ? [{ label: 'Reset tab name', run: () => rename(menuTab.id, '') }] : []),
                { label: paneState[menuTab.focus]?.status === 'open' ? 'Restart session' : 'Reconnect', run: () => { activate(menuTab.id); apis.current[menuTab.focus]?.restart(); } },
                null,
                { label: 'Close tab', hint: menuTabPanes > 1 ? '' : 'Alt+Shift+W', run: () => closeTabs([menuTab.id]) },
                { label: 'Close other tabs', disabled: tabs.length < 2, run: () => closeTabs(otherTabs(menuTab.id)) },
                { label: 'Close tabs to the right', disabled: !tabsRightOf(menuTab.id).length, run: () => closeTabs(tabsRightOf(menuTab.id)) },
              ]} />
          </>
        )}
      </div>
    </div>,
    document.body,
  );
}

/** Right-click menu for a tab, kept inside the viewport and driven by the keyboard too. */
function TabMenu({ x, y, items, onClose }) {
  const ref = useRef(null);
  const [pos, setPos] = useState({ left: x, top: y });
  useLayoutEffect(() => {
    const el = ref.current;
    if (!el) return;
    const { width, height } = el.getBoundingClientRect();
    setPos({ left: Math.max(4, Math.min(x, window.innerWidth - width - 4)), top: Math.max(4, Math.min(y, window.innerHeight - height - 4)) });
    el.querySelector('[role="menuitem"]:not(:disabled)')?.focus();
  }, [x, y]);
  const onKeyDown = (e) => {
    const list = [...ref.current.querySelectorAll('[role="menuitem"]:not(:disabled)')];
    const at = list.indexOf(document.activeElement);
    if (e.key === 'Escape' || e.key === 'Tab') { e.preventDefault(); e.stopPropagation(); onClose(); }
    else if (e.key === 'ArrowDown') { e.preventDefault(); list[(at + 1) % list.length]?.focus(); }
    else if (e.key === 'ArrowUp') { e.preventDefault(); list[(at - 1 + list.length) % list.length]?.focus(); }
    else if (e.key === 'Home') { e.preventDefault(); list[0]?.focus(); }
    else if (e.key === 'End') { e.preventDefault(); list[list.length - 1]?.focus(); }
  };
  return (
    <div ref={ref} role="menu" aria-label="Tab actions" onKeyDown={onKeyDown} style={pos}
      className="fixed z-[91] w-60 p-1.5 rounded-xl border border-term-fg/10 bg-term-raised animate-pop-in">
      {items.map((item, i) => (item ? (
        <button key={item.label} type="button" role="menuitem" disabled={item.disabled}
          onClick={() => { onClose(); item.run(); }}
          className="w-full flex items-center justify-between gap-4 px-3 h-8 rounded-md text-left font-johnson-text text-xs text-term-text hover:bg-term-fg/10 focus-visible:outline-none focus-visible:bg-term-fg/10 disabled:opacity-40 disabled:hover:bg-transparent">
          {item.label}{item.hint && <span className="text-term-muted">{item.hint}</span>}
        </button>
      ) : <div key={`sep${i}`} role="separator" className="my-1 h-px bg-term-fg/10" />))}
    </div>
  );
}
