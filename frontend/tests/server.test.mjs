import assert from 'node:assert/strict';
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import http from 'node:http';
import { tmpdir } from 'node:os';
import path from 'node:path';
import test, { after, before } from 'node:test';
import { start } from '../server.mjs';

const dist = mkdtempSync(path.join(tmpdir(), 'dist-'));
let server;

const get = (url, headers = {}, method = 'GET') => new Promise((resolve, reject) => {
  http.request({ port: server.address().port, path: url, headers, method }, (res) => {
    const parts = [];
    res.on('data', (d) => parts.push(d)).on('end', () => resolve({ status: res.statusCode, headers: res.headers, body: Buffer.concat(parts) }));
  }).on('error', reject).end();
});

before(async () => {
  mkdirSync(path.join(dist, 'assets'));
  writeFileSync(path.join(dist, 'index.html'), '<!doctype html><title>app</title>');
  writeFileSync(path.join(dist, 'assets', 'app-1a2b.js'), `console.log(${JSON.stringify('x'.repeat(5000))})`);
  server = await start({ port: 0, host: '127.0.0.1', dist, cert: '', key: '' });
});
after(() => { server.close(); rmSync(dist, { recursive: true }); });

test('page addresses get the app, missing files get a 404', async () => {
  const page = await get('/server-manager?server=dev');
  assert.equal(page.status, 200);
  assert.match(page.headers['content-type'], /text\/html/);
  assert.equal(page.headers['cache-control'], 'no-cache');
  assert.equal(page.headers['x-content-type-options'], 'nosniff');
  assert.equal((await get('/assets/app-old.js')).status, 404);
  assert.equal((await get('/logo-gone.png')).status, 404);
  assert.equal((await get('/../server.mjs')).status, 404);
  assert.equal((await get('/%E0%A4%A')).status, 400);
  assert.equal((await get('/', {}, 'POST')).status, 405);
});

test('assets are compressed, cached for good and answered with 304', async () => {
  const plain = await get('/assets/app-1a2b.js');
  const br = await get('/assets/app-1a2b.js', { 'accept-encoding': 'gzip, br' });
  assert.equal(plain.headers['content-encoding'], undefined);
  assert.equal(br.headers['content-encoding'], 'br');
  assert.ok(br.body.length < plain.body.length);
  assert.match(plain.headers['cache-control'], /immutable/);
  assert.equal((await get('/assets/app-1a2b.js', { 'accept-encoding': 'br;q=0, gzip' })).headers['content-encoding'], 'gzip');
  const again = await get('/assets/app-1a2b.js', { 'if-none-match': plain.headers.etag });
  assert.equal(again.status, 304);
  assert.equal(again.body.length, 0);
});
