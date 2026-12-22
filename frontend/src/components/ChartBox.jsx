import React, { startTransition, useEffect, useRef, useState } from 'react';
import { ResponsiveContainer } from 'recharts';

// Charts are built one per frame: several at once would hold the page still for
// a moment, which shows on a PC without a GPU.
const waiting = [];
let building = false;

function buildNext() {
  const build = waiting.shift();
  if (!build) {
    building = false;
    return;
  }
  building = true;
  build();
  // The next one after this frame has been drawn.
  requestAnimationFrame(() => setTimeout(buildNext));
}

function takeTurn(build) {
  waiting.push(build);
  if (!building) buildNext();
  return () => {
    const i = waiting.indexOf(build);
    if (i >= 0) waiting.splice(i, 1);
  };
}

/**
 * A chart's place on the page. Charts are the heaviest thing to draw, so each
 * one waits until it is about to scroll into view, and settles into a new size
 * once instead of redrawing all the way there.
 */
export default function ChartBox({ children, ...box }) {
  const ref = useRef(null);
  const [near, setNear] = useState(false);
  useEffect(() => {
    const el = ref.current;
    let leave = () => {};
    const io = new IntersectionObserver(([entry]) => {
      if (!entry.isIntersecting) return;
      io.disconnect();
      leave = takeTurn(() => startTransition(() => setNear(true)));
    }, { root: el.closest('main'), rootMargin: '300px 0px' });
    io.observe(el);
    return () => { io.disconnect(); leave(); };
  }, []);
  return (
    <div ref={ref} {...box}>
      {near ? <ResponsiveContainer debounce={200}>{children}</ResponsiveContainer> : <div className="h-full w-full rounded-xl bg-jj-gray-01" />}
    </div>
  );
}
