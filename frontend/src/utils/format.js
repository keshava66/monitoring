/* Formatting helpers. No React in here, so tests/ can import them directly. */

export const cx = (...parts) => parts.filter(Boolean).join(' ');

// Building a formatter costs far more than using one, so each is made once.
const whole = new Intl.NumberFormat('en-US');
const compact = new Intl.NumberFormat('en-US', { notation: 'compact', maximumFractionDigits: 1 });
const dateTime = new Intl.DateTimeFormat('en-US', { month: 'short', day: 'numeric', year: 'numeric', hour: '2-digit', minute: '2-digit', second: '2-digit' });

export const fmtNum = (n) => (n == null || Number.isNaN(Number(n)) ? '—' : whole.format(Number(n)));

export const fmtCompact = (n) => (n == null || Number.isNaN(Number(n)) ? '—' : compact.format(Number(n)));

export const fmtBytes = (b) => {
  if (b == null || Number.isNaN(Number(b))) return '—';
  let v = Number(b);
  for (const unit of ['B', 'KB', 'MB', 'GB', 'TB']) {
    if (Math.abs(v) < 1024 || unit === 'TB') return unit === 'B' ? `${Math.round(v)} B` : `${v.toFixed(2)} ${unit}`;
    v /= 1024;
  }
  return '—';
};

export const fmtPct = (ratio, digits = 1) => (ratio == null ? '—' : `${(Number(ratio) * 100).toFixed(digits)}%`);

export const formatDateTime = (iso) => {
  if (!iso) return '—';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return String(iso);
  return dateTime.format(d);
};

export const relativeTime = (iso) => {
  if (!iso) return '';
  const diff = Date.now() - new Date(iso).getTime();
  if (Number.isNaN(diff)) return '';
  const mins = Math.floor(diff / 60000);
  if (mins < 1) return 'just now';
  if (mins < 60) return `${mins}m ago`;
  const hrs = Math.floor(mins / 60);
  if (hrs < 24) return `${hrs}h ago`;
  return `${Math.floor(hrs / 24)}d ago`;
};

/** Seconds as "2h 5m", "3m 10s" or "12s". */
export const fmtSpan = (seconds) => {
  const s = Math.max(0, Math.round(Number(seconds) || 0));
  const [d, h, m] = [Math.floor(s / 86400), Math.floor((s % 86400) / 3600), Math.floor((s % 3600) / 60)];
  if (d) return `${d}d ${h}h`;
  if (h) return `${h}h ${m}m`;
  return m ? `${m}m ${s % 60}s` : `${s}s`;
};

export const plural = (n, one, many = `${one}s`) => `${fmtNum(n)} ${Number(n) === 1 ? one : many}`;

// ── Colour contrast ──────────────────────────────────────────────────────────
// Role colours are picked by people: text drawn in or on one has to stay
// readable whatever they chose (WCAG AA, 4.5:1).

const rgb = (hex) => {
  const h = String(hex || '').replace('#', '');
  const full = h.length === 3 ? [...h].map((c) => c + c).join('') : h;
  return /^[0-9a-f]{6}/i.test(full) ? [0, 2, 4].map((i) => parseInt(full.slice(i, i + 2), 16)) : [110, 98, 89];
};
const luminance = (c) => {
  const [r, g, b] = c.map((v) => { const x = v / 255; return x <= 0.03928 ? x / 12.92 : ((x + 0.055) / 1.055) ** 2.4; });
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
};
export const contrast = (a, b) => {
  const [hi, lo] = [luminance(rgb(a)), luminance(rgb(b))].sort((x, y) => y - x);
  return (hi + 0.05) / (lo + 0.05);
};
const toHex = (c) => `#${c.map((v) => Math.round(v).toString(16).padStart(2, '0')).join('')}`;

/** The colour itself, darkened just enough to read as text on a light tint. */
export const inkOf = (hex, on = '#f7f5f3') => {
  let c = rgb(hex);
  for (let i = 0; i < 24 && contrast(toHex(c), on) < 4.5; i += 1) c = c.map((v) => v * 0.92);
  return toHex(c);
};

/** White, or near-black when white would not be readable on the colour. */
export const textOn = (hex) => (contrast(hex, '#ffffff') >= 4 ? '#ffffff' : '#312c2a');

// ── CSV ──────────────────────────────────────────────────────────────────────

/** Rows of values as CSV. Text that a spreadsheet would run as a formula is defused. */
export const toCsv = (header, rows) => [header, ...rows].map((row) => row.map((v) => {
  if (v == null) return '';
  const text = typeof v === 'number' ? String(v) : String(v).replace(/^(?=[=+\-@\t\r])/, "'");
  return /[",\n\r]/.test(text) ? `"${text.replace(/"/g, '""')}"` : text;
}).join(',')).join('\r\n');
