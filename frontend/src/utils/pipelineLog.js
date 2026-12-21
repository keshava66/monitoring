/* Turns the extraction pipeline's terminal lines into run state. No React in here. */

// Log-line patterns emitted by the extraction pipeline.
const RE = {
  processing: /── Processing:\s+(.+?)\s+\(([0-9.]+)\s*MB\)/,
  modified: /Modified doc — deleting existing chunks/,
  step1: /Step 1\/5/,
  step2: /Step 2\/5(?:.*?(\d+) page workers)?/,
  step3: /Step 3\/5/,
  step4: /Step 4\/5/,
  step5: /Step 5\/5/,
  pages: /Pages:\s*(\d+).*?TOC entries:\s*(\d+).*?Has TOC:\s*(True|False)/i,
  ocrPages: /OCR pages:\s*(\d+).*?Table pages:\s*(\d+)/,
  chunks: /Chunks:\s*(\d+).*?Levels:\s*\{([^}]+)\}/,
  embedProg: /Embedded (\d+)\/(\d+) chunks.*?rate=([0-9.]+)\/s/,
  embedFinal: /Embedded:\s*(\d+)\/(\d+)\s+Avg tokens:\s*([0-9.]+)/,
  embedFailed: /(\d+) chunks have zero vectors/,
  success: /✅ SUCCESS\s*—\s*(\d+) chunks\s+(\d+) pages\s+([0-9.]+)s/,
  failed: /❌ FAILED:\s*(.+)/,
  pipelineStart: /(EPOD|RIMDOCS)? ?INGESTION PIPELINE/i,
  startIngestion: /Starting ingestion:\s*([\d,]+)[^,]*,\s*(\d+) parallel/,
  summaryHeader: /PIPELINE RUN SUMMARY/,
  summaryTotal: /Total files processed\s*:\s*(\d+)/,
  summaryElapsed: /Total elapsed\s*:\s*([0-9.]+)s/,
  summaryStatus: /^\s+(SUCCESS|ERROR|SKIPPED|WOULD_PROCESS)\s*:\s*(\d+)/,
  progress: /── Progress:\s*([\d,]+)\/([\d,?]+)\s*([0-9.]+%)?.*?rate=([0-9.]+)\s*doc\/s.*?ETA=([^\s|]+)/,
  done: /── DONE:\s*([\d,]+) docs in ([^\s|]+)/,
  rateLimit: /Rate-limited.*?waiting (\d+\.?\d*)s/,
  queueBuilt: /Queue built.*?(\d[\d,]*) to process.*?(\d[\d,]*) skipped/,
};

export const NODES = [
  { id: 'start', step: 'Start', label: 'Pipeline init', desc: 'Scan storage and build the work queue', color: '#6e6259' },
  { id: 'pdf', step: 'Step 1', label: 'PDF structure', desc: 'Layout, reading order and table of contents', color: '#541980' },
  { id: 'ocr', step: 'Step 2a', label: 'Vision OCR', desc: 'OCR for scanned pages', color: '#0f68b2' },
  { id: 'tables', step: 'Step 2b', label: 'Table extraction', desc: 'Table detection and structuring', color: '#004685' },
  { id: 'chunk', step: 'Step 3', label: 'Chunking', desc: 'Hierarchical parent / child chunks', color: '#c4a000' },
  { id: 'embed', step: 'Step 4', label: 'Embeddings', desc: 'Vector embeddings for every chunk', color: '#8c3bbb' },
  { id: 'db', step: 'Step 5', label: 'Database', desc: 'Commit chunks and vectors to Postgres', color: '#328714' },
  { id: 'end', step: 'Finish', label: 'Run summary', desc: 'Totals for the completed run', color: '#eb1700' },
];
export const NODE = Object.fromEntries(NODES.map((n) => [n.id, n]));
export const META_LABELS = {
  docs: 'Documents', workers: 'Parallel workers', pages: 'Pages', tocEntries: 'TOC entries', hasToc: 'Has TOC',
  ocrPages: 'OCR pages', tablePages: 'Table pages', pageWorkers: 'Page workers', count: 'Chunks', levels: 'Levels',
  done: 'Embedded', total: 'Total', rate: 'Rate (chunks/s)', avgTokens: 'Avg tokens', zeroVectors: 'Zero vectors',
  chunks: 'Chunks', elapsed: 'Elapsed (s)', error: 'Error', success: 'Succeeded', skipped: 'Skipped', would_process: 'Would process',
};

const idleStages = () => Object.fromEntries(NODES.map((n) => [n.id, { status: 'idle', meta: {}, pct: 0 }]));
const num = (s) => parseInt(String(s || '0').replace(/,/g, ''), 10) || 0;
const nowTs = () => new Date().toLocaleTimeString('en-US', { hour12: false });
const HISTORY_MAX = 200;

export const initialState = () => ({
  stages: idleStages(),
  doc: { name: null, sizeMb: null, modified: false },
  queue: { done: 0, total: 0, rate: null, eta: null, finished: false, skipped: 0 },
  history: [],
  seq: 0,
  rateLimit: null,
});

const set = (state, id, patch) => ({ ...state, stages: { ...state.stages, [id]: { ...state.stages[id], ...patch } } });

const addHistory = (s, status, detail) => ({
  ...s,
  seq: s.seq + 1,
  history: [{ id: s.seq + 1, name: s.doc.name || 'Document started before this view', status, detail, ts: nowTs() }, ...s.history].slice(0, HISTORY_MAX),
});

/** Applies one terminal line to the run state. */
function step(state, line) {
  let s = state;
  let m;
  if (RE.pipelineStart.test(line) && !RE.summaryHeader.test(line)) return set(s, 'start', { status: 'active', meta: {}, pct: 0 });
  if ((m = line.match(RE.startIngestion))) {
    s = set(s, 'start', { status: 'done', meta: { docs: m[1], workers: m[2] }, pct: 100 });
    return { ...s, queue: { ...s.queue, total: num(m[1]) } };
  }
  if ((m = line.match(RE.queueBuilt))) return { ...s, queue: { ...s.queue, total: num(m[1]), skipped: num(m[2]) } };
  if (RE.summaryHeader.test(line)) {
    if (s.stages.db.status === 'active') s = set(s, 'db', { status: 'done' });
    return set(s, 'end', { status: 'active', meta: {}, pct: 0 });
  }
  if ((m = line.match(RE.summaryTotal))) return set(s, 'end', { meta: { ...s.stages.end.meta, total: m[1] } });
  if ((m = line.match(RE.summaryStatus))) return set(s, 'end', { meta: { ...s.stages.end.meta, [m[1].toLowerCase()]: m[2] } });
  if ((m = line.match(RE.summaryElapsed))) return set(s, 'end', { status: 'done', pct: 100, meta: { ...s.stages.end.meta, elapsed: m[1] } });
  if ((m = line.match(RE.processing))) {
    const stages = idleStages();
    // A document being processed means initialisation finished, even if its log lines are out of view.
    stages.start = s.stages.start.status === 'idle' ? { status: 'done', meta: {}, pct: 100 } : s.stages.start;
    return { ...s, stages, doc: { name: m[1], sizeMb: parseFloat(m[2]), modified: false }, rateLimit: null };
  }
  if (RE.modified.test(line)) return { ...s, doc: { ...s.doc, modified: true } };
  if (RE.step1.test(line)) return set(s, 'pdf', { status: 'active', meta: {}, pct: 0 });
  if ((m = line.match(RE.step2))) {
    s = set(s, 'pdf', { status: 'done', pct: 100 });
    s = set(s, 'ocr', { status: 'active', meta: m[1] ? { pageWorkers: m[1] } : {}, pct: 0 });
    return set(s, 'tables', { status: 'active', meta: {}, pct: 0 });
  }
  if (RE.step3.test(line)) {
    s = set(s, 'ocr', { status: 'done', pct: 100 });
    s = set(s, 'tables', { status: 'done', pct: 100 });
    return set(s, 'chunk', { status: 'active', meta: {}, pct: 0 });
  }
  if (RE.step4.test(line)) return set(set(s, 'chunk', { status: 'done', pct: 100 }), 'embed', { status: 'active', meta: {}, pct: 0 });
  if (RE.step5.test(line)) return set(set(s, 'embed', { status: 'done', pct: 100 }), 'db', { status: 'active', meta: {}, pct: 0 });
  if ((m = line.match(RE.pages))) return set(s, 'pdf', { meta: { pages: m[1], tocEntries: m[2], hasToc: m[3] }, pct: 100 });
  if ((m = line.match(RE.ocrPages))) {
    s = set(s, 'ocr', { meta: { ...s.stages.ocr.meta, ocrPages: m[1] }, pct: 100 });
    return set(s, 'tables', { meta: { tablePages: m[2] }, pct: num(m[2]) > 0 ? 50 : 100 });
  }
  if ((m = line.match(RE.chunks))) return set(s, 'chunk', { meta: { count: m[1], levels: m[2] }, pct: 100 });
  if ((m = line.match(RE.embedProg))) {
    const total = num(m[2]);
    return set(s, 'embed', { meta: { ...s.stages.embed.meta, done: m[1], total: m[2], rate: m[3] }, pct: total ? Math.round((num(m[1]) / total) * 100) : 0 });
  }
  if ((m = line.match(RE.embedFinal))) return set(s, 'embed', { meta: { done: m[1], total: m[2], avgTokens: m[3] }, pct: 100 });
  if ((m = line.match(RE.embedFailed))) return set(s, 'embed', { meta: { ...s.stages.embed.meta, zeroVectors: m[1] } });
  if ((m = line.match(RE.rateLimit))) return { ...s, rateLimit: `Rate-limited by the model provider, pausing ${m[1]}s` };
  if ((m = line.match(RE.success))) {
    for (const id of ['pdf', 'ocr', 'tables', 'chunk', 'embed']) s = set(s, id, { status: 'done', pct: 100 });
    s = set(s, 'db', { status: 'done', pct: 100, meta: { chunks: m[1], pages: m[2], elapsed: m[3] } });
    return addHistory({ ...s, rateLimit: null }, 'SUCCESS', `${m[1]} chunks · ${m[2]} pages · ${m[3]}s`);
  }
  if ((m = line.match(RE.failed))) {
    const activeId = ['db', 'embed', 'chunk', 'tables', 'ocr', 'pdf'].find((id) => s.stages[id].status === 'active');
    if (activeId) s = set(s, activeId, { status: 'error', meta: { ...s.stages[activeId].meta, error: m[1] } });
    return addHistory(s, 'ERROR', m[1]);
  }
  if ((m = line.match(RE.progress))) {
    return { ...s, queue: { ...s.queue, done: num(m[1]), total: m[2].includes('?') ? s.queue.total : num(m[2]), rate: m[4], eta: m[5], finished: false } };
  }
  if ((m = line.match(RE.done))) return { ...s, queue: { ...s.queue, done: num(m[1]), eta: '0s', finished: true } };
  return s;
}

/**
 * Actions: 'reset' (clear the view) or a batch of streamed lines, where a null
 * entry means the agent started a new terminal log (new run or cleared):
 * the run state starts over but the session's processed list is kept.
 */
export function reducer(state, action) {
  if (action === 'reset') return initialState();
  let s = state;
  for (const line of action) s = line === null ? { ...initialState(), history: s.history, seq: s.seq } : step(s, line);
  return s;
}
