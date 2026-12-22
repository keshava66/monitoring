import React, { startTransition, useEffect, useRef, useState } from 'react';
import { ResponsiveContainer } from 'recharts';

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
    const io = new IntersectionObserver(([entry]) => {
      if (!entry.isIntersecting) return;
      io.disconnect();
      startTransition(() => setNear(true));
    }, { root: el.closest('main'), rootMargin: '300px 0px' });
    io.observe(el);
    return () => io.disconnect();
  }, []);
  return (
    <div ref={ref} {...box}>
      {near ? <ResponsiveContainer debounce={200}>{children}</ResponsiveContainer> : <div className="h-full w-full rounded-xl bg-jj-gray-01" />}
    </div>
  );
}
