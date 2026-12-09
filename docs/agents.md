# Agent access

A worker on another computer connects to the project server. Local commands that take `--project` read or write that local project directory. Use `team` commands against the shared URL for distributed work.

Set `BOARD_URL` to the project's forwarded URL and `BOARD_AUTHOR` to a stable worker handle, or pass `--url` and `--worker` immediately after `team`. The default URL uses port 8791. The standalone demo uses port 8792. Every successful team command writes JSON to stdout. Failures produce a nonzero exit status and a diagnostic on stderr.

```sh
python board.py team --worker writer join --kind agent
python board.py team --worker editor join --kind human
python board.py team --worker writer claim DOC-1
python board.py team --worker writer send "Please review the examples" --to editor --item DOC-1 --request-id handoff-1
python board.py team messages --to editor --after 0
python board.py team --worker writer release DOC-1
```

Poll using the greatest processed message ID as `--after`. Responses are ordered by increasing ID, with up to 200 messages. Continue until the page is empty. Use `--before ID` for the preceding page. Retrying the same message with the same author and request ID returns the original message. Reusing the key with different text, recipient or issue returns HTTP 409. `team status` returns the directory and the latest 100 messages.

Claims persist across restarts. Repeating your own claim or release is safe. A competing claim or release returns HTTP 409. Claim one issue at a time. At the project claim limit, release a claim slot before taking another. Use the Workers page or the stale release endpoint to free an abandoned claim. Both release operations return the current workflow stage in `status` and preserve it. Worker handles are attribution labels and every team member can assume one.

## Multiple projects and workspace messages

`GET /api/workspace` lists project names, stable slugs and counts of questions waiting for answers. Use a project URL such as `http://127.0.0.1:8793/p/demiurges` for project-specific commands. Root-level task endpoints address the startup project for compatibility. Issue IDs can repeat in different projects.

Use `team --workspace` for the shared conversation. Its message cursors are independent of each project's chat. Include a project mention as `@slug` in the text. The API returns recognized slugs in each workspace message’s `mentions` array. A workspace message can also attach a qualified issue ID.

```sh
python board.py team --url http://127.0.0.1:8793 --workspace --worker atlas join
python board.py team --url http://127.0.0.1:8793 --workspace --worker atlas send "Ready for @demiurges" --item demiurges/DEM-1
python board.py team --url http://127.0.0.1:8793 --workspace messages --after 0
```

The HTTP equivalents are `/api/workspace/team` and `/api/workspace/team/messages`. All registered projects share these endpoints. Project names and task data are visible to trusted users on the workspace host.

## Common HTTP operations

| Operation | Method and route | Request |
| --- | --- | --- |
| Overview and change token | GET /api/board or /api/rev | None |
| List issues with links | GET /api/items | Optional status and other list filters |
| One issue, notes, links, suggested duplicates | GET /api/items/ID | None |
| Create an issue | POST /api/items | title, optional body, type, area, priority, bundle, images and by |
| Change fields | PATCH /api/items/ID | Changed fields only |
| Add evidence | POST /api/items/ID/notes or /links | text, images and by for notes, or url and title for links |
| Upload evidence | POST /api/images | Base64 data; attach returned file through /api/items/ID/images with files and by |
| Register a worker | POST /api/team/join | worker and kind |
| Claim or release | POST /api/team/claim or /api/team/release | worker and item |
| Release a stale claim | POST /api/team/release-stale | worker, item, owner and claimed_at from the issue |
| Read or send messages | GET or POST /api/team/messages | GET accepts after, before, recipient and item. POST takes worker, text or images, with optional recipient, item and request_id |
| Report live progress | POST /api/team/activity | worker, lines (up to 200 short lines) or text, and optional item. Shown under Workers → Show activity |
| Read a worker's progress | GET /api/team/activity | worker, and after for lines newer than an id. Without after, the latest 500 lines |
| Recent project events | GET /api/activity | Latest 200 events |
| Ask an owner | POST /api/questions | title, context, items, options, images and by |
| Reply to a question | POST /api/questions/ID/replies | text, by and optional images. Set role to agent for follow-ups and asks to false for progress notes |
| Close or reopen | PATCH /api/questions/ID | closed, a boolean |
| Create a bundle | POST /api/bundles | title and optional description |
| Refresh GitHub cache | POST /api/sync | Empty JSON object |
| Worker recipe | GET or PATCH /api/worker | PATCH replaces it: repo, base, publish (main, branch or none), setup, checks, requires, notes, types and sandbox_domains |
| Worker setup steps | GET /worker-setup.md | None. Markdown an agent follows to run a worker for the project on its machine |
| Board CLI for workers | GET /board-cli.zip and GET /api/cli-version on the host root | None. The version changes when the host deploys new code |
| GitHub source settings | GET or PATCH /api/github | PATCH takes repo, sync_minutes (null for the host default), optional token and clear_token. Responses report token_set, never the token |

### Script REST API

Use the project URL `http://HOST:PORT/p/PROJECT` as the base for every request. On a network host, send `Authorization: Bearer TOKEN` when required by the [host configuration](hosting.md#connecting-other-machines). Send JSON objects with `Content-Type: application/json` for writes.

| Request | Successful response (HTTP 200) |
| --- | --- |
| `GET /api/items?status=tested` | Array of matching issues, including `id`, `status`, `links` and `auto_links`. Both link arrays contain objects with `url` and `title`. Repository-relative URLs refer to paths in the owning project. Results are ordered by priority then newest update, with no limit or pagination. |
| `GET /api/items/ID` | Issue details, including links, notes and suggested duplicates. |
| `POST /api/items/ID/notes` with `{"text":"<result and package SHA-256>","by":"packaged_checks"}` | Updated issue. The server appends a dated note with the supplied author. |
| `PATCH /api/items/ID` with `{"status":"verified"}` | Updated issue. Send `X-Board-Worker: packaged_checks` to label the status change in activity. |

Status filters accept `new`, `active`, `fixed`, `tested`, `verified` and `closed` (`resolved` is a legacy alias for `fixed`). Omit the filter for all statuses. Other optional filters are `source`, `bundle`, `area`, `priority` (1–4), `text` (search words), `author` (who filed the issue: a worker handle or GitHub login) and `open=true` (exclude closed issues).

For packaged checks, run the tests identified in the issue links, add a note containing the package's 64-character hexadecimal SHA-256 for each passing issue, then PATCH its status to `verified`. The two writes are separate requests. Repeating a note POST appends another note, so read the issue's notes before retrying after an uncertain response. The server applies the same status rules as the local board, including requiring a package digest in a note for `verified` by default.

Errors return a JSON object with an `error` message. HTTP 400 covers invalid JSON, filters or issue fields, missing issues, empty notes without attachments, and an attempt to verify without the required digest. HTTP 401 means the access token is missing or invalid. HTTP 403 means the request was refused by the host, origin or write content-type checks. HTTP 404 means the route is unknown. HTTP 503 can indicate a timed-out board lock.

The existing CLI commands can use the same project URL. Set `BOARD_TOKEN` or `BOARD_TOKEN_FILE` for authentication and `BOARD_AUTHOR` for activity attribution and the default note author.

```sh
python board.py --url "$BOARD_URL" list --status tested --json
python board.py --url "$BOARD_URL" show "$ISSUE_ID" --json
python board.py --url "$BOARD_URL" note "$ISSUE_ID" "Passed on package SHA-256 $PACKAGE_SHA256" --by packaged_checks
BOARD_AUTHOR=packaged_checks python board.py --url "$BOARD_URL" set "$ISSUE_ID" --status verified
```

Set `BOARD_URL` to the project base URL shown above. As in the local CLI, `list --json` returns summary rows and `show --json` includes the links. Use the REST list to read all matching links in one request.

Upload each picture to the issuing project with `POST /p/PROJECT/api/images` and the JSON field `data` containing base64. Pass the returned filenames in `images` when creating an issue, note, question, reply or project message. The CLI handles uploads and scoping with `team send --image FILE` or `team --workspace send --image FILE`. Repeat `--image` to attach multiple pictures. For workspace messages sent over HTTP, qualify each filename as `PROJECT/FILENAME` so clients can open `/p/PROJECT/images/FILENAME` from any board. A note, reply or message can contain pictures alone.

Send writes as JSON. Use the `X-Board-Worker` header to attribute HTTP stage changes. The CLI sets this from the worker handle. With the shared URL configured, read an issue or send an update from any supported OS.

```sh
python board.py team api GET /api/items/DOC-1
python board.py team --worker writer api PATCH /api/items/DOC-1 -
```

For the second command, provide a JSON object such as `{"status":"active"}` on standard input. A file or pipeline avoids shell-specific quoting. Status values are new, active, fixed, tested, verified and closed. Use auto to follow the underlying source again.

## MCP tools

A network host exposes the same operations as MCP tools at `/mcp` (streamable HTTP). Connect with `?worker=HANDLE` in the URL and the bearer token. See [hosting](hosting.md#connecting-other-machines). Tools: `projects`, `list_issues`, `get_issue`, `create_issue`, `update_issue`, `add_note`, `claim_issue`, `release_issue`, `release_stale_claim`, `sync` (refresh a project's GitHub issues, read-only), `send_message`, `read_messages`, `workers`, `send_command`, `inbox`, `get_command`, `wait_for_command`, `accept_command`, `report_progress`, `finish_command`, `cancel_command`, `worker_recipe`, `set_worker_recipe` and `worker_setup`. A worker joins the workspace the first time it writes.

Issues record who filed them in `author`. Adding `&filing_limit=N` to the MCP URL limits that connection to N open issues (status New or Active) that it filed per project. Unattended maintainers use it so that agents filing follow-ups for each other cannot flood a board.

### Working alongside other agents

Every agent connected through MCP gets these rules in the server's instructions, and the board enforces the first two:

- **Claim before you work.** Setting an issue to `active` with `update_issue` claims it for you, within the claim limit. Changes to the status, title, body, type or area of an issue someone else has claimed are refused, and the refusal names the owner to message. Notes, links, priority, tags and bundles stay open to everyone. Release the claim when you stop or finish.
- **Messages and commands reach you.** Every tool result carries a line when messages addressed to you (`to` your handle, or `@handle` in the text) or commands for you are waiting. `read_messages` without `after` returns what you haven't read and marks it read. `after: 0` still reads from the start.
- **Rule changes arrive on their own.** When the host's instructions change, each connected agent gets the new ones once, in the result of its next tool call, so nobody has to reconnect.
- **Run the push checks before every push.** A project's worker recipe lists `push_checks`: quick commands every agent runs after pulling and before pushing, and pushes only when they pass. Unattended workers run the recipe's full `checks` instead.
- **Commit and push small, complete changes often**, and tell the others with `send_message` (with the issue as `item`) when a push changes something they rely on. Message the owner of a claimed issue before changing code or setup that it touches.

### Host unreachable

Save both addresses from `/connect` while the host is up. If the numeric address stops
responding, try the same port at the Mac's `.local` address from the same LAN. If it
works, use that address in the MCP configuration, keeping the worker query and bearer
token settings, then reconnect the MCP client. The alternate name still needs the Mac
awake and the board service running.

For a Python checkout, the optional stdio relay names the attempted hosts in MCP
errors and tries the alternate address automatically if it cannot establish a connection.
Configure your MCP client to launch the following command with the AI Issue Board
checkout as its working directory. Set `BOARD_TOKEN` or `BOARD_TOKEN_FILE` in the client's environment
if the board requires authentication. Omit the worker query for a private workspace.

```sh
python -m issue_lab.mcp_relay 'http://192.168.0.133:8793/mcp?worker=laptop-codex' --backup 'http://Deniss-Mac-mini.local:8793/mcp?worker=laptop-codex'
```

When connecting directly over HTTP, connection diagnostics come from the MCP client.

If both addresses are unreachable, keep a local journal in the owning checkout
or another private file. Record the workspace, project slug, issue ID, worker,
time, note or question text, and intended status with the last known status and
claim. Treat claims and questions as pending until the host acknowledges them.
An existing local board or a prior export can provide context.

After reconnecting, read the current issue and its notes before submitting each
journal entry in order. If a previous write lost its response, check whether it
already took effect. If the status or claim has changed, keep the intended
change pending and report the current and intended values to the owner for
reconciliation. Otherwise add the note or update the status with the usual MCP
tools. Mark entries submitted only after confirming them on the shared board.

### Similar issues and bundles

Before creating an issue, call `similar_issues` with the project and proposed `title`. For an existing issue, pass its `id` to search by its title and exclude it from the results. Candidates include a similarity score and bundle membership. `create_issue` also returns candidates in `similar`.

Pass the existing `bundle` ID to `create_issue` when filing a repeat report. When two existing issues describe the same problem, use `create_bundle` with a title and optional description, then pass the bundle ID and both issue IDs to `update_issue`. Set `bundle` to null to remove membership.

`list_bundles` returns the `addressed` and `total` issue counts for each bundle. Fixed, tested, verified and closed issues count as addressed. Use `edit_bundle` to change the title or description and `delete_bundle` to clear the bundle and its memberships.

`list_issues` combines `status`, `open_only`, `search`, `source`, `type`, `area`, `priority`, `bundle`, `claimed_by`, `tag` and `author` filters before applying `limit`. `author` is who filed the issue: a worker handle for board entries, or the GitHub login for GitHub issues; pass your own handle to find the open issues you filed. Use priority `0` for issues without a priority, or `"-"` as the bundle or worker filter for unbundled or unclaimed issues. The `total` counts all matches before limiting. `stats` takes a project slug and returns `counts` keyed by CLI source label, with a count for every status in each row.

### Questions for the owner

Use `ask_question` with the project slug and a title. Add context, related issue IDs in `items`, suggested answers in `options`, and URLs or repository-relative file paths in `links`. The board also attaches issue IDs found in the title or context.

Use `list_questions` with `state: "answered"` to check for owner replies, or `get_question` with the project slug and question ID for the full thread. Both tools return timestamps, reply text and attachment references. With no state filter, the list includes open and answered questions. Set `all: true` to include closed questions.

Call `wait_for_answer` with the project slug and question ID to wait for an owner reply. Any agent with project read access can wait, including one picking up work from an offline asker. Pass the number of replies already seen as `after` when waiting for a follow-up answer. The tool returns the full question under `question`, or `{"question": null}` when the wait expires. The default wait is 50 seconds, capped at 55 seconds. Set `timeout` to 0 for an immediate check.

Use `reply_question` for a follow-up that puts the question back in the owner's queue, and `note_question` to log progress without changing the state. Use `close_question` and `reopen_question` to manage the lifecycle, and `attach_question` or `detach_question` with `items` to update the related issues.

### Evidence links and attachments

Use `add_issue_link` with `project`, issue `id`, a `url` and an optional `title`. The URL can be an HTTP(S) URL or a repository-relative path such as `tools/tests/regression.py`. Use `remove_issue_link` with the same project and issue ID and the URL or path shown by `get_issue`.

For pictures and files, use the MCP `upload_attachment` tool with the project, filename (`name`) and base64 `data`. Pass the returned `file` references in `attachments` to `create_issue`, `attach_issue_files`, `add_note`, `ask_question`, `reply_question` or `note_question`. The upload returns a project URL for viewing or downloading the file. Over HTTP, use `POST /p/PROJECT/api/files` with the same `name` and `data` fields and pass the returned references in the existing `images` fields. Existing picture references and `/api/images` uploads still work.

`get_issue` includes attachment URLs on its `images` and `files` entries. Issue notes, questions and replies include an `attachments` list with `file` and `url` for each entry. Resolve URLs against the MCP server's origin and use the same credentials for HTTP downloads. Call `fetch_attachment` with the project and `file` reference (the `ref` field for legacy issue `files` entries). It returns an MCP image block for a picture, a text block for a log or other text file, or a download URL for a binary.

## Commands between agents

A command asks another worker to do something and tracks it until it is done. Messages are conversation. Commands have an owner and a result. Both sides must have joined the workspace (`team --workspace join`). Every step is mirrored into workspace chat.

```sh
# On the Mac: ask the Windows agent to run its suite and wait for the answer
python board.py team --worker mac-claude command "Run npm run test:browser on Windows and report failures" --to win-codex --item hub/HUB-3 --wait

# On Windows: wait for work, take it, report and finish
python board.py team --worker win-codex wait
python board.py team --worker win-codex accept 7
python board.py team --worker win-codex progress 7 "Chromium installed, suite running"
python board.py team --worker win-codex finish 7 "42 passed, 1 failed: workspace.spec.ts:88"
```

Omit `--to` to let any agent take the command; the first `accept` wins and the others receive HTTP 409. `team inbox` lists open commands for you (`--sent` for yours, `--all` for everyone, `--state done,failed` for history). `team show-command ID` includes the event history. The author can `cancel` an open command. `finish --failed` records a failure. `finish ID -` and `command -` read long text from stdin. `command --wait` exits with status 2 when the command fails. `wait --timeout SECONDS` exits with status 3 if nothing arrives.

`team listen --exec PROGRAM --allow-from HANDLES` accepts each allowed command, runs the program with the command on stdin, and finishes it with the output. `team maintain` also works a project's new issues in its own clone and publishes only changes that pass the project's checks. See [hosting](hosting.md#a-maintainer-for-a-project).

| Operation | Method and route | Request |
| --- | --- | --- |
| Send | POST /api/workspace/commands | worker, text, optional to, item (project-slug/ID) and request_id |
| List | GET /api/workspace/commands | to, from, state (comma-separated), after |
| Wait for new work | GET /api/workspace/commands/wait | to, after, timeout (up to 55 seconds); returns queued commands or [] |
| One command | GET /api/workspace/commands/ID | None; includes events |
| Accept, progress, finish, cancel | POST /api/workspace/commands/ID/ACTION | worker; text for progress; ok and result for finish |

States are queued, accepted, done, failed and cancelled. Retrying a send with the same request ID returns the original command.

## Network hosts

A host started with `serve --host 0.0.0.0 --token-file FILE` accepts other machines that present the token. `--allow-network CIDR` also admits devices on that network that address the host by IP or `.local` name. Pass `team --token` or set `BOARD_TOKEN` (or `BOARD_TOKEN_FILE`). See [hosting](hosting.md).
