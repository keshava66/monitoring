import { useEffect, useState } from 'react';

const kept = new Map();

/**
 * useState that is still there when the page is opened again, so coming back
 * shows the last figures at once while fresh ones load. Memory only: a reload
 * or signing out starts clean. `keep` false leaves what was kept alone.
 */
export function useKept(key, initial, keep = true) {
  const [value, setValue] = useState(() => (kept.has(key) ? kept.get(key) : initial));
  useEffect(() => { if (keep) kept.set(key, value); }, [key, value, keep]);
  return [value, setValue];
}
