// Serves the production build (dist/). Started by linux_manage/frontend.sh.
//
// Every file is read into memory once, at start. Nothing is opened per request
// (the `serve` package leaks a file handle on each cached page load until the
// process dies), and a new build can replace dist/ while this one keeps
// answering with a complete, matching set of files.
//
// Env: PORT (8502), HOST (0.0.0.0), TLS_CERT + TLS_KEY (PEM paths, HTTPS when
// both are set, picked up again when renewed), DIST_DIR (./dist)

import { createHash } from 'node:crypto';
import { readFileSync, readdirSync, statSync } from 'node:fs';
import http from 'node:http';
import http2 from 'node:http2';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { promisify } from 'node:util';
import zlib from 'node:zlib';

const env = process.env;
const PORT = Number(env.PORT || 8502);
const HOST = env.HOST || '0.0.0.0';
const DIST = path.resolve(env.DIST_DIR || path.join(path.dirname(fileURLToPath(import.meta.url)), 'dist'));
const SHUTDOWN_MS = 10_000;
const CERT_CHECK_MS = 60 * 60 * 1000;
const KEEP_ALIVE_MS = 75_000; // a reused connection skips the TLS handshake

const TYPES = {
  '.html': 'text/html; charset=utf-8', '.js': 'text/javascript; charset=utf-8', '.css': 'text/css; charset=utf-8',
  '.json': 'application/json; charset=utf-8', '.svg': 'image/svg+xml', '.png': 'image/png', '.webp': 'image/webp',
  '.ico': 'image/x-icon', '.woff2': 'font/woff2', '.txt': 'text/plain; charset=utf-8',
};
const COMPRESS = new Set(['.html', '.js', '.css', '.json', '.svg', '.txt']);
const SECURITY = {
  'X-Content-Type-Options': 'nosniff',
  'Referrer-Policy': 'strict-origin-when-cross-origin',
  // SAMEORIGIN, not DENY: silent sign-in renews tokens in a hidden frame of this site.
  'X-Frame-Options': 'SAMEORIGIN',
  'Content-Security-Policy': "frame-ancestors 'self'; object-src 'none'; base-uri 'self'",
  'Strict-Transport-Security': 'max-age=31536000; includeSubDomains',
};

const cacheFor = (url) => {
  if (url.startsWith('/assets/')) return 'public, max-age=31536000, immutable'; // the name changes with the content
  if (url.startsWith('/fonts/')) return 'public, max-age=2592000';
  if (url.endsWith('.html')) return 'no-cache';
  return 'public, max-age=86400';
};

async function load(dir) {
  const files = new Map();
  const names = readdirSync(dir, { recursive: true }).filter((n) => statSync(path.join(dir, n)).isFile());
  // One at a time: compressing everything at once costs hundreds of MB for nothing.
  for (const name of names) {
    const url = `/${name.split(path.sep).join('/')}`;
    const ext = path.extname(name).toLowerCase();
    const body = readFileSync(path.join(dir, name));
    const file = {
      body, type: TYPES[ext] || 'application/octet-stream', cache: cacheFor(url),
      etag: `"${createHash('sha256').update(body).digest('base64url').slice(0, 24)}"`,
    };
    if (COMPRESS.has(ext) && body.length > 1024) {
      [file.br, file.gzip] = await Promise.all([
        promisify(zlib.brotliCompress)(body, { params: { [zlib.constants.BROTLI_PARAM_QUALITY]: 9 } }),
        promisify(zlib.gzip)(body, { level: 9 }),
      ]);
    }
    files.set(url, file);
  }
  return files;
}

export function handler(files) {
  return (req, res) => {
    const send = (status, headers, body) => {
      res.writeHead(status, { ...SECURITY, ...headers });
      res.end(req.method === 'HEAD' ? undefined : body);
    };
    if (req.method !== 'GET' && req.method !== 'HEAD') { send(405, { Allow: 'GET, HEAD' }); return; }
    let url;
    try { url = decodeURIComponent(req.url.split('?')[0]); } catch { send(400, {}); return; }
    let file = files.get(url);
    if (!file) {
      // A page address is the app's to handle. A missing file is just missing:
      // answering it with the page would hand HTML to a script tag.
      if (path.extname(url) || url.startsWith('/assets/')) {
        send(404, { 'Content-Type': 'text/plain; charset=utf-8', 'Cache-Control': 'no-store' }, 'Not found');
        return;
      }
      file = files.get('/index.html');
    }
    const headers = { 'Content-Type': file.type, 'Cache-Control': file.cache, ETag: file.etag };
    if (file.gzip) headers.Vary = 'Accept-Encoding';
    const seen = (req.headers['if-none-match'] || '').split(',').map((t) => t.trim().replace(/^W\//, ''));
    if (seen.includes(file.etag)) { send(304, headers); return; }
    const accepts = String(req.headers['accept-encoding'] || '');
    const encoding = ['br', 'gzip'].find((e) => file[e] && new RegExp(`\\b${e}\\b(?!\\s*;\\s*q=0(?:\\.0+)?\\b)`).test(accepts));
    const body = encoding ? file[encoding] : file.body;
    if (encoding) headers['Content-Encoding'] = encoding;
    send(200, { ...headers, 'Content-Length': body.length }, body);
  };
}

export async function start({ port = PORT, host = HOST, dist = DIST, cert = env.TLS_CERT, key = env.TLS_KEY } = {}) {
  const files = await load(dist);
  if (!files.has('/index.html')) throw new Error(`no build in ${dist}`);
  const readPair = () => ({ cert: readFileSync(cert), key: readFileSync(key) });
  const secure = !!(cert && key);
  // Browsers speak HTTP/2 only over TLS: every file of a page then comes down one connection.
  const server = secure ? http2.createSecureServer({ ...readPair(), allowHTTP1: true }, handler(files)) : http.createServer(handler(files));
  server.keepAliveTimeout = KEEP_ALIVE_MS;
  if (secure) {
    let current = `${readPair().cert}`;
    setInterval(() => {
      try {
        const pair = readPair();
        if (`${pair.cert}` === current) return;
        server.setSecureContext(pair);
        current = `${pair.cert}`;
        console.log('TLS certificate renewed');
      } catch (err) { console.error(`Keeping the current TLS certificate: ${err.message}`); }
    }, CERT_CHECK_MS).unref();
  }
  const sessions = new Set();
  server.on('session', (s) => { sessions.add(s); s.once('close', () => sessions.delete(s)); });
  /** Stops taking requests, lets the running ones finish and hangs up on idle browsers. */
  server.stop = () => new Promise((resolve) => {
    server.close(resolve);
    server.closeIdleConnections?.();
    sessions.forEach((s) => s.close());
    setTimeout(() => { server.closeAllConnections?.(); sessions.forEach((s) => s.destroy()); resolve(); }, SHUTDOWN_MS).unref();
  });
  await new Promise((resolve, reject) => { server.once('error', reject); server.listen(port, host, resolve); });
  console.log(`Serving ${files.size} files from ${dist} on ${secure ? 'https' : 'http'}://${host}:${server.address().port}`);
  return server;
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  start().then((server) => {
    const stop = () => server.stop().then(() => process.exit(0));
    process.on('SIGTERM', stop);
    process.on('SIGINT', stop);
  }, (err) => {
    console.error(`Cannot start: ${err.message}`);
    process.exit(1);
  });
}
