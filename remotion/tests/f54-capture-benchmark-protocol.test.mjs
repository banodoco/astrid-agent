/**
 * Browser-free checks for the F54 benchmark's worker protocol.
 *
 * The hosted run failed every request the same way: `WorkerError` with an empty
 * message and no frames. The worker's stdout carries two kinds of line — its
 * own ndjson replies, and Remotion's echo of every in-page console log, e.g.
 * `[Tab 0, src/FrameProbe.tsx:7] ASTRID_FRAME_DIAG {...}` — and the host read
 * the first line as the reply, so each request answered with the previous
 * request's line. These tests pin the reading of that stream, the failure text
 * a refusal produces, and the diagnostics a failed request carries.
 *
 * No Chromium, no Remotion, no render: a stand-in worker writes the same stdout
 * shapes the real one does.
 *
 *   node --test remotion/tests/f54-capture-benchmark-protocol.test.mjs
 */
import assert from 'node:assert/strict';
import {mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync} from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import test, {after} from 'node:test';

import * as benchmark from './f54-capture-benchmark.mjs';

const TEMPORARY = [];
after(() => {
  for (const root of TEMPORARY) rmSync(root, {recursive: true, force: true});
});

function tempRoot(prefix = 'f54-protocol-') {
  const root = mkdtempSync(path.join(os.tmpdir(), prefix));
  TEMPORARY.push(root);
  return root;
}

// The two stdout lines the hosted run actually saw: Remotion's echo of the
// probe's console log, then the worker's own reply.
const AWS_PROSE_LINE = '[Tab 0, src/FrameProbe.tsx:7] ASTRID_FRAME_DIAG '
  + '{"frame":1,"ua":"Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) '
  + 'HeadlessChrome/149.0.7790.0 Safari/537.36","hardwareConcurrency":2}';
const AWS_REPLY_LINE = '{"ok":true,"findings":[],"diagnostics":{"epoch":1798730470856,'
  + '"startedMs":34,"frameUpdates":[{"frame":1,"renderMs":104.01561199999924,"elapsedMs":357}],'
  + '"browser":[{"elapsedMs":281,"data":"{\\"frame\\":1}"}]}}';

/**
 * A worker that writes the same stdout shapes the real one does, so the host's
 * reading of that stream is exercised without Remotion or a browser.
 */
const STAND_IN_WORKER = `const reply = (payload) => process.stdout.write(JSON.stringify(payload) + '\\n');
const echo = (frame) => process.stdout.write('[Tab 0, src/FrameProbe.tsx:7] ASTRID_FRAME_DIAG '
  + JSON.stringify({frame, ua: 'HeadlessChrome/149.0.7790.0', hardwareConcurrency: 2}) + '\\n');
const refuseEveryRender = process.env.F54_STANDIN_REFUSE === '1';

function answer(request) {
  for (let index = 0; index < (request.echo ?? 0); index += 1) echo(request.seq ?? index);
  if (typeof request.literal === 'string') process.stdout.write(request.literal + '\\n');
  for (const line of request.raw ?? []) process.stdout.write(line + '\\n');
  if (request.silent === true) return;
  // A render prints the probe's log line before it answers, as the real one does.
  if (request.type === 'render') echo(request.frames?.[0] ?? 0);
  if (request.refuse === true || (refuseEveryRender && request.type === 'render')) {
    reply({ok: false, cleanup_uncertain: true, error: 'the bundle failed: missing entry point',
      error_details: {name: 'Error', message: 'the bundle failed: missing entry point',
        stack: 'Error: the bundle failed\\n    at bundleProject (/tmp/worker.mjs:12:9)'},
      cleanup_error: null, cleanup_error_details: null});
    return;
  }
  if (request.split === true) {
    process.stdout.write('{"ok":true,"seq":' + request.seq);
    process.stdout.write(',"split":true,"findings":[]}\\n');
    return;
  }
  reply({ok: true, seq: request.seq, findings: [],
    diagnostics: {browser: [{elapsedMs: 12, data: JSON.stringify({frame: request.seq})}]}});
  for (const line of request.extra_after ?? []) process.stdout.write(line + '\\n');
}

let buffer = '';
process.stdin.setEncoding('utf8');
process.stdin.on('data', chunk => {
  buffer += chunk;
  let newline = buffer.indexOf('\\n');
  while (newline >= 0) {
    const line = buffer.slice(0, newline);
    buffer = buffer.slice(newline + 1);
    if (line.trim()) answer(JSON.parse(line));
    newline = buffer.indexOf('\\n');
  }
});
process.stdin.on('end', () => process.exit(0));
`;

function standInProject(root) {
  const project = path.join(root, 'project');
  mkdirSync(path.join(project, 'src'), {recursive: true});
  writeFileSync(path.join(project, 'src', 'astrid-frame-worker.mjs'), STAND_IN_WORKER);
  return project;
}

function startSession(root, extra = {}) {
  return new benchmark.WorkerSession({label: 'protocol-check', nodePath: process.execPath,
    project: standInProject(root), env: {...process.env, ...extra}});
}

/** A reply lands in its own event-loop turn, so waiting must yield to the loop. */
async function until(predicate, {timeoutMs = 5000} = {}) {
  const deadline = Date.now() + timeoutMs;
  while (predicate() !== true) {
    if (Date.now() > deadline) throw new Error('the worker\'s output never arrived');
    await new Promise(resolve => setTimeout(resolve, 10));
  }
}

// --------------------------------------------------------------------------
// Reading the worker's stdout.
// --------------------------------------------------------------------------

test('the first line of a render is prose, not the reply', async () => {
  const session = startSession(tempRoot());
  try {
    const cursor = session.outputCursor();
    const reply = await session.send({seq: 1, literal: AWS_PROSE_LINE, echo: 1}, {timeoutMs: 20000});
    assert.equal(reply.ok, true, 'the worker answered: its reply must be the reply');
    assert.equal(reply.seq, 1);
    assert.equal(reply.unparsable, undefined, 'prose must never be reported as the reply');
    assert.equal(reply.parse_error, undefined);
    assert.deepEqual(session.unsolicited, [], 'one request, one reply, in order');
    assert.equal(session.stray_frames, 0);
    // The prose is still evidence, quoted for the request it happened during.
    const output = session.outputSince(cursor);
    assert.equal(output.stdout_lines, 3, 'two lines of prose and one reply');
    assert.match(output.stdout_text, /ASTRID_FRAME_DIAG/);
    assert.match(output.stdout_text, /\{"ok":true/);
  } finally {
    await session.close({graceMs: 2000});
  }
});

test('the two lines the hosted run produced are read as the worker wrote them', async () => {
  const session = startSession(tempRoot());
  try {
    // Exactly the pair recovered from the AWS report, in that order: the worker
    // says nothing of its own beyond them.
    const reply = await session.send({seq: 1, raw: [AWS_PROSE_LINE, AWS_REPLY_LINE], silent: true},
      {timeoutMs: 20000});
    assert.equal(reply.ok, true);
    assert.equal(reply.diagnostics.frameUpdates[0].frame, 1);
    assert.equal(reply.diagnostics.browser[0].data, '{"frame":1}');
    assert.equal(session.unsolicited.length, 0);
  } finally {
    await session.close({graceMs: 2000});
  }
});

test('every request stays aligned when each render prints prose', async () => {
  const session = startSession(tempRoot());
  try {
    const seen = [];
    for (const seq of [1, 2, 3]) {
      seen.push((await session.send({seq, echo: 2}, {timeoutMs: 20000})).seq);
    }
    assert.deepEqual(seen, [1, 2, 3], 'each request must answer itself, not the one before it');
    assert.equal(session.stray_frames, 0);
    assert.deepEqual(session.unsolicited, []);
  } finally {
    await session.close({graceMs: 2000});
  }
});

test('a JSON line the renderer printed is not a reply either', async () => {
  const session = startSession(tempRoot());
  try {
    // A composition that logs an object, and a bare page-log object: neither
    // carries the protocol's boolean `ok`, so neither may answer a request.
    const logged = '{"frame":1,"ua":"HeadlessChrome/149.0.7790.0","hardwareConcurrency":2}';
    const reply = await session.send({seq: 1, raw: [logged, '[Tab 3] hello', 'a plain line']},
      {timeoutMs: 20000});
    assert.equal(reply.ok, true);
    assert.equal(reply.seq, 1);
    assert.equal(session.stray_frames, 0);
  } finally {
    await session.close({graceMs: 2000});
  }
});

test('a reply split across writes is one reply, whatever is written beside it', async () => {
  const session = startSession(tempRoot());
  try {
    const reply = await session.send({seq: 7, echo: 1, split: true}, {timeoutMs: 20000});
    assert.equal(reply.ok, true);
    assert.equal(reply.seq, 7);
    assert.deepEqual(reply.findings, []);
    assert.equal(session.stray_frames, 0);
  } finally {
    await session.close({graceMs: 2000});
  }
});

test('a reply nobody asked for is counted and never answers a later request', async () => {
  const session = startSession(tempRoot());
  try {
    const first = await session.send({seq: 1, extra_after: ['{"ok":true,"stray":true,"seq":99}']},
      {timeoutMs: 20000});
    assert.equal(first.seq, 1);
    await until(() => session.stray_frames === 1);
    assert.deepEqual(session.unsolicited.map(frame => frame.seq), [99],
      'the desynchronisation must be visible in the record, not silently absorbed');
    const second = await session.send({seq: 2}, {timeoutMs: 20000});
    assert.equal(second.seq, 2, 'a frame nobody waited for must not answer a later request');
    assert.equal(session.stray_frames, 1);
  } finally {
    await session.close({graceMs: 2000});
  }
});

test('a request that never answers fails with the worker\'s own output attached', async () => {
  const session = startSession(tempRoot());
  try {
    await assert.rejects(
      () => session.send({seq: 1, silent: true, raw: [AWS_PROSE_LINE]}, {timeoutMs: 1500}),
      error => {
        assert.equal(error.code, 'request_timeout');
        assert.match(error.message, /timed out after 1500 ms/);
        assert.match(error.worker_output.stdout_text, /ASTRID_FRAME_DIAG/);
        assert.equal(error.worker_output.stray_frames, 0);
        return true;
      });
  } finally {
    await session.close({graceMs: 500});
  }
});

/**
 * A stand-in renderer: it echoes an in-page log to stdout the way Remotion's
 * own BrowserPage does, then hands the same log to the worker's callback, so the
 * real worker answers over a stream that carries prose.
 */
function echoModules(root) {
  const modules = path.join(root, 'stub-modules');
  const renderer = path.join(modules, '@remotion', 'renderer');
  mkdirSync(renderer, {recursive: true});
  writeFileSync(path.join(renderer, 'package.json'), `${JSON.stringify({
    name: '@remotion/renderer', version: '0.0.0-stub', type: 'module', exports: './index.mjs'})}\n`);
  writeFileSync(path.join(renderer, 'index.mjs'), `export async function openBrowser() {
  return {close: async () => undefined};
}
export async function selectComposition() {
  return {id: 'F54Capture', width: 96, height: 54, fps: 24, durationInFrames: 48};
}
export async function renderFrames(options) {
  const text = 'ASTRID_FRAME_DIAG ' + JSON.stringify({frame: options.frames[0],
    ua: 'HeadlessChrome/149.0.7790.0', hardwareConcurrency: 2});
  // Remotion prints the log itself, then calls the callback: both happen.
  process.stdout.write('[Tab 0, src/FrameProbe.tsx:7] ' + text + '\\n');
  options.onBrowserLog?.({text, type: 'log', stackTrace: []});
}
`);
  const cli = path.join(modules, '@remotion', 'cli');
  mkdirSync(cli, {recursive: true});
  writeFileSync(path.join(cli, 'remotion-cli.js'), '// stub Remotion CLI: the bundle step never runs here\n');
  return modules;
}

test('the real worker answers over a stream that also carries the renderer\'s prose', async () => {
  const root = tempRoot();
  const project = benchmark.generateProject(root, {nodeModules: echoModules(root)});
  const workerRoot = path.join(root, 'worker');
  const temp = path.join(root, 'tmp');
  mkdirSync(workerRoot, {recursive: true, mode: 0o700});
  mkdirSync(temp, {recursive: true, mode: 0o700});
  const propsPath = path.join(root, 'props.json');
  writeFileSync(propsPath, '{"benchmark":"f54-capture"}\n');
  // The real worker, rendered by a stand-in: this is the hosted failure's shape.
  const session = new benchmark.WorkerSession({label: 'real-worker', nodePath: process.execPath,
    project: project.project,
    env: {...process.env, ASTRID_FRAME_WORKER_ROOT: workerRoot, TMPDIR: temp, TMP: temp, TEMP: temp}});
  try {
    const record = await benchmark.measureRequest({
      session, plan: {index: 1, frame: 1, warmup: false}, mode: 'cold-both', attemptRoot: root,
      nodePath: process.execPath, propsPath, remotionCli: project.remotion_cli,
      browserExecutable: null, sampleMs: 50, timeoutMs: 60000,
      observedPids: new Set([session.pid])});
    assert.equal(record.response.ok, true, 'the reply the renderer echoed prose in front of is the reply');
    assert.equal(record.response.findings.length, 0);
    assert.equal(record.response.diagnostics.browser.length, 1, 'the worker collected its own probe line');
    assert.match(record.worker_output.stdout_text, /^\[Tab 0, src\/FrameProbe\.tsx:7\] ASTRID_FRAME_DIAG /m);
    // The stand-in draws nothing, so the run fails on the missing frame — the
    // one thing that is genuinely missing, never on a reply the host misread.
    assert.equal(record.error?.code, 'frame_output_invalid');
    assert.match(record.error.message, /no frame output in/);
    assert.equal(record.worker_output.stray_frames, 0);
    assert.deepEqual(session.unsolicited, []);
  } finally {
    await session.close({graceMs: 5000});
  }
});

// --------------------------------------------------------------------------
// The session hygiene of a written report.
// --------------------------------------------------------------------------

/**
 * The sessions one mode opens, named off the plan the record carries: a mode
 * that reuses Node runs the whole plan in one session, a mode that does not
 * opens one per request. `--repetitions`/`--warmup` move the labels, so they
 * are never hard-coded here.
 */
function sessionLabels(plan, mode) {
  const indexes = [...Array((plan.warmup ?? 0) + (plan.repetitions ?? 0)).keys()];
  const labels = benchmark.lifecycleFor(mode).reuse_node === true
    ? [`${mode}-${indexes.join('-')}`]
    : indexes.map(index => `${mode}-${index}`);
  if (plan.readiness !== false) labels.push(`${mode}-readiness`);
  return labels;
}

/**
 * What a run's own record must show about its sessions: one worker at a time,
 * every one of them closed before the next starts, and each closed exactly once
 * by the mode that opened it. The hosted report failed all of this — three
 * sessions open at once, `mode` missing from every cleanup entry, and a
 * readiness sequence issued before any cleanup — so it is also the red control.
 *
 * Pure, so it reads a report from anywhere: the suite skips it unless
 * F54_CAPTURE_REPORT names one.
 */
function sessionHygiene(record) {
  const reasons = [];
  const started = [];
  let open = 0;
  for (const event of record.events ?? []) {
    if (event.event === 'session-start') {
      open += 1;
      if (open > 1) {
        reasons.push(`sequence ${event.sequence}: ${event.label} started while ${open - 1} other session(s) were open`);
      }
      started.push(event.label);
    } else if (event.event === 'session-end') {
      open -= 1;
      if (!started.includes(event.label)) reasons.push(`sequence ${event.sequence}: ${event.label} ended without starting`);
    }
  }
  if (open !== 0) reasons.push(`${open} session(s) never ended`);
  for (const mode of record.plan?.modes ?? []) {
    const modeRecord = record.modes?.[mode] ?? {};
    const entries = (record.cleanup ?? []).filter(entry => String(entry.label ?? '').startsWith(`${mode}-`));
    const expected = sessionLabels(record.plan ?? {}, mode);
    // Every session the plan calls for is closed, and no other session pretends
    // to be one of this mode's.
    for (const label of expected) {
      if (!entries.some(entry => entry.label === label)) {
        reasons.push(`${mode}: the session ${label} has no cleanup entry`);
      }
    }
    for (const entry of entries) {
      if (entry.mode !== mode) reasons.push(`cleanup ${entry.label}: recorded as mode ${String(entry.mode)}`);
      if (entry.sequences_closed !== true) {
        reasons.push(`cleanup ${entry.label}: the session was still open when cleanup was recorded`);
      }
      if (!expected.includes(entry.label)) reasons.push(`cleanup ${entry.label}: a session this plan never opened`);
    }
    const last = modeRecord.last_cleanup_sequence ?? 0;
    if (!(last > 0)) reasons.push(`${mode}: no cleanup sequence was recorded, so nothing precedes its next job`);
    const readiness = modeRecord.readiness?.sequence;
    if (Number.isInteger(readiness) && !(readiness > last)) {
      reasons.push(`${mode}: the next-job check at ${readiness} did not follow this mode's cleanup at ${last}`);
    }
  }
  const closes = (record.cleanup ?? []).map(entry => `${entry.label}@${entry.sequence}`);
  if (new Set(closes).size !== closes.length) reasons.push('a session was closed more than once');
  return reasons;
}

/** A record whose sessions are clean, and the same record as the hosted run left it. */
function hygieneRecord({plan = {warmup: 1, repetitions: 3}, theFix = true} = {}) {
  const sessions = ['cold-both', 'warm-both'].flatMap(mode => sessionLabels(plan, mode));
  const events = sessions.map((label, index) => ({sequence: index * 2 + 1, event: 'session-start', label}))
    .concat(sessions.map((label, index) => ({sequence: index * 2 + 2, event: 'session-end', label})))
    .sort((left, right) => left.sequence - right.sequence);
  const cleanup = sessions.map((label, index) => ({label,
    mode: label.startsWith('warm-both') ? 'warm-both' : 'cold-both',
    sequence: index * 2 + 2, exited: {code: 0, signal: null}, sequences_closed: theFix}));
  const modeRecord = mode => {
    const own = cleanup.filter(entry => entry.mode === mode && !entry.label.endsWith('-readiness'));
    const last = own[own.length - 1].sequence;
    return {lifecycle: benchmark.lifecycleFor(mode),
      last_cleanup_sequence: theFix ? last : 0,
      readiness: plan.readiness === false ? null : {sequence: cleanup.length * 2 + 1, ok: true}};
  };
  return {plan: {modes: ['cold-both', 'warm-both'], readiness: true, ...plan}, events, cleanup,
    modes: {'cold-both': modeRecord('cold-both'), 'warm-both': modeRecord('warm-both')}};
}

test('a clean record shows one worker at a time, closed once, by its own mode', () => {
  // A plan that is not the default, so the labels are read off it: this mode
  // reuses Node, so its whole plan is one session named by its indexes.
  const clean = hygieneRecord();
  assert.deepEqual(sessionHygiene(clean), []);
  assert.ok(clean.cleanup.some(entry => entry.label === 'warm-both-0-1-2-3'), 'the plan names the retained session');
  assert.ok(clean.cleanup.some(entry => entry.label === 'cold-both-2'), 'a cold mode opens one session per request');
  assert.deepEqual(sessionHygiene(hygieneRecord({plan: {warmup: 0, repetitions: 1}})), []);
  // The hosted record, reduced: the mode was never recorded, nothing was closed,
  // and the next job was measured before any cleanup.
  const hosted = hygieneRecord({theFix: false});
  hosted.cleanup = hosted.cleanup.map(entry => ({...entry, mode: undefined}));
  const reasons = sessionHygiene(hosted);
  assert.ok(reasons.length >= 4, reasons.join('\n'));
  assert.ok(reasons.some(reason => /recorded as mode undefined/.test(reason)), reasons.join('\n'));
  assert.ok(reasons.some(reason => /no cleanup sequence was recorded/.test(reason)), reasons.join('\n'));
  // A plan whose sessions were never all opened is not a clean record either.
  const missing = hygieneRecord();
  missing.cleanup = missing.cleanup.filter(entry => entry.label !== 'warm-both-0-1-2-3');
  assert.ok(sessionHygiene(missing).some(reason => /the session warm-both-0-1-2-3 has no cleanup entry/.test(reason)));
  // --no-readiness opens no readiness session, so none is expected — and a
  // readiness session recorded against a plan that asked for none is unplanned.
  const noReadiness = hygieneRecord({plan: {warmup: 1, repetitions: 1, readiness: false}});
  assert.ok(!noReadiness.cleanup.some(entry => entry.label.endsWith('-readiness')));
  assert.equal(noReadiness.modes['warm-both'].readiness, null);
  assert.deepEqual(sessionHygiene(noReadiness), []);
  const strayReadiness = hygieneRecord({plan: {warmup: 1, repetitions: 1, readiness: false}});
  strayReadiness.cleanup.push({label: 'warm-both-readiness', mode: 'warm-both', sequence: 99,
    exited: null, sequences_closed: true});
  assert.ok(sessionHygiene(strayReadiness)
    .some(reason => /a session this plan never opened/.test(reason)), 'a readiness session the plan refused');
  // A session whose spawn failed still closes, and its events carry no pid.
  const failedSpawn = hygieneRecord();
  failedSpawn.cleanup = failedSpawn.cleanup.map(({label, mode, sequence, sequences_closed}) =>
    ({label, mode, sequence, sequences_closed, exited: null}));
  failedSpawn.events = failedSpawn.events.map(({sequence, event, label}) => ({sequence, event, label}));
  assert.deepEqual(sessionHygiene(failedSpawn), [], 'the checker never requires a pid it cannot have');
  // Two sessions open at once is the shape the report failed on.
  const overlap = hygieneRecord();
  overlap.events = [{sequence: 1, event: 'session-start', label: 'cold-both-0'},
    {sequence: 2, event: 'session-start', label: 'warm-both-0-1-2-3'},
    {sequence: 3, event: 'session-end', label: 'cold-both-0'},
    {sequence: 4, event: 'session-end', label: 'warm-both-0-1-2-3'}];
  assert.ok(sessionHygiene(overlap).some(reason => /started while 1 other session/.test(reason)));
});

const REPORT = process.env.F54_CAPTURE_REPORT ?? null;
test('the report a real run wrote closes every session before the next starts',
  {skip: REPORT === null ? 'set F54_CAPTURE_REPORT to check a run\'s record' : false}, () => {
    const record = JSON.parse(readFileSync(REPORT, 'utf8'));
    assert.deepEqual(sessionHygiene(record), [],
      'the run\'s sessions must be one at a time, closed once, by their own mode');
  });

// --------------------------------------------------------------------------
// Classification, which is what the reading rests on.
// --------------------------------------------------------------------------

test('prose and replies are told apart by the protocol, never by position', () => {
  const replies = [{ok: true}, {ok: false, error: 'x'}, {ok: false, cleanup_uncertain: true}];
  for (const reply of replies) assert.equal(benchmark.isProtocolFrame(reply), true, JSON.stringify(reply));
  const prose = [null, undefined, 'ok', 7, [], [1, 2], {}, {ok: 'yes'}, {ok: null},
    {frame: 1, ua: 'HeadlessChrome'}, JSON.parse(AWS_REPLY_LINE.replace('"ok":true', '"ok":true,"x":1'))];
  assert.equal(benchmark.isProtocolFrame(prose[prose.length - 1]), true, 'a reply is a reply');
  for (const line of prose.slice(0, -1)) assert.equal(benchmark.isProtocolFrame(line), false, JSON.stringify(line));
  assert.equal(benchmark.isRendererEcho(AWS_PROSE_LINE), true);
  assert.equal(benchmark.isRendererEcho('[Tab 0] a log with no tag'), true);
  assert.equal(benchmark.isRendererEcho('[Tab 12, src/x.tsx:3] text'), true);
  assert.equal(benchmark.isRendererEcho('{"ok":true}'), false);
  assert.equal(benchmark.isRendererEcho('[tabs] not an echo'), false);
});

// --------------------------------------------------------------------------
// The failure a refusal produces.
// --------------------------------------------------------------------------

test('a refusal always names a cause', () => {
  const cases = [
    [{ok: false, error: 'the bundle failed', error_details: {name: 'Error', message: 'the bundle failed'}},
      /the bundle failed/],
    [{ok: false, cleanup_uncertain: true, cleanup_error: 'Original Chrome cleanup is unresolved'},
      /cleanup failed: Original Chrome cleanup is unresolved/],
    [{ok: false, cleanup_uncertain: true}, /could not confirm its own cleanup/],
    [{ok: false, findings: ['frame 1 never painted']}, /findings: frame 1 never painted/],
    [{}, /refused the request without a message/],
    [{ok: false}, /refused the request without a message/],
    [{ok: false, unparsable: AWS_PROSE_LINE, parse_error: "Unexpected token 'T', \"[Tab 0, src\"... is not valid JSON"},
      /is not JSON: Unexpected token 'T'/],
  ];
  // The reason a hosted failure must name: what the line was, and that it was
  // never JSON in the first place.
  const misread = benchmark.replyFailureText(
    {ok: false, unparsable: AWS_PROSE_LINE, parse_error: "Unexpected token 'T', \"[Tab 0, src\"... is not valid JSON"});
  assert.match(misread, /not JSON/);
  assert.ok(misread.includes(AWS_PROSE_LINE), 'the line the host could not read is quoted');
  for (const [reply, pattern] of cases) {
    const text = benchmark.replyFailureText(reply);
    assert.equal(typeof text, 'string');
    assert.ok(text.length > 0, `empty failure text for ${JSON.stringify(reply)}`);
    assert.match(text, pattern);
    assert.ok(text.length <= 2048, 'the failure text is bounded');
  }
  assert.equal(benchmark.replyFailureText({ok: false, error: 'x', error_details: {message: 'x'}}), 'x',
    'one cause is not stated twice');
  // What the hosted run recorded: an empty message, from a reply that had none.
  assert.notEqual(benchmark.replyFailureText({ok: false}), '');
});

// --------------------------------------------------------------------------
// The reason a failed run reports, which is this reading seen from the record.
// --------------------------------------------------------------------------

/** One mode, one measured request, and whatever the caller wants checked. */
function recordWith({request = {}, readiness = null, cleanup = []} = {}) {
  const plan = {modes: ['cold-both'], repetitions: 1, warmup: 0, readiness: true,
    frames_by_mode: benchmark.framesByMode({repetitions: 1, warmup: 0})};
  const entry = benchmark.planRequests({repetitions: 1, warmup: 0})[0];
  return {plan, modes: {'cold-both': {lifecycle: benchmark.lifecycleFor('cold-both'),
    requests: [{request_id: `cold-both-r${entry.index}`, mode: 'cold-both', repetition: entry.index,
      warmup: entry.warmup, frame: entry.frame, ok: false, frames: [], request: {outputDir: '/tmp/frames'},
      browser: {observed: false, identity: null}, node: {alive_after_response: false}, ...request}],
    retirements: [], readiness, last_cleanup_sequence: 0}}, cleanup, events: []};
}

test('a failed request is reported with the line the host could not read', () => {
  // The hosted record, reduced: the reason was `()` because the reply the host
  // had kept was prose it had tried to parse — an empty error message.
  const record = recordWith({request: {error: {name: 'WorkerError', message: ''},
    response: {ok: false, unparsable: AWS_PROSE_LINE,
      parse_error: "Unexpected token 'T', \"[Tab 0, src\"... is not valid JSON"}}});
  const reason = benchmark.validateRun(record).find(entry => entry.startsWith('cold-both-r0: the request'));
  assert.match(reason, /did not succeed \(.*not JSON/);
  assert.ok(reason.includes(AWS_PROSE_LINE), 'the reason quotes the line the host could not read');

  // A readiness check that failed the same way names it too.
  const withReadiness = recordWith({request: {ok: true, frames: [{name: 'frame-0.png', sha256: 'a'}],
    browser: {observed: true, identity: '1@start'}, node: {alive_after_response: true}},
    readiness: {ok: false, elapsed_ms: 1, frame: 1, sequence: 900, frames: [], error: {message: ''},
      response: {parse_error: 'x is not valid JSON', unparsable: '[Tab 0] y'}}});
  const readinessReason = benchmark.validateRun(withReadiness)
    .find(entry => entry.startsWith('cold-both: the next job after cleanup failed'));
  assert.match(readinessReason, /x is not valid JSON/);
  assert.match(readinessReason, /\[Tab 0\] y/);
});

test('cleanup reports a stray reply and a session whose exit was never seen', () => {
  const reasons = benchmark.validateRun(recordWith({cleanup: [
    {label: 'cold-both-0', exited: null, remaining_pids: [], sequences_closed: true, stray_frames: 1}]}));
  assert.ok(reasons.some(reason => /^cleanup cold-both-0: 1 worker reply frame\(s\) arrived that no request was waiting for/
    .test(reason)), reasons.join('\n'));
  assert.ok(reasons.some(reason => reason === 'cleanup cold-both-0: the worker did not exit cleanly (no exit was observed)'),
    reasons.join('\n'));
});

test('a refused render is recorded with the worker\'s words and its stdout', async () => {
  const root = tempRoot();
  const session = startSession(root, {F54_STANDIN_REFUSE: '1'});
  const attemptRoot = path.join(root, 'attempt');
  mkdirSync(attemptRoot, {recursive: true});
  try {
    const record = await benchmark.measureRequest({
      session, plan: {index: 1, frame: 1, warmup: false}, mode: 'cold-both', attemptRoot,
      nodePath: process.execPath, propsPath: path.join(root, 'props.json'),
      remotionCli: path.join(root, 'remotion-cli.js'), browserExecutable: null, sampleMs: 50,
      timeoutMs: 20000, observedPids: new Set([session.pid])});
    assert.equal(record.ok, false);
    assert.equal(record.error.name, 'WorkerError');
    assert.match(record.error.message, /the bundle failed: missing entry point/);
    assert.equal(record.error.code, 'cleanup_uncertain');
    assert.deepEqual(record.frames, []);
    assert.equal(record.worker_output.stray_frames, 0);
    assert.match(record.worker_output.stdout_text, /\{"ok":false/);
    assert.equal(record.response.ok, false);
    assert.equal(record.request_id, 'cold-both-r1');
  } finally {
    await session.close({graceMs: 2000});
  }
});

test('a render that answers with prose first is recorded as the success it is', async () => {
  const root = tempRoot();
  const session = startSession(root);
  const attemptRoot = path.join(root, 'attempt');
  mkdirSync(attemptRoot, {recursive: true});
  try {
    const record = await benchmark.measureRequest({
      session, plan: {index: 1, frame: 1, warmup: false}, mode: 'warm-both', attemptRoot,
      nodePath: process.execPath, propsPath: path.join(root, 'props.json'),
      remotionCli: path.join(root, 'remotion-cli.js'), browserExecutable: null, sampleMs: 50,
      timeoutMs: 20000, observedPids: new Set([session.pid])});
    // The stand-in writes no frame, so the run fails on the frame — never on a
    // reply the host misread.
    assert.equal(record.response.ok, true);
    assert.notEqual(record.error?.name, 'WorkerError');
    assert.match(record.error.message, /no frame output in/);
    assert.match(record.worker_output.stdout_text, /ASTRID_FRAME_DIAG/);
    assert.equal(record.worker_output.stray_frames, 0);
    assert.deepEqual(session.unsolicited, []);
  } finally {
    await session.close({graceMs: 2000});
  }
});
