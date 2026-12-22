/*
 * Everything that moves forever does so on one beat (TICK in tailwind.config.js),
 * so the browser draws one frame for all of it. Things appear at different
 * moments, though, and would each keep a beat of their own: this shifts every
 * one of them, by less than a frame, onto the shared one.
 */
const BEAT_MS = 1000 / 30;
const HALF_FRAME_MS = 1000 / 120;
let phase = null;

/** The nearest beat to a moment on the document's timeline. */
export function onBeat(ms) {
  // Halfway between two screen refreshes. Right on one, rounding would let some
  // things move a frame before the others and double the frames drawn.
  phase ??= (document.timeline.currentTime + HALF_FRAME_MS) % BEAT_MS;
  return Math.round((ms - phase) / BEAT_MS) * BEAT_MS + phase;
}

// Its frames fall at start + delay + whole beats.
const join = (a) => {
  if (a.startTime === null) return;
  const delay = a.effect.getTiming().delay || 0;
  a.startTime = onBeat(a.startTime + delay) - delay;
};

const seen = new WeakSet();
let queued = false;

// Once a frame at most, however many things start in it: asking an element for
// its animations makes the browser work out the page's styles first.
function joinNew() {
  queued = false;
  document.getAnimations().forEach((a) => {
    if (seen.has(a)) return;
    seen.add(a);
    // One the browser has only just handed to its compositor has no start time until it is ready.
    if (a.effect?.getTiming().iterations === Infinity) a.ready.then(join, () => { /* cancelled first */ });
  });
}

export function keepTheBeat() {
  document.addEventListener('animationstart', () => {
    if (queued) return;
    queued = true;
    requestAnimationFrame(joinNew);
  });
}
