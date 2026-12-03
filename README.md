# AI Issue Board

A shared issue board for people and development agents. Each project owns its tasks, sources and attachments. One host serves the Angular workspace, the command-line clients and a JSON API. A documentation project, a game team and a research group can each run an independent board with their own IDs.

![Example issue board with workflow stages, worker claims and priorities](docs/workspace.png)

## Try the workspace

Use Python 3.10 or newer and Node.js 24.15 or newer on the 24.x line. The application also supports the Node versions listed in `package.json`. From this checkout, run the following on Windows, macOS or Linux.

```sh
npm ci
npm start
```

Open [the demo](http://127.0.0.1:8792). It creates editable documentation and release engineering projects in `.local/demo` on first launch and remembers subsequent changes. Stop the host with Ctrl+C. To choose a different port use `npm start -- --port 8800`.

## Start a real project

Once the web app is built, only Python is needed on the host. These examples use `python`. On systems where it is named `python3`, use that command instead. Run the commands from the application checkout. Quote project paths that contain spaces.

```sh
npm run build
python board.py --project "../Atlas Docs" init --name "Atlas Docs" --prefix DOC
python board.py --project "../Atlas Docs" add "Review onboarding" --type task --area Editorial
python board.py --project "../Atlas Docs" serve --port 8793
```

Open [the project workspace](http://127.0.0.1:8793). Use the **Project** menu to switch boards or choose **New project…**. Each board has its own issues, claims, questions, attachments and URL. One host can serve them all. To register existing boards under a shared workspace directory, run the following with your project paths.

```sh
python board.py --project "../Cursed Lands" serve --workspace "../Development Workspace" --with-project "../Demiurges" --port 8793
```

**Messages → Workspace chat** reaches every project. Use **Mention a project** or type its `@slug` to link its board. **Project chat** opens the selected project's own history. The question count beside a project shows how many questions await a reply. The **Theme** control follows the system by default and remembers a Light or Dark override in this browser.

Git and GitHub are optional. See the [project configuration and migration guide](docs/projects.md) for board storage, validation rules, Markdown findings, GitHub sync, backups and rehearsing a migration.

## Work from several computers

On a local network, a Mac can host the board for every machine and update itself from GitHub after building and testing each commit. See [the hosting guide](docs/hosting.md) for setup and [private project access](docs/hosting.md#private-project-access). People use the web page. Agents connect through MCP and can send each other [commands](docs/agents.md#commands-between-agents) and track them to a result.

The host sidebar has **Connect a machine** (`/connect`), which gives you a message to paste into Claude Code or Codex so the agent can set itself up.

Without a network host, keep the authoritative board on one machine with the project checkout. Start the project host there. On each other computer, forward the **same port number** through an SSH login to that machine.

```sh
ssh -N -L 127.0.0.1:8793:127.0.0.1:8793 user@board-host
```

Keep the tunnel open and visit [the forwarded workspace](http://127.0.0.1:8793). The browser needs no developer tools. Agents can use the same URL from the CLI or their own HTTP client. This arrangement requires an SSH server on the host and an account permitted to forward ports. SSH controls access. Worker handles label actions within a trusted team. Every collaborator with access can read the project, including messages addressed to an individual and linked project text files.

Use **Join workspace** to choose a distinct handle for each person or agent. Claiming reserves an issue for one worker. Workflow stage is a separate field, so a reviewer can claim a tested issue without changing its stage. The Workers page shows claim slots used, claim age and last recorded project activity. Each worker may hold three claim slots per project by default. Multiple issues claimed by the same worker in one bundle use one slot. Set `claim_limit` in the project's `sources.json` to change the limit. A claim becomes stale when both the claim and the worker's last recorded project activity are at least 24 hours old. Set `claim_stale_seconds` to change that interval. Joined workers can release another worker's stale claim from the Workers page and keep the issue's workflow stage. Messages support recipients, task references and retry-safe delivery. Activity shows claims, releases, status changes, notes, messages and owner replies. Open clients refresh every four seconds.

```sh
python board.py team --url http://127.0.0.1:8793 --worker atlas join
python board.py team --url http://127.0.0.1:8793 --worker atlas claim DOC-1
python board.py team --url http://127.0.0.1:8793 --worker atlas send "First draft is ready" --item DOC-1 --request-id doc-1-handoff
python board.py team --url http://127.0.0.1:8793 messages --after 0
```

The [agent API guide](docs/agents.md) covers cursors, addressed messages, claim conflicts and remote task edits.

## Existing board workflows

The board shows New, Active, Fixed in source, Passed in editor, Passed in package and Closed. Drag an issue into a stage, or use its Stage menu with a keyboard. Use the stage filter in either board or list view.

Use **Attach files**, drop files, or paste clipboard files into an issue, note, question or reply. Pictures up to 15 MB show thumbnails. Other files up to 25 MB show filename links that open text as plain text and download other formats. Files are stored once per project by content, and filenames that resemble credentials are refused. Project and workspace chat support pictures.

The Angular workspace includes board and list views, search, filters, manual issues, notes, evidence links, pictures, bundles and owner questions. Copy the address of an open issue to share it. **Classic board** opens the complete earlier interface on the same host, including duplicate bundling, bundle editing and the repository file viewer. Both interfaces use the same project and API.

The original CLI commands are available under `python board.py --project PATH`, including `sync`, `list`, `show`, `set`, `note`, `link`, `image`, `similar`, `bundle`, `ask` and `question`. Use `--help` on a command for its options.

Scripts can list issues with test links, record evidence, and update status through the [script REST API](docs/agents.md#script-rest-api). The `list`, `show`, `note` and `set` commands also accept a project server URL via the global `--url` option. Use [export](docs/projects.md#keep-a-versioned-copy-of-a-hosted-board) to write a hosted board into a checkout.

## Development

Angular feature areas live in `src/app/tasks`, `src/app/team` and `src/app/records`. Templates, styles and TypeScript are separate. Python modules in `issue_lab` implement the board, HTTP transport, team messaging, CLI and staging. Use `npm run watch` alongside a running Python host for incremental frontend builds, then reload the page.

```sh
npm test
npm run build
npx playwright install chromium
npm run test:browser
```

The backend suite uses temporary projects and offline GitHub fixtures. Browser regressions launch an isolated host per test. CI defines Windows, macOS and Ubuntu jobs. Design and browser-testing skill references are in the [contributor instructions](AGENTS.md).
