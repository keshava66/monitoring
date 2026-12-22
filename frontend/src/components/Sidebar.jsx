import React, { useEffect, useLayoutEffect, useRef } from 'react';
import { NavLink, useLocation } from 'react-router-dom';
import { useRBAC } from '../context/RBACContext';
import { useShell } from '../context/ShellContext';
import { Icon, cx, useDialogBehaviour } from './ui';
import { NAV_GROUPS, allowedPages } from '../navigation';
import { preloadPage } from '../pageLoaders';
import { reducedMotion } from '../utils/motion';
import jjLogo from '/jj-logo.png';
import jjLogoSmall from '/jj-logo-small.png';

function NavList({ collapsed, onNavigate }) {
  const { hasPermission, hasAnyPermission } = useRBAC();
  const items = allowedPages(hasPermission, hasAnyPermission);
  const groups = NAV_GROUPS.map((g) => ({ name: g, items: items.filter((i) => i.group === g) })).filter((g) => g.items.length);
  return (
    <nav aria-label="Main" className="flex-1 overflow-y-auto scroll-none px-3 py-5">
      {groups.map((group, gi) => (
        <div key={group.name} className={cx(gi > 0 && 'mt-6')}>
          {collapsed ? (
            gi > 0 && <span className="block mx-auto mb-3 w-6 h-px bg-jj-gray-03" aria-hidden="true" />
          ) : (
            <p className="px-3 mb-2 font-johnson-text text-[10.5px] uppercase tracking-[0.2em] text-jj-gray-06">{group.name}</p>
          )}
          <ul className="flex flex-col gap-1">
            {group.items.map((item) => (
              <li key={item.path}>
                <NavLink
                  to={item.path}
                  onClick={onNavigate}
                  onPointerEnter={() => preloadPage(item.path)}
                  aria-label={collapsed ? item.label : undefined}
                  title={collapsed ? item.label : undefined}
                  className={({ isActive }) => cx(
                    'group relative flex items-center gap-3 h-11 rounded-xl font-johnson-text text-[14.5px] transition-[background-color,color,box-shadow] duration-300 ease-out focus-ring',
                    collapsed ? 'justify-center px-0 w-12 mx-auto' : 'px-3',
                    isActive ? 'bg-jj-red text-white shadow-glow' : 'text-jj-gray-07 hover:bg-white hover:text-jj-gray-08 hover:shadow-[0_10px_24px_-18px_rgba(49,44,42,0.6)]',
                  )}
                >
                  {({ isActive }) => (
                    <>
                      <Icon name={item.icon} className={cx('w-[18px] h-[18px] transition-transform duration-300 ease-out group-hover:scale-110', !isActive && 'text-jj-gray-06 group-hover:text-jj-red')} />
                      {!collapsed && <span className="truncate">{item.label}</span>}
                    </>
                  )}
                </NavLink>
              </li>
            ))}
          </ul>
        </div>
      ))}
    </nav>
  );
}

function MobileNav({ onClose }) {
  const ref = useRef(null);
  useDialogBehaviour(true, onClose, ref);
  return (
    <div ref={ref} tabIndex={-1} className="lg:hidden fixed inset-0 z-[60] outline-none" role="dialog" aria-modal="true" aria-label="Navigation">
      <div className="absolute inset-0 bg-[#1f1b18]/40 animate-fade-in" onClick={onClose} aria-hidden="true" />
      <aside className="relative h-full w-72 max-w-[85vw] bg-[#fbfaf8] flex flex-col shadow-overlay rounded-r-[28px] animate-slide-in-left pt-[env(safe-area-inset-top)] pb-[env(safe-area-inset-bottom)] pl-[env(safe-area-inset-left)]">
        <div className="h-16 shrink-0 flex items-center justify-between px-5 border-b border-jj-gray-02">
          <img src={jjLogo} alt="Johnson & Johnson" className="h-7 object-contain" />
          <button type="button" onClick={onClose} aria-label="Close navigation"
            className="w-10 h-10 flex items-center justify-center rounded-xl text-jj-gray-07 hover:bg-white focus-ring">
            <Icon name="close" className="w-4 h-4" />
          </button>
        </div>
        <NavList collapsed={false} onNavigate={onClose} />
      </aside>
    </div>
  );
}

/**
 * Opening and closing the rail. The page takes its new layout once and then
 * glides from where it was: animating the width instead would lay out and
 * repaint everything on every frame.
 */
function useRailGlide(collapsed) {
  const rail = useRef(null);
  const width = useRef(0);
  useLayoutEffect(() => {
    const el = rail.current;
    const from = width.current;
    width.current = el.offsetWidth;
    const dx = from - width.current;
    if (!from || !width.current || !dx || reducedMotion()) return undefined;
    const run = (target, frames) => target.animate(frames, { duration: 320, easing: 'cubic-bezier(0.16, 1, 0.3, 1)' });
    const slide = (target, px) => run(target, [{ transform: `translateX(${px}px)` }, { transform: 'translateX(0)' }]);
    const parts = [...el.querySelectorAll('[data-rail-edge]'), ...document.querySelectorAll('[data-rail-title]')].map((t) => slide(t, dx));
    // On a wide screen the page is centred, so it moves less than the rail does.
    const main = document.getElementById('main');
    const limit = parseFloat(getComputedStyle(main.lastElementChild || main).maxWidth) || Infinity;
    const margin = (room) => Math.max(0, room - limit) / 2;
    parts.push(slide(main, dx + margin(main.clientWidth - dx) - margin(main.clientWidth)));
    // Opening: names appear as the edge passes them.
    if (dx < 0) parts.push(run(el.querySelector('[data-rail-body]'), [{ clipPath: `inset(0 ${-dx}px 0 0)` }, { clipPath: 'inset(0 0 0 0)' }]));
    return () => parts.forEach((a) => a.cancel());
  }, [collapsed]);
  return rail;
}

/** Desktop rail (collapsible) + mobile off-canvas drawer. */
export default function Sidebar() {
  const location = useLocation();
  const { collapsed, toggleSidebar, navOpen, closeNav } = useShell();
  const rail = useRailGlide(collapsed);
  // Close the mobile drawer whenever the route changes.
  useEffect(() => { closeNav(); }, [location.pathname, closeNav]);

  return (
    <>
      <aside ref={rail} className={cx('relative z-[45] hidden lg:block flex-shrink-0', collapsed ? 'w-[5rem]' : 'w-[16.5rem]')}>
        {/* The ground is always full width; closed, the rest of it waits off screen. */}
        <div data-rail-edge aria-hidden="true" className="absolute inset-y-0 right-0 w-[16.5rem] bg-[#fbfaf8] border-r border-jj-gray-02" />
        <button data-rail-edge type="button" onClick={toggleSidebar} aria-label={collapsed ? 'Expand sidebar' : 'Collapse sidebar'} title={`${collapsed ? 'Expand' : 'Collapse'} sidebar ( [ )`}
          className="absolute -right-3.5 top-[4.5rem] z-10 w-7 h-7 rounded-full bg-white border border-jj-gray-02 shadow-soft flex items-center justify-center text-jj-red hover:scale-110 transition-transform duration-200 focus-ring">
          <Icon name={collapsed ? 'chevronRight' : 'chevronLeft'} className="w-3 h-3" />
        </button>
        <div data-rail-body className="relative h-full flex flex-col">
          <div className={cx('h-16 flex items-center border-b border-jj-gray-02', collapsed ? 'justify-center' : 'px-6')}>
            {collapsed
              ? <img src={jjLogoSmall} alt="Johnson & Johnson" className="w-9 h-9 object-contain" />
              : <img src={jjLogo} alt="Johnson & Johnson" className="h-7 object-contain" />}
          </div>
          <NavList collapsed={collapsed} />
          <div className={cx('border-t border-jj-gray-02 py-4 font-johnson-text text-[11px] text-jj-gray-06', collapsed ? 'text-center px-2' : 'px-6')}>
            {collapsed ? 'RDI' : 'Regulatory Data & Insights · Internal use'}
          </div>
        </div>
      </aside>

      {navOpen && <MobileNav onClose={closeNav} />}
    </>
  );
}
