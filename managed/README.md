# Managed DeepConsole agent instances

`managed/dcagent.py` runs **managed agent instances**: each one is an isolated abuddi
backend with its own state, workspace, port, token and log, that you can teach
(a curriculum of memory, knowledge, grimoires and agent hats), talk to headlessly,
quiz, and open in a DeepConsole window. Standard library only.

```
py -3 managed/dcagent.py create dev1 [--abuddi DIR]
py -3 managed/dcagent.py start dev1            # detached backend on a free port
py -3 managed/dcagent.py teach dev1 [--curriculum FILE]
py -3 managed/dcagent.py quiz dev1             # did the teaching take?
py -3 managed/dcagent.py ask dev1 [--project REPO] [--session ID] [--approve auto|interactive|deny] "message"
py -3 managed/dcagent.py open dev1             # DeepConsole window attached to dev1
py -3 managed/dcagent.py status dev1
py -3 managed/dcagent.py stop dev1
py -3 managed/dcagent.py list
py -3 managed/scan_projects.py --write         # refresh the curriculum's per-project section
```

## Layout

```
%USERPROFILE%\.deepconsole-agents\
  venv\                     shared venv: Python 3.14 + abuddi requirements.txt (created on first use)
  <name>\                   instance root (owner-only ACL)
    instance.json           port, pid, bearer token, abuddi dir, approval policy, taught manifest, projects
    data\                   ABUDDI_DATA_DIR: memory_store, knowledge.json, grimoires, agents, sessions, logs
    work\                   the agent's workspace (default working dir of every session)
      projects\<repo>\      the agent's own clones
    run\                    the backend's process cwd (empty; never a repo)
    transcripts\            one .jsonl per `ask` / quiz question
    electron-profile\       the `open` window's Electron userData
    backend.log, ui.log
```

The abuddi source dir defaults to `C:\github\abuddi-safety-fixes` (it has sub-agent
working-dir confinement and engine-enforced command approval); override with
`create --abuddi DIR` or `DCAGENT_ABUDDI_DIR`. Other overrides: `DCAGENT_HOME`,
`DCAGENT_KEY_FILE` (default `C:\github\abuddi\.env`), `DCAGENT_BASE_PYTHON`,
`DCAGENT_DEEPCONSOLE_DIR`.

## Teaching: where each kind of knowledge goes

What abuddi actually puts in front of the model decides the placement
(see abuddi `engine.py`):

| Store | Surfaced how | Used for |
|---|---|---|
| meta memory `meta/deepconsole` | injected into **every** turn's system prompt; each value cut at 300 chars | short, always-on rules: Python, git identity + trailer, branch/push rules, where to work, worktrees, line endings, tests, secrets, project index |
| endowed grimoire `working-on-a-github-project` | injected into every turn (chapters cut at 5000 chars) | the step-by-step procedure |
| knowledge facts `project:<repo>` | **not** injected; the model calls `knowledge_read()` (the system prompt tells it to) | per-project details: path, GitHub remote, default branch, stack, install/test/run, cautions, sources |
| agent hat `github-dev` | only used when triage delegates sub-tasks | the same rules for delegated children |

abuddi has no HTTP endpoint for knowledge facts (only `POST /knowledge/learning`), so
`teach` merges facts into the instance's own `data/knowledge.json` (the backend re-reads
it on every access) and marks them validated so the background curator leaves them alone.
`start` also turns the curator off for the instance (`instance.json: "curator": false`).
Everything else goes through the API. Re-running `teach` updates in place and removes
items an earlier run taught that the curriculum no longer has.

Curriculum strings may use `{name}`, `{root}`, `{work}`, `{projects_dir}`.

## Safety model

- **Isolation.** Own data dir, port, random bearer token (`ABUDDI_AUTH_TOKEN`; the server
  removes it from its environment so agent commands don't inherit it), workspace and
  process cwd. `ABUDDI_*`/`DEEPSEEK_*`/`DEEPCONSOLE_*` variables from your shell are not
  passed through. The DeepSeek key is read from the environment or the key file and passed
  only in the backend's environment; it is never written to instance files, and transcripts
  are scrubbed of it and of the token.
- **Clones, not checkouts.** `ask --project <repo>` clones the user's local checkout into
  `work/projects/<repo>`, renames that remote to `local`, adds `origin` = the GitHub URL and
  sets both push URLs to `no-push`. Existing clones are only fetched.
- **Command approval.** Instance sessions use `command_approval: "always"`, so every
  `run_command` reaches the client. `--approve auto` approves a command only if abuddi does
  not mark it risky, it is not a `git push`, its working dir is inside the instance root, and
  it touches the protected roots (`C:\github`) only to read, clone or fetch. `interactive`
  prompts y/n/always (showing what auto would do); `deny` declines everything. Ordinary
  `ask_user` questions get `--answer-file` answers or "Proceed with your best judgement."
- **Process hygiene.** `stop` kills only the recorded pid's tree, and only after checking
  that the pid's command line is this instance's uvicorn on this instance's port.
- **Known gaps (abuddi behaviour).** File tools (`write_file`, `edit_file`) are not
  approval-gated or confined for top-level sessions, so the agent *could* write outside its
  workspace; `ask` prints a warning after the turn if it did. Agent commands inherit the
  backend's environment, including `DEEPSEEK_API_KEY`.

## `open`

Runs `npm start -- --user-data-dir=<root>\electron-profile` in this repo with
`DEEPCONSOLE_LLM_PORT`/`DEEPCONSOLE_LLM_TOKEN` (attach to the instance's backend,
`services/backend.js`), `DEEPCONSOLE_WORKSPACE=<root>\work` (new chats work there) and
`DEEPCONSOLE_OVERMIND=off` (don't spawn or join the dev Overmind fleet). The last two are
small `main.js` additions. Closing the window does not stop the backend.
