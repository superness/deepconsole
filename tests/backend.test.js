const { test } = require('node:test');
const assert = require('node:assert');
const fs = require('fs');
const os = require('os');
const path = require('path');
const http = require('http');
const B = require('../services/backend');

function serve(handler) {
  return new Promise((resolve) => {
    const srv = http.createServer(handler);
    srv.listen(0, '127.0.0.1', () => resolve(srv));
  });
}
const tmpDir = () => fs.mkdtempSync(path.join(os.tmpdir(), 'dc-be-'));

test('checkHealth accepts only abuddi', async () => {
  const good = await serve((req, res) => res.end(JSON.stringify({ status: 'ok', service: 'localllm-abuddi' })));
  const other = await serve((req, res) => res.end(JSON.stringify({ status: 'ok', service: 'something-else' })));
  const html = await serve((req, res) => res.end('<html>'));
  try {
    assert.equal((await B.checkHealth(good.address().port)).ok, true);
    assert.equal((await B.checkHealth(other.address().port)).ok, false);
    assert.equal((await B.checkHealth(html.address().port)).ok, false);
    const free = await B.findFreePort();
    assert.equal((await B.checkHealth(free)).ok, false);
  } finally { good.close(); other.close(); html.close(); }
});

test('findFreePort returns a usable port', async () => {
  const p = await B.findFreePort();
  assert.ok(Number.isInteger(p) && p > 0);
});

test('resolvePython order', () => {
  assert.equal(B.resolvePython({ DEEPCONSOLE_PYTHON: 'C:/py/python.exe' }, () => ({ status: 0 })).cmd, 'C:/py/python.exe');
  const py = B.resolvePython({}, () => ({ status: 0 }));
  assert.deepEqual([py.cmd, py.args], ['py', ['-3']]);
  assert.equal(B.resolvePython({}, () => ({ status: 1 })).cmd, 'python');
  assert.equal(B.resolvePython({}, () => { throw new Error('ENOENT'); }).cmd, 'python');
});

test('error classifiers', () => {
  assert.ok(B.isBindError("ERROR: [Errno 13] error while attempting to bind on address ('127.0.0.1', 8000): [winerror 10013]"));
  assert.ok(B.isPythonMissing(9009, ''));
  assert.ok(B.isPythonMissing(1, 'Python was not found; run without arguments'));
  assert.ok(!B.isPythonMissing(1, 'boom'));
});

test('findPackagedExe prefers onedir, falls back to single file', () => {
  const r = 'C:/res';
  const onedir = path.join(r, 'abuddi-backend', 'abuddi-backend.exe');
  const single = path.join(r, 'abuddi-backend.exe');
  assert.equal(B.findPackagedExe(r, (p) => p === onedir || p === single).exe, onedir);
  assert.equal(B.findPackagedExe(r, (p) => p === single).exe, single);
  assert.equal(B.findPackagedExe(r, () => false).exe, null);
});

// Fake abuddi: /health is open, everything else needs `Bearer <token>`.
function fakeAbuddi(token) {
  return serve((req, res) => {
    if (req.url === '/health') return res.end(JSON.stringify({ service: 'localllm-abuddi', auth: !!token }));
    if (req.headers.authorization !== `Bearer ${token}`) { res.statusCode = 401; return res.end('{"detail":"unauthorized"}'); }
    if (req.url === '/auth/check') return res.end('{"ok":true}');
    res.statusCode = 404; res.end('{}');
  });
}

test('manager attaches to a healthy backend recorded in backend.json', async () => {
  delete process.env.DEEPCONSOLE_LLM_PORT;
  const srv = await fakeAbuddi('tok-1');
  const dir = tmpDir();
  B.writeState(path.join(dir, 'backend.json'), { port: srv.address().port, pid: 1, startedAt: 'x', mode: 'packaged', token: 'tok-1' });
  const statuses = [];
  const m = new B.BackendManager({ packaged: true, userDataDir: dir, resourcesPath: dir, onStatus: (s) => statuses.push(s) });
  try {
    const st = await m.start();
    assert.equal(st.state, 'ready');
    assert.equal(st.port, srv.address().port);
    assert.equal(m.owned, false);
    assert.equal(m.getToken(), 'tok-1');
    assert.deepEqual(statuses.map((s) => s.state), ['starting', 'ready']);
  } finally { m.stop(); srv.close(); }
});

test('newToken is 64 hex chars and unique; authHeaders', () => {
  const a = B.newToken(); const b = B.newToken();
  assert.match(a, /^[0-9a-f]{64}$/);
  assert.notEqual(a, b);
  assert.deepEqual(B.authHeaders('x'), { Authorization: 'Bearer x' });
  assert.deepEqual(B.authHeaders(null), {});
});

test('verifyToken accepts only the right token', async () => {
  const srv = await fakeAbuddi('right');
  try {
    const port = srv.address().port;
    assert.equal(await B.verifyToken(port, 'right'), true);
    assert.equal(await B.verifyToken(port, 'wrong'), false);
    assert.equal(await B.verifyToken(port, null), false);
    assert.equal(await B.verifyToken(await B.findFreePort(), 'right'), false);
  } finally { srv.close(); }
});

test('backend.json without a token (or a wrong one) is not ours: no attach', async () => {
  delete process.env.DEEPCONSOLE_LLM_PORT;
  const srv = await fakeAbuddi('real');
  try {
    for (const token of [undefined, 'stale-token']) {
      const dir = tmpDir();
      B.writeState(path.join(dir, 'backend.json'), { port: srv.address().port, pid: 1, startedAt: 'x', mode: 'packaged', token });
      // packaged with no exe: it must try to spawn its own (and fail clearly), not attach
      const m = new B.BackendManager({ packaged: true, userDataDir: dir, resourcesPath: dir });
      const st = await m.start();
      assert.equal(st.state, 'failed');
      assert.match(st.message, /not found/i);
      assert.notEqual(st.port, srv.address().port);
      assert.equal(m.getToken(), m.token);
    }
  } finally { srv.close(); }
});

test('DEEPCONSOLE_LLM_PORT backend without a known token fails instead of attaching', async () => {
  const srv = await fakeAbuddi('real');
  const prevPort = process.env.DEEPCONSOLE_LLM_PORT; const prevTok = process.env.DEEPCONSOLE_LLM_TOKEN;
  process.env.DEEPCONSOLE_LLM_PORT = String(srv.address().port);
  try {
    delete process.env.DEEPCONSOLE_LLM_TOKEN;
    let m = new B.BackendManager({ packaged: true, userDataDir: tmpDir(), resourcesPath: tmpDir() });
    let st = await m.start();
    assert.equal(st.state, 'failed');
    assert.match(st.message, /access token/);
    process.env.DEEPCONSOLE_LLM_TOKEN = 'real';
    m = new B.BackendManager({ packaged: true, userDataDir: tmpDir(), resourcesPath: tmpDir() });
    st = await m.start();
    assert.equal(st.state, 'ready');
    assert.equal(m.getToken(), 'real');
    m.stop();
  } finally {
    srv.close();
    if (prevPort === undefined) delete process.env.DEEPCONSOLE_LLM_PORT; else process.env.DEEPCONSOLE_LLM_PORT = prevPort;
    if (prevTok === undefined) delete process.env.DEEPCONSOLE_LLM_TOKEN; else process.env.DEEPCONSOLE_LLM_TOKEN = prevTok;
  }
});

test('spawned backend gets a fresh token via ABUDDI_AUTH_TOKEN, recorded in backend.json', async () => {
  delete process.env.DEEPCONSOLE_LLM_PORT;
  const dir = tmpDir();
  // fake "exe": a node script that serves /health + /auth/check, checking the env token
  const res = path.join(dir, 'res'); fs.mkdirSync(path.join(res, 'abuddi-backend'), { recursive: true });
  const m = new B.BackendManager({ packaged: true, userDataDir: dir, resourcesPath: res, pollMs: 50, startupTimeoutMs: 15000 });
  const script = path.join(dir, 'fake.js');
  fs.writeFileSync(script, `
    const port = +process.argv[process.argv.indexOf('--port') + 1];
    const tok = process.env.ABUDDI_AUTH_TOKEN;
    require('http').createServer((q, r) => {
      if (q.url === '/health') return r.end(JSON.stringify({ service: 'localllm-abuddi' }));
      if (q.headers.authorization === 'Bearer ' + tok && q.url === '/auth/check') return r.end('{"ok":true}');
      r.statusCode = 401; r.end('{}');
    }).listen(port, '127.0.0.1');`);
  m._command = (port) => ({ cmd: process.execPath, args: [script, '--port', String(port)], cwd: dir,
    env: { ...process.env, ABUDDI_AUTH_TOKEN: m.token }, label: 'fake' });
  try {
    const st = await m.start();
    assert.equal(st.state, 'ready', st.message);
    assert.equal(m.owned, true);
    assert.match(m.getToken(), /^[0-9a-f]{64}$/);
    const saved = B.readState(path.join(dir, 'backend.json'));
    assert.equal(saved.token, m.getToken());
    assert.equal(saved.port, st.port);
  } finally { m.stop(); }
});

test('_command passes the token to the child and strips DEEPCONSOLE_LLM_TOKEN', () => {
  const dir = tmpDir();
  const m = new B.BackendManager({ packaged: false, userDataDir: dir, devServerDir: dir,
    env: () => ({ DEEPCONSOLE_LLM_TOKEN: 'leak', DEEPCONSOLE_PYTHON: 'x' }) });
  m.token = 'abc';
  const c = m._command(1234);
  assert.equal(c.env.ABUDDI_AUTH_TOKEN, 'abc');
  assert.equal(c.env.DEEPCONSOLE_LLM_TOKEN, undefined);
});

test('packaged manager fails clearly when the exe is missing', async () => {
  delete process.env.DEEPCONSOLE_LLM_PORT;
  const dir = tmpDir();
  const m = new B.BackendManager({ packaged: true, userDataDir: dir, resourcesPath: dir });
  const st = await m.start();
  assert.equal(st.state, 'failed');
  assert.match(st.message, /not found/i);
  assert.ok(Number.isInteger(st.port));
});

test('early exit is reported as failed with exit code and log tail', async () => {
  delete process.env.DEEPCONSOLE_LLM_PORT;
  const prev = process.env.DEEPCONSOLE_PYTHON;
  process.env.DEEPCONSOLE_PYTHON = process.execPath; // node rejects `-m uvicorn …` and exits non-zero
  const dir = tmpDir();
  const m = new B.BackendManager({ packaged: false, userDataDir: dir, devServerDir: dir });
  try {
    const st = await m.start();
    assert.equal(st.state, 'failed');
    assert.match(st.message, /exit code \d+/);
    assert.ok(st.logTail.length > 0);
    assert.equal(m.owned, false);
  } finally {
    if (prev === undefined) delete process.env.DEEPCONSOLE_PYTHON; else process.env.DEEPCONSOLE_PYTHON = prev;
  }
});

test('packaged backend never inherits ClaudePlus / git-workflow settings', () => {
  const res = tmpDir();
  fs.mkdirSync(path.join(res, 'abuddi-backend'), { recursive: true });
  fs.writeFileSync(path.join(res, 'abuddi-backend', 'abuddi-backend.exe'), '');
  const env = { PATH: 'x', ABUDDI_CLAUDEPLUS_URL: 'http://127.0.0.1:8081', ABUDDI_GIT_WORKFLOW: '1', ABUDDI_GIT_WORKFLOW_DIR: 'C:/repo' };
  const packaged = new B.BackendManager({ packaged: true, userDataDir: tmpDir(), resourcesPath: res, env: () => ({ ...env }) });
  const c = packaged._command(12345);
  assert.ok(!c.error, c.error);
  assert.strictEqual(c.env.ABUDDI_CLAUDEPLUS_URL, undefined);
  assert.strictEqual(c.env.ABUDDI_GIT_WORKFLOW, undefined);
  assert.strictEqual(c.env.ABUDDI_GIT_WORKFLOW_DIR, undefined);
  assert.strictEqual(c.env.PATH, 'x');
});
