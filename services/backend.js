// Backend (abuddi) lifecycle manager for DeepConsole.
//
// Responsibilities (see release-fixes contract):
//  - resolve the backend port: DEEPCONSOLE_LLM_PORT env -> port recorded in the
//    shared state file (verified via /health) -> a free OS-assigned port
//  - verify an existing service really is abuddi (/health -> service === "localllm-abuddi")
//  - share one backend between instances via <userData>/backend.json
//  - spawn the packaged exe or the dev uvicorn server, surface failures
//    (early exit, port-in-use, missing Python, timeout) as a status object
//  - kill only a backend this instance spawned, tree-wide on Windows
//  - auth: the instance that spawns the backend generates a random bearer token
//    (ABUDDI_AUTH_TOKEN for the child), records it in backend.json, and sends it
//    on every request. An instance only attaches to a backend whose token it
//    knows AND that accepts it (GET /auth/check); otherwise it spawns its own.
//
// Electron-free on purpose: everything app-specific is injected, so it can be
// unit tested with plain `node --test`.

const http = require('http');
const net = require('net');
const fs = require('fs');
const path = require('path');
const cp = require('child_process');
const crypto = require('crypto');

const ABUDDI_SERVICE = 'localllm-abuddi';
const LOG_TAIL_LINES = 30;

// GET /health and decide whether the answer comes from abuddi.
// Resolves { ok, reason }; never rejects.
function checkHealth(port, timeoutMs = 1500) {
  return new Promise((resolve) => {
    let done = false;
    const finish = (v) => { if (!done) { done = true; resolve(v); } };
    const req = http.get({ hostname: '127.0.0.1', port, path: '/health', timeout: timeoutMs }, (res) => {
      let body = '';
      res.setEncoding('utf8');
      res.on('data', (c) => { if (body.length < 65536) body += c; });
      res.on('end', () => {
        if (res.statusCode !== 200) return finish({ ok: false, reason: `HTTP ${res.statusCode}` });
        try {
          const j = JSON.parse(body);
          if (j && j.service === ABUDDI_SERVICE) return finish({ ok: true });
          return finish({ ok: false, reason: `not abuddi (service=${j && j.service})` });
        } catch { return finish({ ok: false, reason: 'non-JSON /health' }); }
      });
      res.on('error', (e) => finish({ ok: false, reason: e.message }));
    });
    req.on('timeout', () => { req.destroy(); finish({ ok: false, reason: 'timeout' }); });
    req.on('error', (e) => finish({ ok: false, reason: e.code || e.message }));
  });
}

// 256-bit random bearer token (hex).
function newToken() { return crypto.randomBytes(32).toString('hex'); }

function authHeaders(token) { return token ? { Authorization: `Bearer ${token}` } : {}; }

// GET /auth/check with the token. Resolves true only on HTTP 200; never rejects.
// (Backends without auth support answer 404 there and are treated as not ours.)
function verifyToken(port, token, timeoutMs = 2000) {
  if (!token) return Promise.resolve(false);
  return new Promise((resolve) => {
    let done = false;
    const finish = (v) => { if (!done) { done = true; resolve(v); } };
    const req = http.get({ hostname: '127.0.0.1', port, path: '/auth/check', timeout: timeoutMs, headers: authHeaders(token) }, (res) => {
      res.resume();
      finish(res.statusCode === 200);
    });
    req.on('timeout', () => { req.destroy(); finish(false); });
    req.on('error', () => finish(false));
  });
}

// Bind a throwaway server to 127.0.0.1:0 and return the port the OS picked.
function findFreePort() {
  return new Promise((resolve, reject) => {
    const srv = net.createServer();
    srv.unref();
    srv.on('error', reject);
    srv.listen(0, '127.0.0.1', () => {
      const { port } = srv.address();
      srv.close(() => resolve(port));
    });
  });
}

function readState(file) {
  try {
    const j = JSON.parse(fs.readFileSync(file, 'utf-8'));
    if (j && Number.isInteger(j.port) && j.port > 0) return j;
  } catch {}
  return null;
}

// The state file holds the backend's bearer token: keep it in the per-user
// userData dir and owner-only where the platform honours modes (POSIX; on
// Windows %APPDATA% is already per-user).
function writeState(file, state) {
  try {
    fs.mkdirSync(path.dirname(file), { recursive: true });
    const tmp = `${file}.${process.pid}.tmp`;
    fs.writeFileSync(tmp, JSON.stringify(state, null, 2), { mode: 0o600 });
    fs.renameSync(tmp, file);
    return true;
  } catch { return false; }
}

// Python interpreter for dev mode: DEEPCONSOLE_PYTHON -> `py -3` (if it runs) -> `python`.
function resolvePython(env = process.env, spawnSync = cp.spawnSync) {
  if (env.DEEPCONSOLE_PYTHON) return { cmd: env.DEEPCONSOLE_PYTHON, args: [], label: env.DEEPCONSOLE_PYTHON };
  try {
    const r = spawnSync('py', ['-3', '-c', 'import sys'], { timeout: 8000, windowsHide: true, stdio: 'ignore' });
    if (r && r.status === 0) return { cmd: 'py', args: ['-3'], label: 'py -3' };
  } catch {}
  return { cmd: 'python', args: [], label: 'python' };
}

// Windows Store "python" stub / missing interpreter.
function isPythonMissing(code, text) {
  return code === 9009 || /Python was not found/i.test(text || '');
}

function isBindError(text) {
  return /error while attempting to bind/i.test(text || '');
}

// Kill a process tree. Synchronous on win32 so it completes before app.quit().
function killTree(pid, { platform = process.platform, spawnSync = cp.spawnSync } = {}) {
  if (!pid) return;
  if (platform === 'win32') {
    try { spawnSync('taskkill', ['/pid', String(pid), '/T', '/F'], { windowsHide: true, stdio: 'ignore', timeout: 10000 }); } catch {}
  } else {
    try { process.kill(pid, 'SIGTERM'); } catch {}
  }
}

// Locate the packaged backend: PyInstaller onedir first, legacy single-file fallback.
function findPackagedExe(resourcesPath, exists = fs.existsSync) {
  const candidates = [
    path.join(resourcesPath, 'abuddi-backend', 'abuddi-backend.exe'),
    path.join(resourcesPath, 'abuddi-backend.exe'),
  ];
  return { exe: candidates.find((p) => exists(p)) || null, candidates };
}

class BackendManager {
  /**
   * @param {object} o
   * @param {boolean} o.packaged
   * @param {string}  o.userDataDir      app.getPath('userData')
   * @param {string}  [o.resourcesPath]  process.resourcesPath (packaged)
   * @param {string}  [o.devServerDir]   ../abuddi (dev)
   * @param {function} [o.env]           () => env object for the child (API key etc.)
   * @param {function} [o.log]
   * @param {function} [o.onStatus]      (status) => void
   * @param {number}  [o.startupTimeoutMs]
   */
  constructor(o) {
    this.packaged = !!o.packaged;
    this.userDataDir = o.userDataDir;
    this.resourcesPath = o.resourcesPath;
    this.devServerDir = o.devServerDir;
    this.envFn = o.env || (() => ({ ...process.env }));
    this.log = o.log || (() => {});
    this.onStatus = o.onStatus || (() => {});
    this.startupTimeoutMs = o.startupTimeoutMs || 60000;
    this.pollMs = o.pollMs || 500;
    this.stateFile = path.join(this.userDataDir, 'backend.json');
    this.mode = this.packaged ? 'packaged' : 'dev';

    const envPort = parseInt(process.env.DEEPCONSOLE_LLM_PORT || '', 10);
    this.envPort = Number.isInteger(envPort) && envPort > 0 ? envPort : null;
    // Token for a backend this instance did not spawn and that has no state file
    // here (DEEPCONSOLE_LLM_PORT / the dev fleet's :8000 backend).
    this.envToken = process.env.DEEPCONSOLE_LLM_TOKEN || null;
    this.token = null;        // bearer token of the backend we use (spawned or attached)

    this.port = this.envPort; // may be null until resolved
    this.child = null;        // ChildProcess we spawned (owned backend)
    this.owned = false;
    this.logLines = [];
    this.status = { state: 'starting', port: this.port, message: 'Starting backend…', logTail: '' };
    this._starting = null;
    this._expectedExit = new Set();
    this._watchdog = null;
  }

  getPort() { return this.port; }
  getToken() { return this.token; }
  getStatus() { return { ...this.status }; }

  _emit(state, message, extra = {}) {
    this.status = { state, port: this.port, message, logTail: '', ...extra };
    this.log(`[LLM] status=${state} port=${this.port} ${message}`);
    try { this.onStatus(this.getStatus()); } catch {}
  }

  _tail() { return this.logLines.slice(-LOG_TAIL_LINES).join('\n'); }

  _pushLog(text) {
    for (const line of String(text).split(/\r?\n/)) {
      if (!line.trim()) continue;
      this.logLines.push(line);
      this.log(`[LLM] ${line}`);
    }
    if (this.logLines.length > 200) this.logLines.splice(0, this.logLines.length - 200);
  }

  // Start (or attach). Concurrent callers share one attempt.
  start() {
    if (!this._starting) {
      this._starting = this._start().finally(() => { this._starting = null; });
    }
    return this._starting;
  }

  async restart() {
    if (this._starting) await this._starting.catch(() => {});
    this._stopWatchdog();
    if (this.owned) this._killOwned();
    this.owned = false;
    return this.start();
  }

  async _start() {
    this._stopWatchdog();
    this._emit('starting', 'Looking for the backend…');

    const st = readState(this.stateFile);

    // 1) explicit env port
    if (this.envPort) {
      this.port = this.envPort;
      if ((await checkHealth(this.port)).ok) {
        const candidates = [this.envToken, st && st.port === this.envPort ? st.token : null].filter(Boolean);
        for (const tok of candidates) {
          if (await verifyToken(this.port, tok)) return this._attach(this.port, 'DEEPCONSOLE_LLM_PORT', tok);
        }
        this.token = null;
        this._emit('failed', `A backend is already running on port ${this.port} (DEEPCONSOLE_LLM_PORT) but this instance does not have its access token. Set DEEPCONSOLE_LLM_TOKEN to that backend's token, or unset DEEPCONSOLE_LLM_PORT.`);
        return this.getStatus();
      }
      return this._spawnAndWait(this.port, { autoPort: false });
    }

    // 2) port recorded by another instance — only if we know (and it accepts) its token
    if (st && (st.mode || 'packaged') === this.mode) {
      if (st.token && (await checkHealth(st.port)).ok && (await verifyToken(st.port, st.token))) {
        return this._attach(st.port, 'shared state file', st.token);
      }
      this.log(`[LLM] ${this.stateFile} (port ${st.port}) is stale or its token is missing/rejected — spawning a new backend`);
    }

    // 2b) dev only: the fleet manager runs the shared backend on 8000 and hands
    //     arms its token via DEEPCONSOLE_LLM_TOKEN. Attach-only; we never bind it.
    if (!this.packaged && this.envToken && (await checkHealth(8000)).ok && (await verifyToken(8000, this.envToken))) {
      return this._attach(8000, 'legacy dev port', this.envToken);
    }

    // 3) free port
    const port = await findFreePort();
    return this._spawnAndWait(port, { autoPort: true });
  }

  _attach(port, why, token) {
    this.port = port;
    this.token = token;
    this.owned = false;
    this._emit('ready', `Attached to existing backend on port ${port} (${why}).`);
    this._startWatchdog();
    return this.getStatus();
  }

  _command(port) {
    const portArgs = ['--host', '127.0.0.1', '--port', String(port)];
    const env = { ...this.envFn(), PYTHONUNBUFFERED: '1', ABUDDI_AUTH_TOKEN: this.token };
    delete env.DEEPCONSOLE_LLM_TOKEN;
    if (this.packaged) {
      const { exe, candidates } = findPackagedExe(this.resourcesPath);
      if (!exe) return { error: `Bundled backend not found. Looked for:\n${candidates.join('\n')}\nThe installation is incomplete — reinstall DeepConsole.` };
      const dataDir = path.join(this.userDataDir, 'backend');
      try { fs.mkdirSync(dataDir, { recursive: true }); } catch {}
      env.ABUDDI_DATA_DIR = dataDir;
      // Release builds never use ClaudePlus or its git-review workflow, even if these
      // happen to be set in the user's environment.
      delete env.ABUDDI_CLAUDEPLUS_URL;
      delete env.ABUDDI_GIT_WORKFLOW;
      delete env.ABUDDI_GIT_WORKFLOW_DIR;
      return { cmd: exe, args: portArgs, cwd: dataDir, env, label: exe };
    }
    const py = resolvePython(process.env);
    return {
      cmd: py.cmd, args: [...py.args, '-m', 'uvicorn', 'server:app', ...portArgs],
      cwd: this.devServerDir, env, label: `${py.label} -m uvicorn (cwd ${this.devServerDir})`, python: py.label,
    };
  }

  _spawnAndWait(port, { autoPort, retried = false }) {
    this.port = port;
    this.token = newToken(); // fresh secret for this backend lifetime
    const c = this._command(port);
    if (c.error) { this._emit('failed', c.error); return Promise.resolve(this.getStatus()); }

    this.logLines = [];
    this._emit('starting', `Starting backend on port ${port}…`);
    this.log(`[LLM] spawn: ${c.label} ${c.args.join(' ')}`);

    return new Promise((resolve) => {
      let settled = false;
      let child;
      const settle = () => { settled = true; clearInterval(poll); clearTimeout(deadline); resolve(this.getStatus()); };

      try {
        child = cp.spawn(c.cmd, c.args, { cwd: c.cwd, env: c.env, stdio: ['ignore', 'pipe', 'pipe'], windowsHide: true });
      } catch (err) {
        this._emit('failed', `Could not start backend: ${err.message}`, { logTail: this._tail() });
        return resolve(this.getStatus());
      }
      this.child = child;
      this.owned = true;
      const token = this.token;
      writeState(this.stateFile, { port, pid: child.pid, startedAt: new Date().toISOString(), mode: this.mode, token });

      child.stdout.on('data', (d) => this._pushLog(d.toString()));
      child.stderr.on('data', (d) => this._pushLog(d.toString()));

      child.on('error', (err) => {
        if (this.child === child) { this.child = null; this.owned = false; }
        const hint = (!this.packaged && err.code === 'ENOENT')
          ? ` Python interpreter "${c.python}" was not found. Install Python 3 or set DEEPCONSOLE_PYTHON to python.exe.` : '';
        if (!settled) { this._emit('failed', `Could not start backend: ${err.message}.${hint}`, { logTail: this._tail() }); settle(); }
      });

      child.on('exit', (code) => {
        const expected = this._expectedExit.delete(child);
        if (this.child === child) { this.child = null; this.owned = false; }
        this.log(`[LLM] process exited with code ${code}`);
        if (expected) { if (!settled) settle(); return; }
        const tail = this._tail();
        if (!settled) {
          if (!this.packaged && isPythonMissing(code, tail)) {
            this._emit('failed', `Python was not found ("${c.python}", exit ${code}). Install Python 3 or set DEEPCONSOLE_PYTHON to the full path of python.exe.`, { logTail: tail });
            return settle();
          }
          if (isBindError(tail)) {
            if (autoPort && !retried) {
              this.log(`[LLM] port ${port} unavailable — retrying on a fresh port`);
              settled = true; clearInterval(poll); clearTimeout(deadline);
              return findFreePort()
                .then((p) => this._spawnAndWait(p, { autoPort, retried: true }))
                .then(resolve, () => { this._emit('failed', `Port ${port} is in use and no free port was found.`, { logTail: tail }); resolve(this.getStatus()); });
            }
            this._emit('failed', `Port ${port} is already in use by another program, so the backend could not start (exit ${code}).${this.envPort ? ' Change or unset DEEPCONSOLE_LLM_PORT.' : ''}`, { logTail: tail });
            return settle();
          }
          this._emit('failed', `Backend exited during startup (exit code ${code}).`, { logTail: tail });
          return settle();
        }
        // exited after it was ready
        this._emit('failed', `Backend stopped unexpectedly (exit code ${code}).`, { logTail: tail });
      });

      const poll = setInterval(async () => {
        if (settled || this.child !== child) return;
        if (!(await checkHealth(port, 1000)).ok || settled) return;
        settled = true; clearInterval(poll); clearTimeout(deadline);
        if (!(await verifyToken(port, token))) {
          this._emit('failed', `The backend on port ${port} is up but rejects this instance's access token (is it an older build without auth support?).`, { logTail: this._tail() });
          return resolve(this.getStatus());
        }
        await this._resolveRace(child, port, token);
        resolve(this.getStatus());
      }, this.pollMs);

      const deadline = setTimeout(() => {
        if (settled) return;
        this._emit('failed', `Backend did not become healthy within ${Math.round(this.startupTimeoutMs / 1000)}s on port ${port}.`, { logTail: this._tail() });
        settle();
      }, this.startupTimeoutMs);
    });
  }

  // Two instances may have spawned at once. If the state file now names a
  // different healthy backend, defer to it and drop ours.
  async _resolveRace(child, port, token) {
    const st = readState(this.stateFile);
    if (st && st.pid !== child.pid && st.port !== port && (st.mode || 'packaged') === this.mode && st.token
        && (await checkHealth(st.port)).ok && (await verifyToken(st.port, st.token))) {
      this.log(`[LLM] another instance's backend is live on ${st.port} — dropping ours (pid ${child.pid})`);
      this._killOwned();
      this._attach(st.port, 'lost startup race', st.token);
      return;
    }
    if (!st || st.pid !== child.pid) {
      writeState(this.stateFile, { port, pid: child.pid, startedAt: new Date().toISOString(), mode: this.mode, token });
    }
    this._emit('ready', `Backend ready on port ${port}.`);
  }

  // Attached instances: if the shared backend disappears (its owner quit), re-run startup.
  _startWatchdog() {
    this._stopWatchdog();
    let misses = 0;
    this._watchdog = setInterval(async () => {
      if (this.owned || this._starting) return;
      if ((await checkHealth(this.port, 2000)).ok) { misses = 0; return; }
      if (++misses >= 2) { this.log('[LLM] shared backend went away — restarting startup'); this._stopWatchdog(); this.start(); }
    }, 5000);
    if (this._watchdog.unref) this._watchdog.unref();
  }

  _stopWatchdog() { if (this._watchdog) { clearInterval(this._watchdog); this._watchdog = null; } }

  _killOwned() {
    const child = this.child;
    if (!child) return;
    this._expectedExit.add(child);
    killTree(child.pid);
    // forget the state entry if it still points at us
    const st = readState(this.stateFile);
    if (st && st.pid === child.pid) { try { fs.unlinkSync(this.stateFile); } catch {} }
    this.child = null;
    this.owned = false;
  }

  // Called on app quit. Synchronous; only kills a backend this instance spawned.
  stop() {
    this._stopWatchdog();
    if (this.child) {
      this.log(`[lifecycle] stopping owned backend pid ${this.child.pid} (attached instances will re-spawn)`);
      this._killOwned();
    } else {
      this.log('[lifecycle] backend not owned by this instance — left running');
    }
  }
}

module.exports = {
  BackendManager, checkHealth, findFreePort, readState, writeState, resolvePython,
  isPythonMissing, isBindError, killTree, findPackagedExe, ABUDDI_SERVICE,
  newToken, authHeaders, verifyToken,
};
