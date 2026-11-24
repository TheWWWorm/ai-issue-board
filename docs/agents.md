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

Claims persist across restarts. Repeating your own claim or release is safe. A competing claim or release returns HTTP 409. Reclaim an abandoned worker's tasks through the trusted team's handoff process. Worker handles are attribution labels and every team member can assume one.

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
| One issue, notes, links, suggested duplicates | GET /api/items/ID | None |
| Create an issue | POST /api/items | title, optional body, type, area, priority, bundle, images and by |
| Change fields | PATCH /api/items/ID | Changed fields only |
| Add evidence | POST /api/items/ID/notes or /links | text, images and by for notes, or url and title for links |
| Upload evidence | POST /api/images | Base64 data; attach returned file through /api/items/ID/images with files and by |
| Register a worker | POST /api/team/join | worker and kind |
| Claim or release | POST /api/team/claim or /api/team/release | worker and item |
| Read or send messages | GET or POST /api/team/messages | GET accepts after, before, recipient and item. POST takes worker, text or images, with optional recipient, item and request_id |
| Recent project events | GET /api/activity | Latest 200 events |
| Ask an owner | POST /api/questions | title, context, items, options, images and by |
| Reply to a question | POST /api/questions/ID/replies | text, by and optional images. Set role to agent for follow-ups and asks to false for progress notes |
| Close or reopen | PATCH /api/questions/ID | closed, a boolean |
| Create a bundle | POST /api/bundles | title and optional description |
| Refresh GitHub cache | POST /api/sync | Empty JSON object |

Upload each picture to the issuing project with `POST /p/PROJECT/api/images` and the JSON field `data` containing base64. Pass the returned filenames in `images` when creating an issue, note, question, reply or project message. The CLI handles uploads and scoping with `team send --image FILE` or `team --workspace send --image FILE`. Repeat `--image` to attach multiple pictures. For workspace messages sent over HTTP, qualify each filename as `PROJECT/FILENAME` so clients can open `/p/PROJECT/images/FILENAME` from any board. A note, reply or message can contain pictures alone.

Send writes as JSON. Use the `X-Board-Worker` header to attribute HTTP stage changes. The CLI sets this from the worker handle. With the shared URL configured, read an issue or send an update from any supported OS.

```sh
python board.py team api GET /api/items/DOC-1
python board.py team --worker writer api PATCH /api/items/DOC-1 -
```

For the second command, provide a JSON object such as `{"status":"active"}` on standard input. A file or pipeline avoids shell-specific quoting. Status values are new, active, fixed, tested, verified and closed. Use auto to follow the underlying source again.
