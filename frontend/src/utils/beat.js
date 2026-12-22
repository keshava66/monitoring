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

const join = (a) => {
  if (a.startTime !== null && a.effect?.getTiming().iterations === Infinity) a.startTime = onBeat(a.startTime);
};

export function keepTheBeat() {
  document.addEventListener('animationstart', (e) => {
    // One the browser has only just handed to its compositor has no start time until it is ready.
    e.target.getAnimations?.().forEach((a) => a.ready.then(join, () => { /* cancelled first */ }));
  });
}
