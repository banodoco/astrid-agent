#!/usr/bin/env node
/** EA-3b browser-alpha-format witness: drive the real Safari through safaridriver
 * (WebDriver over HTTP) and prove on decoded canvas pixels that the VideoToolbox
 * HEVC-with-alpha copy moves and keeps its transparency over a solid underlay.
 *
 *   node tools/proof/ea3b/safari-ea3b.mjs --media artifacts --out artifacts
 *
 * The page it serves is tools/proof/ea3b/safari-ea3b.html. Every failed assertion
 * prints the exact values it saw and exits non-zero, so a failure on a virtualised
 * runner is quoted rather than smoothed over.
 */
import { execFileSync, spawn } from 'node:child_process';
import { createReadStream } from 'node:fs';
import { mkdir, stat, writeFile } from 'node:fs/promises';
import { createServer } from 'node:http';
import path from 'node:path';
import process from 'node:process';
import { fileURLToPath } from 'node:url';

const here = path.dirname(fileURLToPath(import.meta.url));
const argv = process.argv.slice(2);
const option = (name, fallback) => {
  const index = argv.indexOf(name);
  return index >= 0 && index + 1 < argv.length ? argv[index + 1] : fallback;
};
const mediaDir = path.resolve(option('--media', 'artifacts'));
const outDir = path.resolve(option('--out', 'artifacts'));
const pageDir = path.resolve(option('--page-dir', here));
const port = Number(option('--port', '4731'));
const driverPort = Number(option('--driver-port', '4444'));
const UNDERLAY = [255, 0, 255];
const failures = [];
const witness = (label, value) => {
  console.log(`EA3B-SAFARI ${label}: ${typeof value === 'string' ? value : JSON.stringify(value)}`);
};
const check = (ok, line) => {
  console.log(`${ok ? 'ok  ' : 'FAIL'} ${line}`);
  if (!ok) failures.push(line);
  return ok;
};
const rgb = value => (Array.isArray(value) ? `rgb(${value[0]},${value[1]},${value[2]}) alpha=${value[3]}` : String(value));
const isUnderlay = value => Array.isArray(value)
  && Math.abs(value[0] - UNDERLAY[0]) <= 8 && Math.abs(value[1] - UNDERLAY[1]) <= 8 && Math.abs(value[2] - UNDERLAY[2]) <= 8;
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));

const copyFile = path.join(mediaDir, 'clip-copy-alpha-hevc.mov');
const stillFile = path.join(mediaDir, 'clip-copy-alpha-still.png');
const pageFile = path.join(pageDir, 'safari-ea3b.html');

let driver = null;
let server = null;
let sessionId = null;
let exitCode = 1;

async function sizeOf(file) {
  try { return (await stat(file)).size; } catch { return 0; }
}

async function serveFile(file, type, req, res) {
  try {
    const value = await stat(file);
    res.setHeader('accept-ranges', 'bytes');
    const range = req.headers.range;
    const match = range ? /^bytes=(\d*)-(\d*)$/.exec(range.trim()) : null;
    if (match) {
      const start = match[1] ? Number(match[1]) : 0;
      const end = match[2] ? Number(match[2]) : value.size - 1;
      res.writeHead(206, {
        'content-type': type,
        'content-length': end - start + 1,
        'content-range': `bytes ${start}-${end}/${value.size}`,
      });
      createReadStream(file, { start, end }).pipe(res);
      return;
    }
    res.writeHead(200, { 'content-type': type, 'content-length': value.size });
    createReadStream(file).pipe(res);
  } catch (error) {
    res.writeHead(500, { 'content-type': 'text/plain' });
    res.end(`cannot read ${file}: ${error}`);
  }
}

async function webdriver(method, route, body) {
  const response = await fetch(`http://127.0.0.1:${driverPort}${route}`, {
    method,
    headers: { 'content-type': 'application/json; charset=utf-8' },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const text = await response.text();
  let json = null;
  try { json = text ? JSON.parse(text) : null; } catch { json = null; }
  if (!response.ok) {
    throw new Error(`WebDriver ${method} ${route} -> HTTP ${response.status} ${text}`);
  }
  if (json && json.value && json.value.error && !json.value.sessionId && !json.value.capabilities) {
    throw new Error(`WebDriver ${method} ${route} -> ${text}`);
  }
  return json;
}

const runSync = script => webdriver('POST', `/session/${sessionId}/execute/sync`, { script, args: [] })
  .then(result => result.value);
const runAsync = (script, args) => webdriver('POST', `/session/${sessionId}/execute/async`, { script, args })
  .then(result => {
    if (result.value && result.value.sampleError) throw new Error(result.value.sampleError);
    return result.value;
  });
const sampleAt = t => runAsync(
  'const done = arguments[arguments.length - 1];'
  + ' window.ea3b.sampleAt(arguments[0]).then(value => done(value), error => done({ sampleError: String(error) }));',
  [t]);

async function screenshot(name) {
  const result = await webdriver('GET', `/session/${sessionId}/screenshot`);
  const bytes = Buffer.from(result.value, 'base64');
  const file = path.join(outDir, `ea3b-${name}.png`);
  await writeFile(file, bytes);
  witness('screenshot', `${file} bytes=${bytes.length}`);
  return file;
}

async function waitForDriver(timeoutMs = 30000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    try {
      const response = await fetch(`http://127.0.0.1:${driverPort}/status`);
      if (response.ok) return await response.text();
    } catch { /* the driver is still starting */ }
    await sleep(500);
  }
  return null;
}

async function main() {
  await mkdir(outDir, { recursive: true });
  const copyBytes = await sizeOf(copyFile);
  const stillBytes = await sizeOf(stillFile);
  check(copyBytes > 0, `the VideoToolbox copy is present (${copyFile} ${copyBytes} bytes)`);
  check(stillBytes > 0, `the still fallback is present (${stillFile} ${stillBytes} bytes)`);
  witness('copy', { file: copyFile, bytes: copyBytes, still: stillFile, stillBytes });
  witness('page', pageFile);
  if (copyBytes === 0 || stillBytes === 0) return;

  witness('sw_vers', execFileSync('sw_vers', { encoding: 'utf8' }).trim().replace(/\n/g, ' | '));
  witness('safaridriver', execFileSync('/usr/bin/safaridriver', ['--version'], { encoding: 'utf8' }).trim());
  witness('xcodebuild', execFileSync('xcodebuild', ['-version'], { encoding: 'utf8' }).trim().replace(/\n/g, ' | '));

  try {
    const enabled = execFileSync('sudo', ['-n', '/usr/bin/safaridriver', '--enable'], { encoding: 'utf8' });
    witness('enable', `sudo -n /usr/bin/safaridriver --enable -> ok ${enabled.trim()}`);
  } catch (error) {
    witness('enable', `sudo -n /usr/bin/safaridriver --enable -> FAILED status=${error.status} stdout=${error.stdout} stderr=${error.stderr}`);
    check(false, 'safaridriver --enable');
    return;
  }

  server = createServer((req, res) => {
    const url = new URL(req.url, `http://127.0.0.1:${port}`);
    if (url.pathname === '/') { serveFile(pageFile, 'text/html; charset=utf-8', req, res); return; }
    if (url.pathname === '/media/clip-copy-alpha-hevc.mov') { serveFile(copyFile, 'video/quicktime', req, res); return; }
    if (url.pathname === '/media/clip-copy-alpha-still.png') { serveFile(stillFile, 'image/png', req, res); return; }
    res.writeHead(404, { 'content-type': 'text/plain' });
    res.end('not found');
  });
  await new Promise((resolve, reject) => {
    server.once('error', reject);
    server.listen(port, '127.0.0.1', resolve);
  });
  const pageUrl = `http://127.0.0.1:${port}/`;
  witness('server', pageUrl);

  driver = spawn('/usr/bin/safaridriver', ['-p', String(driverPort)], { stdio: ['ignore', 'pipe', 'pipe'] });
  driver.stdout.on('data', chunk => process.stdout.write(`[safaridriver] ${chunk}`));
  driver.stderr.on('data', chunk => process.stdout.write(`[safaridriver] ${chunk}`));
  const status = await waitForDriver();
  if (!status) {
    witness('driver-status', 'safaridriver never answered /status');
    check(false, 'safaridriver answered /status');
    return;
  }
  witness('driver-status', status);

  let session;
  try {
    session = await webdriver('POST', '/session', { capabilities: { alwaysMatch: { browserName: 'safari' } } });
  } catch (error) {
    witness('session-error', String(error && error.message ? error.message : error));
    check(false, 'Safari accepted a WebDriver session');
    return;
  }
  sessionId = session.value.sessionId;
  witness('session', { sessionId, capabilities: session.value.capabilities });
  witness('safari-version', String(session.value.capabilities.browserVersion));

  await webdriver('POST', `/session/${sessionId}/url`, { url: pageUrl });

  let ready = false;
  for (let attempt = 0; attempt < 60 && !ready; attempt++) {
    ready = await runSync('return Boolean(window.ea3b && window.ea3b.ready)');
    if (!ready) await sleep(500);
  }
  check(ready, 'the witness page reported ready');
  if (!ready) {
    witness('page-state', await runSync('return window.ea3b ? window.ea3b.state() : { missing: true, html: document.body.innerText.slice(0, 400) }'));
    return;
  }

  const meta = await runSync('return window.ea3b.meta()');
  witness('page-meta', meta);
  check(Math.abs(meta.duration - 2) < 0.6, `the copy reports a ~2 s duration (${meta.duration} s)`);
  check(meta.videoWidth === 320 && meta.videoHeight === 180, `the copy decodes at 320x180 (${meta.videoWidth}x${meta.videoHeight})`);
  check(meta.stillWidth > 0, `the still fallback decoded (${meta.stillWidth}x${meta.stillHeight})`);

  const first = await sampleAt(0.1);
  witness('sample-0.1s', first);
  const second = await sampleAt(1.5);
  witness('sample-1.5s', second);
  await screenshot('motion-0.1s');
  await screenshot('motion-1.5s');

  const motion = Math.abs(second.redCentroidX - first.redCentroidX);
  check(motion > 50, `the artwork moves between 0.1 s and 1.5 s (red centroid ${first.redCentroidX.toFixed(1)} -> ${second.redCentroidX.toFixed(1)}, ${motion.toFixed(1)} px)`);
  check(first.redPixels > 500, `the artwork decoded with red pixels (${first.redPixels})`);
  check(first.rawAlpha.outside === 0, `the transparent region of the decoded copy has alpha 0 (raw canvas alpha at (6,6) = ${first.rawAlpha.outside})`);
  check(first.rawAlpha.inside >= 247, `the artwork of the decoded copy is opaque (raw canvas alpha inside = ${first.rawAlpha.inside})`);
  check(first.rawAlpha.min <= 8 && first.rawAlpha.max >= 247, `the decoded copy carries both fully transparent and fully opaque pixels (min=${first.rawAlpha.min} max=${first.rawAlpha.max} transparent-px=${first.rawAlpha.transparentPixels} opaque-px=${first.rawAlpha.opaquePixels})`);
  check(isUnderlay(first.composite.transparent), `the underlay shows through the alpha region over the magenta underlay (${rgb(first.composite.transparent)})`);
  check(!isUnderlay(first.composite.inside), `the artwork covers the underlay (${rgb(first.composite.inside)})`);
  check(isUnderlay(second.composite.transparent), `the second frame keeps its transparency (${rgb(second.composite.transparent)})`);

  const trimStart = await sampleAt(0.4);
  const trimEnd = await sampleAt(1.0);
  witness('trim-0.4s', trimStart);
  witness('trim-1.0s', trimEnd);
  await screenshot('trim-1.0s');
  check(trimEnd.redCentroidX - trimStart.redCentroidX > 30, `the trimmed range [0.4 s, 1.0 s] still carries motion (red centroid ${trimStart.redCentroidX.toFixed(1)} -> ${trimEnd.redCentroidX.toFixed(1)})`);
  check(trimStart.rawAlpha.outside === 0 && trimEnd.rawAlpha.outside === 0, `both trimmed frames keep their transparency (alphas ${trimStart.rawAlpha.outside} / ${trimEnd.rawAlpha.outside})`);

  const fallbackMode = await runSync('return window.ea3b.useFallback(true)');
  const fallback = await runSync('return window.ea3b.sample()');
  witness('still-fallback', fallback);
  await screenshot('still-fallback');
  check(fallbackMode === 'still', `the still fallback is the visible source (${fallbackMode})`);
  check(isUnderlay(fallback.composite.transparent), `the still keeps its transparency over the underlay (${rgb(fallback.composite.transparent)})`);
  check(!isUnderlay(fallback.composite.inside), `the still artwork covers the underlay (${rgb(fallback.composite.inside)})`);
  check(fallback.rawAlpha.outside === 0 && fallback.rawAlpha.inside >= 247, `the still carries alpha (outside=${fallback.rawAlpha.outside} inside=${fallback.rawAlpha.inside})`);
  await runSync('window.ea3b.useFallback(false); return window.ea3b.mode || true;');

  witness('summary', { failures: failures.length, page: pageUrl });
}

try {
  await main();
  exitCode = failures.length === 0 ? 0 : 1;
} catch (error) {
  witness('error', String(error && error.stack ? error.stack : error));
  failures.push('uncaught failure');
  exitCode = 1;
} finally {
  if (sessionId) {
    try { await webdriver('DELETE', `/session/${sessionId}`); } catch { /* the session is going away anyway */ }
  }
  if (driver) driver.kill('SIGTERM');
  if (server) await new Promise(resolve => server.close(resolve));
  for (const line of failures) console.log(`EA3B-SAFARI failed: ${line}`);
  console.log(`EA3B-SAFARI result: ${failures.length === 0 ? 'PASS' : `FAIL (${failures.length})`}`);
  process.exit(exitCode);
}
