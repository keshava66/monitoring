import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import http from 'node:http';
import http2 from 'node:http2';
import https from 'node:https';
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

test('over TLS it speaks HTTP/2 and HTTP/1.1, and stops without waiting for idle browsers', async (t) => {
  const [cert, key] = ['cert.pem', 'key.pem'].map((f) => path.join(dist, f));
  try {
    execFileSync('openssl', ['req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1', '-subj', '/CN=localhost', '-addext', 'subjectAltName=DNS:localhost', '-keyout', key, '-out', cert], { stdio: 'ignore' });
  } catch { t.skip('openssl is not installed'); return; }
  const secure = await start({ port: 0, host: '127.0.0.1', dist, cert, key });
  const { port } = secure.address();
  const ca = readFileSync(cert);

  const session = http2.connect(`https://localhost:${port}`, { ca });
  const seen = await new Promise((resolve, reject) => {
    let body = '';
    const req = session.request({ ':path': '/dashboard' });
    req.on('response', (h) => { req.status = h[':status']; }).on('data', (d) => { body += d; }).on('end', () => resolve({ status: req.status, body })).on('error', reject).end();
  });
  assert.equal(seen.status, 200);
  assert.match(seen.body, /<title>app/);

  const agent = new https.Agent({ keepAlive: true });
  const old = await new Promise((resolve, reject) => {
    https.get({ host: 'localhost', port, path: '/assets/app-1a2b.js', ca, agent }, (res) => { res.resume().on('end', () => resolve(res)); }).on('error', reject);
  });
  assert.equal(old.statusCode, 200);
  assert.equal(old.httpVersion, '1.1');

  const asked = Date.now();
  await secure.stop();
  assert.ok(Date.now() - asked < 3000, 'both connections were still open');
  agent.destroy();
  session.destroy();
});
