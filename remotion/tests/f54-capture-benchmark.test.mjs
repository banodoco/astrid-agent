/**
 * Browser-free checks for the F54 capture benchmark.
 *
 * No Chromium, no render, no network: these pin the two things the hosted run
 * rests on — the real frame worker's own protocol (loaded, exercised and shut
 * down through the harness's driver, with the renderer stubbed so nothing draws)
 * and the data rules that make a comparison between lifecycle modes valid or
 * fail it. A stub renderer is used here and only here; the hosted benchmark
 * itself uses the pinned Remotion renderer and a real browser.
 *
 *   node --test remotion/tests/f54-capture-benchmark.test.mjs
 */
import assert from 'node:assert/strict';
import {spawn} from 'node:child_process';
import {chmodSync, existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync} from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import test, {after} from 'node:test';
import zlib from 'node:zlib';

import * as benchmark from './f54-capture-benchmark.mjs';

const TEMPORARY = [];
after(() => {
  for (const root of TEMPORARY) rmSync(root, {recursive: true, force: true});
});

function tempRoot(prefix = 'f54-check-') {
  const root = mkdtempSync(path.join(os.tmpdir(), prefix));
  TEMPORARY.push(root);
  return root;
}

/** A stand-in renderer module so the real worker can load and speak its protocol. */
function stubModules(root) {
  const renderer = path.join(root, 'stub-modules', '@remotion', 'renderer');
  mkdirSync(renderer, {recursive: true});
  writeFileSync(path.join(renderer, 'package.json'), `${JSON.stringify({
    name: '@remotion/renderer', version: '0.0.0-stub', type: 'module', exports: './index.mjs'})}\n`);
  writeFileSync(path.join(renderer, 'index.mjs'), `import {appendFileSync} from 'node:fs';
const record = (name) => {
  if (process.env.F54_CHECK_LOG) appendFileSync(process.env.F54_CHECK_LOG, name + '\\n');
};
export async function openBrowser() {
  record('openBrowser');
  return {close: async () => record('browser.close')};
}
export async function selectComposition() {
  record('selectComposition');
  return {id: 'F54Capture', width: 96, height: 54, fps: 24, durationInFrames: 48};
}
export async function renderFrames() {
  record('renderFrames');
}
`);
  const cli = path.join(root, 'stub-modules', '@remotion', 'cli');
  mkdirSync(cli, {recursive: true});
  writeFileSync(path.join(cli, 'remotion-cli.js'), '// stub Remotion CLI: the bundle step never runs here\n');
  return path.join(root, 'stub-modules');
}

function workerEnvironment(root, extra = {}) {
  const workerRoot = path.join(root, 'worker');
  const temp = path.join(root, 'tmp');
  mkdirSync(workerRoot, {recursive: true, mode: 0o700});
  mkdirSync(temp, {recursive: true, mode: 0o700});
  return {...process.env, ASTRID_FRAME_WORKER_ROOT: workerRoot, TMPDIR: temp, TMP: temp, TEMP: temp, ...extra};
}

function startSession(root, project, extra = {}) {
  return new benchmark.WorkerSession({label: 'check', nodePath: process.execPath,
    project: project.project, env: workerEnvironment(root, extra)});
}

/** The next raw reply, for a request the driver must write by hand. */
function nextReply(session) {
  return new Promise((resolve, reject) => session.pending.push({resolve, reject}));
}

// --------------------------------------------------------------------------
// The generated project and the real worker's protocol.
// --------------------------------------------------------------------------

test('the generated project carries the real worker and the CLI path the worker launches', () => {
  const root = tempRoot();
  const project = benchmark.generateProject(root, {nodeModules: stubModules(root)});
  for (const relative of benchmark.PROJECT_FILES) {
    assert.ok(existsSync(path.join(project.project, relative)), `missing ${relative}`);
  }
  assert.equal(benchmark.sha256File(project.worker), benchmark.sha256File(benchmark.WORKER_SOURCE),
    'the worker under test must be the repository worker byte for byte');
  assert.equal(benchmark.sha256File(path.join(project.project, 'shared-browser.mjs')),
    benchmark.sha256File(benchmark.SHARED_BROWSER_SOURCE));
  assert.ok(project.remotion_cli.startsWith(project.project));
  assert.ok(existsSync(project.remotion_cli));
  // The bundler entry is index.ts, which holds no JSX; the composition tree is tsx.
  assert.match(readFileSync(path.join(project.project, 'src', 'index.ts'), 'utf8'), /registerRoot\(Root\)/);
  const rootSource = readFileSync(path.join(project.project, 'src', 'Root.tsx'), 'utf8');
  assert.match(rootSource, new RegExp(`id="${benchmark.COMPOSITION_ID}"`));
  assert.match(rootSource, new RegExp(`width=\\{${benchmark.RESOLUTION[0]}\\}`));
  assert.match(rootSource, new RegExp(`height=\\{${benchmark.RESOLUTION[1]}\\}`));
  assert.match(rootSource, new RegExp(`fps=\\{${benchmark.FPS}\\}`));
  assert.match(rootSource, new RegExp(`durationInFrames=\\{${benchmark.DURATION_IN_FRAMES}\\}`));
  assert.equal(benchmark.treeDigest(project.project, benchmark.PROJECT_FILES), project.digest);
});

test('the real worker loads, answers release, refuses a bad request and shuts down cleanly', async () => {
  const root = tempRoot();
  const log = path.join(root, 'stub.log');
  const project = benchmark.generateProject(root, {nodeModules: stubModules(root)});
  const session = startSession(root, project, {F54_CHECK_LOG: log});
  try {
    const started = process.hrtime.bigint();
    const release = await session.send({type: 'release'}, {timeoutMs: 30000});
    const loadMs = Number(process.hrtime.bigint() - started) / 1e6;
    assert.equal(release.ok, true);
    assert.equal(release.released, true);
    assert.equal(release.exit, false);
    assert.ok(loadMs > 0, 'the load handshake must be timed');
    assert.equal(session.exited, null, 'a release must leave the retained Node process alive');
    assert.equal(existsSync(log), false, 'the load handshake must open no browser and render nothing');

    const unknown = await session.send({type: 'f54-unknown'}, {timeoutMs: 30000});
    assert.equal(unknown.ok, false);
    assert.match(String(unknown.error), /unknown request type: f54-unknown/);
    assert.equal(unknown.cleanup_uncertain, false);
    assert.equal(typeof unknown.error_details?.message, 'string');
    assert.equal(session.exited, null, 'a refused request must not end the session');
    assert.equal(existsSync(log), false);

    const malformed = nextReply(session);
    session.process.stdin.write('{"type": \n');
    const parsed = await malformed;
    assert.equal(parsed.ok, false);
    assert.equal(typeof parsed.error, 'string');
    assert.ok(parsed.error.length > 0);
    assert.equal(parsed.cleanup_uncertain, false);

    const shutdown = await session.send({type: 'shutdown'}, {timeoutMs: 30000});
    assert.deepEqual({ok: shutdown.ok, shutdown: shutdown.shutdown, exit: shutdown.exit},
      {ok: true, shutdown: true, exit: true});
    assert.deepEqual(await session.waitForExit(15000), {code: 0, signal: null});
    assert.equal(existsSync(log), false);
    assert.deepEqual(session.unsolicited, [], 'one reply per request, in order');
  } finally {
    await session.close();
  }
});

test('a worker whose stdin ends releases and exits zero without a browser', async () => {
  const root = tempRoot();
  const project = benchmark.generateProject(root, {nodeModules: stubModules(root)});
  const session = startSession(root, project);
  try {
    session.process.stdin.end();
    assert.deepEqual(await session.waitForExit(20000), {code: 0, signal: null});
  } finally {
    await session.close();
  }
});

test('the run refuses to render without an explicit opt-in', async () => {
  await assert.rejects(() => benchmark.runBenchmark({optIn: false, venueLabel: 'never'}),
    error => error.code === 'opt_in_required');
  assert.throws(() => benchmark.requirePlatform({platform: 'win32'}),
    error => error.code === 'unsupported_platform');
  // The real call sites pass nothing at all.
  benchmark.requirePlatform();
  benchmark.requireOptIn({optIn: true, env: {}});
  assert.throws(() => benchmark.requireOptIn({optIn: false, env: {}}),
    error => error.code === 'opt_in_required');
  benchmark.requireOptIn({optIn: false, env: {F54_CAPTURE_BENCHMARK_OPT_IN: '1'}});
});

// --------------------------------------------------------------------------
// Venue: a real browser is required, never downloaded.
// --------------------------------------------------------------------------

test('a browser executable is resolved from the explicit path or the environment, and never invented', () => {
  const root = tempRoot();
  const browser = path.join(root, 'chrome-headless-shell');
  writeFileSync(browser, '#!/bin/sh\necho "Chromium 141.0.0.0"\n');
  chmodSync(browser, 0o755);
  assert.equal(benchmark.resolveBrowser({explicit: browser, env: {}}), browser);
  assert.equal(benchmark.resolveBrowser({env: {ASTRID_REMOTION_BROWSER_EXECUTABLE: browser}}), browser);
  assert.equal(benchmark.browserFacts(browser).version, 'Chromium 141.0.0.0');
  assert.equal(benchmark.browserFacts(browser).sha256, benchmark.sha256File(browser));
  assert.throws(() => benchmark.resolveBrowser({env: {}, remotionRoot: path.join(root, 'absent')}),
    error => error.code === 'browser_missing');
});

test('the venue record names the machine it ran on', () => {
  const facts = benchmark.venueFacts({env: {GITHUB_ACTIONS: 'true', RUNNER_OS: 'macOS', AWS_REGION: 'eu-west-1'}});
  assert.deepEqual(facts.hosted_provenance, {GITHUB_ACTIONS: 'true', RUNNER_OS: 'macOS', AWS_REGION: 'eu-west-1'});
  assert.equal(facts.platform, process.platform);
  assert.ok(facts.cpus >= 1 && facts.total_memory_bytes > 0);
  assert.equal(benchmark.venueFacts({env: {}}).hosted_provenance.GITHUB_ACTIONS, undefined);
});

// --------------------------------------------------------------------------
// The process-tree record.
// --------------------------------------------------------------------------

test('the process table keeps group, session and memory, and the subtree finds browser descendants', () => {
  const table = [
    '  100   1   100   100  1024 node /usr/bin/node /repo/remotion/src/astrid-frame-worker.mjs',
    '  200 100   100   100  4096 /cache/chrome-headless-shell --type=renderer --no-sandbox',
    '  300 200   100   100   512 /cache/chrome-headless-shell --type=gpu-process',
    '  400   1   400   400   256 ps -axo pid=,ppid=,pgid=,sid=,rss=,command=',
  ].join('\n');
  const rows = benchmark.readProcessTable({run: () => table});
  assert.equal(rows.length, 4);
  assert.deepEqual(rows[0], {pid: 100, ppid: 1, pgid: 100,
    sid: benchmark.SESSION_OBSERVABLE ? 100 : null, rss_bytes: 1024 * 1024,
    executable: 'node', name: 'node', argv: ['node', '/usr/bin/node', '/repo/remotion/src/astrid-frame-worker.mjs']});
  assert.equal(rows[1].rss_bytes, 4096 * 1024);
  const descendants = benchmark.subtree(rows, 100);
  assert.deepEqual(descendants.map(row => row.pid), [200, 300]);
  assert.equal(benchmark.isBrowserProcess(rows[1], '/cache/chrome-headless-shell'), true);
  assert.equal(benchmark.isBrowserProcess(rows[0], '/cache/chrome-headless-shell'), false);
  assert.equal(benchmark.isBrowserProcess(rows[1], undefined), true);

  const snapshot = benchmark.boundary('after-response', rows, 100, [200, 300, 999]);
  assert.equal(snapshot.root.pid, 100);
  assert.deepEqual(snapshot.descendants.map(row => row.pid), [200, 300]);
  assert.deepEqual(snapshot.observed_pids_gone, [999]);
  assert.equal(snapshot.rss_bytes, (1024 + 4096 + 512) * 1024);
  assert.equal(benchmark.boundary('gone', rows, 777).root, null);
  assert.equal(benchmark.boundary('gone', rows, 777).rss_bytes, 0);
});

// --------------------------------------------------------------------------
// The plan: identical inputs across modes, distinct frames within one.
// --------------------------------------------------------------------------

test('every mode requests the same frames, once each, with warm-ups flagged', () => {
  const frames = benchmark.framesByMode({repetitions: 2, warmup: 1});
  assert.deepEqual(Object.keys(frames), benchmark.MODES);
  assert.deepEqual(frames['cold-both'], [0, 1, 2]);
  assert.deepEqual(new Set(Object.values(frames).map(value => JSON.stringify(value))).size, 1,
    'a comparison needs identical frame inputs in every mode');
  const plan = benchmark.planRequests({repetitions: 2, warmup: 1});
  assert.deepEqual(plan.map(entry => [entry.frame, entry.warmup]), [[0, true], [1, false], [2, false]]);
  assert.equal(new Set(plan.map(entry => entry.frame)).size, plan.length, 'frames must never repeat');
  assert.throws(() => benchmark.planRequests({repetitions: 0, warmup: 0}), /repetitions/);
  assert.throws(() => benchmark.planRequests({repetitions: 1, warmup: -1}), /warmup/);
  assert.deepEqual(benchmark.lifecycleFor('cold-both'), {reuse_node: false, release_after_request: false});
  assert.deepEqual(benchmark.lifecycleFor('warm-node-cold-chrome'), {reuse_node: true, release_after_request: true});
  assert.deepEqual(benchmark.lifecycleFor('warm-both'), {reuse_node: true, release_after_request: false});
  assert.throws(() => benchmark.lifecycleFor('nope'), /unknown mode/);
});

test('the process table is read from this platform\'s ps, with session identity', () => {
  // The keyword differs per platform (`sess` on macOS, `sid` on Linux) and a
  // wrong one makes ps print the remaining columns and nothing else.
  assert.equal(benchmark.PROCESS_COLUMNS.includes(`${benchmark.SESSION_KEYWORD}=`), true);
  const rows = benchmark.readProcessTable();
  assert.ok(rows.length > 1, 'the process table must not be empty');
  const self = benchmark.findByPid(rows, process.pid);
  assert.ok(self !== null, 'the reading process must appear in its own process table');
  assert.ok(self.ppid > 0);
  assert.ok(self.pgid > 0);
  // macOS ps cannot report a session id at all, so the record says null there
  // rather than passing off its always-zero `sess` column as identity.
  if (benchmark.SESSION_OBSERVABLE) assert.ok(self.sid > 0, `sid must be a real session, saw ${self.sid}`);
  else assert.equal(self.sid, null);
  assert.ok(self.rss_bytes > 0, `rss must be a number of bytes, saw ${self.rss_bytes}`);
  assert.ok(self.executable.length > 0);
  assert.match(benchmark.processStartTimes([process.pid])[process.pid], /^\w{3} /);
});

test('absence is confirmed against the real process table, never assumed', async () => {
  // One reading must tell a live process from a pid that cannot exist: a result
  // that reported every input absent would fail here.
  const live = await benchmark.absent([process.pid, process.pid + 1000000], {timeoutMs: 120, sampleMs: 30});
  assert.deepEqual(live.remaining, [process.pid], 'a live process must be observed, not assumed gone');

  // A real child that is genuinely running when the observation starts and gone
  // before it ends: the call can only answer with the child absent once the table
  // has stopped listing it, so the proof is the observation, never a stopwatch
  // reading that a busy machine can invalidate.
  const child = spawn(process.execPath, ['-e', 'setTimeout(() => {}, 500)'], {stdio: 'ignore'});
  assert.ok(Number.isInteger(child.pid) && child.pid > 0, 'the child under observation must have started');
  const exited = new Promise(resolve => child.once('exit', resolve));
  const gone = await benchmark.absent([child.pid, 0, -1, null], {timeoutMs: 30000, sampleMs: 25});
  await exited;
  assert.deepEqual(gone.remaining, [], 'a pid that left the table reads as absent, and so do pids that never existed');
});

test('the comparison digest covers the inputs a render reads and nothing else', () => {
  const inputs = {composition_id: 'F54Capture', frames: [1], resolution: [96, 54], project_digest: 'p',
    props_sha256: 'r', node_sha256: 'n', cli_sha256: 'c', worker_sha256: 'w', browser_sha256: 'b',
    port: 1234, output_dir: '/tmp/one', request_id: 'cold-both-r1'};
  const digest = benchmark.inputsDigest(inputs);
  assert.equal(digest, benchmark.inputsDigest({...inputs, port: 4321, output_dir: '/tmp/two',
    request_id: 'warm-both-r1'}), 'per-run ports and paths must not change the comparison identity');
  assert.notEqual(digest, benchmark.inputsDigest({...inputs, frames: [2]}));
  assert.notEqual(digest, benchmark.inputsDigest({...inputs, project_digest: 'other'}));
  assert.notEqual(digest, benchmark.inputsDigest({...inputs, browser_sha256: 'other'}));
});

// --------------------------------------------------------------------------
// Frame verification: a real PNG of the authored size, or a failure.
// --------------------------------------------------------------------------

const CRC_TABLE = (() => {
  const table = new Int32Array(256);
  for (let index = 0; index < 256; index += 1) {
    let value = index;
    for (let bit = 0; bit < 8; bit += 1) value = value & 1 ? 0xedb88320 ^ (value >>> 1) : value >>> 1;
    table[index] = value;
  }
  return table;
})();

function crc32(buffer) {
  let value = 0xffffffff;
  for (const byte of buffer) value = CRC_TABLE[(value ^ byte) & 0xff] ^ (value >>> 8);
  return (value ^ 0xffffffff) >>> 0;
}

/** A genuine RGBA PNG, so the frame check is exercised on real bytes. */
function png(width, height, colour) {
  const stride = width * 4 + 1;
  const raw = Buffer.alloc(stride * height);
  for (let y = 0; y < height; y += 1) {
    for (let x = 0; x < width; x += 1) {
      const offset = y * stride + 1 + x * 4;
      raw[offset] = colour[0];
      raw[offset + 1] = colour[1];
      raw[offset + 2] = colour[2];
      raw[offset + 3] = colour[3];
    }
  }
  const header = Buffer.alloc(13);
  header.writeUInt32BE(width, 0);
  header.writeUInt32BE(height, 4);
  header[8] = 8;
  header[9] = 6;
  const chunk = (type, data) => {
    const length = Buffer.alloc(4);
    length.writeUInt32BE(data.length);
    const body = Buffer.concat([Buffer.from(type, 'ascii'), data]);
    const checksum = Buffer.alloc(4);
    checksum.writeUInt32BE(crc32(body));
    return Buffer.concat([length, body, checksum]);
  };
  return Buffer.concat([Buffer.from(benchmark.PNG_SIGNATURE, 'hex'), chunk('IHDR', header),
    chunk('IDAT', zlib.deflateSync(raw)), chunk('IEND', Buffer.alloc(0))]);
}

test('frames are accepted only as real PNG images of the authored size', () => {
  const root = tempRoot();
  const first = png(96, 54, [10, 32, 64, 255]);
  writeFileSync(path.join(root, 'frame-0.png'), first);
  const verified = benchmark.verifyFrames(root, {width: 96, height: 54});
  assert.equal(verified.length, 1);
  assert.deepEqual({name: verified[0].name, width: verified[0].width, height: verified[0].height,
    bytes: verified[0].bytes}, {name: 'frame-0.png', width: 96, height: 54, bytes: first.length});
  assert.equal(verified[0].sha256, benchmark.sha256Buffer(first));
  assert.equal(benchmark.pngInfo(first).width, 96);

  const wrongSize = tempRoot();
  writeFileSync(path.join(wrongSize, 'frame-0.png'), png(48, 27, [10, 32, 64, 255]));
  assert.throws(() => benchmark.verifyFrames(wrongSize, {width: 96, height: 54}), /48x27/);

  const junk = tempRoot();
  writeFileSync(path.join(junk, 'frame-0.png'), Buffer.from('not an image'));
  assert.throws(() => benchmark.verifyFrames(junk, {width: 96, height: 54}), /not a PNG/);

  const empty = tempRoot();
  assert.throws(() => benchmark.verifyFrames(empty, {width: 96, height: 54}), /no frame output/);
  assert.throws(() => benchmark.verifyFrames(path.join(empty, 'absent'), {width: 96, height: 54}),
    /no frame output directory/);
});

// --------------------------------------------------------------------------
// Fail-closed comparison rules.
// --------------------------------------------------------------------------

function requestEntry({mode, index, warmup, frame, nodePid, nodeStart, browserPid, browserStart,
  elapsed = 100 + index, sha = `sha-${frame}`}) {
  return {request_id: `${mode}-r${index}`, mode, repetition: index, warmup, frame, ok: true,
    elapsed_ms: elapsed, peak_tree_rss_bytes: 1024,
    request: {type: 'render', frames: [frame], outputDir: `/run/${mode}-r${index}/frames`},
    node: {pid: nodePid, start_time: nodeStart, alive_after_response: true},
    node_startup: {handshake_ok: true, load_ms: 200},
    browser: {observed: true, executable: '/browser',
      identity: `${browserPid}@${browserStart}`,
      main: {pid: browserPid, start_time: browserStart, ppid: nodePid, sources: ['sample'],
        direct_child_of_worker: true},
      pids: [{pid: browserPid, sources: ['sample']}]},
    frames: sha === null ? [] : [{name: `frame-${frame}.png`, bytes: 100, width: 96, height: 54,
      sha256: sha}],
    inputs: {composition_id: benchmark.COMPOSITION_ID, frames: [frame], resolution: benchmark.RESOLUTION,
      project_digest: 'project', props_sha256: 'props', node_sha256: 'node', cli_sha256: 'cli',
      worker_sha256: 'worker', browser_sha256: 'browser',
      // Identical inputs for the same frame in every mode: that is the premise
      // every differential in the record rests on.
      digest: `digest-${frame}`}};
}

/**
 * A record in the shape a real run writes when everything holds: every planned
 * request of every mode including warm-ups, a release where the mode needs one,
 * a next-job check after each mode's cleanup, and one event stream that shows no
 * mode ran while another held a worker.
 *
 * The per-mode shapes are the point: cold-both starts a worker per request,
 * warm-node-cold-chrome retains the worker and releases the browser, warm-both
 * retains both and reuses one browser process.
 */
function validRecord({repetitions = 2, warmup = 1, readiness = true} = {}) {
  const plan = {modes: benchmark.MODES, repetitions, warmup, readiness,
    frames_by_mode: benchmark.framesByMode({repetitions, warmup})};
  const entries = benchmark.planRequests({repetitions, warmup});
  const shapes = {
    'cold-both': {perRequestWorker: true, release: false, node: index => 1000 + index,
      nodeStart: index => `cold-node-${index}`, browser: index => 2000 + index,
      browserStart: index => `cold-chrome-${index}`, elapsed: 900},
    'warm-node-cold-chrome': {perRequestWorker: false, release: true, node: () => 3000,
      nodeStart: () => 'warm-node', browser: index => 4000 + index,
      browserStart: index => `cold-chrome-${index}`, elapsed: 400},
    'warm-both': {perRequestWorker: false, release: false, node: () => 5000,
      nodeStart: () => 'warm-node', browser: () => 6000, browserStart: () => 'warm-chrome',
      elapsed: 250},
  };
  const modes = {};
  const events = [];
  const cleanup = [];
  let sequence = 0;
  const recordEvent = (event, details = {}) => {
    sequence += 1;
    events.push({sequence, event, ...details});
    return sequence;
  };
  for (const mode of benchmark.MODES) {
    const shape = shapes[mode];
    const modeRecord = {lifecycle: benchmark.lifecycleFor(mode), requests: [], retirements: [],
      readiness: null, last_cleanup_sequence: 0};
    modes[mode] = modeRecord;
    const groups = shape.perRequestWorker ? entries.map(entry => [entry]) : [entries];
    for (const group of groups) {
      const label = `${mode}-${group.map(entry => entry.index).join('-')}`;
      const nodePid = shape.node(group[0].index);
      recordEvent('session-start', {label, mode, pid: nodePid});
      for (const entry of group) {
        modeRecord.requests.push(requestEntry({mode, index: entry.index, warmup: entry.warmup,
          frame: entry.frame, nodePid, nodeStart: shape.nodeStart(entry.index),
          browserPid: shape.browser(entry.index), browserStart: shape.browserStart(entry.index),
          elapsed: shape.elapsed + entry.index}));
        recordEvent('request', {label, mode, request_id: `${mode}-r${entry.index}`,
          frame: entry.frame, ok: true});
        if (shape.release) {
          recordEvent('release', {label, mode, request_id: `${mode}-r${entry.index}`, ok: true});
          modeRecord.retirements.push({request_id: `${mode}-r${entry.index}`, ok: true, remaining: [],
            node_alive: true,
            browser_identity: `${shape.browser(entry.index)}@${shape.browserStart(entry.index)}`});
        }
      }
      recordEvent('session-end', {label, mode, pid: nodePid});
      cleanup.push({label, mode, pid: nodePid, exited: {code: 0, signal: null}, remaining_pids: [],
        sequences_closed: true, sequence});
    }
    modeRecord.last_cleanup_sequence = cleanup
      .filter(entry => entry.mode === mode).reduce((max, entry) => Math.max(max, entry.sequence), 0);
    if (readiness) {
      const label = `${mode}-readiness`;
      recordEvent('session-start', {label, mode, pid: 7000});
      modeRecord.readiness = {ok: true, frames: [{sha256: 'ready'}], elapsed_ms: 50,
        sequence: recordEvent('readiness', {label, mode, ok: true})};
      recordEvent('session-end', {label, mode, pid: 7000});
      cleanup.push({label, mode, pid: 7000, exited: {code: 0, signal: null}, remaining_pids: [],
        sequences_closed: true, sequence});
    }
  }
  return {plan, modes, cleanup, events,
    deltas: benchmark.deltasBetween(modes, entries.filter(entry => !entry.warmup).map(entry => entry.frame))};
}

/** The frames a run compares: the measured ones, never a warm-up. */
function measuredFrames(record) {
  return benchmark.planRequests(record.plan).filter(entry => !entry.warmup).map(entry => entry.frame);
}

test('a complete record with observed reuse and retirement is valid', () => {
  const record = validRecord();
  record.invalid_comparison = benchmark.validateRun(record);
  assert.deepEqual(record.invalid_comparison, []);
  for (const [name, delta] of Object.entries(record.deltas)) {
    assert.equal(delta.valid, true, name);
    assert.equal(typeof delta.ms, 'number');
  }
  // The fixture has to exercise the whole plan, or it proves nothing about a run.
  for (const mode of benchmark.MODES) {
    assert.equal(record.modes[mode].requests.length, record.plan.warmup + record.plan.repetitions);
    assert.equal(record.modes[mode].requests.filter(entry => entry.warmup).length, record.plan.warmup);
    const cleaned = record.cleanup.filter(entry => entry.mode === mode
      && entry.label !== `${mode}-readiness`);
    assert.ok(cleaned.length, `${mode} must evidence its own cleanup`);
    assert.ok(record.modes[mode].readiness.sequence > Math.max(...cleaned.map(entry => entry.sequence)),
      `${mode}: the next-job check must follow the mode's own cleanup`);
    assert.equal(record.modes[mode].last_cleanup_sequence, Math.max(...cleaned.map(entry => entry.sequence)),
      `${mode}: the recorded cleanup sequence must be the last of the mode's own workers`);
  }
  // One worker at a time: a mode must never run while another holds one.
  let open = 0;
  for (const event of record.events) {
    if (event.event === 'session-start') open += 1;
    if (event.event === 'session-end') open -= 1;
    assert.ok(open <= 1, `two sessions were open at ${event.label}`);
  }
  assert.equal(open, 0, 'every session the record opened was closed');
});

test('the Node differential counts the launch the cold mode pays in the request path', () => {
  const record = validRecord();
  const frame = measuredFrames(record)[0];
  const delta = record.deltas[`node_startup_frame_${frame}`];
  const cold = record.modes['cold-both'].requests.find(entry => entry.frame === frame);
  const warm = record.modes['warm-node-cold-chrome'].requests.find(entry => entry.frame === frame);
  assert.equal(delta.cold_total_ms, cold.elapsed_ms + cold.node_startup.load_ms);
  assert.equal(delta.ms, delta.cold_total_ms - warm.elapsed_ms);
  assert.equal(delta.cold_launch_ms, cold.node_startup.load_ms);
  assert.equal(delta.warm_node_launch_ms, warm.node_startup.load_ms);
  assert.match(delta.definition, /starting the worker process/);
  // Without a recorded launch the differential is incomparable, not silently zero.
  delete cold.node_startup.load_ms;
  const recomputed = benchmark.deltasBetween(record.modes, measuredFrames(record));
  assert.equal(recomputed[`node_startup_frame_${frame}`].valid, false);
  assert.match(recomputed[`node_startup_frame_${frame}`].reason, /launch time was not recorded/);
});

test('a differential is never quoted from a warm-up', () => {
  const record = validRecord();
  const everyFrame = benchmark.planRequests(record.plan).map(entry => entry.frame);
  const includingWarmups = benchmark.deltasBetween(record.modes, everyFrame);
  assert.equal(includingWarmups[`node_startup_frame_${everyFrame[0]}`].valid, false,
    'frame 0 is a warm-up in every mode, so it is not a comparison');
  assert.equal(includingWarmups[`node_startup_frame_${everyFrame[1]}`].valid, true);
  assert.equal(record.deltas[`node_startup_frame_${everyFrame[0]}`], undefined,
    'the run itself compares measured frames only');
  assert.equal(Object.keys(record.deltas).length, measuredFrames(record).length * 2);
});

test('every validity premise fails the run when it does not hold', () => {
  const cases = [
    ['warm-ups are not above the rules', /cold-both-r0: the warm-up did not succeed/,
      record => {
        record.modes['cold-both'].requests[0].ok = false;
        record.modes['cold-both'].requests[0].error = {message: 'warm-up boom'};
      }],
    ['a failed request', /warm-both-r1: the request did not succeed/,
      record => {
        record.modes['warm-both'].requests[1].ok = false;
        record.modes['warm-both'].requests[1].error = {message: 'boom'};
      }],
    ['a missing planned request', /cold-both-r2: the planned request is missing from the record/,
      record => {
        record.modes['cold-both'].requests = record.modes['cold-both'].requests
          .filter(entry => entry.request_id !== 'cold-both-r2');
      }],
    ['an unplanned request', /cold-both-r9: an unplanned request ran in cold-both/,
      record => {
        record.modes['cold-both'].requests.push({...record.modes['cold-both'].requests[1],
          request_id: 'cold-both-r9', repetition: 9});
      }],
    ['a request with no frame output', /warm-both-r1: no frame output/,
      record => {
        record.modes['warm-both'].requests[1].frames = [];
      }],
    ['a frame that is not the frame asked for', /is not the frame that was asked for/,
      record => {
        record.modes['warm-both'].requests[1].frames[0].name = 'frame-9.png';
      }],
    ['no main browser process observed', /no main browser process was observed/,
      record => {
        record.modes['warm-both'].requests[1].browser = {observed: false, identity: null};
      }],
    ['a worker that is gone at its own response boundary', /already gone at its own response boundary/,
      record => {
        record.modes['warm-both'].requests[1].node.alive_after_response = false;
      }],
    ['two requests drawing the same bytes', /no frame was drawn uncached/,
      record => {
        const requests = record.modes['cold-both'].requests;
        requests[2].frames[0].sha256 = requests[1].frames[0].sha256;
      }],
    ['a reused Node in a cold mode', /expected a fresh Node process per request/,
      record => {
        const requests = record.modes['cold-both'].requests;
        requests[2].node = {...requests[1].node};
      }],
    ['a fresh Node in a retained-Node mode', /expected one retained Node process/,
      record => {
        record.modes['warm-both'].requests[2].node = {pid: 9999, start_time: 'warm-node',
          alive_after_response: true};
      }],
    ['a retained browser in a cold-browser mode', /was reused across requests, so the run was not cold/,
      record => {
        record.modes['warm-node-cold-chrome'].requests[2].browser =
          {...record.modes['warm-node-cold-chrome'].requests[1].browser};
      }],
    ['a replaced browser in the retained-browser mode', /was not the same process \(pid and start time\)/,
      record => {
        record.modes['warm-both'].requests[2].browser = {observed: true, identity: '6001@warm-chrome',
          main: {pid: 6001, start_time: 'warm-chrome'}, pids: [{pid: 6001}]};
      }],
    ['the same browser pid restarting mid-run', /was not the same process \(pid and start time\)/,
      record => {
        const browser = record.modes['warm-both'].requests[2].browser;
        browser.identity = '6000@warm-chrome-restarted';
        browser.main.start_time = 'warm-chrome-restarted';
      }],
    ['a release that was not recorded', /the release this mode depends on was not recorded/,
      record => {
        record.modes['warm-node-cold-chrome'].retirements = [];
      }],
    ['a release that failed', /the release was not acknowledged/,
      record => {
        record.modes['warm-node-cold-chrome'].retirements[1].ok = false;
      }],
    ['a browser left live by release', /browser process\(es\) were still live after release/,
      record => {
        record.modes['warm-node-cold-chrome'].retirements[1].remaining = [{pid: 4001}];
      }],
    ['a release that ended the worker', /release ended the Node process/,
      record => {
        record.modes['warm-node-cold-chrome'].retirements[1].node_alive = false;
      }],
    ['a worker that exited uncleanly', /cleanup cold-both-0: the worker did not exit cleanly/,
      record => {
        record.cleanup[0].exited = {code: 1, signal: null};
      }],
    ['a worker killed by a signal', /did not exit cleanly \(code null, signal SIGKILL\)/,
      record => {
        record.cleanup[0].exited = {code: null, signal: 'SIGKILL'};
      }],
    ['a process surviving cleanup', /1 process\(es\) survived cleanup/,
      record => {
        record.cleanup[0].remaining_pids = [4242];
      }],
    ['cleanup of a session that was never open', /was still open when cleanup was recorded/,
      record => {
        record.cleanup[0].sequences_closed = false;
      }],
    ['no cleanup at all', /no worker cleanup was recorded/,
      record => {
        record.cleanup = [];
      }],
    ['two sessions overlapping', /two sessions overlapped/,
      record => {
        record.events.splice(2, 0, {sequence: 99, event: 'session-start', label: 'extra', mode: 'cold-both'});
      }],
    ['a session left open at the end', /1 session\(s\) were still open at the end of the run/,
      record => {
        const label = record.events.filter(event => event.event === 'session-end').at(-1).label;
        record.events = record.events.filter(event => !(event.event === 'session-end' && event.label === label));
      }],
    ['a session that ended without starting', /a session ended that never started/,
      record => {
        record.events.push({sequence: 99, event: 'session-end', label: 'ghost', mode: 'cold-both'});
      }],
    ['a missing next-job check', /warm-both: the next-job check after cleanup was not recorded/,
      record => {
        record.modes['warm-both'].readiness = null;
      }],
    ['a failing next-job check', /warm-both: the next job after cleanup failed \(boom\)/,
      record => {
        record.modes['warm-both'].readiness = {ok: false, error: {message: 'boom'}, sequence: 999};
      }],
    ['a next-job check that ran before cleanup', /ran before this mode's workers were cleaned up/,
      record => {
        record.modes['warm-both'].readiness = {ok: true, frames: [{sha256: 'r'}], sequence: 1};
      }],
    ['a mode that did not run', /warm-both: the mode did not run/,
      record => {
        delete record.modes['warm-both'];
      }],
    ['an unplanned mode', /cold-warm: an unplanned mode ran/,
      record => {
        record.modes['cold-warm'] = {requests: [], retirements: [], readiness: {ok: true, sequence: 999}};
      }],
    ['modes given different frames', /the modes did not request the same frame inputs/,
      record => {
        record.plan.frames_by_mode = {...record.plan.frames_by_mode, 'warm-both': [5, 6, 7]};
      }],
    ['the same frame drawn differently in two modes', /the modes drew different bytes/,
      record => {
        record.modes['warm-both'].requests[1].frames[0].sha256 = 'other-bytes';
      }],
    ['a frame missing from one mode', /frame 1: not every mode rendered it/,
      record => {
        record.modes['warm-both'].requests[1].frames = [];
      }],
    ['two modes sharing an output directory', /the modes shared an output directory/,
      record => {
        record.modes['warm-both'].requests[1].request.outputDir =
          record.modes['cold-both'].requests[1].request.outputDir;
      }],
    ['different inputs behind a differential', /not comparable/,
      record => {
        record.modes['warm-both'].requests[1].inputs.digest = 'other-inputs';
      }],
  ];
  for (const [name, pattern, mutate] of cases) {
    const record = validRecord();
    mutate(record);
    record.deltas = benchmark.deltasBetween(record.modes, measuredFrames(record));
    const found = benchmark.validateRun(record);
    assert.ok(found.some(reason => pattern.test(reason)), `${name}: expected ${pattern} in ${JSON.stringify(found)}`);
  }
  assert.deepEqual(benchmark.validateRun(validRecord()), [], 'the unmutated plan must stay valid');
});

test('a missing or invalid differential is recorded, never inferred', () => {
  const record = validRecord();
  record.modes['warm-both'].requests[1].inputs.digest = 'different-bytes';
  const computed = benchmark.deltasBetween(record.modes, measuredFrames(record));
  const [name, delta] = Object.entries(computed).find(([key]) => key.startsWith('chromium_start'));
  assert.equal(delta.valid, false);
  assert.match(delta.reason, /identical inputs/);
  assert.match(name, /^chromium_start_frame_\d/);

  record.deltas = {};
  assert.ok(benchmark.validateRun(record).some(reason => /not recorded/.test(reason)));

  const empty = benchmark.deltasBetween({}, [0, 1]);
  for (const entry of Object.values(empty)) {
    assert.equal(entry.valid, false);
    assert.equal(typeof entry.reason, 'string');
  }
});

// --------------------------------------------------------------------------
// Command line.
// --------------------------------------------------------------------------

test('the command line requires the opt-in and a named venue', () => {
  const parsed = benchmark.parseArgs(['run', '--opt-in', '--venue-label', 'aws-ec2-linux-cpu',
    '--repetitions', '3', '--warmup', '0', '--browser', '/opt/chrome', '--report', '/tmp/r.json', '--json']);
  assert.deepEqual({optIn: parsed.optIn, venueLabel: parsed.venueLabel, repetitions: parsed.repetitions,
    warmup: parsed.warmup, browser: parsed.browser, report: parsed.report, json: parsed.json,
    readiness: parsed.readiness},
  {optIn: true, venueLabel: 'aws-ec2-linux-cpu', repetitions: 3, warmup: 0, browser: '/opt/chrome',
    report: '/tmp/r.json', json: true, readiness: true});
  assert.equal(benchmark.parseArgs([]).optIn, false);
  assert.equal(benchmark.parseArgs(['--no-readiness']).readiness, false);
  assert.throws(() => benchmark.parseArgs(['--nope']), /unexpected argument/);
  assert.throws(() => benchmark.parseArgs(['--venue-label']), /needs a value/);
  assert.throws(() => benchmark.parseArgs(['--repetitions', 'x']), /non-negative integer/);
});
