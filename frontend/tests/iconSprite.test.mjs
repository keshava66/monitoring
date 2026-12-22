import assert from 'node:assert/strict';
import { test } from 'node:test';
import { toSprite, toSymbol } from '../src/utils/iconSprite.js';

test('colours become the text colour, "none" stays none', () => {
  const out = toSymbol('icon-a', '<svg viewBox="0 0 32 32"><path fill="#000" stroke="black" d="M0 0"/><path fill="none" d="M1 1"/></svg>');
  assert.equal(out, '<symbol id="icon-a" viewBox="0 0 32 32"><path fill="currentColor" stroke="currentColor" d="M0 0"/><path fill="none" d="M1 1"/></symbol>');
});

test('the outer svg settings still hold, and a size without viewBox becomes one', () => {
  const out = toSymbol('icon-b', '<?xml version="1.0"?><!-- made by hand --><svg width="20" height="10" fill="none"><path fill="black" d="M0 0"/></svg>');
  assert.equal(out, '<symbol id="icon-b" viewBox="0 0 20 10"><g fill="none"><path fill="currentColor" d="M0 0"/></g></symbol>');
});

test('class rules are written onto their elements and the style sheet goes', () => {
  const out = toSymbol('icon-c', `<svg viewBox="0 0 32 32"><defs><style type="text/css">
    .cls-1{fill:#000;stroke-width:0px;}
    .st0, .st1 { fill-rule:evenodd }
  </style></defs><path class="cls-1" d="M0 0"/><path class="st1" style="opacity:.5" d="M1 1"/></svg>`);
  assert.doesNotMatch(out, /<style|class=/);
  assert.match(out, /<path d="M0 0" style="fill:currentColor;stroke-width:0px;"\/>/);
  assert.match(out, /<path d="M1 1" style="fill-rule:evenodd;opacity:.5;"\/>/);
});

test('ids and references stay inside their own icon', () => {
  const out = toSymbol('icon-d', `<svg viewBox="0 0 32 32"><style>.st0{clip-path:url(#c);}</style>
    <defs><rect id="r" width="4" height="4"/></defs><clipPath id="c"><use xlink:href="#r"/></clipPath>
    <g class="st0" mask="url( #m )"><path d="M0 0"/></g></svg>`);
  assert.match(out, /<rect id="icon-d-r"/);
  assert.match(out, /<clipPath id="icon-d-c"><use href="#icon-d-r"\/><\/clipPath>/);
  assert.match(out, /<g mask="url\(#icon-d-m\)" style="clip-path:url\(#icon-d-c\);">/);
});

test('every icon shipped with the app converts', async () => {
  const { readdirSync, readFileSync } = await import('node:fs');
  const dir = new URL('../src/assets/icons/', import.meta.url);
  const files = Object.fromEntries(readdirSync(dir).map((f) => [`icon-${f}`, readFileSync(new URL(f, dir), 'utf8')]));
  const sprite = toSprite(files);
  assert.equal(sprite.match(/<symbol /g).length, Object.keys(files).length);
  assert.doesNotMatch(sprite, /<style|class="|<\?xml|fill="#|fill="black"|stroke="#/i);
  const ids = [...sprite.matchAll(/ id="([^"]+)"/g)].map((m) => m[1]);
  assert.equal(new Set(ids).size, ids.length, 'ids are unique across icons');
  [...sprite.matchAll(/(?:href="#|url\(#)([^")]+)/g)].forEach(([, ref]) => assert.ok(ids.includes(ref), `points at nothing: ${ref}`));
});
