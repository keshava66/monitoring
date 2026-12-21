import assert from 'node:assert/strict';
import test from 'node:test';
import { initialState, reducer } from '../src/utils/pipelineLog.js';

const DOC = [
  'RIMDOCS INGESTION PIPELINE',
  'Queue built: 1,240 to process, 311 skipped',
  'Starting ingestion: 1,240 documents, 16 parallel',
  '── Processing: s3://bucket/us/a report.pdf (4.20 MB)',
  'Step 1/5 structure', 'Pages: 120  TOC entries: 14  Has TOC: True',
  'Step 2/5 ocr and tables, 8 page workers', 'OCR pages: 12  Table pages: 0',
  'Step 3/5 chunk', 'Chunks: 300  Levels: {1: 12, 2: 40}',
  'Step 4/5 embed', 'Embedded 150/300 chunks rate=55.2/s',
];

test('follows a document through its stages', () => {
  let s = reducer(initialState(), DOC);
  assert.equal(s.queue.total, 1240);
  assert.equal(s.queue.skipped, 311);
  assert.deepEqual(s.doc, { name: 's3://bucket/us/a report.pdf', sizeMb: 4.2, modified: false });
  assert.equal(s.stages.chunk.status, 'done');
  assert.equal(s.stages.embed.status, 'active');
  assert.equal(s.stages.embed.pct, 50);

  s = reducer(s, ['Step 5/5 db', '✅ SUCCESS — 300 chunks  120 pages  3.1s', '── Progress: 1/1,240 0.1%  rate=0.31 doc/s  ETA=1h02m']);
  assert.equal(s.stages.db.status, 'done');
  assert.equal(s.history[0].status, 'SUCCESS');
  assert.equal(s.queue.done, 1);
  assert.equal(s.queue.eta, '1h02m');
});

test('a failure marks the stage it happened in', () => {
  const s = reducer(initialState(), [...DOC, '❌ FAILED: model timed out']);
  assert.equal(s.stages.embed.status, 'error');
  assert.equal(s.stages.embed.meta.error, 'model timed out');
  assert.equal(s.history[0].name, 's3://bucket/us/a report.pdf');
});

test('a new terminal log starts over but keeps the processed list', () => {
  let s = reducer(initialState(), [...DOC, '❌ FAILED: x']);
  s = reducer(s, [null]);
  assert.equal(s.doc.name, null);
  assert.equal(s.stages.pdf.status, 'idle');
  assert.equal(s.history.length, 1);
  assert.equal(reducer(s, 'reset').history.length, 0);
});
