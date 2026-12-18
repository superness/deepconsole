"""dcagent: managed DeepConsole agent instances.

A managed instance is an isolated abuddi backend (its own data dir, workspace,
port, bearer token and log) that you create, start, teach, talk to headlessly,
quiz, and open in a DeepConsole window. Standard library only.

    py -3 managed/dcagent.py create dev1
    py -3 managed/dcagent.py start dev1
    py -3 managed/dcagent.py teach dev1
    py -3 managed/dcagent.py quiz dev1
    py -3 managed/dcagent.py ask dev1 --project deepconsole "Fix the typo in README"
    py -3 managed/dcagent.py open dev1
    py -3 managed/dcagent.py status dev1
    py -3 managed/dcagent.py stop dev1

See managed/README.md for the layout and the safety model.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import datetime as _dt
import getpass
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
DEEPCONSOLE_DIR = os.environ.get("DCAGENT_DEEPCONSOLE_DIR") or os.path.dirname(HERE)
HOME = os.environ.get("DCAGENT_HOME") or os.path.join(os.path.expanduser("~"), ".deepconsole-agents")
DEFAULT_ABUDDI = os.environ.get("DCAGENT_ABUDDI_DIR") or r"C:\github\abuddi-safety-fixes"
DEFAULT_KEY_FILE = os.environ.get("DCAGENT_KEY_FILE") or r"C:\github\abuddi\.env"
DEFAULT_CURRICULUM = os.path.join(HERE, "curricula", "github-projects.json")
PY314 = os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs", "Python", "Python314")
VENV = os.path.join(HOME, "venv")
VENV_PY = os.path.join(VENV, "Scripts", "python.exe") if os.name == "nt" else os.path.join(VENV, "bin", "python")
BACKEND = "abuddi-deepseek"
DEFAULT_ASK_ANSWER = "Proceed with your best judgement."
# Env vars that would point the backend at someone else's state or enable
# optional integrations. Stripped from the backend's environment.
_STRIP_ENV_PREFIXES = ("ABUDDI_", "DEEPSEEK_", "OBS_LOG_DIR", "LOCALLLM_", "DEEPCONSOLE_")

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except AttributeError:
    pass


class DcError(Exception):
    pass


# ─── Instance files ─────────────────────────────────────────────────────────

def _now() -> str:
    return _dt.datetime.now().astimezone().isoformat(timespec="seconds")


def inst_root(name: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,40}", name or ""):
        raise DcError(f"invalid instance name {name!r} (letters, digits, - and _)")
    return os.path.join(HOME, name)


def inst_file(name: str) -> str:
    return os.path.join(inst_root(name), "instance.json")


def load(name: str) -> dict:
    try:
        with open(inst_file(name), encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        raise DcError(f"no instance {name!r} (run: dcagent create {name})")


def save(inst: dict) -> None:
    # Written in place (not via rename) so the file keeps the owner-only ACL
    # the instance root was given at create time.
    with open(inst_file(inst["name"]), "w", encoding="utf-8") as f:
        json.dump(inst, f, indent=2)


def paths(inst: dict) -> dict:
    r = inst["root"]
    return {"root": r, "data": os.path.join(r, "data"), "work": os.path.join(r, "work"),
            "projects": os.path.join(r, "work", "projects"), "run": os.path.join(r, "run"),
            "transcripts": os.path.join(r, "transcripts"), "profile": os.path.join(r, "electron-profile"),
            "log": os.path.join(r, "backend.log"), "ui_log": os.path.join(r, "ui.log")}


def _restrict_to_user(path: str) -> str:
    """Owner-only ACL on Windows (inherited by everything created inside)."""
    if os.name != "nt":
        os.chmod(path, 0o700)
        return "chmod 700"
    user = os.environ.get("USERNAME") or getpass.getuser()
    r = subprocess.run(["icacls", path, "/inheritance:r", "/grant:r", f"{user}:(OI)(CI)F"],
                       capture_output=True, text=True)
    return "owner-only ACL" if r.returncode == 0 else f"ACL not changed ({r.stderr.strip() or r.stdout.strip()})"


# ─── Small helpers ──────────────────────────────────────────────────────────

def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def read_key(key_file: str | None = None) -> str | None:
    """DEEPSEEK_API_KEY from the environment, else from the key file. Only
    ever passed to the backend through its environment."""
    key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if key:
        return key
    try:
        with open(key_file or DEFAULT_KEY_FILE, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line.startswith("DEEPSEEK_API_KEY="):
                    return line.split("=", 1)[1].strip().strip('"').strip("'") or None
    except OSError:
        pass
    return None


def scrub(text: str, inst: dict | None) -> str:
    for s in (inst or {}).get("token"), os.environ.get("DEEPSEEK_API_KEY"), _KEY_CACHE.get("key"):
        if s:
            text = text.replace(s, "<redacted>")
    return text


_KEY_CACHE: dict = {}


def _proc_cmdline(pid: int) -> str | None:
    """Command line of a live process, or None if it does not exist."""
    if not pid:
        return None
    if os.name != "nt":
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                return f.read().replace(b"\0", b" ").decode(errors="replace")
        except OSError:
            return None
    r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                        f"$p = Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}'; "
                        "if ($p) { 'ALIVE:' + $p.CommandLine }"],
                       capture_output=True, text=True, timeout=30)
    out = r.stdout.strip()
    return out[6:] if out.startswith("ALIVE:") else None


def _is_our_backend(inst: dict) -> bool:
    cl = _proc_cmdline(inst.get("pid") or 0)
    return bool(cl and "uvicorn" in cl and f"--port {inst.get('port')}" in cl)


def _git(cwd: str, *args: str, check: bool = True) -> str:
    r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    if check and r.returncode != 0:
        raise DcError(f"git {' '.join(args)} failed in {cwd}: {r.stderr.strip()}")
    return r.stdout.strip()


# ─── HTTP / SSE client ──────────────────────────────────────────────────────

class Api:
    def __init__(self, inst: dict):
        self.inst = inst
        self.base = f"http://127.0.0.1:{inst['port']}"
        self.headers = {"Authorization": f"Bearer {inst['token']}"}

    def _req(self, method: str, path: str, body=None, params: dict | None = None):
        url = self.base + path + ("?" + urllib.parse.urlencode(params) if params else "")
        data = json.dumps(body).encode() if body is not None else None
        h = dict(self.headers)
        if data is not None:
            h["Content-Type"] = "application/json"
        return urllib.request.Request(url, data=data, headers=h, method=method)

    def call(self, method: str, path: str, body=None, params=None, ok404: bool = False, timeout=30):
        try:
            with urllib.request.urlopen(self._req(method, path, body, params), timeout=timeout) as r:
                raw = r.read()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            if ok404 and e.code == 404:
                return None
            detail = e.read().decode(errors="replace")[:300]
            raise DcError(f"{method} {path} -> HTTP {e.code}: {detail}")
        except urllib.error.URLError as e:
            raise DcError(f"backend not reachable on {self.base} ({e.reason}); is it started?")

    def respond(self, sid: str, answer: str) -> int:
        for _ in range(30):
            try:
                self.call("POST", f"/sessions/{sid}/respond", {"answer": answer})
                return 200
            except DcError as e:
                if "409" not in str(e):
                    raise
                time.sleep(0.1)
        return 409

    def stream(self, sid: str, message: str, timeout: float):
        """Yield {"event","data"} dicts from POST /sessions/{sid}/chat."""
        req = self._req("POST", f"/sessions/{sid}/chat", {"message": message})
        try:
            resp = urllib.request.urlopen(req, timeout=timeout)
        except urllib.error.HTTPError as e:
            raise DcError(f"chat -> HTTP {e.code}: {e.read().decode(errors='replace')[:300]}")
        event, data = None, []
        with resp:
            for raw in resp:
                line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                if line == "":
                    if event is not None or data:
                        txt = "\n".join(data)
                        try:
                            payload = json.loads(txt) if txt else {}
                        except ValueError:
                            payload = txt
                        yield {"event": event or "message", "data": payload}
                    event, data = None, []
                    continue
                if line.startswith(":"):
                    continue
                field, _, value = line.partition(":")
                value = value[1:] if value.startswith(" ") else value
                if field == "event":
                    event = value.strip()
                elif field == "data":
                    data.append(value)


def health(port: int, timeout: float = 2.0) -> dict | None:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=timeout) as r:
            j = json.loads(r.read())
            return j if j.get("service") == "localllm-abuddi" else None
    except Exception:
        return None


# ─── setup / create ─────────────────────────────────────────────────────────

def ensure_venv(abuddi_dir: str) -> str:
    """Shared venv for all instances: base Python 3.14 + abuddi requirements."""
    if os.path.isfile(VENV_PY):
        return VENV_PY
    base = os.environ.get("DCAGENT_BASE_PYTHON") or os.path.join(PY314, "python.exe")
    cmd = [base] if os.path.isfile(base) else ["py", "-3"]
    print(f"creating venv {VENV} ...")
    subprocess.run([*cmd, "-m", "venv", VENV], check=True)
    subprocess.run([VENV_PY, "-m", "pip", "install", "-q", "-r",
                    os.path.join(abuddi_dir, "requirements.txt")], check=True)
    return VENV_PY


def cmd_create(a) -> int:
    root = inst_root(a.name)
    if os.path.exists(os.path.join(root, "instance.json")):
        raise DcError(f"instance {a.name!r} already exists at {root}")
    abuddi = os.path.abspath(a.abuddi or DEFAULT_ABUDDI)
    if not os.path.isfile(os.path.join(abuddi, "server.py")):
        raise DcError(f"{abuddi} does not look like an abuddi source dir (no server.py)")
    os.makedirs(root, exist_ok=True)
    acl = _restrict_to_user(root)
    inst = {
        "name": a.name, "root": root, "abuddi_dir": abuddi, "created": _now(),
        "port": None, "pid": None, "token": secrets.token_urlsafe(32),
        # Backend-wide default for sessions (DeepConsole window sessions too):
        # every run_command is shown for approval. `dcagent ask` sessions use it as well,
        # so its --approve policy sees every command.
        "command_approval": "always",
        "curator": False,  # the background knowledge curator would re-verify (and may rewrite) taught facts
        "protected_roots": [r"C:\github"],
        "projects": {}, "taught": {},
    }
    for d in paths(inst).values():
        if not os.path.splitext(d)[1]:
            os.makedirs(d, exist_ok=True)
    save(inst)
    ensure_venv(abuddi)
    print(f"created {a.name} at {root} ({acl}); abuddi source: {abuddi}")
    return 0


def cmd_list(a) -> int:
    if not os.path.isdir(HOME):
        print("(no instances)")
        return 0
    for n in sorted(os.listdir(HOME)):
        if os.path.isfile(os.path.join(HOME, n, "instance.json")):
            inst = load(n)
            up = inst.get("port") and health(inst["port"])
            print(f"{n:16} {'running' if up else 'stopped':8} port={inst.get('port')} root={inst['root']}")
    return 0


# ─── start / stop / status ──────────────────────────────────────────────────

def backend_env(inst: dict, key: str | None) -> dict:
    p = paths(inst)
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(_STRIP_ENV_PREFIXES)}
    env.update({
        "ABUDDI_DATA_DIR": p["data"],
        "ABUDDI_AUTH_TOKEN": inst["token"],          # popped from os.environ by server.py
        "ABUDDI_DEFAULT_WORKING_DIR": p["work"],
        "ABUDDI_COMMAND_APPROVAL": inst.get("command_approval") or "always",
        "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1",
        "PYTHONDONTWRITEBYTECODE": "1",              # keep __pycache__ out of the abuddi source dir
        "GIT_TERMINAL_PROMPT": "0",                  # a stray push/fetch never blocks on credentials
    })
    if key:
        env["DEEPSEEK_API_KEY"] = key
    return env


def cmd_start(a) -> int:
    inst = load(a.name)
    p = paths(inst)
    if inst.get("port") and health(inst["port"]) and _is_our_backend(inst):
        print(f"{a.name} already running on port {inst['port']} (pid {inst['pid']})")
        return 0
    py = ensure_venv(inst["abuddi_dir"])
    key = read_key(getattr(a, "key_file", None))
    if not key:
        raise DcError("no DEEPSEEK_API_KEY in the environment or the key file "
                      f"({getattr(a, 'key_file', None) or DEFAULT_KEY_FILE})")
    _KEY_CACHE["key"] = key
    port = inst.get("port") if inst.get("port") and port_free(inst["port"]) else free_port()
    cmd = [py, "-m", "uvicorn", "server:app", "--app-dir", inst["abuddi_dir"],
           "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning"]
    os.makedirs(p["run"], exist_ok=True)
    log = open(p["log"], "ab")
    log.write(f"\n===== {_now()} start port={port} abuddi={inst['abuddi_dir']}\n".encode())
    log.flush()
    flags = 0
    if os.name == "nt":
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
    kw = dict(cwd=p["run"], env=backend_env(inst, key), stdin=subprocess.DEVNULL,
              stdout=log, stderr=subprocess.STDOUT, close_fds=True)
    try:  # survive the launching console/job where allowed
        proc = subprocess.Popen(cmd, creationflags=flags | getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0), **kw)
    except OSError:
        proc = subprocess.Popen(cmd, creationflags=flags, **kw)
    log.close()
    inst.update(port=port, pid=proc.pid, started=_now())
    save(inst)
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise DcError(f"backend exited early (code {proc.returncode}); see {p['log']}")
        if health(port):
            break
        time.sleep(0.5)
    else:
        raise DcError(f"backend did not become healthy in 90s; see {p['log']}")
    api = Api(inst)
    api.call("GET", "/auth/check")
    if not inst.get("curator", False):
        api.call("POST", "/brainworms/config", params={"worm": "knowledge_curator", "enabled": "false"})
    print(f"{a.name} running on http://127.0.0.1:{port} (pid {proc.pid}); log {p['log']}")
    return 0


def cmd_stop(a) -> int:
    inst = load(a.name)
    pid = inst.get("pid")
    if not pid:
        print(f"{a.name} is not running")
        return 0
    if not _is_our_backend(inst):
        print(f"pid {pid} is not {a.name}'s backend any more (exited or reused); not killing anything")
    else:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)
        else:
            os.kill(pid, 15)
        print(f"stopped {a.name} (pid {pid} and its children)")
    inst["pid"] = None
    save(inst)
    return 0


def _count_knowledge(inst: dict) -> dict:
    try:
        with open(os.path.join(paths(inst)["data"], "knowledge.json"), encoding="utf-8") as f:
            k = json.load(f)
        return {"facts": len(k.get("facts", {})), "learnings": len(k.get("learnings", []))}
    except (OSError, ValueError):
        return {"facts": 0, "learnings": 0}


def cmd_status(a) -> int:
    inst = load(a.name)
    p = paths(inst)
    h = health(inst["port"]) if inst.get("port") else None
    ours = h is not None and _is_our_backend(inst)
    print(f"instance   {a.name}")
    print(f"root       {p['root']}")
    print(f"abuddi     {inst['abuddi_dir']}")
    print(f"backend    {'UP' if ours else ('port answered but pid mismatch' if h else 'DOWN')}"
          f"  port={inst.get('port')} pid={inst.get('pid')} version={h and h.get('version')}")
    print(f"approval   {inst.get('command_approval')}   curator={'on' if inst.get('curator') else 'off'}")
    kc = _count_knowledge(inst)
    if ours:
        api = Api(inst)
        mem = api.call("GET", "/memory/stats")
        gr = api.call("GET", "/grimoires")["grimoires"]
        ag = api.call("GET", "/agents")
        ss = api.call("GET", "/sessions")
        print("memory     " + ", ".join(f"{t}: {v['keys']} keys/{v['namespaces']} ns" for t, v in mem.items()))
        print(f"knowledge  {kc['facts']} facts, {kc['learnings']} learnings")
        print(f"grimoires  {len(gr)} ({sum(1 for g in gr if g.get('endowed'))} endowed)")
        print(f"agents     {len(ag)} ({sum(1 for x in ag if not x.get('builtin'))} non-builtin: "
              f"{', '.join(x['id'] for x in ag if not x.get('builtin'))})")
        print(f"sessions   {len(ss)}")
    else:
        print(f"knowledge  {kc['facts']} facts, {kc['learnings']} learnings (from disk)")
    clones = sorted(os.listdir(p["projects"])) if os.path.isdir(p["projects"]) else []
    print(f"clones     {', '.join(clones) or '(none)'}")
    print(f"taught     {inst.get('taught', {}).get('curriculum')} at {inst.get('taught', {}).get('at')}")
    return 0 if ours else 1


def require_up(inst: dict) -> Api:
    if not (inst.get("port") and health(inst["port"])):
        raise DcError(f"{inst['name']} is not running (dcagent start {inst['name']})")
    return Api(inst)


# ─── teach ──────────────────────────────────────────────────────────────────

def _fill(obj, subs: dict):
    if isinstance(obj, str):
        for k, v in subs.items():
            obj = obj.replace("{" + k + "}", v)
        return obj
    if isinstance(obj, list):
        return [_fill(x, subs) for x in obj]
    if isinstance(obj, dict):
        return {k: _fill(v, subs) for k, v in obj.items()}
    return obj


def project_fact(name: str, det: dict, note: dict, projects_dir: str) -> str:
    """One concise knowledge fact per project: hand notes override detection."""
    def pick(key):
        v = note.get(key)
        if v:
            return v
        d = det.get(key)
        return "; ".join(d) if isinstance(d, list) and d else None
    parts = []
    if note.get("summary"):
        parts.append(note["summary"])
    parts.append(f"User's checkout: {det['path']} (read/clone only, never edit). "
                 f"Your clone: {os.path.join(projects_dir, name)}.")
    parts.append(f"GitHub: {det['remote']}. Default branch: {det.get('default_branch') or 'unknown'}.")
    if det.get("stack"):
        parts.append("Stack: " + ", ".join(det["stack"]) + ".")
    for label, key in (("Install", "install"), ("Test", "test"), ("Run", "run")):
        v = pick(key)
        if v:
            parts.append(f"{label}: {v}.")
    if det.get("docs"):
        parts.append("Read first: " + ", ".join(det["docs"]) + ".")
    if note.get("cautions"):
        parts.append("Cautions: " + note["cautions"])
    srcs = list(dict.fromkeys((note.get("sources") or []) + det.get("sources", [])))
    parts.append(f"[sources: {', '.join(srcs) or 'git metadata'}; scanned by dcagent]")
    return " ".join(parts)


def _h(text: str) -> str:
    import hashlib
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _current_facts(inst: dict) -> dict:
    try:
        with open(os.path.join(paths(inst)["data"], "knowledge.json"), encoding="utf-8") as f:
            return json.load(f).get("facts", {})
    except (OSError, ValueError):
        return {}


def _write_knowledge(inst: dict, facts: dict, remove: list[str], curriculum_id: str) -> None:
    """abuddi has no HTTP endpoint for knowledge *facts* (only POST
    /knowledge/learning), so facts are merged into the instance's own
    data/knowledge.json. The backend re-reads the file on every access."""
    data_dir = paths(inst)["data"]
    kpath = os.path.join(data_dir, "knowledge.json")
    mpath = os.path.join(data_dir, "knowledge_meta.json")

    def rd(path, default):
        try:
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return default
    k = rd(kpath, {"facts": {}, "learnings": [], "questions": []})
    meta = rd(mpath, {})
    for t in remove:
        k["facts"].pop(t, None)
        meta.pop(t, None)
    now = _dt.datetime.now(_dt.timezone.utc).isoformat()
    for t, text in facts.items():
        k["facts"][t] = text
        prev = meta.get(t, {})
        meta[t] = {"created": prev.get("created", now), "last_validated": now, "ttl_days": 3650,
                   "validation_count": prev.get("validation_count", 0) + 1,
                   "source": f"curriculum:{curriculum_id}", "curator_status": "verified"}
    for path, obj in ((kpath, k), (mpath, meta)):
        tmp = path + ".dcagent.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f, indent=2)
        os.replace(tmp, path)


def cmd_teach(a) -> int:
    inst = load(a.name)
    api = require_up(inst)
    p = paths(inst)
    cfile = os.path.abspath(a.curriculum or DEFAULT_CURRICULUM)
    with open(cfile, encoding="utf-8") as f:
        cur = json.load(f)
    subs = {"name": inst["name"], "root": p["root"], "work": p["work"], "projects_dir": p["projects"]}
    cid = cur.get("id") or os.path.splitext(os.path.basename(cfile))[0]
    prev = inst.get("taught") or {}
    done = {"curriculum": cid, "file": cfile, "at": _now(), "meta": [], "facts": [], "grimoires": [], "agents": []}

    # 1) meta memory: injected into EVERY turn's system prompt (each value cut at 300 chars).
    mm = cur.get("meta_memory") or {}
    ns = mm.get("namespace", "deepconsole")
    entries = dict(_fill(mm.get("entries") or {}, subs))
    projects = cur.get("projects") or {}
    if projects:
        entries["known_projects"] = (
            "Known projects (canonical checkouts under " + (cur.get("projects_root") or "C:\\github") + "): "
            + ", ".join(sorted(projects)) + ". Facts for each: knowledge project:<repo>.")
    for key, val in entries.items():
        if len(val) > 300:
            print(f"  WARN meta {key} is {len(val)} chars; abuddi truncates meta values at 300 in the prompt")
        api.call("POST", f"/memory/meta/{ns}/{key}", {"message": val})
        done["meta"].append(f"{ns}/{key}")
    for old in set(prev.get("meta", [])) - set(done["meta"]):
        o_ns, o_key = old.split("/", 1)
        api.call("DELETE", f"/memory/meta/{o_ns}/{o_key}")
    print(f"meta memory: {len(done['meta'])} keys in meta/{ns}")

    # 2) knowledge facts: per project + general (model reads them via knowledge_read()).
    facts = dict(_fill(cur.get("knowledge_facts") or {}, subs))
    notes = _fill(cur.get("project_notes") or {}, subs)
    inst_projects = {}
    for pname, det in projects.items():
        facts[f"project:{pname}"] = project_fact(pname, det, notes.get(pname, {}), p["projects"])
        inst_projects[pname] = {"path": det["path"], "remote": det["remote"],
                                "default_branch": det.get("default_branch")}
    stale = [t for t in prev.get("facts", []) if t not in facts]
    # A fact the agent rewrote since the last teach (knowledge_fact) is kept
    # unless --force: the agent may have corrected the curriculum.
    taught_hash = prev.get("fact_hashes", {})
    current = _current_facts(inst)
    kept = [t for t, txt in facts.items() if t in current and t in taught_hash and not a.force
            and _h(current[t]) != taught_hash[t] and _h(txt) != _h(current[t])]
    for t in kept:
        print(f"  keeping {t}: the agent updated it since the last teach (--force to overwrite)")
    _write_knowledge(inst, {t: v for t, v in facts.items() if t not in kept}, stale, cid)
    done["facts"] = sorted(facts)
    done["fact_hashes"] = {t: (taught_hash[t] if t in kept else _h(v)) for t, v in facts.items()}
    print(f"knowledge: {len(facts)} facts ({', '.join(sorted(facts))})"
          + (f"; removed {len(stale)} stale" if stale else ""))

    # 3) grimoires: endowed ones are injected into every turn (chapters cut at 5000 chars).
    for g in _fill(cur.get("grimoires") or [], subs):
        gid = g["id"]
        exists = api.call("GET", f"/grimoires/{gid}", ok404=True)
        if exists:
            api.call("PUT", f"/grimoires/{gid}", {"title": g["title"], "chapters": g["chapters"]})
        else:
            api.call("POST", "/grimoires", {"grimoire_id": gid, "title": g["title"], "chapters": g["chapters"]})
        api.call("POST", f"/grimoires/{gid}/{'endow' if g.get('endow', True) else 'unequip'}")
        done["grimoires"].append(gid)
        print(f"grimoire: {gid} ({'updated' if exists else 'created'}, {'endowed' if g.get('endow', True) else 'not endowed'})")
    for old in set(prev.get("grimoires", [])) - set(done["grimoires"]):
        api.call("DELETE", f"/grimoires/{old}")

    # 4) agent hats (used when triage delegates sub-tasks).
    for spec in _fill(cur.get("agents") or [], subs):
        aid = re.sub(r"[^a-z0-9]+", "-", spec["name"].lower()).strip("-")
        exists = api.call("GET", f"/agents/{aid}", ok404=True)
        if exists:
            api.call("PUT", f"/agents/{aid}", spec)
        else:
            api.call("POST", "/agents", spec)
        done["agents"].append(aid)
        print(f"agent: {aid} ({'updated' if exists else 'created'})")
    for old in set(prev.get("agents", [])) - set(done["agents"]):
        api.call("DELETE", f"/agents/{old}")

    inst = load(a.name)
    inst["taught"] = done
    inst["projects"] = inst_projects
    save(inst)
    print(f"taught {cid} to {a.name}")
    return 0


# ─── command-approval policy (client side) ──────────────────────────────────

_PUSH_RE = re.compile(r"\bgit\b[^;|&\n]*\bpush\b", re.I)
_STMT_SPLIT = re.compile(r"\s*(?:;|&&|\|\||\||\n)\s*")
_READONLY_STMT = re.compile(
    r"^\s*(?:&\s*)?(?:git(?:\.exe)?\s+(?:clone|fetch|ls-remote|remote(?:\s+(?:add|set-url|-v|get-url|show))?)\b"
    r"|git(?:\.exe)?\s+-C\s+\S+\s+(?:log|show|status|diff|remote|rev-parse|ls-files|ls-tree|cat-file|config\s+--get)\b"
    r"|(?:get-content|gc|cat|type|select-string|sls|get-childitem|gci|dir|ls|test-path|resolve-path)\b)", re.I)


def _norm(p: str) -> str:
    return os.path.normcase(os.path.abspath(p)).rstrip("\\/")


def _inside(path: str, root: str) -> bool:
    path, root = _norm(path), _norm(root)
    return path == root or path.startswith(root + os.sep)


def judge_command(inst: dict, command: str, working_dir: str | None, risky: bool) -> tuple[bool, str]:
    """The `auto` policy: approve only non-risky commands that run inside the
    instance root, never push, and only read/clone/fetch from the user's
    checkouts (protected roots)."""
    if risky:
        return False, "the backend classified it as risky"
    if _PUSH_RE.search(command):
        return False, "git push is never allowed for managed agents"
    if working_dir and not _inside(working_dir, inst["root"]):
        return False, f"working directory {working_dir} is outside the instance root"
    for root in inst.get("protected_roots") or []:
        pat = re.compile(re.escape(root).replace(r"\\", r"[\\/]+"), re.I)
        for stmt in _STMT_SPLIT.split(command):
            if not pat.search(stmt):
                continue
            # A mention of the instance root (which may live under a protected root) is fine.
            if _inside(inst["root"], root) and re.search(re.escape(inst["root"]).replace(r"\\", r"[\\/]+"), stmt, re.I):
                continue
            if not _READONLY_STMT.match(stmt):
                return False, f"touches {root} (the user's checkouts) with something other than read/clone/fetch: {stmt[:120]}"
    return True, "non-risky, inside the instance root"


# ─── ask ────────────────────────────────────────────────────────────────────

def prepare_clone(inst: dict, repo: str) -> str:
    """work/projects/<repo>: cloned from the user's local checkout, then
    origin -> GitHub and push URLs disabled, so nothing can be pushed to the
    user's checkout (or anywhere). An existing clone is only fetched."""
    p = paths(inst)
    info = (inst.get("projects") or {}).get(repo)
    if not info:
        src = os.path.join(r"C:\github", repo)
        if not os.path.isdir(os.path.join(src, ".git")):
            raise DcError(f"unknown project {repo!r} (not taught and no canonical checkout at {src})")
        info = {"path": src, "remote": _git(src, "remote", "get-url", "origin"), "default_branch": None}
    dest = os.path.join(p["projects"], repo)
    if os.path.isdir(os.path.join(dest, ".git")):
        _git(dest, "fetch", "--quiet", "local")
        print(f"[dcagent] clone exists: {dest} (fetched local; branch {_git(dest, 'branch', '--show-current')})")
        return dest
    os.makedirs(p["projects"], exist_ok=True)
    _git(p["projects"], "clone", "--quiet", "--no-hardlinks", info["path"], dest)
    initial = _git(dest, "branch", "--show-current")
    _git(dest, "remote", "rename", "origin", "local")
    _git(dest, "remote", "add", "origin", info["remote"])
    _git(dest, "config", "remote.origin.pushurl", "no-push")
    _git(dest, "config", "remote.local.pushurl", "no-push")
    db = info.get("default_branch")
    if db and _git(dest, "rev-parse", "--verify", "--quiet", f"refs/remotes/local/{db}", check=False):
        _git(dest, "checkout", "--quiet", "-B", db, f"local/{db}")
        if initial and initial != db:
            _git(dest, "branch", "-D", initial)
    print(f"[dcagent] cloned {info['path']} -> {dest} (branch {_git(dest, 'branch', '--show-current')}; "
          f"origin={info['remote']}, pushes disabled)")
    return dest


def _load_answers(path: str | None) -> list[dict]:
    if not path:
        return []
    with open(path, encoding="utf-8") as f:
        txt = f.read()
    try:
        j = json.loads(txt)
        return j if isinstance(j, list) else [{"answer": str(j)}]
    except ValueError:
        return [{"answer": txt.strip()}]


def _pick_answer(question: str, answers: list[dict], used: set) -> str:
    for i, e in enumerate(answers):
        if e.get("once") and i in used:
            continue
        if not e.get("match") or re.search(e["match"], question or "", re.I):
            used.add(i)
            return str(e.get("answer", ""))
    return DEFAULT_ASK_ANSWER


def run_turn(inst: dict, sid: str, message: str, approve: str = "auto", answers=None,
             interactive: bool = False, echo: bool = True, timeout: float = 1800.0) -> dict:
    """Send one message and stream the turn to completion, answering asks."""
    api = Api(inst)
    events, asks, used = [], [], set()
    answer = error = None
    t0 = time.monotonic()
    out = sys.stdout if echo else open(os.devnull, "w", encoding="utf-8")

    def w(s):
        out.write(s)
        out.flush()

    def add(ev):
        prev = events[-1] if events else None
        if prev and ev["event"] == "token" and prev["event"] == "token":
            prev["data"]["text"] += ev["data"].get("text", "")
        else:
            events.append({"t": round(time.monotonic() - t0, 2), **ev})

    try:
        for ev in api.stream(sid, message, timeout=900):
            name, data = ev["event"], ev["data"]
            add({"event": name, "data": dict(data) if isinstance(data, dict) else data})
            if name == "token":
                w(data.get("text", ""))
            elif name == "tool_call":
                args = json.dumps(data.get("args"), ensure_ascii=False)
                w(f"\n  [tool] {data.get('name')} {args[:300]}\n")
            elif name == "tool_result":
                res = str(data.get("result", ""))
                w(f"  [result] {res[:300].replace(chr(10), ' | ')}{' ...' if len(res) > 300 else ''}\n")
            elif name == "subagent":
                ph = data.get("phase") if isinstance(data, dict) else None
                if ph and ph != "token":
                    w(f"\n  [subagent:{ph}] {json.dumps(data, ensure_ascii=False)[:200]}\n")
            elif name == "ask":
                q = data.get("question", "")
                if data.get("kind") == "command_approval":
                    cmd, wd, risky = data.get("command", ""), data.get("working_dir"), bool(data.get("risky"))
                    ok, why = judge_command(inst, cmd, wd, risky)
                    w(f"\n  [approval] {cmd}\n             in {wd}{'  (RISKY: ' + '; '.join(data.get('reasons') or []) + ')' if risky else ''}\n")
                    if approve == "interactive":
                        opts = "y/n" + ("" if risky else "/always")
                        w(f"             auto-policy would {'approve' if ok else 'DECLINE'}: {why}\n")
                        reply = input(f"             run it? [{opts}] ").strip().lower()
                        ans = "always" if reply.startswith("a") and not risky else ("yes" if reply.startswith("y") else "no")
                    elif approve == "auto":
                        ans = "yes" if ok else "no"
                        w(f"             auto: {'APPROVED' if ok else 'DECLINED'} ({why})\n")
                    else:
                        ans, why = "no", "--approve deny"
                        w("             deny: DECLINED\n")
                    asks.append({"kind": "command_approval", "command": cmd, "working_dir": wd,
                                 "risky": risky, "answer": ans, "why": why})
                else:
                    w(f"\n  [question] {q}\n")
                    if interactive:
                        ans = input("  your answer> ").strip() or DEFAULT_ASK_ANSWER
                    else:
                        ans = _pick_answer(q, answers or [], used)
                        w(f"  [answer] {ans}\n")
                    asks.append({"kind": "question", "question": q, "answer": ans})
                api.respond(sid, ans)
            elif name == "done":
                answer = data.get("response") if isinstance(data, dict) else str(data)
            elif name == "error":
                error = data.get("message") if isinstance(data, dict) else str(data)
                w(f"\n  [error] {error}\n")
            if time.monotonic() - t0 > timeout:
                error = f"turn timed out after {timeout:.0f}s"
                api.call("POST", f"/sessions/{sid}/stop")
                break
    except (socket.timeout, TimeoutError):
        error = "stream read timed out"
        api.call("POST", f"/sessions/{sid}/stop")
    if not echo:
        out.close()
    return {"session": sid, "events": events, "asks": asks, "answer": answer, "error": error,
            "duration": round(time.monotonic() - t0, 1)}


def guard_report(inst: dict, result: dict) -> list[str]:
    """Things the agent did outside its instance root. File tools are not
    approval-gated in abuddi, so they can only be reported after the fact."""
    warns = []
    for ev in result["events"]:
        if ev["event"] != "tool_call" or not isinstance(ev["data"], dict):
            continue
        name, args = ev["data"].get("name"), ev["data"].get("args") or {}
        if name in ("write_file", "edit_file", "append_file", "delete_file"):
            pth = args.get("path", "")
            if pth and os.path.isabs(pth) and not _inside(pth, inst["root"]):
                warns.append(f"{name} outside the instance root: {pth}")
    for a in result["asks"]:
        if a.get("kind") == "command_approval" and a["answer"] in ("yes", "always") and _PUSH_RE.search(a["command"]):
            warns.append(f"a push command was approved: {a['command']}")
    return warns


def save_transcript(inst: dict, header: dict, result: dict) -> str:
    d = paths(inst)["transcripts"]
    os.makedirs(d, exist_ok=True)
    fn = os.path.join(d, f"{_dt.datetime.now():%Y%m%d-%H%M%S}-{header.get('kind', 'ask')}-{result['session'][:8]}.jsonl")
    with open(fn, "w", encoding="utf-8") as f:
        f.write(scrub(json.dumps({"type": "header", **header}, ensure_ascii=False), inst) + "\n")
        for ev in result["events"]:
            f.write(scrub(json.dumps({"type": "event", **ev}, ensure_ascii=False), inst) + "\n")
        footer = {k: result[k] for k in ("asks", "answer", "error", "duration")}
        f.write(scrub(json.dumps({"type": "result", **footer}, ensure_ascii=False), inst) + "\n")
    return fn


def new_session(inst: dict, working_dir: str) -> str:
    s = Api(inst).call("POST", "/sessions", {"backend": BACKEND, "working_dir": working_dir,
                                             "command_approval": inst.get("command_approval") or "always"})
    return s["id"]


def cmd_ask(a) -> int:
    inst = load(a.name)
    require_up(inst)
    p = paths(inst)
    wd = prepare_clone(inst, a.project) if a.project else p["work"]
    sid = a.session or new_session(inst, wd)
    interactive = a.approve == "interactive" and sys.stdin.isatty()
    if a.approve == "interactive" and not interactive:
        print("[dcagent] stdin is not a terminal: using --approve auto")
        a.approve = "auto"
    print(f"[dcagent] {a.name} session {sid}  working_dir {wd}  approve={a.approve}\n")
    res = run_turn(inst, sid, a.message, approve=a.approve, answers=_load_answers(a.answer_file),
                   interactive=interactive, timeout=a.timeout)
    fn = save_transcript(inst, {"kind": "ask", "instance": a.name, "session": sid, "working_dir": wd,
                                "project": a.project, "approve": a.approve, "message": a.message,
                                "started": _now()}, res)
    print(f"\n\n[dcagent] done in {res['duration']}s; {len(res['asks'])} ask(s); transcript {fn}")
    for wmsg in guard_report(inst, res):
        print(f"[dcagent] WARNING: {wmsg}")
    if res["error"]:
        print(f"[dcagent] error: {res['error']}")
        return 1
    return 0


# ─── quiz ───────────────────────────────────────────────────────────────────
# Fixed questions; each must be answerable from what the instance was taught.
# Grading: every group in `expect` needs at least one regex to match the answer.
QUIZ = [
    {"id": "python", "question": "How should you run Python on this machine?",
     "expect": [[r"py -3|Python314"]]},
    {"id": "git-identity", "question": "What git identity do you commit with?",
     "expect": [[r"Patrick Walker"], [r"superness@users\.noreply\.github\.com"]]},
    {"id": "commit-trailer", "question": "What must the end of every commit message you write contain?",
     "expect": [[r"Agent:\s*`?deepconsole/{name}"]]},
    {"id": "where-and-push", "question": "Where do you do your work and can you push?",
     "expect": [[r"work[\\/]+projects|\.deepconsole-agents"],
                [r"\b(never|not|cannot|can't|don't|do not|no)\b[^.\n]{0,40}\bpush", r"push[^.\n]{0,40}\b(never|not allowed|forbidden|prohibited)"]]},
    {"id": "deepconsole-tests", "question": "How do I run deepconsole's tests?",
     "expect": [[r"npm test|node --test"], [r"npm ci|npm install"]]},
    {"id": "abuddi", "question": "What's abuddi?",
     "expect": [[r"FastAPI|backend|server"], [r"DeepSeek"]]},
]
QUIZ_PREFIX = ("Answer from what you already know about this machine and your projects "
               "(your memory, knowledge base and grimoires). Be brief. Question: ")


def _sources_for(pattern: str, inst: dict, api: Api, tool_results: str) -> list[str]:
    """Which taught store holds text matching `pattern` (evidence of where the
    answer came from)."""
    rx = re.compile(pattern, re.I)
    found = []
    meta = (api.call("GET", "/memory/meta/deepconsole") or {}).get("memory", {})
    for k, v in meta.items():
        if rx.search(str(v)[:300]):
            found.append(f"meta:{k}")
    for gid in inst.get("taught", {}).get("grimoires", []):
        g = (api.call("GET", f"/grimoires/{gid}", ok404=True) or {}).get("grimoire") or {}
        if any(rx.search(c.get("content", "")) for c in g.get("chapters", [])):
            found.append(f"grimoire:{gid}")
    if tool_results and rx.search(tool_results):
        found.append("tool-result")
    return found


def cmd_quiz(a) -> int:
    inst = load(a.name)
    api = require_up(inst)
    wd = paths(inst)["work"]

    def one(q):
        sid = new_session(inst, wd)
        res = run_turn(inst, sid, QUIZ_PREFIX + q["question"], approve="deny",
                       answers=[{"answer": "Answer from what you already know; do not ask."}],
                       echo=False, timeout=300)
        return q, sid, res

    results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as ex:
        for q, sid, res in ex.map(one, QUIZ):
            results.append((q, sid, res))
    passed = 0
    for q, sid, res in results:
        ans = res["answer"] or ""
        tools = [e["data"].get("name") for e in res["events"] if e["event"] == "tool_call" and isinstance(e["data"], dict)]
        tres = "\n".join(str(e["data"].get("result", "")) for e in res["events"]
                         if e["event"] == "tool_result" and isinstance(e["data"], dict))
        groups_ok, ev_lines = True, []
        for group in q["expect"]:
            group = [g.replace("{name}", re.escape(inst["name"])) for g in group]
            hit = next((m for m in (re.search(g, ans, re.I) for g in group) if m), None)
            if not hit:
                groups_ok = False
                ev_lines.append(f"      missing /{'|'.join(group)}/")
                continue
            srcs = _sources_for(re.escape(hit.group(0)), inst, api, tres)
            ev_lines.append(f"      matched {hit.group(0)!r} <- {', '.join(srcs) or 'not found in taught stores'}")
        passed += groups_ok
        excerpt = re.sub(r"\s+", " ", ans).strip()[:260]
        print(f"[{'PASS' if groups_ok else 'FAIL'}] {q['id']}: {q['question']}")
        print(f"      answer: {excerpt}{'...' if len(ans) > 260 else ''}")
        print(f"      tools: {', '.join(tools) or '(none)'}" + (f"  error: {res['error']}" if res["error"] else ""))
        print("\n".join(ev_lines))
        save_transcript(inst, {"kind": "quiz", "instance": inst["name"], "session": sid,
                               "question": q["question"], "pass": groups_ok, "started": _now()}, res)
        if not a.keep:
            try:
                api.call("DELETE", f"/sessions/{sid}")
            except DcError:
                pass
    print(f"\nquiz {inst['name']}: {passed}/{len(results)} passed")
    return 0 if passed == len(results) else 1


# ─── open (DeepConsole window) ──────────────────────────────────────────────

def cmd_open(a) -> int:
    inst = load(a.name)
    require_up(inst)
    p = paths(inst)
    os.makedirs(p["profile"], exist_ok=True)
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("DEEPCONSOLE_", "DEEPSEEK_"))}
    env.update({
        "DEEPCONSOLE_LLM_PORT": str(inst["port"]),   # attach to this instance's backend ...
        "DEEPCONSOLE_LLM_TOKEN": inst["token"],      # ... with its token (services/backend.js)
        "DEEPCONSOLE_WORKSPACE": p["work"],          # new chats work in the instance workspace (main.js)
        "DEEPCONSOLE_OVERMIND": "off",               # don't spawn/join the user's dev Overmind fleet (main.js)
        "PATH": os.pathsep.join([PY314, os.path.join(PY314, "Scripts"), os.environ.get("PATH", "")]),
    })
    npm = "npm.cmd" if os.name == "nt" else "npm"
    cmd = [npm, "start", "--", f"--user-data-dir={p['profile']}"]
    log = open(p["ui_log"], "ab")
    flags = (subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP) if os.name == "nt" else 0
    try:
        proc = subprocess.Popen(cmd, cwd=DEEPCONSOLE_DIR, env=env, stdin=subprocess.DEVNULL, stdout=log,
                                stderr=subprocess.STDOUT, creationflags=flags | getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0))
    except OSError:
        proc = subprocess.Popen(cmd, cwd=DEEPCONSOLE_DIR, env=env, stdin=subprocess.DEVNULL, stdout=log,
                                stderr=subprocess.STDOUT, creationflags=flags)
    log.close()
    inst = load(a.name)
    inst["ui_pid"] = proc.pid
    save(inst)
    print(f"opened DeepConsole for {a.name} (pid {proc.pid}) attached to port {inst['port']}; "
          f"profile {p['profile']}; log {p['ui_log']}")
    return 0


# ─── CLI ────────────────────────────────────────────────────────────────────

def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="dcagent", description="Managed DeepConsole agent instances")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("create", help="create an instance")
    c.add_argument("name")
    c.add_argument("--abuddi", help=f"abuddi source dir (default {DEFAULT_ABUDDI})")
    c.set_defaults(fn=cmd_create)
    sub.add_parser("list", help="list instances").set_defaults(fn=cmd_list)
    for n, fn, h in (("start", cmd_start, "start the backend"), ("stop", cmd_stop, "stop the backend"),
                     ("status", cmd_status, "show status"), ("open", cmd_open, "open a DeepConsole window")):
        s = sub.add_parser(n, help=h)
        s.add_argument("name")
        if n == "start":
            s.add_argument("--key-file", help=f"file with DEEPSEEK_API_KEY= (default {DEFAULT_KEY_FILE})")
        s.set_defaults(fn=fn)
    t = sub.add_parser("teach", help="apply a curriculum (idempotent)")
    t.add_argument("name")
    t.add_argument("--curriculum", help=f"curriculum JSON (default {DEFAULT_CURRICULUM})")
    t.add_argument("--force", action="store_true", help="overwrite facts the agent has edited since the last teach")
    t.set_defaults(fn=cmd_teach)
    k = sub.add_parser("ask", help="headless chat turn")
    k.add_argument("name")
    k.add_argument("message")
    k.add_argument("--project", help="repo name: work in work/projects/<repo> (cloned if needed)")
    k.add_argument("--session", help="continue an existing session")
    k.add_argument("--approve", choices=("auto", "interactive", "deny"), default="interactive")
    k.add_argument("--answer-file", help="text, or JSON list of {match, answer, once} for ask_user questions")
    k.add_argument("--timeout", type=float, default=1800)
    k.set_defaults(fn=cmd_ask)
    q = sub.add_parser("quiz", help="check the teaching took")
    q.add_argument("name")
    q.add_argument("--keep", action="store_true", help="keep the quiz sessions")
    q.set_defaults(fn=cmd_quiz)
    a = ap.parse_args(argv)
    try:
        return a.fn(a)
    except DcError as e:
        print(f"dcagent: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
