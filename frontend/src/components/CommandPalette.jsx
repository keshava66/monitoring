import React, { useEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { useNavigate } from 'react-router-dom';
import { useAuth } from '../context/AuthContext';
import { useRBAC } from '../context/RBACContext';
import { SEARCH_KEYS, useShell } from '../context/ShellContext';
import { apiJson } from '../utils/apiClient';
import { saveReducedMotion, useReducedMotion } from '../utils/motion';
import { AGENT_STATE, MANAGE_SERVERS, PIPELINES, PIPELINE_VIEW_PERMISSIONS, SUBPAGES, allowedTools } from '../navigation';
import { Dot, Icon, cx, useDialogBehaviour } from './ui';

/** Every word typed has to appear somewhere; a match at the start of the name comes first. */
const rank = (item, words) => {
  const name = item.label.toLowerCase();
  const all = `${name} ${item.hint || ''} ${item.words || ''}`.toLowerCase();
  if (!words.every((w) => all.includes(w))) return -1;
  return (name.startsWith(words[0]) ? 4 : 0) + (words.every((w) => name.includes(w)) ? 2 : 0) + (item.top ? 1 : 0);
};

function Palette({ onClose }) {
  const navigate = useNavigate();
  const { logout } = useAuth();
  const { hasPermission, hasAnyPermission } = useRBAC();
  const { toggleSidebar, collapsed } = useShell();
  const reduceMotion = useReducedMotion();
  const box = useRef(null);
  const list = useRef(null);
  const [query, setQuery] = useState('');
  const [at, setAt] = useState(0);
  const [agents, setAgents] = useState([]);
  useDialogBehaviour(true, onClose, box);

  const seesPipelines = hasAnyPermission(PIPELINE_VIEW_PERMISSIONS);
  useEffect(() => {
    if (!seesPipelines) return undefined;
    const ctrl = new AbortController();
    apiJson('/api/agents/status', { signal: ctrl.signal, timeoutMs: 12_000 }).then((d) => setAgents(d.agents)).catch(() => { /* the pages themselves are still listed */ });
    return () => ctrl.abort();
  }, [seesPipelines]);

  const items = useMemo(() => {
    const go = (to) => () => navigate(to);
    return [
      ...allowedTools(hasPermission, hasAnyPermission).map((t) => ({ id: t.path, label: t.label, hint: t.description, icon: t.icon, color: t.color, top: true, run: go(t.path) })),
      ...agents.map((a) => {
        const p = PIPELINES.find((x) => x.id === a.id);
        return p && { id: `agent:${a.id}`, label: a.name || `${p.product.toUpperCase()} ${p.label}`, hint: `Pipeline · ${p.product.toUpperCase()} ${p.label}`, words: 'extraction agent', icon: 'link', color: '#ff6017',
          state: AGENT_STATE[a.state], run: go(`/extraction-pipelines?tab=${a.id}`) };
      }).filter(Boolean),
      ...MANAGE_SERVERS.filter((s) => hasPermission(s.permission)).map((s) => ({ id: `server:${s.id}`, label: `${s.label} server`, hint: `Server Manager · ${s.alias}`, words: 'services restart logs', icon: 'server', color: '#8c3bbb', run: go(`/server-manager?server=${s.id}`) })),
      ...SUBPAGES.filter((s) => hasPermission(s.permission)).map((s) => ({ ...s, id: s.to, run: go(s.to) })),
      { id: 'motion', label: reduceMotion ? 'Turn animations back on' : 'Reduce motion', hint: 'Preference', icon: 'slow', words: 'animation accessibility', run: () => saveReducedMotion(!reduceMotion) },
      { id: 'sidebar', label: collapsed ? 'Expand the sidebar' : 'Collapse the sidebar', hint: 'Preference · press [ anywhere', icon: 'menu', run: toggleSidebar },
      { id: 'logout', label: 'Sign out', hint: 'Account', icon: 'logout', words: 'log out exit', run: () => logout() },
    ];
  }, [navigate, logout, hasPermission, hasAnyPermission, agents, reduceMotion, collapsed, toggleSidebar]);

  const shown = useMemo(() => {
    const words = query.toLowerCase().split(/\s+/).filter(Boolean);
    if (!words.length) return items.filter((i) => i.top || i.id.startsWith('agent:') || i.id.startsWith('server:'));
    return items.map((item) => [rank(item, words), item]).filter(([r]) => r >= 0).sort((a, b) => b[0] - a[0]).map(([, item]) => item);
  }, [items, query]);
  const current = Math.min(at, shown.length - 1);

  useEffect(() => { list.current?.querySelector('[aria-selected="true"]')?.scrollIntoView({ block: 'nearest' }); }, [current]);

  const pick = (item) => { if (item) { onClose(); item.run(); } };
  const onKeyDown = (e) => {
    const moves = { ArrowDown: 1, ArrowUp: -1 };
    if (moves[e.key] && shown.length) { e.preventDefault(); setAt((current + moves[e.key] + shown.length) % shown.length); }
    if (e.key === 'Enter') { e.preventDefault(); pick(shown[current]); }
  };

  return createPortal(
    <div className="fixed inset-0 z-[72] flex justify-center items-start p-3 sm:pt-[12vh]">
      <div className="absolute inset-0 bg-[#1f1b18]/45 animate-fade-in" onClick={onClose} aria-hidden="true" />
      <div ref={box} role="dialog" aria-modal="true" aria-label="Quick search" tabIndex={-1}
        className="relative w-full max-w-xl max-h-[min(34rem,calc(100dvh-1.5rem))] flex flex-col bg-white rounded-3xl shadow-overlay overflow-hidden animate-dialog-in outline-none">
        <div className="flex items-center gap-3 px-5 h-14 border-b border-jj-gray-02 shrink-0">
          <Icon name="search" className="w-4 h-4 text-jj-red" />
          <input data-autofocus value={query} onChange={(e) => { setQuery(e.target.value); setAt(0); }} onKeyDown={onKeyDown}
            role="combobox" aria-expanded="true" aria-controls="palette-list" aria-activedescendant={shown.length ? `palette-${current}` : undefined}
            placeholder="Go to a page, pipeline or server…" aria-label="Quick search" autoComplete="off" spellCheck={false}
            className="flex-1 min-w-0 h-full bg-transparent font-johnson-text text-[15px] text-jj-gray-08 placeholder:text-jj-gray-06 focus:outline-none" />
          <button type="button" onClick={onClose} className="kbd focus-ring">Esc</button>
        </div>
        <ul ref={list} id="palette-list" role="listbox" aria-label="Results" className="flex-1 min-h-0 overflow-y-auto scroll-thin p-2">
          {shown.length === 0 && <li className="px-3 py-8 text-center font-johnson-text text-sm text-jj-gray-06">Nothing matches “{query}”.</li>}
          {shown.map((item, i) => (
            <li key={item.id} id={`palette-${i}`} role="option" aria-selected={i === current} onPointerMove={() => setAt(i)} onClick={() => pick(item)}
              className={cx('flex items-center gap-3 px-3 py-2.5 rounded-xl cursor-pointer', i === current && 'bg-jj-gray-01')}>
              <span className="shrink-0 w-8 h-8 rounded-lg grid place-items-center" style={{ background: `${item.color || '#6e6259'}14`, color: item.color || '#6e6259' }}><Icon name={item.icon} className="w-4 h-4" /></span>
              <span className="flex-1 min-w-0">
                <span className="block font-johnson-text text-sm text-jj-gray-08 truncate">{item.label}</span>
                <span className="block font-johnson-text text-xs text-jj-gray-06 truncate">{item.hint}</span>
              </span>
              {item.state && <span className="shrink-0 flex items-center gap-1.5 font-johnson-text text-xs text-jj-gray-06"><Dot color={item.state.color} className="w-1.5 h-1.5" />{item.state.label}</span>}
            </li>
          ))}
        </ul>
        <div className="hidden sm:flex items-center gap-4 px-5 h-10 border-t border-jj-gray-02 bg-[#faf9f7] font-johnson-text text-xs text-jj-gray-06 shrink-0">
          <span>↑ ↓ to move</span><span>Enter to open</span><span className="ml-auto">{SEARCH_KEYS} or / opens this anywhere</span>
        </div>
      </div>
    </div>,
    document.body,
  );
}

export default function CommandPalette() {
  const { paletteOpen, closePalette } = useShell();
  return paletteOpen ? <Palette onClose={closePalette} /> : null;
}
