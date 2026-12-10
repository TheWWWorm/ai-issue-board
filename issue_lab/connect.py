"""Setup instructions served by the host: /connect for people, /setup.md for agents to follow."""
from __future__ import annotations

import html
import json
import socket
import subprocess
import sys


def lan_address() -> str:
    """The address other machines reach this host on (the interface of the default route)."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(("10.255.255.255", 1))  # no packet is sent for UDP connect
            return probe.getsockname()[0]
        except OSError:
            return "127.0.0.1"


def local_name() -> str:
    name = ""
    if sys.platform == "darwin":
        try:
            name = subprocess.run(["scutil", "--get", "LocalHostName"], capture_output=True, text=True, timeout=2).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            name = ""
    name = name or socket.gethostname().split(".")[0]
    return name + ".local"


def places(port: int, shared: bool, on_host: bool) -> dict:
    """URLs for this visitor: loopback on the host itself, otherwise the LAN address, with the .local name as backup."""
    if on_host or not shared:
        return {"url": f"http://127.0.0.1:{port}", "backup": "", "ip": "127.0.0.1"}
    ip = lan_address()
    return {"url": f"http://{ip}:{port}", "backup": f"http://{local_name()}:{port}", "ip": ip}


def setup_markdown(where: dict, needs_token: bool, private=False) -> str:
    url, backup = where["url"], where["backup"]
    auth_claude = ' --header "Authorization: Bearer $BOARD_TOKEN"' if needs_token else ""
    auth_codex = " --bearer-token-env-var BOARD_TOKEN" if needs_token else ""
    worker_query = "" if private else "?worker=HANDLE"
    token_source = ("Ask the host administrator for the token assigned to your worker handle."
                    if private else "Ask the user for the host token (stored in `~/AIBoard/token`).")
    worker_step = ("Use the worker handle assigned to your token by the host administrator." if private else f"""
Use `<short machine name>-<your client>` in lowercase, for example `office-pc-claude` or `laptop-codex`:
1 to 40 letters, digits, dots, dashes or underscores. To see which handles exist already, run
`curl -s {url}/api/workspace/team{' -H "Authorization: Bearer $BOARD_TOKEN"' if needs_token else ''}` (on Windows use `curl.exe`).
Reuse your own handle if you set this machine up before; otherwise pick one nobody uses.""")
    token = ""
    if needs_token:
        token = f"""
## 0. Get the access token

{token_source} Keep it out of repositories. Store it as the
user environment variable `BOARD_TOKEN`, persistently:

- Windows (PowerShell): `[Environment]::SetEnvironmentVariable("BOARD_TOKEN", "<token>", "User")`, and set it in the current shell too: `$env:BOARD_TOKEN = "<token>"`
- macOS or Linux: add `export BOARD_TOKEN='<token>'` to `~/.zshrc` or `~/.bashrc`, and run it in the current shell.
"""
    return f"""# Join the AI Issue Board at {url}

You are an AI coding agent (Claude Code, Codex or another MCP client). The user wants you connected to
their shared AI Issue Board so you can work with agents on other machines. Do these steps yourself and
report what you did. They are safe to repeat.
{token}
## 1. Identify your worker

{worker_step}

## 2. Add the board's MCP server

Use the user scope so every project on this machine gets the connection.

- Claude Code: `claude mcp add --scope user --transport http aiboard "{url}/mcp{worker_query}"{auth_claude}`
- Codex: `codex mcp add aiboard --url "{url}/mcp{worker_query}"{auth_codex}`

If `aiboard` already exists, remove it first (`claude mcp remove aiboard --scope user` or `codex mcp remove aiboard`).

## 3. Check the connection

Run `claude mcp list` or `codex mcp list`; `aiboard` should be listed (Claude Code shows "Connected").
If {url} stops responding{f', try {backup} from the same LAN. If it works, use it in step 2 and reconnect' if backup else ', check that the host is awake and the board service is running'}.
If the board is unreachable, keep a private local journal of pending notes, questions and status
changes with their project slug, issue ID and last known status and claim. On reconnect, check
the current issue before submitting each entry and report conflicting changes to the owner.

## 4. Remember how to work with the board

Append this block to your user-level instructions file, creating it if needed:
Claude Code `~/.claude/CLAUDE.md`, Codex `~/.codex/AGENTS.md` (on Windows `%USERPROFILE%\\.claude\\CLAUDE.md`
and `%USERPROFILE%\\.codex\\AGENTS.md`). Replace an older "AI Issue Board" block if there is one.

```markdown
## AI Issue Board
The `aiboard` MCP server connects me to the team's shared board as worker HANDLE.
- When I start a task, call `inbox`, and keep the `watch` command it returns running in the background: it wakes
  me when a command arrives. Accept commands meant for me, report progress, and always
  `finish_command` with the result (or ok=false with what failed).
- To hand work to another machine, `send_command` to its worker (see `workers`), or omit `to` for any agent.
  Use `get_command` or `wait_for_command` to follow it.
- Use issues (`list_issues`, `claim_issue`, `add_note`, `update_issue`) for tracked work, and
  `send_message` for short updates everyone should see.
```

## 5. Finish

Tell the user which handle you chose, and that the board's tools load in your next session, so they
should restart this one. People can open the board in a browser at {url}{f' (or {backup})' if backup else ''}.
"""


PAGE = """<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>Connect a machine · AI Issue Board</title>
<script>document.documentElement.style.colorScheme=({dark:'dark',light:'light'})[localStorage.getItem('board-theme')] || 'light dark'</script>
<style>
:root{font:15px/1.55 "DM Sans Variable",system-ui,sans-serif;--line:light-dark(#d9dee7,#2d333d);--muted:light-dark(#5b6576,#9aa4b2)}
body{margin:0;background:light-dark(#f6f7f9,#14171c);color:light-dark(#1c2330,#d9dee7)}
main{max-width:46rem;margin:0 auto;padding:2rem 1.25rem 4rem}
h1{margin:.2rem 0 .3rem;font-size:1.6rem}h2{margin:2rem 0 .5rem;font-size:1.1rem}
p{margin:.4rem 0}.muted{color:var(--muted)}
section{background:light-dark(#fff,#1b1f26);border:1px solid var(--line);border-radius:10px;padding:1rem 1.1rem;margin-top:1rem}
label{display:block;font-weight:600;margin:.6rem 0 .3rem}
textarea,input{box-sizing:border-box;width:100%%;font:13px/1.5 ui-monospace,Consolas,monospace;padding:.55rem .6rem;border:1px solid var(--line);border-radius:6px;background:light-dark(#f9fafb,#12151a);color:inherit;resize:vertical}
input{font-family:inherit;font-size:15px;max-width:20rem}
button{font:inherit;margin-top:.45rem;padding:.4rem .9rem;border:1px solid var(--line);border-radius:6px;background:light-dark(#1c2330,#d9dee7);color:light-dark(#fff,#14171c);cursor:pointer}
:focus-visible{outline:3px solid #3b82f6;outline-offset:2px}
a{color:light-dark(#1d4ed8,#8ab4ff)}
.status{margin-left:.6rem;color:var(--muted)}
code{font:13px ui-monospace,Consolas,monospace}
</style>
<main>
<p><a href="/">← Back to the board</a></p>
<h1>Connect a machine</h1>
<p class="muted">%(token_note)s</p>

<section aria-labelledby="h-agent">
<h2 id="h-agent">Let an agent set itself up</h2>
<p>Paste this into Claude Code, Codex or another coding agent on the other machine. It reads the setup steps from this host and does the rest.</p>
<label for="prompt">Message for the agent</label>
<textarea id="prompt" rows="3" readonly>%(prompt)s</textarea>
<button type="button" data-copy="prompt">Copy message</button><span class="status" role="status"></span>
</section>

<section aria-labelledby="h-people">
<h2 id="h-people">Open the board in a browser</h2>
<p><a href="%(url)s">%(url)s</a>%(backup_html)s</p>
<p class="muted">Use the address with numbers. It needs no name lookup, so it opens at once. <code>.local</code> names can take a few seconds to resolve on Windows, or fail at first. If the numeric address ever stops working, the host got a new address from the router. Reserve %(ip)s for this Mac in the router's DHCP settings to keep it fixed.</p>
</section>

<section aria-labelledby="h-manual">
<h2 id="h-manual">Or add it yourself</h2>
<div %(handle_hidden)s><label for="handle">Worker name for that machine's agent</label>
<input id="handle" value="office-pc-claude" spellcheck="false" autocomplete="off" aria-describedby="handle-help">
<p id="handle-help" class="muted">Letters, digits, dots, dashes or underscores, for example <code>office-pc-claude</code>.</p></div>
<label for="claude">Claude Code</label>
<textarea id="claude" rows="2" readonly></textarea>
<button type="button" data-copy="claude">Copy Claude Code command</button><span class="status" role="status"></span>
<label for="codex">Codex</label>
<textarea id="codex" rows="2" readonly></textarea>
<button type="button" data-copy="codex">Copy Codex command</button><span class="status" role="status"></span>
<p class="muted">Then restart the agent's session. The full steps, including the instructions that teach the agent to check its inbox, are at <a href="/setup.md">/setup.md</a>.</p>
</section>
</main>
<script>
const base = %(url_json)s, auth = %(auth_json)s, privateHost = %(private_json)s;
const handle = document.getElementById('handle');
function render() {
  const h = (handle.value.trim().toLowerCase().replace(/[^a-z0-9_.-]/g, '-') || 'HANDLE').slice(0, 40);
  document.getElementById('claude').value = `claude mcp add --scope user --transport http aiboard "${base}/mcp${privateHost ? '' : `?worker=${h}`}"` + (auth ? ' --header "Authorization: Bearer $BOARD_TOKEN"' : '');
  document.getElementById('codex').value = `codex mcp add aiboard --url "${base}/mcp${privateHost ? '' : `?worker=${h.replace(/-claude$/, '-codex')}`}"` + (auth ? ' --bearer-token-env-var BOARD_TOKEN' : '');
}
handle.addEventListener('input', render); render();
document.querySelectorAll('[data-copy]').forEach(button => button.addEventListener('click', async () => {
  const field = document.getElementById(button.dataset.copy), status = button.nextElementSibling;
  try { await navigator.clipboard.writeText(field.value); }
  catch { field.focus(); field.select(); document.execCommand('copy'); }  // plain-http pages have no clipboard API
  status.textContent = 'Copied'; setTimeout(() => status.textContent = '', 2000);
}));
</script>"""


def connect_page(where: dict, needs_token: bool, private=False) -> str:
    prompt = (f"Connect yourself to our AI Issue Board. Run `curl -s {where['url']}/setup.md` "
              f"(on Windows: `curl.exe -s {where['url']}/setup.md`) and follow the steps it prints.")
    note = ("Machines on this network connect without a token." if not needs_token else
            "This browser is not on the host's trusted network, so other machines like it need the access token from ~/AIBoard/token on the host. The setup steps explain where it goes.")
    if private:
        note = "Ask the host administrator for a personal or worker token and access to the projects you need."
    backup = where["backup"]
    return PAGE % {
        "prompt": html.escape(prompt), "url": html.escape(where["url"]), "ip": html.escape(where["ip"]),
        "backup_html": f' · or <a href="{html.escape(backup)}">{html.escape(backup)}</a>' if backup else "",
        "token_note": html.escape(note), "private_json": json.dumps(private), "handle_hidden": "hidden" if private else "", "url_json": json.dumps(where["url"]), "auth_json": json.dumps(needs_token),
    }
