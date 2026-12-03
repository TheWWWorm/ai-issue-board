"""Live progress of a worker: short lines sent to the board's activity log as the work happens.

People follow them on the Workers page. Agent CLIs that stream JSON events (Claude Code with
``--output-format stream-json --verbose``) are turned into readable steps; any other output is
passed through line by line.
"""
from __future__ import annotations

import json
import sys
import threading
import time

LINE = 600  # characters per reported line


def clip(text: str, size: int = LINE) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= size else text[: size - 1] + "…"


class Reporter:
    """Batches activity lines and posts them from a background thread, so reporting never slows the work."""

    def __init__(self, post, every: float = 1.5):
        self.post, self.every = post, every
        self.pending: list[tuple[str, str]] = []
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.closed = False
        self.failing = False
        self.thread = threading.Thread(target=self.pump, daemon=True)
        self.thread.start()

    def say(self, line, item: str = "") -> None:
        """Report plain text (one entry per line) or an entry dict {kind, text, body}."""
        if isinstance(line, str):
            entries = [entry("step", t.rstrip()) for t in line.splitlines() if t.strip()]
        else:
            entries = [line] if (line.get("text") or line.get("body", "")).strip() else []
        if not entries:
            return
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S ") + (f"[{item}] " if item else "")
        for e in entries:
            marker = {"tool": "● ", "text": "● ", "result": "  ⎿ ", "error": "  ⎿ ✗ "}.get(e["kind"], "")
            print(stamp + marker + e["text"], file=sys.stderr, flush=True)
        with self.lock:
            self.pending.extend((item, e) for e in entries)
        self.wake.set()

    def flush(self) -> None:
        with self.lock:
            batch, self.pending = self.pending, []
        while batch:
            item = batch[0][0]
            lines = []
            while batch and batch[0][0] == item and len(lines) < 200:
                lines.append(batch.pop(0)[1])
            try:
                self.post(item, lines)
                self.failing = False
            except Exception as error:  # the board being briefly away must not stop the work
                if not self.failing:
                    print(f"board: could not report activity: {error}", file=sys.stderr, flush=True)
                self.failing = True

    def pump(self) -> None:
        while not self.closed:
            self.wake.wait()
            time.sleep(self.every)  # gather a burst of lines into one request
            self.wake.clear()
            self.flush()

    def close(self) -> None:
        self.flush()


def entry(kind: str, text: str, body: str = "") -> dict:
    return {"kind": kind, "text": text, "body": body}


def plural(count: int, word: str) -> str:
    return f"{count} {word}{'' if count == 1 else 's'}"


def content_text(content) -> str:
    if isinstance(content, list):
        return "\n".join(c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text")
    return content if isinstance(content, str) else ""


def diff(old: str, new: str) -> str:
    return "\n".join(["-" + line for line in old.splitlines()] + ["+" + line for line in new.splitlines()])


class Transcript:
    """Turns Claude Code stream-json events into entries shaped like its terminal view:
    a call such as Read(path) or Bash(command), then its result with any output or diff."""

    def __init__(self, root: str = ""):
        self.root = root
        self.calls: dict[str, tuple[str, dict]] = {}

    def path(self, value) -> str:
        value = str(value or "")
        return value[len(self.root) + 1:] if self.root and value.startswith(self.root + "/") else value

    def call(self, name: str, data: dict) -> dict:
        if name == "Read":
            return entry("tool", f"Read({self.path(data.get('file_path'))})")
        if name in ("Edit", "MultiEdit"):
            return entry("tool", f"Update({self.path(data.get('file_path'))})")
        if name == "Write":
            return entry("tool", f"Write({self.path(data.get('file_path'))})")
        if name == "NotebookEdit":
            return entry("tool", f"Update({self.path(data.get('notebook_path'))})")
        if name == "Bash":
            return entry("tool", f"Bash({clip(data.get('command', ''), 500)})")
        if name == "Glob":
            return entry("tool", f'Search(pattern: "{data.get("pattern", "")}"'
                         + (f', path: "{self.path(data["path"])}"' if data.get("path") else "") + ")")
        if name == "Grep":
            return entry("tool", f'Search(pattern: "{clip(data.get("pattern", ""), 200)}"'
                         + (f', path: "{self.path(data["path"])}"' if data.get("path") else "") + ")")
        if name == "TodoWrite":
            marks = {"completed": "☒", "in_progress": "◼"}
            return entry("tool", "Update Todos", "\n".join(f"{marks.get(t.get('status'), '☐')} {t.get('content', '')}"
                                                           for t in data.get("todos") or []))
        if name in ("WebFetch", "WebSearch"):
            return entry("tool", f"{name}({clip(data.get('url') or data.get('query', ''), 300)})")
        if name == "Task":
            return entry("tool", f"Task({clip(data.get('description', ''), 200)})")
        detail = ", ".join(f"{k}: {clip(json.dumps(v), 80)}" for k, v in list(data.items())[:3])
        return entry("tool", f"{name}({detail})")

    def result(self, name: str, data: dict, output: str, failed: bool) -> list[dict]:
        if failed:
            first, _, rest = output.strip().partition("\n")
            return [entry("error", clip(first, 300) or "Failed", rest[:8000])]
        lines = output.splitlines()
        if name == "Read":
            return [entry("result", f"Read {plural(len(lines), 'line')}")]
        if name in ("Edit", "MultiEdit"):
            edits = data.get("edits") or [data]
            body = "\n".join(diff(e.get("old_string", ""), e.get("new_string", "")) for e in edits)
            added = sum(line.startswith("+") for line in body.splitlines())
            removed = sum(line.startswith("-") for line in body.splitlines())
            return [entry("result", f"Updated {self.path(data.get('file_path'))} with {plural(added, 'addition')}"
                          f" and {plural(removed, 'removal')}", body)]
        if name == "Write":
            written = (data.get("content") or "").splitlines()
            return [entry("result", f"Wrote {plural(len(written), 'line')} to {self.path(data.get('file_path'))}",
                          "\n".join("+" + line for line in written[:200]))]
        if name == "TodoWrite":
            return []
        if name in ("Glob", "Grep"):
            found = [line for line in lines if line.strip()]
            noun = "file" if name == "Glob" or (data.get("output_mode") or "files_with_matches") == "files_with_matches" else "line"
            if found and found[0].startswith("Found "):
                found = found[1:]
            return [entry("result", f"Found {plural(len(found), noun)}", "\n".join(found)[:8000])]
        if not output.strip():
            return [entry("result", "(No content)")]
        first, _, rest = output.strip("\n").partition("\n")
        return [entry("result", clip(first, 400), rest[:8000])]

    def describe(self, event: dict) -> list[dict]:
        kind = event.get("type")
        if kind == "system" and event.get("subtype") == "init":
            return [entry("step", f"Agent started ({event.get('model', 'model unknown')})")]
        if kind == "assistant":
            found = []
            for part in (event.get("message") or {}).get("content") or []:
                if part.get("type") == "text" and part.get("text", "").strip():
                    found.append(entry("text", part["text"].strip()))
                elif part.get("type") == "tool_use":
                    name, data = part.get("name", "?"), part.get("input") or {}
                    self.calls[part.get("id", "")] = (name, data)
                    found.append(self.call(name, data))
            return found
        if kind == "user":
            found = []
            for part in (event.get("message") or {}).get("content") or []:
                if isinstance(part, dict) and part.get("type") == "tool_result":
                    name, data = self.calls.pop(part.get("tool_use_id", ""), ("?", {}))
                    found += self.result(name, data, content_text(part.get("content")), bool(part.get("is_error")))
            return found
        if kind == "result":
            seconds = round((event.get("duration_ms") or 0) / 1000)
            outcome = "finished" if not event.get("is_error") else f"stopped ({event.get('subtype', 'error')})"
            return [entry("step", f"Agent {outcome} after {event.get('num_turns', '?')} turns, {seconds // 60} min {seconds % 60} s")]
        return []


def describe(event: dict, root: str = "") -> list[dict]:
    """Entries for one event on its own (results then lack their call's details)."""
    return Transcript(root).describe(event)


class AgentOutput:
    """Collects an agent's output while reporting it: JSON events become entries, plain lines pass through."""

    def __init__(self, say, root: str):
        self.say = say
        self.transcript = Transcript(root)
        self.text: list[str] = []
        self.errors: list[str] = []
        self.result: str | None = None

    def stdout(self, line: str) -> None:
        stripped = line.strip()
        if stripped.startswith("{"):
            try:
                event = json.loads(stripped)
            except ValueError:
                event = None
            if isinstance(event, dict) and "type" in event:
                if event["type"] == "result" and isinstance(event.get("result"), str):
                    self.result = event["result"]
                for found in self.transcript.describe(event):
                    self.say(found)
                return
        self.text.append(line.rstrip("\n"))
        self.say(clip(line))

    def stderr(self, line: str) -> None:
        self.errors.append(line.rstrip("\n"))
        del self.errors[:-200]
        self.say(clip(line))

    def summary(self) -> str:
        if self.result is not None:
            return self.result.strip()
        return "\n".join(self.text).strip() or "\n".join(self.errors).strip()[-4000:]
