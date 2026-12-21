import React, { createContext, useCallback, useContext, useEffect, useMemo, useState } from 'react';
import { useMediaQuery } from '../components/ui';

const ShellContext = createContext(null);
const COLLAPSE_KEY = 'rdi-monitoring:sidebar-collapsed';
export const SEARCH_KEYS = /Mac|iPhone|iPad/.test(navigator.platform || navigator.userAgent) ? '⌘ K' : 'Ctrl K';
const typing = (el) => !!el?.closest?.('input, textarea, select, [contenteditable="true"], .xterm');

const readCollapsed = () => {
  try { return { 1: true, 0: false }[localStorage.getItem(COLLAPSE_KEY)] ?? null; } catch { return null; }
};

/** The frame around every page: sidebar, quick search and their shortcuts. */
export function ShellProvider({ children }) {
  const [paletteOpen, setPaletteOpen] = useState(false);
  const [navOpen, setNavOpen] = useState(false);
  // null until the person decides: small laptops start with the narrow rail, so pages get the room.
  const [choice, setChoice] = useState(readCollapsed);
  const tight = useMediaQuery('(max-width: 1279.98px)');
  const collapsed = choice ?? tight;

  const toggleSidebar = useCallback(() => {
    setChoice(!collapsed);
    try { localStorage.setItem(COLLAPSE_KEY, collapsed ? '0' : '1'); } catch { /* storage unavailable */ }
  }, [collapsed]);
  const openPalette = useCallback(() => setPaletteOpen(true), []);
  const closePalette = useCallback(() => setPaletteOpen(false), []);
  const openNav = useCallback(() => setNavOpen(true), []);
  const closeNav = useCallback(() => setNavOpen(false), []);

  useEffect(() => {
    const onKey = (e) => {
      // Dialogs, menus and the terminal keep their keys.
      if (e.defaultPrevented || document.querySelector('[aria-modal="true"]')) return;
      const search = e.key.toLowerCase() === 'k' && (e.metaKey || e.ctrlKey) && !e.shiftKey && !e.altKey;
      const plain = !e.metaKey && !e.ctrlKey && !e.altKey && !typing(document.activeElement);
      if (search || (plain && e.key === '/')) { e.preventDefault(); setPaletteOpen(true); }
      else if (plain && e.key === '[') toggleSidebar();
    };
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, [toggleSidebar]);

  const value = useMemo(() => ({ paletteOpen, openPalette, closePalette, navOpen, openNav, closeNav, collapsed, toggleSidebar }),
    [paletteOpen, openPalette, closePalette, navOpen, openNav, closeNav, collapsed, toggleSidebar]);
  return <ShellContext.Provider value={value}>{children}</ShellContext.Provider>;
}

export const useShell = () => {
  const ctx = useContext(ShellContext);
  if (!ctx) throw new Error('useShell must be used within a ShellProvider');
  return ctx;
};
