"""Scan a folder of git checkouts (default C:\\github) and write the per-project
section of a DeepConsole agent curriculum.

One entry per *canonical* repository: a directory whose `.git` is a real
directory (not a worktree's `.git` file) and whose `origin` is a GitHub URL.
Worktrees and local clones (origin is a local path) are skipped and listed
under `skipped` with the reason. Directories that are not git repos are listed
too, so nothing is silently dropped.

Facts are detected from files only (package.json scripts, requirements*.txt,
pyproject.toml, pytest.ini, tests/ folders, CLAUDE.md / README.md presence).
Hand-written notes in the curriculum's `project_notes` override and extend
the detected facts at teach time; this script never touches them. Nothing is
read from .env or other secret files, and no file content beyond a few
structural fields is copied.

Usage:
    py -3 managed/scan_projects.py [--root C:\\github] [--write managed/curricula/github-projects.json]
Without --write the section is printed as JSON.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_ROOT = r"C:\github"
DEFAULT_CURRICULUM = os.path.join(HERE, "curricula", "github-projects.json")
_GITHUB_RE = re.compile(r"^(?:https://github\.com/|git@github\.com:)([^/]+)/([^/]+?)(?:\.git)?/?$")


def _git(path: str, *args: str) -> str | None:
    try:
        r = subprocess.run(["git", "-C", path, *args], capture_output=True, text=True,
                           timeout=20, encoding="utf-8", errors="replace")
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout.strip() if r.returncode == 0 else None


def github_url(remote: str | None) -> str | None:
    """Normalise a GitHub remote to https://github.com/<owner>/<repo>, else None."""
    m = _GITHUB_RE.match((remote or "").strip())
    return f"https://github.com/{m.group(1)}/{m.group(2)}" if m else None


def _read_json(path: str) -> dict | None:
    try:
        with open(path, encoding="utf-8-sig") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _has_tests(dirpath: str) -> bool:
    if not os.path.isdir(dirpath):
        return False
    for name in os.listdir(dirpath):
        if re.match(r"^test_.*\.py$|.*_test\.py$|.*\.test\.(js|mjs|cjs|ts)$", name):
            return True
    return False


def detect(path: str) -> dict:
    """File-based facts for one checkout. Every field records its source."""
    info: dict = {"stack": [], "install": [], "test": [], "run": [], "docs": [], "sources": []}

    def src(name: str) -> None:
        if name not in info["sources"]:
            info["sources"].append(name)

    for doc in ("CLAUDE.md", "README.md"):
        if os.path.isfile(os.path.join(path, doc)):
            info["docs"].append(doc)

    pkg = _read_json(os.path.join(path, "package.json"))
    if pkg is not None:
        src("package.json")
        deps = {**(pkg.get("dependencies") or {}), **(pkg.get("devDependencies") or {})}
        info["stack"].append("Electron (Node.js)" if "electron" in deps else "Node.js")
        lock = os.path.isfile(os.path.join(path, "package-lock.json"))
        info["install"].append("npm ci" if lock else "npm install")
        scripts = pkg.get("scripts") or {}
        if "test" in scripts and "no test specified" not in scripts["test"]:
            info["test"].append(f"npm test ({scripts['test']})")
        if "start" in scripts:
            info["run"].append(f"npm start ({scripts['start']})")

    reqs = [f for f in ("requirements.txt", "requirements-dev.txt") if os.path.isfile(os.path.join(path, f))]
    pyproject = os.path.isfile(os.path.join(path, "pyproject.toml"))
    if reqs or pyproject:
        info["stack"].append("Python")
        for r in reqs:
            src(r)
            info["install"].append(f"py -3 -m pip install -r {r}")
        if pyproject:
            src("pyproject.toml")
    pytest_ini = os.path.isfile(os.path.join(path, "pytest.ini"))
    if pytest_ini:
        src("pytest.ini")
    for tdir in ("tests", "test"):
        full = os.path.join(path, tdir)
        if _has_tests(full):
            src(f"{tdir}/")
            if any(n.endswith(".py") for n in os.listdir(full)):
                info["test"].append(f"py -3 -m pytest {tdir} -q")
    return info


def scan(root: str) -> dict:
    projects: dict = {}
    skipped: dict = {}
    seen_remote: dict = {}
    for name in sorted(os.listdir(root), key=str.lower):
        path = os.path.join(root, name)
        if not os.path.isdir(path) or name.startswith("."):
            continue
        dotgit = os.path.join(path, ".git")
        if not os.path.exists(dotgit):
            skipped[name] = "not a git repository"
            continue
        if not os.path.isdir(dotgit):
            skipped[name] = "git worktree (not the canonical checkout)"
            continue
        remote = github_url(_git(path, "remote", "get-url", "origin"))
        if not remote:
            skipped[name] = "origin is not a GitHub URL (local clone or no remote)"
            continue
        if remote.lower() in seen_remote:
            skipped[name] = f"second checkout of {remote} (canonical: {seen_remote[remote.lower()]})"
            continue
        seen_remote[remote.lower()] = name
        head = _git(path, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
        default_branch = head.split("/", 1)[1] if head and "/" in head else None
        projects[name] = {
            "path": path,
            "remote": remote,
            "default_branch": default_branch,
            **detect(path),
        }
    return {"root": root, "projects": projects, "skipped": skipped}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--root", default=DEFAULT_ROOT)
    ap.add_argument("--write", nargs="?", const=DEFAULT_CURRICULUM, default=None,
                    help="update the 'projects'/'scan_skipped' keys of this curriculum file in place")
    a = ap.parse_args(argv)
    result = scan(a.root)
    if not a.write:
        json.dump(result, sys.stdout, indent=2)
        print()
        return 0
    cur = _read_json(a.write) or {}
    cur["projects_root"] = result["root"]
    cur["projects"] = result["projects"]
    sk = result["skipped"]
    wt = sorted(n for n, why in sk.items() if why.startswith("git worktree"))
    cur["scan_skipped"] = {n: why for n, why in sk.items() if n not in wt}
    cur["scan_skipped_worktrees"] = wt
    tmp = a.write + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(cur, f, indent=2)
        f.write("\n")
    os.replace(tmp, a.write)
    print(f"wrote {len(result['projects'])} projects ({len(result['skipped'])} skipped) to {a.write}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
