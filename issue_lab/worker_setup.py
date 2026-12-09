"""Workers on any connected machine: a project's worker recipe, the steps an agent follows to run one,
and the board's own CLI for that machine to download (so it follows the host's releases).

The owner (or an agent) stores the recipe once. Asking a machine to run a worker is then one command:
the agent there reads /p/PROJECT/worker-setup.md and does the rest, asking its user where it must.
"""
from __future__ import annotations

import hashlib
import io
import re
import zipfile

from .boardlib import HERE, BoardError

PUBLISH = ("main", "branch", "none")
DOMAIN = re.compile(r"^(\*\.)?[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$")
REPO = re.compile(r"^(https://[^\s\"']+|git@[^\s\"']+:[^\s\"']+)$")


def clean_recipe(data) -> dict:
    """A validated worker recipe; raises BoardError with a readable reason."""
    if not isinstance(data, dict):
        raise BoardError("the worker recipe is an object")
    unknown = set(data) - {"repo", "base", "publish", "setup", "checks", "push_checks", "requires", "notes", "types",
                         "sandbox_domains"}
    if unknown:
        raise BoardError("unknown worker recipe fields: " + ", ".join(sorted(unknown)))

    def text(name, limit, default=""):
        value = data.get(name, default)
        if not isinstance(value, str) or len(value) > limit:
            raise BoardError(f"{name} is text of at most {limit} characters")
        return value.strip()

    def lines(name, limit=20, size=300):
        value = data.get(name, [])
        if not isinstance(value, list) or len(value) > limit or not all(isinstance(v, str) and 0 < len(v.strip()) <= size for v in value):
            raise BoardError(f"{name} is a list of at most {limit} non-empty lines of up to {size} characters")
        if any("\n" in v or "\r" in v for v in value):
            raise BoardError(f"each of {name} is a single line")
        return [v.strip() for v in value]

    recipe = {"repo": text("repo", 300), "base": text("base", 100, "main") or "main",
              "publish": text("publish", 10, "branch") or "branch", "setup": lines("setup"), "checks": lines("checks"),
              "push_checks": lines("push_checks"),
              "requires": text("requires", 4000), "notes": lines("notes", 20, 1000),
              "types": text("types", 100, "bug,feature,task,issue") or "bug,feature,task,issue",
              "sandbox_domains": lines("sandbox_domains", 30, 200)}
    if recipe["repo"] and not REPO.fullmatch(recipe["repo"]):
        raise BoardError("repo is an https:// or git@ URL of the project's repository")
    if recipe["publish"] not in PUBLISH:
        raise BoardError("publish is main, branch or none")
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_./-]*", recipe["base"]):
        raise BoardError("base is a branch name")
    bad = [d for d in recipe["sandbox_domains"] if not DOMAIN.fullmatch(d)]
    if bad:
        raise BoardError("sandbox_domains are host names such as registry.npmjs.org: " + ", ".join(bad))
    return recipe


def cli_zip() -> bytes:
    """board.py and the issue_lab package: everything a remote worker runs. Deterministic, so its digest is a version."""
    files = [HERE.parent / "board.py"] + sorted(p for p in HERE.rglob("*") if p.is_file() and "__pycache__" not in p.parts
                                                and p.suffix in (".py", ".html"))
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in files:
            info = zipfile.ZipInfo(path.relative_to(HERE.parent).as_posix(), (2020, 1, 1, 0, 0, 0))
            info.external_attr = 0o644 << 16
            archive.writestr(info, path.read_bytes(), zipfile.ZIP_DEFLATED)
    return buffer.getvalue()


def cli_version() -> str:
    return hashlib.sha256(cli_zip()).hexdigest()[:16]


BOARD_TOOLS = ("projects list_issues get_issue similar_issues create_issue add_note send_message read_messages workers "
               "send_command inbox get_command ask_question list_questions get_question").split()


def worker_markdown(project: str, name: str, recipe: dict, url: str, needs_token: bool) -> str:
    """Steps an agent on any machine follows to run a worker for this project, adapted to its OS."""
    if not recipe.get("repo"):
        return f"""# No worker recipe for {name} yet

This project has no worker recipe, so a machine cannot set up a worker for it. Tell the user, and offer to
write one: read the project's README, CI configuration and AGENTS.md, then store the recipe with the board's
`set_worker_recipe` tool (project `{project}`): repository, setup and check commands, what a machine needs,
and where passing changes go. Ask the user to confirm it before you store it.
"""
    tools = ",".join(["Read", "Edit", "Write", "Glob", "Grep"] + [f"mcp__board__{t}" for t in BOARD_TOOLS])
    checks = recipe["checks"]
    bash_allow = [f"Bash({c}*)" for c in checks]
    token = ("\nThe host needs its access token from other networks: ask the user for it and add a line\n"
             "`BOARD_TOKEN=<token>` to `worker.env` (step 4). Never write it anywhere else.\n" if needs_token else "")
    args = ["team", "--url", url, "--worker", "HANDLE", "maintain", "--project", project, "--repo", recipe["repo"],
            "--clone", "WORKDIR/clone", "--base", recipe["base"], "--publish", recipe["publish"], "--types", recipe["types"],
            "--exec", "AGENT_COMMAND", "--env-file", "WORKDIR/worker.env", "--follow-host"]
    for command in recipe["setup"]:
        args += ["--setup", command]
    for command in checks:
        args += ["--check", command]
    for note in recipe["notes"]:
        args += ["--note", note]
    arg_lines = "\n".join(args)
    domains = recipe["sandbox_domains"]
    sandbox_settings = f"""{{
  "permissions": {{
    "deny": ["Read(~/.ssh/**)", "Read(~/.aws/**)", "Read(~/.config/gh/**)", "Read(WORKDIR/worker.env)"]
  }},
  "sandbox": {{
    "enabled": true, "failIfUnavailable": true, "autoAllowBashIfSandboxed": true, "allowUnsandboxedCommands": false,
    "filesystem": {{"denyRead": ["~/.ssh", "~/.aws", "~/.config/gh", "WORKDIR/worker.env"]}},
    "network": {{"allowedDomains": {json_list(domains)}, "allowLocalBinding": true}}
  }}
}}"""
    windows_settings = f"""{{
  "permissions": {{
    "allow": {json_list(bash_allow)},
    "deny": ["Read(~/.ssh/**)", "Read(~/.aws/**)", "Read(~/.config/gh/**)", "Read(WORKDIR/worker.env)"]
  }}
}}"""
    requires = recipe["requires"] or "Nothing beyond the project's own tools."
    return f"""# Run a worker for {name} on this machine

You are a coding agent on a machine connected to the AI Issue Board at {url}. You were asked to set up an
unattended worker for project `{project}` here. The worker claims the project's new issues one at a time,
lets an agent CLI work each one in its own clone, runs the project's checks and publishes only passing
changes ({ {"main": f"pushed to `{recipe['base']}`", "branch": "pushed to a branch per issue", "none": "kept in the clone"}[recipe["publish"]] }).
Several machines can run workers for the same project: each claims different issues, and a change that
conflicts with one published meanwhile is replayed and resolved by the agent before it is checked again.

Do the steps yourself and report what you did. Ask the user before installing software, before anything
that needs their sign-in, and before step 7 starts a background service, unless they already said to.
If a step fails, stop and report it: finish the command that asked you with ok=false and what failed.

## 1. Check what this machine needs

- Python 3.10 or newer (`python3 --version`, on Windows `py -3 --version`), Git, and Claude Code (`claude --version`).
- What the project needs:

{requires}

## 2. Pick a handle and a folder

Use `<short machine name>-{project}-<n>` in lowercase, for example `office-pc-{project}-1`. Check the board's
`workers` tool and pick one nobody uses. This is HANDLE below. Use the folder `~/AIBoard-workers/HANDLE`
(on Windows `%USERPROFILE%\\AIBoard-workers\\HANDLE`). This is WORKDIR below. Create it.

## 3. Get the board's CLI

Download {url}/board-cli.zip into WORKDIR and unpack it into `WORKDIR/app`
(PowerShell: `Invoke-WebRequest -UseBasicParsing {url}/board-cli.zip -OutFile board-cli.zip; Expand-Archive -Force board-cli.zip app`;
macOS or Linux: `curl -sfo board-cli.zip {url}/board-cli.zip && unzip -oq board-cli.zip -d app`).
The launcher in step 7 downloads it again on every start, so the worker follows the host's releases.

## 4. Give the agent its own Claude Code setup

The worker runs Claude Code without its user's own instructions and MCP servers, so it cannot act as
the user's interactive agent. Create `WORKDIR/claude-home`. Ask the user to run `claude setup-token` in a
terminal and save the token it prints into `WORKDIR/worker.env` as a line `CLAUDE_CODE_OAUTH_TOKEN=<token>`.
Never print, paste or log the token. Add the line `CLAUDE_CONFIG_DIR=WORKDIR/claude-home` (the real path).
Make the file readable only by the user (macOS or Linux `chmod 600`; Windows
`icacls worker.env /inheritance:r /grant:r "$env:USERNAME:F"`).{token}

Then write `WORKDIR/claude-home/settings.json`, replacing WORKDIR with the real path:

- **macOS, Linux or WSL**: Claude Code's sandbox lets the agent run any command in its clone and nothing
  outside it, with network access only to the listed domains:

```json
{sandbox_settings}
```

- **Windows**: Claude Code's sandbox does not run on native Windows, so the agent may only run the
  project's checks. Everything else it does with its file tools:

```json
{windows_settings}
```

AGENT_COMMAND is then:

```text
claude -p --output-format stream-json --verbose --strict-mcp-config --mcp-config {{board_mcp_config}} --permission-mode acceptEdits --allowedTools {tools}
```

`{{board_mcp_config}}` stays as written: the worker replaces it with its own board connection.

## 5. Write the worker's arguments

Write `WORKDIR/worker.args` with one argument per line, exactly as below, replacing HANDLE, WORKDIR
(the real path) and AGENT_COMMAND (all on its one line):

```text
{arg_lines}
```

## 6. Check it once

Clone {recipe['repo']} into a scratch folder, run the setup commands, then each check, on `{recipe['base']}`
as it is. If a command needs another name on this machine (for example `py -3` for `python`, or a
tool's full path), change it in `worker.args` and in the Windows allow list, and say so in your report.
If a check still fails, the worker could never publish: stop and report which one and why.
Pushing must work without a prompt (Git's credential manager, or an SSH key that can push to the
repository). Check with `git push --dry-run` from that clone. Then run the worker for one issue:
`python WORKDIR/app/board.py @WORKDIR/worker.args --once` (Windows: `py -3`). With no open issue it
returns at once, and that is fine.

## 7. Keep it running

Write a launcher that downloads the CLI (step 3), then runs `python app/board.py @worker.args` from WORKDIR,
appends its output to `WORKDIR/worker.log`, waits 15 seconds and starts over. The worker exits by itself
when the host deploys a new release, so the launcher picks that up.

- Windows: `WORKDIR\\run-worker.ps1`, started at logon with
  `schtasks /Create /F /SC ONLOGON /TN "AI Issue Board HANDLE" /TR "powershell -NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File WORKDIR\\run-worker.ps1"`,
  then `schtasks /Run /TN "AI Issue Board HANDLE"`.
- macOS: `WORKDIR/run-worker.sh` with a LaunchAgent in `~/Library/LaunchAgents/com.aiboard.HANDLE.plist`
  (RunAtLoad and KeepAlive), loaded with `launchctl bootstrap gui/$(id -u)`.
- Linux: `WORKDIR/run-worker.sh` as a `systemd --user` service with `Restart=always`, enabled and started.

## 8. Report

Finish the command that asked you (or tell the user) with the handle, the folder, which checks passed,
how it is kept running, and anything the user still has to do. The worker appears on the board's Workers
page, where **Show activity** follows what it does. To stop it, remove the scheduled task, LaunchAgent or
service.
"""


def json_list(values) -> str:
    import json
    return json.dumps(values)
