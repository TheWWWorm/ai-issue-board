# Projects and migration

## Workspace storage

Use `serve --workspace DIRECTORY` to choose the directory for the project registry and workspace messages in `workspace.sqlite3`. The default is `.workspace` beside the startup project's board data. Use **Project → New project…** to create a board in the workspace's `projects/` folder. Repeat `--with-project PATH` to register existing project directories in place. Registrations persist across restarts. Use the same workspace directory when restarting the host.

Back up the workspace directory along with the registered project folders. A single project's staging command copies its project chat and board. A complete workspace backup also includes workspace chat, the project registry and all managed projects. Restore registered external projects at their recorded paths.

## Project data

New projects keep their board in `.issue-board/` under the project root. The application also recognizes the earlier `tools/issue_board/` layout. The project's Markdown and GitHub records, status overrides, questions, images and custom entries remain in the owning project. One host serves all computers working on that project.

| File | Contents |
| --- | --- |
| sources.json | Project name, manual ID prefix, optional external sources and validation policy |
| board.json | Tasks, overrides, tags, evidence metadata, bundles, owner questions, claims and attributed stage changes |
| images/ | Content-addressed PNG, JPEG, GIF and WebP attachments, up to 15 MB each |
| files/ | File attachments carried over from a legacy board |
| team.sqlite3 | Worker directory and persistent team messages |
| issue-board-ids.json | Allocated numbers for an independent folder. A Git checkout uses its common Git directory for worktree-wide allocation |
| .dev/board/github.json | Refreshable GitHub cache under the project root |

Keep project data in the project or its private backups. Keep a single live SQLite database on the authoritative host's local filesystem. Stop the project server and local writers before taking a full filesystem backup, or use SQLite's online backup API for the message database. Back up the source configuration, task JSON, referenced records, allocation counter and attachments with it.

## Keep a versioned copy of a hosted board

Run the export from a script before staging a commit, or run the same command on a schedule.
Use the project's scoped URL and the usual `BOARD_TOKEN_FILE` or `BOARD_TOKEN` credentials.

```sh
python board.py --project /path/to/checkout --url http://board-host.local:8793/p/my-project export --activity
```

The command updates `board.json` in the checkout's board directory (`.issue-board/`, or the existing
`tools/issue_board/` layout). It copies `images/` and `files/`, preserves checkout-only attachments, and
reports a conflict if an attachment at the same path has different bytes. The hosted board replaces local
board edits on export. Review and stage the exported files with the related code changes.

Use `--activity` to write `activity.json` alongside the board. It contains the full project activity feed,
including project chat text. Review it before adding it to a repository. Without that flag, the command
leaves any existing activity file alone.

To return to a local board, use the exported `board.json` and sibling attachments in a checkout with the
project's source configuration and referenced records, or pass that file to the `import` command below.
The activity JSON is a readable history. The [host backup](hosting.md) preserves the databases for recovery.

## Configure project sources

A minimal source configuration looks like this.

```json
{
  "name": "Editorial research",
  "prefix": "EDIT",
  "records": [
    {"path": "reviews/usability.md", "prefix": "UX", "label": "Usability findings", "shapes": ["priority-headings"]}
  ]
}
```

Supported Markdown shapes are `priority-headings`, `tables`, `numbered` and `bullets`. The optional keys `sections`, `bullet_sections`, `open` and `done` select headings or completed items. Use `resolves` to identify a related findings record whose fixes the new record describes. Keep record prefixes distinct from one another, the manual prefix, GH and Q.

Set `github.repo` to an owner/repository string for issue imports. Optional `changelog` and `test_catalog` paths enable source and regression links. Sync only reads GitHub. The GitHub CLI can read issues with comments using the host's existing permissions. The public REST fallback reads issue bodies, labels and comment counts. Source updates retain local decisions and preserve the previous board's source-status override rules.

Verification requires a note with the package SHA-256 by default. For projects without packaged builds, set `require_package_digest` to `false` in the source configuration to allow verification without a package. Generic projects keep issue titles as supplied. In the original data layout, manual IDs default to CL and game title parsing is enabled. Use `prefix`, `github.parse_game_titles` and `github.title_suffixes` to configure these defaults.

## Import a board.py snapshot

Use a stable copy of the schema-1 `board.json` with its sibling `images/` and `files/` folders.
Configure the destination with the legacy manual prefix, such as `CL`. For matching stats, use
the same source settings, Markdown records, changelog, test catalog and GitHub cache as the
legacy board. Keep the GitHub cache fixed during the comparison.

```sh
python board.py --project DEST import LEGACY/tools/issue_board/board.json --dry-run
python board.py --project DEST import LEGACY/tools/issue_board/board.json
python board.py --project DEST stats
```

The JSON report lists the source and destination counts, additions, changes and destination-only
records and attachments. Repeating an import with identical board data and attachments is a no-op. Use `--replace`
after reviewing the dry run to replace a different destination snapshot, including removal of
destination-only board records. Attachment files are copied by their original names.
Destination-only attachments stay in place, and same-path attachments with different contents
block the import. Compare the resulting stats with `python tools/board.py stats` in the legacy
project and spot-check entries, questions and attachment contents before switching.

## Rehearse an existing project

Run these from the application checkout, substituting real paths. The destination must be a new directory outside the source project.

```sh
python board.py --project "../Existing Project" stage "../Board Rehearsal"
python board.py --project "../Board Rehearsal" serve --port 8794 --no-sync --sync-minutes 0
```

Staging copies board data, pictures, the optional cached GitHub issues, the team database if present, and configured source records. It creates an independent project and leaves the source available to its existing clients. Repo-relative evidence links to other project files will need those files to open in the rehearsal. Changes made during rehearsal belong to the copy. To discard it, stop its server and remove that specific rehearsal directory.

Before an eventual cutover, compare the merged IDs, fields, questions and bundles against the existing reader. Exercise a new issue, a two-worker claim, a message, an owner reply and its attachment on the copy. For production cutover, schedule one writer transition, take a fresh backup and bring the old project launcher and any direct Python callers onto this version together. The old engine launcher continues to operate independently during rehearsal.

## Markdown from a private GitHub checkout

On the host, add a top-level setting to the project's `sources.json` alongside its existing `records` array.

```json
"record_checkout": {"repo": "OWNER/REPOSITORY", "branch": "main"}
```

All configured Markdown paths then refer to that GitHub repository, and so do the
`changelog` and `test_catalog` settings when present, so changelog releases and regression
tests still mark public issues. Copy the original
records array, including its paths, prefixes and parser options, to preserve finding IDs.
Give the host a GitHub token with read access to that repository's contents through
the `BOARD_RECORDS_GITHUB_TOKEN` environment variable in the host process. Git also
supports an existing HTTPS credential helper when the variable is unset.

The host maintains a shallow bare checkout and a snapshot of the configured Markdown
files under `.dev/board/`. It refreshes on startup and at the `--sync-minutes` interval
(default 10 minutes). The **Sources** page shows the current commit, missing files and
finding counts. Edit the existing JSON array on that page, then use **Refresh checkout**
when adding a new path. For a terminal-only refresh, run
`python board.py --project PROJECT sync-records`.

A failed refresh retains the last complete snapshot. The host logs scheduled refresh
errors, and the Sources page reports errors for manual refreshes. The checkout content
is private project data and the configured record files are visible to board clients.

### GitHub issues

Set a repository under **Sources → GitHub issues** (or `"github": {"repo": "OWNER/REPOSITORY"}`
in `sources.json`) to show its issues as `GH-*` entries. The board only reads from GitHub.
The host fetches at startup and then at the project's **Refresh interval**
(`github.sync_minutes`), or at the `--sync-minutes` interval when the project sets none.
A project interval of 0 turns periodic fetches off; `--sync-minutes 0` turns them off for
every project. A changed repository is fetched within a minute. **Fetch issues now**,
`python board.py --project PROJECT sync` and the MCP `sync` tool fetch immediately.

Without a token the host uses `gh` when installed (with comment text) or the public REST
API (without comments). A **Read-only token** (a fine-grained token with read access to
issues) brings comment text and private repositories through the REST API. The token is
kept in `.dev/board/github.credential` on the host, outside `sources.json`, and is never
returned to clients. A closed GitHub issue replaces a stage set on the board before it
closed, as with other sources.
