// Decorative motion that never stops redraws at most TICK times a second. All of
// it shares that beat, so a PC without a GPU draws one frame for everything that
// moves instead of one each. The movements are slow enough (under a pixel a
// frame) that a faster beat looks the same and only costs CPU.
const TICK = 30
const endless = (name, seconds, fps = TICK, segments = 1) => `${name} ${seconds}s steps(${Math.round((seconds * fps) / segments)}) infinite`

// Keyframes along a curve, for motion that is stepped: steps() replaces the easing.
const along = (curve, segments, frame) => Object.fromEntries(
  Array.from({ length: segments + 1 }, (_, i) => [`${(i / segments) * 100}%`, frame(curve(i / segments))]),
)
const smooth = (t) => t * t * (3 - 2 * t)
const wave = (t) => (1 - Math.cos(2 * Math.PI * t)) / 2

/** @type {import('tailwindcss').Config} */
export default {
  content: ['./index.html', './src/**/*.{js,jsx}'],
  theme: {
    extend: {
      screens: { '3xl': '2100px' },
      colors: {
        // The terminal's own palette, dark or light (index.css .term-ui).
        term: Object.fromEntries(['bg', 'surface', 'raised', 'text', 'muted', 'strong', 'fg', 'accent', 'accent2', 'ok', 'warn', 'bad', 'busy']
          .map((k) => [k, `rgb(var(--t-${k}) / <alpha-value>)`])),
        'jj-red': '#eb1700',
        'jj-white': '#ffffff',
        'jj-black': '#000000',
        'jj-gray-01': '#f1efed',
        'jj-gray-02': '#e8e6e3',
        'jj-gray-03': '#d5cfc9',
        'jj-gray-04': '#cbc4bc',
        'jj-gray-05': '#857a73',
        'jj-gray-06': '#6e6259',
        'jj-gray-07': '#574d46',
        'jj-gray-08': '#312c2a',
        'jj-yellow-01': '#fbe058',
        'jj-orange-03': '#ff6017',
        'jj-maroon-05': '#9e0000',
        'jj-violet-01': '#b19beb',
        'jj-violet-03': '#8c3bbb',
        'jj-violet-05': '#541980',
        'jj-blue-01': '#69d0ff',
        'jj-blue-03': '#0f68b2',
        'jj-blue-05': '#004685',
        'jj-green-01': '#53ce76',
        'jj-green-03': '#328714',
        'jj-green-05': '#3b5a0d',
        terminal: '#0d1117',
      },
      borderRadius: { '4xl': '2rem' },
      transitionTimingFunction: { out: 'cubic-bezier(0.16,1,0.3,1)' },
      fontFamily: {
        // J&J fonts only. There is no J&J monospace, so code, paths and the
        // terminal chrome use JohnsonText with tabular figures (see index.css);
        // only the text inside the shell uses a code font (Terminal.jsx).
        sans: ['JohnsonText', 'sans-serif'],
        'johnson-text': ['JohnsonText', 'sans-serif'],
        'johnson-display': ['JohnsonDisplay', 'sans-serif'],
        mono: ['JohnsonText', 'sans-serif'],
      },
      boxShadow: {
        // Tight blurs: a wide shadow blur is the costliest thing to repaint on a
        // PC without a GPU (measured: it alone made scrolling drop frames).
        card: '0 1px 2px rgba(49,44,42,0.04), 0 8px 16px -12px rgba(49,44,42,0.32)',
        soft: '0 1px 2px rgba(49,44,42,0.05), 0 10px 20px -14px rgba(49,44,42,0.38)',
        lift: '0 2px 4px rgba(49,44,42,0.06), 0 14px 26px -14px rgba(49,44,42,0.42)',
        glow: '0 10px 24px -10px rgba(235,23,0,0.65)',
        'glow-lg': '0 16px 34px -12px rgba(235,23,0,0.6)',
        overlay: '0 1px 2px rgba(49,44,42,0.06), 0 10px 28px -8px rgba(49,44,42,0.20), 0 28px 56px -16px rgba(49,44,42,0.16)',
      },
      keyframes: {
        'fade-in': { from: { opacity: '0' }, to: { opacity: '1' } },
        // Entrances move with translate / scale and leave transform alone: ending
        // on "transform: none" would undo the centring and hover lifts elements
        // get from their own classes. No "to": they end wherever the element is.
        'dialog-in': { from: { opacity: '0', translate: '0 12px', scale: '0.98' } },
        'drawer-in': { from: { opacity: '0', translate: '24px 0' } },
        'pop-in': { from: { opacity: '0', translate: '0 -4px', scale: '0.98' } },
        'pop-up': { from: { opacity: '0', translate: '0 4px', scale: '0.98' } },
        'toast-in': { from: { opacity: '0', translate: '0 8px' } },
        'slide-in-left': { from: { translate: '-100% 0' } },
        blink: { '0%,100%': { opacity: '1' }, '50%': { opacity: '0' } },
        rise: { from: { opacity: '0', translate: '0 16px' } },
        'word-in': { from: { opacity: '0', translate: '0 0.45em', filter: 'blur(6px)' } },
        spin: { to: { transform: 'rotate(360deg)' } },
        halo: { '0%,100%': { opacity: '0.55' }, '50%': { opacity: '0.95' } },
        ring: along(smooth, 8, (t) => ({ opacity: (0.6 * (1 - t)).toFixed(3), transform: `scale(${(0.82 + 0.78 * t).toFixed(3)})` })),
        'ring-tight': { '0%': { opacity: '0.55', transform: 'scale(1)' }, '100%': { opacity: '0', transform: 'scale(1.3)' } },
        'pulse-soft': { '0%': { opacity: '0.55', transform: 'scale(1)' }, '100%': { opacity: '0', transform: 'scale(2.4)' } },
        breathe: along(wave, 6, (t) => ({ opacity: (0.45 + 0.55 * t).toFixed(3) })),
        dash: { to: { strokeDashoffset: '-40' } },
        shimmer: { '0%': { transform: 'translateX(-130%) skewX(-18deg)' }, '60%,100%': { transform: 'translateX(260%) skewX(-18deg)' } },
      },
      animation: {
        'fade-in': 'fade-in 160ms ease-out',
        'dialog-in': 'dialog-in 220ms cubic-bezier(0.16,1,0.3,1)',
        'drawer-in': 'drawer-in 240ms cubic-bezier(0.16,1,0.3,1)',
        'pop-in': 'pop-in 140ms cubic-bezier(0.16,1,0.3,1)',
        'pop-up': 'pop-up 140ms cubic-bezier(0.16,1,0.3,1)',
        'toast-in': 'toast-in 220ms cubic-bezier(0.16,1,0.3,1)',
        'slide-in-left': 'slide-in-left 240ms cubic-bezier(0.16,1,0.3,1)',
        blink: 'blink 1s step-end infinite',
        rise: 'rise 0.7s cubic-bezier(0.16,1,0.3,1) both',
        'word-in': 'word-in 0.8s cubic-bezier(0.16,1,0.3,1) both',
        'spin-slow': endless('spin', 40),
        // Soft light: the screen has about a dozen shades between its extremes, so
        // these need no more frames than that.
        'spin-med': endless('spin', 14, 15),
        halo: 'halo 9s steps(12) infinite',
        ring: endless('ring', 3.2, TICK, 8),
        // A few pixels across: a quarter of the beat already moves them by less than one.
        'ring-tight': endless('ring-tight', 2.4, TICK / 4),
        'pulse-soft': endless('pulse-soft', 2, TICK / 4),
        breathe: endless('breathe', 2, TICK / 2, 6),
        dash: endless('dash', 1.6),
        shimmer: 'shimmer 2.8s ease-in-out infinite',
      },
    },
  },
  plugins: [],
}
