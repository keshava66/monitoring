import assert from 'node:assert/strict';
import test from 'node:test';
import { contrast, fmtBytes, fmtSpan, inkOf, plural, relativeTime, textOn, toCsv } from '../src/utils/format.js';

test('sizes, spans and counts read naturally', () => {
  assert.equal(fmtBytes(0), '0 B');
  assert.equal(fmtBytes(1536), '1.50 KB');
  assert.equal(fmtBytes(null), '—');
  assert.equal(fmtSpan(12), '12s');
  assert.equal(fmtSpan(7500), '2h 5m');
  assert.equal(fmtSpan(90061), '1d 1h');
  assert.equal(plural(1, 'person', 'people'), '1 person');
  assert.equal(plural(1200, 'file'), '1,200 files');
  assert.equal(relativeTime(new Date(Date.now() - 5 * 60_000).toISOString()), '5m ago');
  assert.equal(relativeTime('not a date'), '');
});

test('text on any role colour stays readable', () => {
  for (const color of ['#a39992', '#fbe058', '#69d0ff', '#ffffff', '#000000', '#eb1700', '#328714']) {
    assert.ok(contrast(inkOf(color), '#f7f5f3') >= 4.5, `${color} as text`);
    assert.ok(contrast(textOn(color), color) >= 3.9, `text on ${color}`);
  }
  assert.equal(inkOf('#312c2a'), '#312c2a'); // already readable: left alone
});

test('CSV quotes what needs it and defuses formulas', () => {
  const csv = toCsv(['Name', 'Note', 'N'], [['a,b', 'say "hi"', -5], ['=cmd()', null, 0]]);
  assert.equal(csv, 'Name,Note,N\r\n"a,b","say ""hi""",-5\r\n\'=cmd(),,0');
});
