import React, { useEffect, useMemo, useReducer, useRef, useState } from 'react';
import { useAuth } from '../context/AuthContext';
import { logAuditEvent } from '../utils/auditLog';
import { META_LABELS, NODE, NODES, initialState, reducer } from '../utils/pipelineLog';
import {
  Badge, Button, Dot, Drawer, EmptyState, Panel, ProgressBar, SearchInput, Tabs, cx, fmtNum, useDebouncedValue,
} from '../components/ui';

const STATUS_STYLE = {
  idle: { label: 'Idle', text: 'text-jj-gray-06' },
  active: { label: 'Running', text: 'text-jj-blue-03' },
  done: { label: 'Done', text: 'text-jj-green-03' },
  error: { label: 'Failed', text: 'text-jj-red' },
  halted: { label: 'Halted', text: 'text-jj-gray-06' },
};

function StageCard({ node, stage, onOpen }) {
  const st = STATUS_STYLE[stage.status];
  const active = stage.status === 'active';
  return (
    <button type="button" onClick={() => onOpen(node.id)}
      className={cx('group relative flex flex-col w-full h-full text-left rounded-2xl border bg-white p-4 transition-transform duration-300 ease-out focus-ring hover:-translate-y-0.5 hover:shadow-lift',
        stage.status === 'error' ? 'border-jj-red/30 bg-[#fff6f4]' : active ? 'border-transparent shadow-lift' : 'border-jj-gray-02 shadow-card')}
      style={active ? { boxShadow: `0 0 0 2px ${node.color}, 0 24px 44px -26px ${node.color}` } : undefined}>
      <div className="relative flex flex-wrap items-center justify-between gap-x-2 gap-y-0.5">
        <p className="font-johnson-display font-medium text-[15px] text-jj-gray-08">{node.label}</p>
        <span className={cx('inline-flex items-center gap-1.5 font-johnson-text text-[12px] font-medium', st.text)}>
          {stage.status !== 'idle' && <Dot color={stage.status === 'error' ? '#eb1700' : stage.status === 'done' ? '#328714' : stage.status === 'halted' ? '#857a73' : node.color} pulse={active} className="w-1.5 h-1.5" />}
          {st.label}
        </span>
      </div>
      <p className="relative mt-1 font-johnson-text font-light text-xs text-jj-gray-06 leading-snug pb-3">{node.desc}</p>
      <ProgressBar value={stage.status === 'idle' ? 0 : stage.pct || (stage.status === 'done' ? 100 : 8)} color={stage.status === 'error' ? '#eb1700' : stage.status === 'halted' ? '#857a73' : node.color} className="relative h-1 mt-auto" label={`${node.label} progress`} />
    </button>
  );
}

function ProgressRing({ pct, done, total }) {
  const R = 44;
  const C = 2 * Math.PI * R;
  return (
    <div className="relative w-28 h-28 flex-shrink-0">
      <svg viewBox="0 0 100 100" className="w-full h-full -rotate-90" aria-hidden="true">
        <circle cx="50" cy="50" r={R} fill="none" stroke="#f1efed" strokeWidth="7" />
        <circle cx="50" cy="50" r={R} fill="none" stroke="#312c2a" strokeWidth="7" strokeLinecap="round" strokeDasharray={C}
          strokeDashoffset={C * (1 - Math.min(100, pct) / 100)} className="transition-[stroke-dashoffset] duration-1000 ease-out" />
      </svg>
      <div className="absolute inset-0 flex flex-col items-center justify-center">
        <span className="font-johnson-display font-light text-2xl leading-none tabular-nums text-jj-gray-08">{total ? `${Math.round(pct)}%` : '—'}</span>
        <span className="mt-1 font-johnson-text font-medium text-[11px] text-jj-gray-06">{fmtNum(done)} done</span>
      </div>
    </div>
  );
}

export default function EPodPipelineViz({ title, agentId, dispatchRef, streamState, running, onStages }) {
  const { user } = useAuth();
  const [state, dispatch] = useReducer(reducer, undefined, initialState);
  const [selected, setSelected] = useState(null);
  const [query, setQuery] = useState('');
  const [filter, setFilter] = useState('ALL');
  const debouncedQuery = useDebouncedValue(query, 400);
  const audit = (details) => logAuditEvent('in-page-extraction-pipelines', user?.email, agentId, `${details} on ${title}`);

  useEffect(() => {
    dispatchRef.current = dispatch;
    return () => { dispatchRef.current = null; };
  }, [dispatchRef]);

  const firstQuery = useRef(true);
  useEffect(() => {
    if (firstQuery.current) { firstQuery.current = false; return; }
    logAuditEvent('in-page-extraction-pipelines', user?.email, agentId, debouncedQuery ? `Filtered processed documents by "${debouncedQuery}" on ${title}` : `Cleared document filter on ${title}`);
  }, [debouncedQuery]); // eslint-disable-line react-hooks/exhaustive-deps

  const history = useMemo(() => state.history.filter((h) => (filter === 'ALL' || h.status === filter)
    && h.name.toLowerCase().includes(debouncedQuery.toLowerCase())), [state.history, filter, debouncedQuery]);
  const counts = useMemo(() => ({
    ALL: state.history.length,
    SUCCESS: state.history.filter((h) => h.status === 'SUCCESS').length,
    ERROR: state.history.filter((h) => h.status === 'ERROR').length,
  }), [state.history]);

  const { queue, doc } = state;
  // A stopped pipeline cannot have running stages: whatever was mid-flight is shown as halted.
  const stages = useMemo(() => (running === false
    ? Object.fromEntries(Object.entries(state.stages).map(([k, v]) => [k, v.status === 'active' ? { ...v, status: 'halted' } : v]))
    : state.stages), [state.stages, running]);
  useEffect(() => { onStages?.({ nodes: NODES, stages }); }, [stages, onStages]);
  const halted = running === false && !queue.finished;
  const queuePct = queue.total ? (queue.done / queue.total) * 100 : 0;
  const sel = selected ? { node: NODE[selected], stage: stages[selected] } : null;

  return (
    <div className="flex flex-col gap-4 sm:gap-5">
      <div className="flex items-center justify-between gap-3">
        <div className="flex items-center gap-2 min-w-0 font-johnson-text text-sm text-jj-gray-06">
          <Dot color={streamState === 'denied' ? '#eb1700' : running === false ? '#857a73' : streamState === 'live' ? '#328714' : '#c4a000'} pulse={running !== false && streamState === 'live'} className="w-2 h-2" />
          {streamState === 'denied' ? 'The live stream is not available for this agent'
            : running === false ? 'Pipeline stopped · showing the last run'
              : streamState === 'live' ? 'Following the live terminal stream' : 'Connecting to the live stream…'}
        </div>
        <Button size="sm" variant="ghost" onClick={() => { dispatch('reset'); audit('Reset pipeline view'); }}>Reset view</Button>
      </div>

      {state.rateLimit && <div role="status" className="rounded-2xl border border-amber-300/50 bg-[#fffaf0] px-4 py-3 font-johnson-text text-sm text-amber-900">{state.rateLimit}</div>}

      <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
        <Panel title="Current document" bodyClassName="pt-3">
          {doc.name ? (
            <div className="flex items-start justify-between gap-3">
              <p className="font-johnson-text text-sm text-jj-gray-08 [overflow-wrap:anywhere]">{doc.name}</p>
              <div className="flex flex-col items-end gap-1 flex-shrink-0">
                {doc.sizeMb != null && <Badge tone="info">{doc.sizeMb} MB</Badge>}
                {doc.modified && <Badge tone="warning">Re-ingesting</Badge>}
              </div>
            </div>
          ) : <p className="font-johnson-text text-sm text-jj-gray-06">No document in progress yet.</p>}
        </Panel>
        <Panel title="Run progress" bodyClassName="pt-3">
          <div className="flex items-center gap-5">
            <ProgressRing pct={queue.finished ? 100 : queuePct} done={queue.done} total={queue.total} />
            <div className="min-w-0 font-johnson-text">
              {queue.total > 0
                ? <p className="text-sm text-jj-gray-06"><span className="font-johnson-display font-light text-3xl text-jj-gray-08 tabular-nums">{fmtNum(queue.done)}</span> of {fmtNum(queue.total)} documents</p>
                : <p className="text-sm text-jj-gray-08">{queue.finished ? `${fmtNum(queue.done)} documents` : 'No run to show yet'}</p>}
              <p className="mt-1.5 text-xs text-jj-gray-06">
                {queue.finished ? 'Run complete' : halted ? (queue.total > 0 ? 'Stopped before the run finished' : 'Progress appears once the pipeline runs') : queue.rate ? <>{queue.rate} docs/s · ETA {queue.eta}</> : 'Waiting for progress'}
              </p>
              {queue.skipped > 0 && <p className="mt-1 text-xs text-jj-gray-06">{fmtNum(queue.skipped)} already ingested and skipped</p>}
            </div>
          </div>
        </Panel>
      </div>

      <Panel title="Stages" bodyClassName="pt-4">
        <div className="grid grid-cols-2 md:grid-cols-4 gap-3">
          {NODES.map((node) => <StageCard key={node.id} node={node} stage={stages[node.id]} onOpen={setSelected} />)}
        </div>
      </Panel>

      <Panel title="Processed this session" className="overflow-hidden" bodyClassName="!p-0 !pt-4">
        <div className="flex flex-col sm:flex-row sm:items-center gap-2 px-5 sm:px-6 pb-4">
          <SearchInput value={query} onChange={setQuery} placeholder="Filter by document name" className="sm:w-72" />
          <Tabs variant="pill" label="Result filter" value={filter}
            onChange={(f) => { setFilter(f); audit(`Filtered processed documents by ${f}`); }}
            tabs={[{ id: 'ALL', label: `All ${counts.ALL}` }, { id: 'SUCCESS', label: `Succeeded ${counts.SUCCESS}` }, { id: 'ERROR', label: `Failed ${counts.ERROR}` }]} />
        </div>
        {history.length === 0 ? (
          <EmptyState icon="records" title={state.history.length ? 'No matching documents' : 'Nothing processed yet'}
            description={state.history.length ? 'Try a different filter.' : 'Documents appear here as the live stream reports them.'} className="py-10" />
        ) : (
          <ul tabIndex={0} aria-label="Processed documents" className="max-h-80 overflow-y-auto scroll-thin focus-ring divide-y divide-jj-gray-02 border-t border-jj-gray-02">
            {history.map((h) => (
              <li key={h.id} className="flex flex-col sm:flex-row sm:items-center gap-1 sm:gap-4 px-5 sm:px-6 py-2.5 font-johnson-text text-sm">
                <span className="flex items-center gap-2 min-w-0 sm:flex-1 sm:basis-1/2">
                  <Dot color={h.status === 'SUCCESS' ? '#328714' : '#eb1700'} className="w-2 h-2" />
                  <span className="truncate text-jj-gray-08" title={h.name}>{h.name}</span>
                </span>
                <span className={cx('min-w-0 text-xs sm:text-[13px] break-words', h.status === 'ERROR' ? 'text-jj-maroon-05 sm:basis-1/2' : 'text-jj-gray-06 sm:shrink-0')}>{h.detail}</span>
                <span className="shrink-0 text-xs text-jj-gray-06 tabular-nums">{h.ts}</span>
              </li>
            ))}
          </ul>
        )}
      </Panel>

      <Drawer open={!!sel} onClose={() => setSelected(null)} title={sel?.node.label} description={sel ? `${sel.node.step} · ${STATUS_STYLE[sel.stage.status].label}` : ''}>
        {sel && (
          <div className="p-5 flex flex-col gap-5">
            <p className="font-johnson-text text-sm text-jj-gray-07">{sel.node.desc}</p>
            <ProgressBar value={sel.stage.pct} color={sel.node.color} className="h-2" label="Stage progress" />
            {Object.keys(sel.stage.meta).length === 0 ? (
              <p className="font-johnson-text text-sm text-jj-gray-06">No details reported for this stage yet.</p>
            ) : (
              <dl className="divide-y divide-jj-gray-02 border-y border-jj-gray-02">
                {Object.entries(sel.stage.meta).map(([k, v]) => (
                  <div key={k} className="flex justify-between gap-4 py-2.5 font-johnson-text text-sm">
                    <dt className="text-jj-gray-06">{META_LABELS[k] || k}</dt>
                    <dd className={cx('text-right break-words min-w-0', k === 'error' ? 'text-jj-red' : 'text-jj-gray-08 tabular-nums')}>{String(v)}</dd>
                  </div>
                ))}
              </dl>
            )}
          </div>
        )}
      </Drawer>
    </div>
  );
}
