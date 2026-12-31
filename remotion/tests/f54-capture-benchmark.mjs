#!/usr/bin/env node
/**
 * F54 capture benchmark — the real Remotion frame worker, three lifecycle modes.
 *
 * Friction 54 (banodoco/astrid-dev#6795) lost a managed render during a custody
 * exchange, and the F54 worklist's items 6/7a ask one question before any
 * interface is locked: does the private Node frame worker and its Chromium child
 * actually stay warm, or are they retired — and what does each lifecycle cost?
 * This harness answers with measurements taken from the real worker, never with
 * an assertion that reuse happened.
 *
 * It drives the real worker over its own stdio protocol (the same request shape
 * astrid/core/execution/remotion_host_session.py writes), because the host
 * intercepts `release` and therefore cannot express the middle mode:
 *
 *   cold-both              a fresh worker process per request; Chromium cold too
 *   warm-node-cold-chrome  one worker process; `release` closes Chromium only
 *   warm-both              one worker process; Chromium retained across requests
 *
 * Every request renders one distinct, never-before-requested frame of one tiny
 * generated composition from one prebuilt input set, so the modes differ only in
 * lifecycle: the bundling work is identical in every request, and the
 * differentials between modes at the same frame index isolate Node startup from
 * Chromium startup instead of conflating them. Warm-up requests are recorded but
 * excluded from the measured set, so module and page-cache effects are equalised.
 *
 * Recorded per request: the actual process tree (pid, parent, group, session and
 * process start time) at every boundary — including Chromium descendants
 * observed live while the request is in flight; peak resident memory of the
 * tree; elapsed time; the renderer's own capture timings and the browser's own
 * ASTRID_FRAME_DIAG lines; the PNG frames (verified: real PNG, authored size,
 * distinct bytes per requested frame); whether Node and Chromium were reused or
 * retired; cleanup; and one fresh job afterwards (next readiness).
 *
 * The run refuses to render unless it is explicitly opted in, the platform is
 * Linux or macOS, and a real browser executable resolves. It never downloads a
 * browser, and it never renders on a machine that has not opted in.
 *
 * Venue (both are supported; the label is required so the evidence names it):
 *   Linux CPU, e.g. an AWS instance:
 *     node remotion/tests/f54-capture-benchmark.mjs run --opt-in \
 *       --venue-label aws-ec2-linux-cpu --browser /usr/bin/chromium \
 *       --report /tmp/f54-capture-benchmark.json
 *   GitHub-hosted macOS:
 *     (cd remotion && npx remotion browser ensure)
 *     BROWSER="$(find remotion/node_modules/.remotion/chrome-headless-shell \
 *       -name chrome-headless-shell -type f | head -1)"
 *     node remotion/tests/f54-capture-benchmark.mjs run --opt-in \
 *       --venue-label github-macos-latest --browser "$BROWSER" \
 *       --report /tmp/f54-capture-benchmark.json
 *
 * A machine may instead pass the browser in ASTRID_REMOTION_BROWSER_EXECUTABLE,
 * the variable production propagates to the worker. Prefer the browser Remotion
 * itself provisioned (`npx remotion browser ensure`); a full Chromium works too
 * but Remotion then launches it with its headless-shell mode.
 *
 * The checks that need no Chromium at all live in f54-capture-benchmark.test.mjs,
 * and `check-project` bundles the generated project with the pinned Remotion CLI
 * without launching a browser at all.
 */
import {createHash} from 'node:crypto';
import {existsSync, mkdirSync, mkdtempSync, readFileSync, readdirSync, rmSync, statSync, symlinkSync,
  writeFileSync} from 'node:fs';
import net from 'node:net';
import os from 'node:os';
import path from 'node:path';
import {spawn, spawnSync} from 'node:child_process';
import {fileURLToPath, pathToFileURL} from 'node:url';

export const SCHEMA = 'astrid.f54-capture-benchmark/v1';
export const COMPOSITION_ID = 'F54Capture';
export const RESOLUTION = [96, 54];
export const FPS = 24;
export const DURATION_IN_FRAMES = 48;
export const MODES = ['cold-both', 'warm-node-cold-chrome', 'warm-both'];
export const REPO_ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..', '..');
export const REMOTION_ROOT = path.join(REPO_ROOT, 'remotion');
export const WORKER_SOURCE = path.join(REMOTION_ROOT, 'src', 'astrid-frame-worker.mjs');
export const SHARED_BROWSER_SOURCE = path.join(REMOTION_ROOT, 'shared-browser.mjs');
export const PROJECT_MODULES = path.join(REMOTION_ROOT, 'node_modules');
export const PNG_SIGNATURE = '89504e470d0a1a0a';

// --------------------------------------------------------------------------
// Digests. A digest is the identity of the bytes the renderer read.
// --------------------------------------------------------------------------

export function sha256Buffer(buffer) {
  return createHash('sha256').update(buffer).digest('hex');
}

export function sha256File(file) {
  return sha256Buffer(readFileSync(file));
}

/** One digest over named files, so a project's bytes have one identity. */
export function treeDigest(root, relativePaths) {
  const rows = [...relativePaths].sort()
    .map(relative => `${relative} ${sha256File(path.join(root, relative))}`);
  return sha256Buffer(Buffer.from(rows.join('\n')));
}

// --------------------------------------------------------------------------
// Pure planning and validation, shared with the browser-free checks.
// --------------------------------------------------------------------------

export function lifecycleFor(mode) {
  switch (mode) {
    case 'cold-both': return {reuse_node: false, release_after_request: false};
    case 'warm-node-cold-chrome': return {reuse_node: true, release_after_request: true};
    case 'warm-both': return {reuse_node: true, release_after_request: false};
    default: throw new Error(`unknown mode: ${mode}`);
  }
}

/** Warm-up requests first, then the measured ones; one distinct frame each. */
export function planRequests({repetitions, warmup}) {
  if (!Number.isInteger(repetitions) || repetitions < 1) throw new Error('repetitions must be a positive integer');
  if (!Number.isInteger(warmup) || warmup < 0) throw new Error('warmup must be a non-negative integer');
  const plan = [];
  for (let index = 0; index < warmup + repetitions; index += 1) {
    plan.push({index, frame: index, warmup: index < warmup});
  }
  return plan;
}

/** The same frame indexes in every mode: the identical inputs a comparison rests on. */
export function framesByMode({repetitions, warmup}) {
  const frames = planRequests({repetitions, warmup}).map(entry => entry.frame);
  return Object.fromEntries(MODES.map(mode => [mode, frames]));
}

/** The comparison-relevant identity of one request's inputs. */
export function comparisonInputs(inputs) {
  const keys = ['composition_id', 'frames', 'resolution', 'project_digest', 'props_sha256',
    'node_sha256', 'cli_sha256', 'worker_sha256', 'browser_sha256'];
  return Object.fromEntries(keys.map(key => [key, inputs[key] ?? null]));
}

export function pngInfo(buffer) {
  if (!Buffer.isBuffer(buffer) || buffer.length < 24) return null;
  if (buffer.subarray(0, 8).toString('hex') !== PNG_SIGNATURE) return null;
  if (buffer.subarray(12, 16).toString('ascii') !== 'IHDR') return null;
  return {width: buffer.readUInt32BE(16), height: buffer.readUInt32BE(20), bytes: buffer.length};
}

/** Every PNG in the output directory, verified as a real image of the authored size. */
export function verifyFrames(directory, {width, height}) {
  if (!existsSync(directory)) throw new Error(`no frame output directory: ${directory}`);
  const names = readdirSync(directory).filter(name => name.endsWith('.png')).sort();
  if (!names.length) throw new Error(`no frame output in ${directory}`);
  return names.map(name => {
    const buffer = readFileSync(path.join(directory, name));
    const info = pngInfo(buffer);
    if (info === null) throw new Error(`${name} is not a PNG image`);
    if (info.width !== width || info.height !== height) {
      throw new Error(`${name} is ${info.width}x${info.height}, expected ${width}x${height}`);
    }
    return {name, bytes: info.bytes, width: info.width, height: info.height, sha256: sha256Buffer(buffer)};
  });
}

export function readProcessTable({run = runPs, columns = PROCESS_COLUMNS} = {}) {
  const rows = [];
  for (const line of run(['-axo', columns]).split('\n')) {
    const match = /^\s*(\d+)\s+(\d+)\s+(\d+)\s+(\d+)\s+(\d+)\s+(.*\S)\s*$/.exec(line);
    if (match === null) continue;
    const [, pid, ppid, pgid, sid, rss, command] = match;
    const argv = command.split(/\s+/);
    rows.push({pid: Number(pid), ppid: Number(ppid), pgid: Number(pgid),
      sid: SESSION_OBSERVABLE && Number(sid) > 0 ? Number(sid) : null,
      rss_bytes: Number(rss) * 1024, executable: argv[0], name: path.basename(argv[0]), argv});
  }
  return rows;
}

export function findByPid(rows, pid) {
  return rows.find(row => row.pid === pid) ?? null;
}

/** Every live descendant of one process, nearest first. */
export function subtree(rows, rootPid) {
  const children = new Map();
  for (const row of rows) {
    if (!children.has(row.ppid)) children.set(row.ppid, []);
    children.get(row.ppid).push(row);
  }
  const found = [];
  const seen = new Set();
  const queue = [rootPid];
  while (queue.length) {
    for (const child of children.get(queue.shift()) ?? []) {
      if (seen.has(child.pid)) continue;
      seen.add(child.pid);
      found.push(child);
      queue.push(child.pid);
    }
  }
  return found;
}

export function isBrowserProcess(row, browserExecutable) {
  const wanted = path.basename(browserExecutable ?? '').toLowerCase();
  const text = `${row.executable} ${row.name}`.toLowerCase();
  if (wanted && text.includes(wanted)) return true;
  return /chrome|chromium|headless/.test(text);
}

/**
 * The browser Remotion launched, as opposed to a renderer, GPU or utility child
 * of it. Chrome's own children carry `--type=`; the process the worker spawned
 * does not, and it is the direct child of the worker.
 */
export function isMainBrowserProcess(row, browserExecutable) {
  if (!isBrowserProcess(row, browserExecutable)) return false;
  return !row.argv.some(value => value.startsWith('--type='));
}

/** The identity that distinguishes one browser run from another. */
export function browserIdentity(row) {
  if (row === null || row === undefined) return null;
  return `${row.pid}@${row.start_time ?? 'start-time-unknown'}`;
}

export function processStartTimes(pids, {run = runPs} = {}) {
  const list = [...new Set(pids)].filter(pid => Number.isInteger(pid) && pid > 0);
  if (!list.length) return {};
  const starts = {};
  for (const line of run(['-p', list.join(','), '-o', 'pid=,lstart=']).split('\n')) {
    const match = /^\s*(\d+)\s+(.*\S)\s*$/.exec(line);
    if (match !== null) starts[Number(match[1])] = match[2];
  }
  return starts;
}

// macOS ps has no `sid` keyword, and its `sess` column reports 0 for every
// process; Linux reports the session id. The session is recorded only where the
// venue really exposes it, and the record says which venues those are.
export const SESSION_KEYWORD = process.platform === 'darwin' ? 'sess' : 'sid';
export const SESSION_OBSERVABLE = process.platform !== 'darwin';
export const PROCESS_COLUMNS = `pid=,ppid=,pgid=,${SESSION_KEYWORD}=,rss=,command=`;

function runPs(args, {timeout = 15000} = {}) {
  const result = spawnSync('ps', args, {encoding: 'utf8', timeout});
  if (result.error) throw new Error(`ps failed: ${result.error.message}`);
  return result.stdout ?? '';
}

export function describeRow(row) {
  if (row === null || row === undefined) return null;
  return {pid: row.pid, ppid: row.ppid, pgid: row.pgid, sid: row.sid, rss_bytes: row.rss_bytes,
    name: row.name, executable: row.executable};
}

/** One process-tree boundary: the worker's own row plus every live descendant. */
export function boundary(label, rows, rootPid, observedPids = []) {
  const root = rootPid === null ? null : findByPid(rows, rootPid);
  const live = rootPid === null ? [] : subtree(rows, rootPid);
  const livePids = new Set([root?.pid, ...live.map(row => row.pid)].filter(Boolean));
  return {label, root_pid: rootPid, root: describeRow(root), descendants: live.map(describeRow),
    observed_pids_gone: [...new Set(observedPids)].filter(pid => !livePids.has(pid)),
    rss_bytes: [root, ...live].filter(Boolean).reduce((total, row) => total + row.rss_bytes, 0)};
}

// --------------------------------------------------------------------------
// Venue: opt-in, platform, and a real browser executable.
// --------------------------------------------------------------------------

export function requireOptIn({optIn, env = process.env}) {
  if (optIn === true || env.F54_CAPTURE_BENCHMARK_OPT_IN === '1') return;
  const error = new Error('the F54 capture benchmark is opt-in: pass --opt-in (or set '
    + 'F54_CAPTURE_BENCHMARK_OPT_IN=1) on a Linux CPU or hosted macOS machine with a real browser, '
    + 'and give --venue-label naming it');
  error.code = 'opt_in_required';
  throw error;
}

export function requirePlatform({platform = process.platform} = {}) {
  if (platform !== 'linux' && platform !== 'darwin') {
    const error = new Error(`the F54 capture benchmark runs on Linux CPU or macOS, not ${platform}`);
    error.code = 'unsupported_platform';
    throw error;
  }
}

/** The browser the worker will launch: an explicit path first, then the per-project download. */
export function resolveBrowser({explicit = null, env = process.env, remotionRoot = REMOTION_ROOT} = {}) {
  const candidates = [explicit, env.ASTRID_REMOTION_BROWSER_EXECUTABLE]
    .filter(value => typeof value === 'string' && value);
  const downloads = path.join(remotionRoot, 'node_modules', '.remotion', 'chrome-headless-shell');
  if (existsSync(downloads)) {
    for (const platformDir of readdirSync(downloads)) {
      for (const archDir of readdirSync(path.join(downloads, platformDir))) {
        candidates.push(path.join(downloads, platformDir, archDir, 'chrome-headless-shell'));
      }
    }
  }
  for (const candidate of candidates) {
    if (existsSync(candidate) && statSync(candidate).isFile()) return path.resolve(candidate);
  }
  const error = new Error('no real browser resolved: pass --browser <path> or set '
    + 'ASTRID_REMOTION_BROWSER_EXECUTABLE, and provision one with `npx remotion browser ensure`');
  error.code = 'browser_missing';
  throw error;
}

export function browserFacts(executable, {run = (args) => spawnSync(executable, args, {encoding: 'utf8', timeout: 30000})} = {}) {
  const result = run(['--version']);
  const text = `${result.stdout ?? ''}${result.stderr ?? ''}`.trim();
  return {executable, version: text ? text.split('\n')[0] : null, sha256: sha256File(executable),
    bytes: statSync(executable).size};
}

export function venueFacts({env = process.env, platform = process.platform} = {}) {
  const provenance = {};
  for (const name of ['GITHUB_ACTIONS', 'RUNNER_OS', 'RUNNER_ARCH', 'ImageOS', 'ImageVersion', 'CI',
    'AWS_REGION', 'AWS_DEFAULT_REGION', 'AWS_EXECUTION_ENV']) {
    if (env[name]) provenance[name] = env[name];
  }
  let cpuModel = null;
  try {
    cpuModel = os.cpus()[0]?.model ?? null;
  } catch { /* a container may not report one */ }
  return {platform, arch: process.arch, release: os.release(), type: os.type(), hostname: os.hostname(),
    cpus: os.cpus().length, total_memory_bytes: os.totalmem(), free_memory_bytes: os.freemem(),
    uptime_seconds: Math.round(os.uptime()), cpu_model: cpuModel, node: process.versions.node,
    process_columns: PROCESS_COLUMNS, session_observable: SESSION_OBSERVABLE,
    hosted_provenance: provenance};
}

// --------------------------------------------------------------------------
// The generated tiny Remotion project.
// --------------------------------------------------------------------------

const COMPOSITION_SOURCE = `import type {ReactElement} from 'react';
import {AbsoluteFill, useCurrentFrame} from 'remotion';
import {FrameProbe} from './FrameProbe';

// One deterministic identity per requested frame, from no external input: two
// requests for the same frame in different lifecycle modes must paint the same
// bytes, and two different frames must not.
export const F54Capture = (): ReactElement => {
  const frame = useCurrentFrame();
  const tint = (frame * 37) % 256;
  return (
    <AbsoluteFill style={{backgroundColor: \`rgb(\${tint}, 32, 64)\`}}>
      <AbsoluteFill style={{alignItems: 'center', justifyContent: 'center', color: 'white',
        fontFamily: 'monospace', fontSize: 18}}>
        F54 frame {frame}
      </AbsoluteFill>
      <FrameProbe />
    </AbsoluteFill>
  );
};
`;

const PROBE_SOURCE = `import type {ReactElement} from 'react';
import {useCurrentFrame} from 'remotion';

// The worker's opt-in per-request diagnostics collect ASTRID_FRAME_DIAG browser
// log lines; this is the browser's own statement of what it painted. Remotion
// also echoes every in-page log to the worker's stdout, tagged "[Tab 0, src/...]",
// so the host reads its replies out of a stream that carries prose too.
export const FrameProbe = (): ReactElement | null => {
  const frame = useCurrentFrame();
  console.log('ASTRID_FRAME_DIAG ' + JSON.stringify({frame, ua: navigator.userAgent,
    hardwareConcurrency: navigator.hardwareConcurrency}));
  return null;
};
`;

// The bundler entry is a .ts file, so it holds no JSX: the composition tree
// lives in Root.tsx, exactly as the product's own Remotion project does.
const INDEX_SOURCE = `import {registerRoot} from 'remotion';
import {Root} from './Root';

registerRoot(Root);
`;

const ROOT_SOURCE = `import type {ReactElement} from 'react';
import {Composition} from 'remotion';
import {F54Capture} from './F54Capture';

// Remotion's root renders compositions only, so the probe is a child of the
// composition rather than a sibling of it.
export const Root = (): ReactElement => (
  <Composition id="${COMPOSITION_ID}" component={F54Capture}
    durationInFrames={${DURATION_IN_FRAMES}} fps={${FPS}} width={${RESOLUTION[0]}} height={${RESOLUTION[1]}} />
);
`;

export const PROJECT_FILES = ['src/index.ts', 'src/Root.tsx', 'src/F54Capture.tsx', 'src/FrameProbe.tsx',
  'src/astrid-frame-worker.mjs', 'shared-browser.mjs', 'package.json', 'tsconfig.json'];

/**
 * Write the tiny project the worker renders. `nodeModules` is the directory to
 * link as the project's node_modules: the pinned Remotion install for a real run,
 * or a stub renderer for the browser-free protocol check.
 */
export function generateProject(root, {nodeModules = PROJECT_MODULES, workerSource = WORKER_SOURCE,
  sharedBrowserSource = SHARED_BROWSER_SOURCE} = {}) {
  const project = path.join(root, 'project');
  mkdirSync(path.join(project, 'src'), {recursive: true});
  writeFileSync(path.join(project, 'src', 'F54Capture.tsx'), COMPOSITION_SOURCE);
  writeFileSync(path.join(project, 'src', 'FrameProbe.tsx'), PROBE_SOURCE);
  writeFileSync(path.join(project, 'src', 'Root.tsx'), ROOT_SOURCE);
  writeFileSync(path.join(project, 'src', 'index.ts'), INDEX_SOURCE);
  writeFileSync(path.join(project, 'src', 'astrid-frame-worker.mjs'), readFileSync(workerSource));
  writeFileSync(path.join(project, 'shared-browser.mjs'), readFileSync(sharedBrowserSource));
  writeFileSync(path.join(project, 'package.json'), `${JSON.stringify({
    name: 'f54-capture-benchmark', version: '0.0.0', private: true, type: 'module'}, null, 2)}\n`);
  writeFileSync(path.join(project, 'tsconfig.json'), `${JSON.stringify({compilerOptions: {
    target: 'ES2020', module: 'ESNext', moduleResolution: 'bundler', jsx: 'react-jsx',
    strict: false, skipLibCheck: true, noEmit: true, esModuleInterop: true}}, null, 2)}\n`);
  mkdirSync(nodeModules, {recursive: true});
  symlinkSync(nodeModules, path.join(project, 'node_modules'), 'dir');
  return {project, composition_id: COMPOSITION_ID,
    worker: path.join(project, 'src', 'astrid-frame-worker.mjs'),
    remotion_cli: path.join(project, 'node_modules', '@remotion', 'cli', 'remotion-cli.js'),
    digest: treeDigest(project, PROJECT_FILES), files: PROJECT_FILES};
}

// --------------------------------------------------------------------------
// The worker session: ndjson over stdio, in its own process group.
// --------------------------------------------------------------------------

// The worker writes its replies as ndjson, but not only replies: Remotion echoes
// every in-page console log to the same stdout, so a render's stream carries
// prose such as `[Tab 0, src/FrameProbe.tsx:7] ASTRID_FRAME_DIAG {...}` between
// the frames. Bounded, so a chatty render cannot grow the record without limit.
const WORKER_OUTPUT_LINES = 20;
const WORKER_OUTPUT_LINE_CHARS = 1024;
const WORKER_OUTPUT_BYTES = 4096;

/** A reply is a JSON object with a boolean `ok`; prose is never a reply. */
export function isProtocolFrame(value) {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
    && typeof value.ok === 'boolean';
}

/**
 * Remotion's own echo of an in-page console log: it prints
 * `[Tab 0, src/FrameProbe.tsx:7] <text>`, or `[Tab 0] <text>` when the page
 * has no source-mapped tag, to the worker's stdout regardless of log level.
 */
export function isRendererEcho(line) {
  return /^\[Tab \d+[,\]]/.test(line);
}

/**
 * The worker's own words for a refused request, never empty. The worker reports
 * `error` (the message), `error_details`, its cleanup failure and its findings;
 * a reader of the report must see the cause, not `()`.
 */
export function replyFailureText(reply) {
  if (typeof reply === 'string' && reply) return reply.slice(0, 2048);
  if (reply === null || typeof reply !== 'object') return `the worker did not answer (${String(reply)})`;
  const parts = [];
  if (typeof reply.error === 'string' && reply.error) parts.push(reply.error);
  const details = reply.error_details;
  if (details !== null && typeof details === 'object') {
    const name = typeof details.name === 'string' && details.name ? details.name : 'Error';
    const message = typeof details.message === 'string' ? details.message : '';
    if (message && !parts.some(part => part.includes(message))) parts.push(`${name}: ${message}`);
    if (typeof details.stack === 'string' && details.stack && !parts.some(part => part.includes(details.stack))) {
      parts.push(details.stack);
    }
  }
  if (typeof reply.cleanup_error === 'string' && reply.cleanup_error) {
    parts.push(`cleanup failed: ${reply.cleanup_error}`);
  }
  if (reply.cleanup_uncertain === true) parts.push('the worker could not confirm its own cleanup');
  if (typeof reply.parse_error === 'string' && reply.parse_error) {
    parts.push(`the worker wrote a line that is not JSON: ${reply.parse_error}`);
  }
  if (typeof reply.unparsable === 'string' && reply.unparsable) {
    parts.push(`the line was: ${reply.unparsable}`);
  }
  const findings = Array.isArray(reply.findings) ? reply.findings : [];
  if (findings.length) {
    const text = findings.map(finding => typeof finding === 'string' ? finding : JSON.stringify(finding)).join('; ');
    parts.push(`findings: ${text}`);
  }
  if (!parts.length) {
    parts.push(`the worker refused the request without a message (${JSON.stringify(reply).slice(0, 512)})`);
  }
  return parts.join(' — ').slice(0, 2048);
}

async function freePort() {
  return await new Promise((resolve, reject) => {
    const server = net.createServer();
    server.on('error', reject);
    server.listen(0, '127.0.0.1', () => {
      const {port} = server.address();
      server.close(() => resolve(port));
    });
  });
}

export class WorkerSession {
  constructor({label, nodePath, project, env}) {
    this.label = label;
    this.project = project;
    this.pending = [];
    this.buffer = '';
    this.stderr = '';
    this.unsolicited = [];
    // The worker's own prose, and the count of reply frames nobody asked for.
    this.output = [];
    this.output_total = 0;
    this.stray_frames = 0;
    this.exited = null;
    this.process = spawn(nodePath, [path.join(project, 'src', 'astrid-frame-worker.mjs')],
      {cwd: project, env, stdio: ['pipe', 'pipe', 'pipe'], detached: true});
    this.pid = this.process.pid;
    // A write after the child ends is an ordinary event here, never a crash.
    this.process.stdin.on('error', () => {});
    this.process.stdout.setEncoding('utf8');
    this.process.stdout.on('data', chunk => this.absorb(chunk));
    this.process.stderr.setEncoding('utf8');
    this.process.stderr.on('data', chunk => {
      this.stderr = `${this.stderr}${chunk}`.slice(-65536);
    });
    this.process.on('exit', (code, signal) => {
      this.exited = {code, signal};
      while (this.pending.length) {
        this.pending.shift().reject(new Error(`worker ${label} exited (code ${code}, signal ${signal})`));
      }
    });
  }

  absorb(chunk) {
    this.buffer += chunk;
    let newline = this.buffer.indexOf('\n');
    while (newline >= 0) {
      const line = this.buffer.slice(0, newline);
      this.buffer = this.buffer.slice(newline + 1);
      if (line.trim()) this.frame(line);
      newline = this.buffer.indexOf('\n');
    }
  }

  /**
   * One stdout line. A line that is not a protocol reply is the worker's own
   * output: it is kept as diagnostics and answers nothing. Consuming prose as a
   * reply is what desynchronised the hosted run — every request then read the
   * line before its own, so a render that succeeded was recorded as a
   * WorkerError with no message and no frames.
   */
  frame(line) {
    this.output_total += 1;
    this.output.push({n: this.output_total, text: line.slice(0, WORKER_OUTPUT_LINE_CHARS)});
    if (this.output.length > WORKER_OUTPUT_LINES) this.output.shift();
    if (isRendererEcho(line)) return;
    let parsed = null;
    try {
      parsed = JSON.parse(line);
    } catch { parsed = null; }
    if (!isProtocolFrame(parsed)) return;
    const waiter = this.pending.shift();
    if (waiter) waiter.resolve(parsed);
    else {
      this.stray_frames += 1;
      this.unsolicited.push(parsed);
    }
  }

  /** A cursor into the worker's stdout, so one request can quote its own lines. */
  outputCursor() {
    return this.output_total;
  }

  /** What the worker wrote between `cursor` and now, bounded and never empty. */
  outputSince(cursor) {
    const at = Number.isInteger(cursor) ? cursor : 0;
    const lines = this.output.filter(entry => entry.n > at).map(entry => entry.text);
    let text = '';
    for (const line of lines) {
      if (text.length >= WORKER_OUTPUT_BYTES) break;
      text += `${text ? '\n' : ''}${line.slice(0, WORKER_OUTPUT_BYTES - text.length - 1)}`;
    }
    return {stdout_lines: this.output_total - at, stdout_text: text};
  }

  /** Send one request, sampling the process table while it is in flight. */
  async send(request, {timeoutMs, sampleMs, onSample} = {}) {
    let timer = null;
    // The boundary of this request's stdout, so a failure can quote what the
    // worker wrote while it was in flight rather than only the last line.
    const cursor = this.outputCursor();
    const strayBefore = this.stray_frames;
    const reply = new Promise((resolve, reject) => {
      const entry = {resolve: null, reject};
      entry.resolve = value => {
        clearTimeout(timer);
        resolve(value);
      };
      this.pending.push(entry);
      timer = setTimeout(() => {
        const index = this.pending.indexOf(entry);
        if (index >= 0) this.pending.splice(index, 1);
        this.kill('SIGKILL');
        const error = new Error(`worker ${this.label} request timed out after ${timeoutMs} ms`);
        error.code = 'request_timeout';
        error.stderr = this.stderr.slice(-2048);
        error.worker_output = {...this.outputSince(cursor), stray_frames: this.stray_frames - strayBefore};
        reject(error);
      }, timeoutMs);
    });
    this.process.stdin.write(`${JSON.stringify(request)}\n`);
    let sampling = false;
    const sampler = onSample === undefined ? null : setInterval(async () => {
      if (sampling) return;
      sampling = true;
      try {
        onSample(await readProcessTableAsync());
      } catch { /* a sampling miss never fails the request */ } finally {
        sampling = false;
      }
    }, sampleMs);
    try {
      return await reply;
    } finally {
      clearInterval(sampler);
    }
  }

  kill(signal) {
    try {
      process.kill(-this.pid, signal);
    } catch { /* the group may already be gone */ }
  }

  async waitForExit(deadlineMs) {
    const deadline = Date.now() + deadlineMs;
    while (this.exited === null && Date.now() < deadline) {
      await new Promise(resolve => setTimeout(resolve, 50));
    }
    return this.exited;
  }

  async close({graceMs = 15000} = {}) {
    if (this.exited === null) {
      try {
        await this.send({type: 'shutdown'}, {timeoutMs: graceMs});
      } catch { /* fall through to the process-group signal */ }
    }
    if (await this.waitForExit(graceMs) === null) {
      this.kill('SIGTERM');
      if (await this.waitForExit(1000) === null) {
        this.kill('SIGKILL');
        await this.waitForExit(5000);
      }
    }
    for (const stream of [this.process.stdin, this.process.stdout, this.process.stderr]) {
      try {
        stream.destroy();
      } catch { /* already closed */ }
    }
    return this.exited;
  }
}

/** Sampling must not block the reply read, so the table is read asynchronously. */
export function readProcessTableAsync({command = 'ps', args = ['-axo', PROCESS_COLUMNS]} = {}) {
  return new Promise(resolve => {
    const child = spawn(command, args, {stdio: ['ignore', 'pipe', 'ignore']});
    let text = '';
    child.stdout.setEncoding('utf8');
    child.stdout.on('data', chunk => {
      text += chunk;
    });
    child.on('error', () => resolve([]));
    child.on('close', () => {
      try {
        resolve(readProcessTable({run: () => text}));
      } catch {
        resolve([]);
      }
    });
  });
}

// --------------------------------------------------------------------------
// The run.
// --------------------------------------------------------------------------

export function workerEnvironment({root, browser, env = process.env}) {
  const inherited = {};
  for (const name of ['HOME', 'LANG', 'LC_ALL', 'LC_CTYPE', 'PATH']) {
    if (env[name]) inherited[name] = env[name];
  }
  const workerRoot = path.join(root, 'worker');
  const temp = path.join(root, 'tmp');
  mkdirSync(workerRoot, {recursive: true, mode: 0o700});
  mkdirSync(temp, {recursive: true, mode: 0o700});
  return {...inherited, ASTRID_FRAME_WORKER_ROOT: workerRoot, TMPDIR: temp, TMP: temp, TEMP: temp,
    ASTRID_REMOTION_BROWSER_EXECUTABLE: browser};
}

function withStartTimes(rows) {
  const starts = processStartTimes(rows.map(row => row.pid));
  return rows.map(row => ({...row, start_time: starts[row.pid] ?? null}));
}

/** The request shape the host session writes, plus the worker's own diagnostics flag. */
export function renderRequest({project, remotionCli, nodePath, propsPath, outputDir, frame, port,
  browserExecutable = null, chromeMode = null, chromeDiagnostics = false}) {
  return {type: 'render', compositionId: COMPOSITION_ID, resolution: RESOLUTION, port,
    projectDir: project, nodeExecutable: nodePath, frames: [frame], remotionCli,
    propsPath, outputDir, environment: chromeDiagnostics ? {ASTRID_FRAME_WORKER_CHROME_DIAGNOSTICS: '1'} : {},
    diagnostics: true,
    // The worker honours this over the environment, so the venue's browser is
    // the one launched; the mode follows it unless the venue pins one.
    ...(browserExecutable ? {browserExecutable} : {}),
    ...(chromeMode ? {chromeMode} : {})};
}

export async function measureRequest({session, plan, mode, attemptRoot, nodePath, propsPath, remotionCli,
  browserExecutable, sampleMs, timeoutMs, observedPids, chromeMode = null,
  chromeDiagnostics = false}) {
  const requestId = `${mode}-r${plan.index}`;
  const outputDir = path.join(attemptRoot, 'frames', requestId);
  mkdirSync(outputDir, {recursive: true});
  const port = await freePort();
  // Every process seen in the worker's subtree, with where it was seen. The
  // before-request boundary is itself evidence that a browser was already
  // retained, and the after-response boundary catches one the samples missed.
  const seen = new Map();
  const see = (row, source) => {
    if (row === null || row === undefined) return;
    const known = seen.get(row.pid) ?? {row, sources: []};
    if (!known.sources.includes(source)) known.sources.push(source);
    seen.set(row.pid, known);
  };
  const beforeRows = readProcessTable();
  const before = boundary('before-request', beforeRows, session.pid, [...observedPids]);
  for (const row of [findByPid(beforeRows, session.pid), ...subtree(beforeRows, session.pid)]) {
    see(row, 'before-request');
  }
  const request = renderRequest({project: session.project, remotionCli, nodePath, propsPath,
    outputDir, frame: plan.frame, port, browserExecutable, chromeMode, chromeDiagnostics});
  const started = process.hrtime.bigint();
  // The stdout boundary of this request, so its record can quote the worker's
  // own lines instead of leaving a refusal unexplained.
  const stdoutCursor = session.outputCursor();
  const strayBefore = session.stray_frames;
  const samples = [];
  let peak = 0;
  let reply = null;
  let failure = null;
  try {
    reply = await session.send(request, {timeoutMs, sampleMs, onSample: rows => {
      const root = findByPid(rows, session.pid);
      const live = root === null ? [] : subtree(rows, session.pid);
      const total = [root, ...live].filter(Boolean).reduce((sum, row) => sum + row.rss_bytes, 0);
      peak = Math.max(peak, total);
      for (const row of [root, ...live]) {
        if (row === null) continue;
        observedPids.add(row.pid);
        see(row, 'sample');
        samples.push({pid: row.pid, ppid: row.ppid, pgid: row.pgid, sid: row.sid, name: row.name,
          rss_bytes: row.rss_bytes, browser: isBrowserProcess(row, browserExecutable)});
      }
    }});
  } catch (error) {
    failure = error;
  }
  const elapsedMs = Number(process.hrtime.bigint() - started) / 1e6;
  const workerOutput = failure?.worker_output ?? {...session.outputSince(stdoutCursor),
    stray_frames: session.stray_frames - strayBefore, stderr_tail: session.stderr.slice(-1024)};
  const rows = readProcessTable();
  const after = boundary('after-response', rows, session.pid, [...observedPids]);
  for (const row of [findByPid(rows, session.pid), ...subtree(rows, session.pid)]) {
    see(row, 'after-response');
  }
  const candidates = withStartTimes([...seen.values()].map(known => ({...known.row,
    sources: known.sources})))
    .filter(row => isMainBrowserProcess(row, browserExecutable));
  // Prefer the worker's own child, then the earliest seen process.
  const main = candidates.slice().sort((left, right) => {
    const leftDirect = left.ppid === session.pid ? 0 : 1;
    const rightDirect = right.ppid === session.pid ? 0 : 1;
    return leftDirect - rightDirect || left.pid - right.pid;
  })[0] ?? null;
  const browserPids = [...seen.keys()].filter(pid => isBrowserProcess(seen.get(pid).row, browserExecutable));
  const nodeRow = findByPid(rows, session.pid);
  const startTimes = processStartTimes([session.pid, ...(main === null ? [] : [main.pid])]);
  const record = {
    request_id: requestId, mode, repetition: plan.index, warmup: plan.warmup, frame: plan.frame,
    ok: reply?.ok === true, elapsed_ms: elapsedMs, peak_tree_rss_bytes: peak, request,
    node: {pid: session.pid, ppid: nodeRow?.ppid ?? null, pgid: nodeRow?.pgid ?? null,
      sid: nodeRow?.sid ?? null, start_time: startTimes[session.pid] ?? null,
      alive_after_response: nodeRow !== null},
    browser: {executable: browserExecutable, observed: main !== null,
      identity: main === null ? null : `${main.pid}@${startTimes[main.pid] ?? main.start_time ?? 'start-time-unknown'}`,
      main: main === null ? null : {pid: main.pid, ppid: main.ppid ?? null, pgid: main.pgid ?? null,
        sid: main.sid ?? null, start_time: startTimes[main.pid] ?? main.start_time ?? null,
        sources: main.sources, direct_child_of_worker: main.ppid === session.pid},
      pids: browserPids.map(pid => ({pid, sources: seen.get(pid).sources})),
      response_diagnostics: reply?.diagnostics?.browser ?? null},
    process_tree: {before_request: before, after_response: after},
    samples, inputs: {composition_id: COMPOSITION_ID, frames: [plan.frame], resolution: RESOLUTION,
      project_digest: null, props_sha256: null, node_sha256: null, cli_sha256: null,
      worker_sha256: null, browser_sha256: null, digest: null},
    frames: [], response: reply, worker_output: workerOutput, error: failure === null ? null : {name: failure.name,
      code: failure.code ?? null, message: String(failure.message).slice(0, 2048), stderr: failure.stderr ?? null},
  };
  if (reply !== null && reply.ok !== true) {
    // The worker's own account of the refusal, so the reason in the report is
    // the cause rather than `()`.
    record.error = {name: 'WorkerError', code: reply.cleanup_uncertain === true ? 'cleanup_uncertain' : null,
      message: replyFailureText(reply), stderr: session.stderr.slice(-2048)};
  }
  if (record.ok) {
    try {
      record.frames = verifyFrames(outputDir, {width: RESOLUTION[0], height: RESOLUTION[1]});
    } catch (error) {
      record.ok = false;
      record.error = {name: error.name, code: 'frame_output_invalid',
        message: String(error.message).slice(0, 2048), stderr: session.stderr.slice(-2048)};
    }
  }
  return record;
}

export function inputsDigest(inputs) {
  return sha256Buffer(Buffer.from(JSON.stringify(comparisonInputs(inputs))));
}

/** Which of `pids` are still in the process table, after a bounded wait. */
export async function absent(pids, {timeoutMs = 2000, sampleMs = 100} = {}) {
  const wanted = [...new Set(pids)].filter(pid => Number.isInteger(pid) && pid > 0);
  const started = process.hrtime.bigint();
  let remaining = wanted;
  for (;;) {
    const rows = readProcessTable();
    remaining = wanted.filter(pid => findByPid(rows, pid) !== null);
    if (!remaining.length || Number(process.hrtime.bigint() - started) / 1e6 >= timeoutMs) break;
    await new Promise(resolve => setTimeout(resolve, sampleMs));
  }
  return {remaining, waited_ms: Number(process.hrtime.bigint() - started) / 1e6};
}

/** The requests a plan says must exist, measured and warm-up alike. */
export function plannedRequests({modes = MODES, repetitions = 2, warmup = 1} = {}) {
  const perMode = planRequests({repetitions, warmup});
  return modes.flatMap(mode => perMode.map(entry => ({mode, ...entry, request_id: `${mode}-r${entry.index}`})));
}

/**
 * Why a request failed: the message the run recorded where it has one, and
 * otherwise the reply it kept beside it, read by the same rule the wire uses. A
 * bare "()" hides the one thing worth knowing — that the reply was not a reply.
 */
function failedReason(error, reply) {
  const message = typeof error?.message === 'string' ? error.message.trim() : '';
  if (message) return message;
  return reply === null || reply === undefined ? 'no reply' : replyFailureText(reply);
}

/** Fail-closed: what the run must show before its numbers mean anything. */
export function validateRun(record) {
  const reasons = [];
  const modes = record.modes ?? {};
  const plan = record.plan ?? {};
  const planned = plannedRequests({modes: plan.modes ?? [], repetitions: plan.repetitions ?? 0,
    warmup: plan.warmup ?? 0});
  const frames = [...new Set(planned.filter(entry => !entry.warmup).map(entry => entry.frame))];
  for (const mode of plan.modes ?? []) {
    const modeRecord = modes[mode];
    if (modeRecord === undefined) {
      reasons.push(`${mode}: the mode did not run`);
      continue;
    }
    const requests = modeRecord.requests ?? [];
    const wanted = planned.filter(entry => entry.mode === mode);
    const at = entry => requests.find(request => request.request_id === entry.request_id);
    for (const entry of wanted) {
      const request = at(entry);
      if (request === undefined) {
        reasons.push(`${entry.warmup ? 'warm-up ' : ''}${entry.request_id}: the planned request is missing from the record`);
        continue;
      }
      if (request.ok !== true) {
        reasons.push(`${entry.request_id}: ${entry.warmup ? 'the warm-up' : 'the request'} did not succeed `
          + `(${failedReason(request.error, request.response)})`);
      }
      if (!request.frames?.length) reasons.push(`${entry.request_id}: no frame output`);
      if (request.browser?.observed !== true || request.browser?.identity === null) {
        reasons.push(`${entry.request_id}: no main browser process was observed, so reuse and retirement are invisible`);
      }
      if (request.node?.alive_after_response !== true) {
        reasons.push(`${entry.request_id}: the worker process was already gone at its own response boundary`);
      }
      if (request.frames?.length && request.frames[0].name !== `frame-${request.frame}.png`) {
        reasons.push(`${entry.request_id}: frame output ${request.frames[0].name} is not the frame that was asked for`);
      }
    }
    for (const request of requests) {
      if (!wanted.some(entry => entry.request_id === request.request_id)) {
        reasons.push(`${request.request_id}: an unplanned request ran in ${mode}`);
      }
    }
    const measured = wanted.filter(entry => !entry.warmup).map(at).filter(Boolean);
    const digests = measured.map(request => request.frames?.[0]?.sha256).filter(Boolean);
    if (new Set(digests).size !== digests.length) {
      reasons.push(`${mode}: two requests produced byte-identical frames, so no frame was drawn uncached`);
    }
    const lifecycle = lifecycleFor(mode);
    const nodeIds = measured.map(request => `${request.node?.pid}@${request.node?.start_time}`);
    if (lifecycle.reuse_node) {
      if (new Set(nodeIds).size !== 1) {
        reasons.push(`${mode}: expected one retained Node process, saw ${new Set(nodeIds).size}`);
      }
    } else if (new Set(nodeIds).size !== nodeIds.length) {
      reasons.push(`${mode}: expected a fresh Node process per request`);
    }
    // Browser identity is the main process the worker launched — pid and start
    // time — never merely "some chrome process was seen"; warm-ups count,
    // because the warm-up is what opens the browser the run then reuses.
    const browserIds = wanted.map(at).filter(Boolean).map(request => request.browser?.identity);
    if (mode === 'warm-both') {
      if (new Set(browserIds).size !== 1) {
        reasons.push(`${mode}: the browser was not the same process (pid and start time) for every request, `
          + `so retention was not observed`);
      }
    } else if (new Set(browserIds).size !== browserIds.length) {
      reasons.push(`${mode}: a browser process was reused across requests, so the run was not cold`);
    }
    for (const retired of modeRecord.retirements ?? []) {
      if (!wanted.some(entry => entry.request_id === retired.request_id)) {
        reasons.push(`${mode}: a release was recorded for an unplanned request ${retired.request_id}`);
        continue;
      }
      if (retired.ok !== true) {
        reasons.push(`${mode} ${retired.request_id}: the release was not acknowledged (${retired.error ?? 'no reply'})`);
      }
      if ((retired.remaining ?? []).length) {
        reasons.push(`${mode} ${retired.request_id}: ${retired.remaining.length} browser process(es) were still live `
          + `after release`);
      }
      if (retired.node_alive !== true) {
        reasons.push(`${mode} ${retired.request_id}: release ended the Node process, so the mode did not retain it`);
      }
    }
    if (lifecycle.release_after_request) {
      for (const entry of wanted) {
        if (!(modeRecord.retirements ?? []).some(retired => retired.request_id === entry.request_id)) {
          reasons.push(`${mode} ${entry.request_id}: the release this mode depends on was not recorded`);
        }
      }
    }
    if (plan.readiness !== false) {
      if (modeRecord.readiness === null || modeRecord.readiness === undefined) {
        reasons.push(`${mode}: the next-job check after cleanup was not recorded`);
      } else if (modeRecord.readiness.ok !== true) {
        reasons.push(`${mode}: the next job after cleanup failed `
          + `(${failedReason(modeRecord.readiness.error, modeRecord.readiness.response)})`);
      } else if (modeRecord.readiness.sequence <= modeRecord.last_cleanup_sequence) {
        reasons.push(`${mode}: the next-job check ran before this mode's workers were cleaned up, so the `
          + `mode's processes were still present`);
      }
    }
  }
  for (const mode of Object.keys(modes)) {
    if (!(plan.modes ?? []).includes(mode)) reasons.push(`${mode}: an unplanned mode ran`);
  }
  const frameSets = new Set(Object.values(plan.frames_by_mode ?? {}).map(value => JSON.stringify(value)));
  if (frameSets.size > 1) reasons.push('the modes did not request the same frame inputs');
  for (const frame of frames) {
    const perMode = (plan.modes ?? []).map(mode => ({mode,
      request: (modes[mode]?.requests ?? []).find(entry => entry.frame === frame && !entry.warmup)}));
    if (perMode.some(({request}) => request === undefined || !request.frames?.length)) {
      reasons.push(`frame ${frame}: not every mode rendered it, so the modes cannot be compared`);
      continue;
    }
    const digests = perMode.map(({request}) => request.frames?.[0]?.sha256);
    if (new Set(digests).size !== 1) {
      reasons.push(`frame ${frame}: the modes drew different bytes from the same prebuilt frame inputs`);
    }
    const dirs = perMode.map(({request}) => request.request?.outputDir);
    if (new Set(dirs).size !== dirs.length) {
      reasons.push(`frame ${frame}: the modes shared an output directory, so a cached file could pass for a render`);
    }
  }
  const cleanup = record.cleanup ?? [];
  if (!cleanup.length) reasons.push('no worker cleanup was recorded, so no exit is evidenced');
  for (const entry of cleanup) {
    if (entry.exited?.code !== 0 || entry.exited?.signal !== null) {
      reasons.push(`cleanup ${entry.label}: the worker did not exit cleanly `
        + (entry.exited === null || entry.exited === undefined
          ? '(no exit was observed)'
          : `(code ${entry.exited.code}, signal ${entry.exited.signal})`));
    }
    if ((entry.remaining_pids ?? []).length) {
      reasons.push(`cleanup ${entry.label}: ${entry.remaining_pids.length} process(es) survived cleanup`);
    }
    if (entry.sequences_closed !== true) {
      reasons.push(`cleanup ${entry.label}: the session was still open when cleanup was recorded`);
    }
    if ((entry.stray_frames ?? 0) > 0) {
      reasons.push(`cleanup ${entry.label}: ${entry.stray_frames} worker reply frame(s) arrived that no `
        + `request was waiting for, so a reply may have been read against the wrong request`);
    }
  }
  // One worker at a time, in one pass: whatever is still open when a session
  // starts is a mode running beside another, and whatever is open at the end
  // never proved its own exit.
  const open = [];
  const overlaps = [];
  for (const event of record.events ?? []) {
    if (event.event === 'session-start') {
      if (open.length) overlaps.push(`${event.label} started while ${open.join(', ')} was still open`);
      open.push(event.label);
    } else if (event.event === 'session-end') {
      const index = open.indexOf(event.label);
      if (index < 0) reasons.push(`events ${event.label}: a session ended that never started`);
      else open.splice(index, 1);
    }
  }
  if (open.length) reasons.push(`events: ${open.length} session(s) were still open at the end of the run`);
  if (overlaps.length) {
    reasons.push(`events: two sessions overlapped, so one mode ran while another held a browser `
      + `(${overlaps.join('; ')})`);
  }
  for (const frame of frames) {
    for (const name of [`node_startup_frame_${frame}`, `chromium_start_frame_${frame}`]) {
      const delta = (record.deltas ?? {})[name];
      if (delta === undefined) reasons.push(`${name}: not recorded`);
      else if (delta.valid !== true) reasons.push(`${name}: not comparable — ${delta.reason}`);
    }
  }
  return reasons;
}

/**
 * The two differentials, each on identical prebuilt inputs and one frame.
 *
 * `frames` are the frame indices of the *measured* requests: warm-ups are
 * excluded from both sides, so no differential is ever quoted from a run whose
 * warm-up failed or whose comparison baseline is a warm-up.
 */
export function deltasBetween(modes, frames) {
  const deltas = {};
  const find = (mode, frame) => modes[mode]?.requests
    .find(entry => entry.frame === frame && !entry.warmup);
  const identical = (a, b) => a !== undefined && b !== undefined && a.ok === true && b.ok === true
    && typeof a.inputs?.digest === 'string' && a.inputs.digest === b.inputs?.digest;
  const startupInclusive = (mode, entry) => {
    if (entry === undefined) return null;
    if (lifecycleFor(mode).reuse_node) return entry.elapsed_ms;
    const load = entry.node_startup?.load_ms;
    return typeof load === 'number' && Number.isFinite(load) ? entry.elapsed_ms + load : null;
  };
  for (const frame of frames) {
    const cold = find('cold-both', frame);
    const nodeWarm = find('warm-node-cold-chrome', frame);
    const warm = find('warm-both', frame);
    const coldStartup = startupInclusive('cold-both', cold);
    const nodeWarmStartup = startupInclusive('warm-node-cold-chrome', nodeWarm);
    deltas[`node_startup_frame_${frame}`] = identical(cold, nodeWarm) && coldStartup !== null
      && nodeWarmStartup !== null
      ? {valid: true, frame, ms: coldStartup - nodeWarmStartup,
        cold_total_ms: coldStartup, cold_request_ms: cold.elapsed_ms,
        cold_launch_ms: cold.node_startup.load_ms, warm_node_request_ms: nodeWarm.elapsed_ms,
        warm_node_launch_ms: nodeWarm.node_startup?.load_ms ?? null,
        definition: 'from starting the worker process to this frame on disk, minus the same request with '
          + 'its worker already loaded; warm-ups excluded from both sides',
        premise: 'identical inputs; one bundle and one Chromium start in both; the warm-Node launch was '
          + 'paid before its warm-up and is reported but not counted'}
      : {valid: false, reason: 'the cold and warm-Node requests are missing, failed, did not read identical '
        + 'inputs, or a cold launch time was not recorded'};
    deltas[`chromium_start_frame_${frame}`] = identical(nodeWarm, warm)
      ? {valid: true, frame, ms: nodeWarm.elapsed_ms - warm.elapsed_ms,
        cold_chromium_request_ms: nodeWarm.elapsed_ms, warm_chromium_request_ms: warm.elapsed_ms,
        definition: 'one request with a cold Chromium minus the same request with the retained one; '
          + 'warm-ups excluded from both sides, Node launch excluded from both',
        premise: 'identical inputs; one retained Node and one bundle in both'}
      : {valid: false, reason: 'the cold-Chromium and warm requests are missing, failed, or did not read '
        + 'identical inputs'};
  }
  return deltas;
}

export async function runBenchmark({
  optIn, venueLabel, browser, report, root, repetitions = 2, warmup = 1, modes = MODES,
  requestTimeoutMs = 240000, sampleMs = 200, readiness = true, nodePath = process.execPath,
  chromeMode = null, chromeDiagnostics = false, keepRoot = false,
} = {}) {
  requireOptIn({optIn});
  requirePlatform();
  const runRoot = root ?? mkdtempSync(path.join(os.tmpdir(), 'f54-capture-benchmark-'));
  mkdirSync(runRoot, {recursive: true});
  const attemptRoot = path.join(runRoot, 'attempt');
  mkdirSync(attemptRoot, {recursive: true});
  const project = generateProject(runRoot);
  if (!existsSync(project.remotion_cli)) {
    const error = new Error(`the Remotion install is missing: run \`npm ci --prefix remotion\` (${PROJECT_MODULES})`);
    error.code = 'remotion_install_missing';
    throw error;
  }
  const propsPath = path.join(runRoot, 'props.json');
  writeFileSync(propsPath, `${JSON.stringify({benchmark: 'f54-capture', seed: 7})}\n`);
  const env = workerEnvironment({root: runRoot, browser});
  const record = {
    schema: SCHEMA, started_at: new Date().toISOString(), venue_label: venueLabel,
    venue: venueFacts(), browser: browserFacts(browser),
    plan: {modes, repetitions, warmup, readiness, frames_by_mode: framesByMode({repetitions, warmup})},
    run_root: runRoot, project: {path: project.project, digest: project.digest, files: project.files,
      worker_sha256: sha256File(project.worker), remotion_root: REMOTION_ROOT,
      remotion_install_present: existsSync(PROJECT_MODULES)},
    props_sha256: sha256File(propsPath), modes: {}, deltas: {}, cleanup: [], events: [],
    invalid_comparison: [], error: null, finished_at: null, duration_ms: null,
    run_root_kept: true, chrome: {mode: chromeMode, diagnostics: chromeDiagnostics},
  };
  const started = process.hrtime.bigint();
  const live = [];
  let sequence = 0;
  const recordEvent = (event, details = {}) => {
    sequence += 1;
    record.events.push({sequence, event, ...details});
    return sequence;
  };
  const openSession = (mode, label) => {
    const session = new WorkerSession({label, mode, nodePath, project: project.project, env});
    // The session's mode is the run's own bookkeeping: the wire never carries it
    // back, and a session without it makes the per-mode close below match
    // nothing, so a retained worker outlives its own next-job check.
    session.mode = mode;
    session.observed = new Set([session.pid]);
    session.recorded_exit = null;
    live.push(session);
    recordEvent('session-start', {label, mode, pid: session.pid});
    return session;
  };
  // A worker is closed where it was opened, and closed once: nothing of one
  // mode may still be running when its next-job check runs or while the next
  // mode starts, and closing twice must not invent a second exit. Whether the
  // session was still open is read before the close, never after it.
  const closeSession = async session => {
    if (session.recorded_exit !== null) return session.recorded_exit;
    const wasOpen = live.indexOf(session) >= 0;
    if (wasOpen) live.splice(live.indexOf(session), 1);
    let exited = null;
    // A close that fails is evidence to record, not an exception to lose the
    // rest of the run to: unobserved pids stay in the record and fail it.
    let gone = {remaining: [...session.observed], waited_ms: 0};
    let failure = null;
    try {
      exited = await session.close();
      gone = await absent([...session.observed]);
    } catch (error) {
      failure = error;
    }
    const sequence = recordEvent('session-end', {label: session.label, mode: session.mode, pid: session.pid});
    const entry = {label: session.label, mode: session.mode, pid: session.pid, exited,
      remaining_pids: gone.remaining, absence_waited_ms: gone.waited_ms, sequence,
      sequences_closed: wasOpen, stderr_tail: session.stderr.slice(-1024),
      // A reply frame the worker wrote with no request waiting for it means the
      // ndjson wire skipped ahead, so a reply may have been read against the
      // wrong request — the one failure that looks like success in the record.
      stray_frames: session.stray_frames};
    if (failure !== null) entry.close_error = String(failure.message).slice(0, 512);
    session.recorded_exit = entry;
    record.cleanup.push(entry);
    return entry;
  };
  const teardown = async () => {
    // The snapshot, not the live list: closeSession decides for itself which
    // sessions were still open, and emptying the list first would erase that.
    for (const session of [...live]) await closeSession(session);
  };
  let thrown = null;
  try {
    for (const mode of modes) {
      const lifecycle = lifecycleFor(mode);
      const modeRecord = {lifecycle, requests: [], retirements: [], readiness: null,
        last_cleanup_sequence: 0};
      record.modes[mode] = modeRecord;
      const plan = planRequests({repetitions, warmup});
      const batches = lifecycle.reuse_node ? [plan] : plan.map(entry => [entry]);
      for (const batch of batches) {
        const session = openSession(mode, `${mode}-${batch.map(entry => entry.index).join('-')}`);
        try {
          // Load without rendering: the handshake proves the worker module loaded
          // and its protocol answers before any browser exists.
          const loadStarted = process.hrtime.bigint();
          const handshake = await session.send({type: 'release'}, {timeoutMs: requestTimeoutMs});
          const loadMs = Number(process.hrtime.bigint() - loadStarted) / 1e6;
          for (const entry of batch) {
            const measured = await measureRequest({session, plan: entry, mode, attemptRoot, nodePath,
              propsPath, remotionCli: project.remotion_cli, browserExecutable: browser, sampleMs,
              timeoutMs: requestTimeoutMs, observedPids: session.observed, chromeMode, chromeDiagnostics});
            measured.node_startup = {handshake_ok: handshake.ok === true, handshake, load_ms: loadMs};
            measured.inputs = {...measured.inputs, project_digest: project.digest,
              props_sha256: record.props_sha256, node_sha256: sha256File(nodePath),
              cli_sha256: sha256File(project.remotion_cli), worker_sha256: sha256File(project.worker),
              browser_sha256: record.browser.sha256, browser_executable: browser, chrome_mode: chromeMode};
            measured.inputs.digest = inputsDigest(measured.inputs);
            modeRecord.requests.push(measured);
            recordEvent('request', {label: session.label, mode, request_id: measured.request_id,
              frame: measured.frame, ok: measured.ok === true});
            if (lifecycle.release_after_request) {
              const releaseStarted = process.hrtime.bigint();
              let reply = null;
              let failure = null;
              try {
                reply = await session.send({type: 'release'}, {timeoutMs: requestTimeoutMs});
              } catch (error) {
                failure = error;
              }
              recordEvent('release', {label: session.label, mode, request_id: measured.request_id,
                ok: reply?.ok === true});
              // The browser the request actually used, not every chrome process
              // that was ever seen under the worker.
              const identity = measured.browser?.main;
              const gone = await absent(identity === null || identity === undefined ? [] : [identity.pid]);
              modeRecord.retirements.push({request_id: measured.request_id, ok: reply?.ok === true,
                elapsed_ms: Number(process.hrtime.bigint() - releaseStarted) / 1e6,
                remaining: gone.remaining, absence_waited_ms: gone.waited_ms,
                browser_identity: measured.browser?.identity ?? null,
                node_alive: findByPid(readProcessTable(), session.pid) !== null,
                error: failure === null ? null : {name: failure.name, message: String(failure.message).slice(0, 512)}});
            }
          }
        } finally {
          if (!lifecycle.reuse_node) await closeSession(session);
        }
      }
      // This mode's workers are gone before its next-job check and before the
      // next mode starts, so no mode is measured with another mode's processes
      // still resident.
      for (const session of live.filter(candidate => candidate.mode === mode)) await closeSession(session);
      modeRecord.last_cleanup_sequence = record.cleanup
        .filter(entry => entry.mode === mode).reduce((max, entry) => Math.max(max, entry.sequence), 0);
      if (readiness) {
        const frame = warmup + repetitions;
        const session = openSession(mode, `${mode}-readiness`);
        try {
          const measured = await measureRequest({session, plan: {index: frame, frame, warmup: false}, mode,
            attemptRoot, nodePath, propsPath, remotionCli: project.remotion_cli, browserExecutable: browser,
            sampleMs, timeoutMs: requestTimeoutMs, observedPids: session.observed, chromeMode,
            chromeDiagnostics});
          modeRecord.readiness = {ok: measured.ok === true, elapsed_ms: measured.elapsed_ms, frame,
            request_id: measured.request_id, frames: measured.frames, error: measured.error,
            response: measured.response, node: measured.node, browser: measured.browser,
            sequence: recordEvent('readiness', {label: session.label, mode, ok: measured.ok === true})};
        } finally {
          await closeSession(session);
        }
      }
    }
    record.deltas = deltasBetween(record.modes,
      planRequests({repetitions, warmup}).filter(entry => !entry.warmup).map(entry => entry.frame));
  } catch (error) {
    thrown = error;
  } finally {
    await teardown();
    record.finished_at = new Date().toISOString();
    record.duration_ms = Number(process.hrtime.bigint() - started) / 1e6;
    if (thrown !== null) {
      record.error = {name: thrown.name ?? 'Error', code: thrown.code ?? null,
        message: String(thrown.message).slice(0, 2048), stack: String(thrown.stack ?? '').slice(-2048)};
    }
    record.invalid_comparison = validateRun(record);
  }
  const resolvedReport = report === null ? null : path.resolve(report);
  if (resolvedReport !== null) {
    mkdirSync(path.dirname(resolvedReport), {recursive: true});
    writeFileSync(resolvedReport, `${JSON.stringify(record, null, 2)}\n`);
    record.report = resolvedReport;
  }
  // Quiet success: a valid run keeps nothing but the record it wrote.
  const reportInsideRoot = resolvedReport !== null
    && (resolvedReport === runRoot || resolvedReport.startsWith(`${runRoot}${path.sep}`));
  if (!keepRoot && thrown === null && record.invalid_comparison.length === 0 && !reportInsideRoot) {
    rmSync(runRoot, {recursive: true, force: true});
    record.run_root_kept = false;
  }
  return record;
}

// --------------------------------------------------------------------------
// Browser-free check: the generated project builds with the pinned Remotion CLI.
// --------------------------------------------------------------------------

/** The worker's own bundle command, run once on the generated project. No browser. */
export function checkProject({report = null, json = false, root = null} = {}) {
  requirePlatform();
  if (!existsSync(PROJECT_MODULES)) {
    const error = new Error(`the Remotion install is missing: run \`npm ci --prefix remotion\` (${PROJECT_MODULES})`);
    error.code = 'remotion_install_missing';
    throw error;
  }
  const runRoot = root ?? mkdtempSync(path.join(os.tmpdir(), 'f54-bundle-check-'));
  mkdirSync(runRoot, {recursive: true});
  const project = generateProject(runRoot);
  const outDir = path.join(runRoot, 'bundle');
  const temp = path.join(runRoot, 'tmp');
  mkdirSync(temp, {recursive: true, mode: 0o700});
  const started = process.hrtime.bigint();
  const bundled = spawnSync(process.execPath,
    [project.remotion_cli, 'bundle', 'src/index.ts', '--out-dir', outDir, '--bundle-cache=false'],
    {cwd: project.project, env: {...process.env, TMPDIR: temp, TMP: temp, TEMP: temp},
      encoding: 'utf8', timeout: 600000});
  const durationMs = Number(process.hrtime.bigint() - started) / 1e6;
  const entries = existsSync(outDir) ? readdirSync(outDir).sort() : [];
  const record = {schema: 'astrid.f54-capture-benchmark/bundle-check/v1',
    created_at: new Date().toISOString(), venue: venueFacts(),
    project: {path: project.project, digest: project.digest, worker_sha256: sha256File(project.worker),
      cli_sha256: sha256File(project.remotion_cli), files: project.files},
    bundle: {exit_code: bundled.status, signal: bundled.signal ?? null, duration_ms: durationMs,
      entries: entries.length, sample: entries.slice(0, 8),
      stderr_tail: String(bundled.stderr ?? '').slice(-2048)},
    ok: bundled.status === 0 && entries.length > 0, renders: 0, browsers_launched: 0};
  if (record.ok) rmSync(runRoot, {recursive: true, force: true});
  else record.run_root = runRoot;
  if (report) {
    mkdirSync(path.dirname(path.resolve(report)), {recursive: true});
    writeFileSync(report, `${JSON.stringify(record, null, 2)}\n`);
    record.report = path.resolve(report);
  }
  process.stdout.write(`${record.ok ? 'ok' : 'FAILED'}: the generated project bundled with the pinned `
    + `Remotion CLI in ${Math.round(durationMs)} ms (${entries.length} bundle entries, no browser, no render)`
    + `${record.ok ? '' : `; kept at ${runRoot}`}\n`);
  if (json) process.stdout.write(`${JSON.stringify(record, null, 2)}\n`);
  return record;
}

// --------------------------------------------------------------------------
// CLI
// --------------------------------------------------------------------------

export function parseArgs(argv) {
  const options = {command: 'run', optIn: false, json: false, venueLabel: null, browser: null,
    report: null, root: null, repetitions: 2, warmup: 1, requestTimeoutMs: 240000, sampleMs: 200,
    readiness: true, help: false, chromeMode: null, chromeDiagnostics: false, keepRoot: false};
  const names = {'--opt-in': ['optIn', true], '--json': ['json', true],
    '--no-readiness': ['readiness', false], '--chrome-diagnostics': ['chromeDiagnostics', true],
    '--keep-root': ['keepRoot', true]};
  const ints = {'--repetitions': 'repetitions', '--warmup': 'warmup',
    '--request-timeout-ms': 'requestTimeoutMs', '--sample-ms': 'sampleMs'};
  const values = {'--venue-label': 'venueLabel', '--browser': 'browser', '--report': 'report',
    '--root': 'root', '--chrome-mode': 'chromeMode'};
  for (let index = 0; index < argv.length; index += 1) {
    const token = argv[index];
    if (!token.startsWith('-')) {
      if (token !== 'run' && token !== 'check-project') throw new Error(`unknown command: ${token}`);
      options.command = token;
    } else if (token === '--help' || token === '-h') options.help = true;
    else if (names[token]) options[names[token][0]] = names[token][1];
    else if (values[token]) {
      const value = argv[++index];
      if (value === undefined) throw new Error(`${token} needs a value`);
      options[values[token]] = value;
    } else if (ints[token]) {
      const value = Number(argv[++index]);
      if (!Number.isInteger(value) || value < 0) throw new Error(`${token} needs a non-negative integer`);
      options[ints[token]] = value;
    } else throw new Error(`unexpected argument: ${token}`);
  }
  return options;
}

const USAGE = `usage: node remotion/tests/f54-capture-benchmark.mjs run --opt-in --venue-label <label> [options]
       node remotion/tests/f54-capture-benchmark.mjs check-project

  check-project            bundle the generated project with the pinned Remotion CLI;
                           no browser, no render, no opt-in

  --opt-in                  required: this renders with real Chromium
  --venue-label <label>     required: names the machine the evidence came from
                            (e.g. aws-ec2-linux-cpu, github-macos-latest)
  --browser <path>          real browser executable (or ASTRID_REMOTION_BROWSER_EXECUTABLE)
  --report <path>           write the JSON evidence here
  --root <dir>              run directory (kept for diagnosis)
  --repetitions <n>         measured requests per mode (default 2)
  --warmup <n>              unmeasured requests per mode first (default 1)
  --request-timeout-ms <n>  per-request bound (default 240000)
  --sample-ms <n>           process-table sampling interval (default 200)
  --chrome-mode <mode>      Remotion chrome mode for the venue's browser
                            (default: the executable decides; usually headless-shell)
  --chrome-diagnostics      ask the worker for per-spawn Chrome diagnostics
  --keep-root               keep the run directory even when the run is valid
  --no-readiness            skip the next-job check after cleanup
  --json                    print the whole record
`;

export function summary(record) {
  const lines = [`F54 capture benchmark ${record.schema}`, `venue: ${record.venue_label}`,
    `browser: ${record.browser.executable} (${record.browser.version ?? 'version unknown'})`,
    `plan: ${record.plan.modes.join(', ')} × ${record.plan.repetitions} measured + ${record.plan.warmup} warm-up`];
  for (const [mode, modeRecord] of Object.entries(record.modes)) {
    for (const entry of modeRecord.requests) {
      lines.push(`${entry.warmup ? 'warm-up ' : 'measured'} ${mode} r${entry.repetition} frame ${entry.frame}: `
        + `${entry.ok === true ? 'ok' : 'FAILED'} ${Math.round(entry.elapsed_ms)} ms, `
        + `node ${entry.node?.pid}${entry.node?.start_time ? ` (started ${entry.node.start_time})` : ''}`
        + `${entry.node_startup?.load_ms === undefined ? '' : ` loaded in ${Math.round(entry.node_startup.load_ms)} ms`}, `
        + `browser ${entry.browser?.identity ?? 'not observed'}, `
        + `${entry.frames.length} frame(s), peak tree ${Math.round((entry.peak_tree_rss_bytes ?? 0) / 1048576)} MiB`);
    }
    for (const retired of modeRecord.retirements) {
      lines.push(`release ${retired.request_id}: ${retired.ok ? 'ok' : 'FAILED'}, `
        + `browser ${retired.browser_identity ?? 'not observed'} still live ${retired.remaining.length}, `
        + `node alive ${retired.node_alive}`);
    }
    if (modeRecord.readiness) {
      lines.push(`next job after cleanup ${mode}: ${modeRecord.readiness.ok ? 'ok' : 'FAILED'} `
        + `(${Math.round(modeRecord.readiness.elapsed_ms)} ms)`);
    }
  }
  for (const entry of record.cleanup ?? []) {
    lines.push(`cleanup ${entry.label}: exit ${entry.exited?.code ?? 'not observed'}`
      + `${entry.exited?.signal ? ` signal ${entry.exited.signal}` : ''}, `
      + `${entry.remaining_pids?.length ?? 0} process(es) left`);
  }
  if (record.error) lines.push(`run error: ${record.error.name} ${record.error.message}`);
  for (const [name, delta] of Object.entries(record.deltas)) {
    lines.push(delta.valid ? `${name}: ${Math.round(delta.ms)} ms` : `${name}: NOT COMPARABLE (${delta.reason})`);
  }
  if (record.invalid_comparison.length) {
    lines.push(`INVALID: ${record.invalid_comparison.length} reason(s)`);
    for (const reason of record.invalid_comparison) lines.push(`  - ${reason}`);
  } else {
    lines.push('valid: every request rendered a distinct verified frame, reuse and retirement were '
      + 'observed rather than assumed, and the differentials rest on identical inputs');
  }
  lines.push(`record: ${record.report ?? '(not written)'}`);
  return lines.join('\n');
}

async function main(argv) {
  let options;
  try {
    options = parseArgs(argv);
  } catch (error) {
    process.stderr.write(`${error.message}\n${USAGE}`);
    return 2;
  }
  if (options.help) {
    process.stdout.write(USAGE);
    return 0;
  }
  if (options.command === 'check-project') {
    try {
      return checkProject({report: options.report, json: options.json, root: options.root}).ok ? 0 : 1;
    } catch (error) {
      process.stderr.write(`${error.code ?? 'error'}: ${error.message}\n`);
      return 2;
    }
  }
  if (!options.venueLabel) {
    process.stderr.write(`--venue-label is required\n${USAGE}`);
    return 2;
  }
  let browser;
  try {
    requireOptIn({optIn: options.optIn});
    requirePlatform();
    browser = resolveBrowser({explicit: options.browser});
  } catch (error) {
    process.stderr.write(`${error.code ?? 'error'}: ${error.message}\n`);
    return 2;
  }
  const record = await runBenchmark({...options, browser, report: options.report
    ?? path.join(os.tmpdir(), `f54-capture-benchmark-${Date.now()}.json`)});
  // One summary on stdout; anything wrong also goes to stderr, so a hosted log
  // shows it without the whole record.
  process.stdout.write(`${summary(record)}\n`);
  if (options.json) process.stdout.write(`${JSON.stringify(record, null, 2)}\n`);
  if (record.error !== null) {
    process.stderr.write(`run failed: ${record.error.name}: ${record.error.message}\n`);
    return 1;
  }
  if (record.invalid_comparison.length) {
    process.stderr.write(`invalid comparison (${record.invalid_comparison.length}):\n`
      + record.invalid_comparison.map(reason => `  - ${reason}\n`).join(''));
    return 1;
  }
  return 0;
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  main(process.argv.slice(2)).then(code => {
    process.exitCode = code;
  }).catch(error => {
    process.stderr.write(`${error?.stack ?? error}\n`);
    process.exitCode = 1;
  });
}
