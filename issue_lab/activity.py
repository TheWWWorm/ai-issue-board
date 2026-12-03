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

    def say(self, text: str, item: str = "") -> None:
        text = text.rstrip()
        if not text.strip():
            return
        print(time.strftime("%Y-%m-%dT%H:%M:%S ") + (f"[{item}] " if item else "") + text, file=sys.stderr, flush=True)
        with self.lock:
            self.pending.extend((item, line[:2000]) for line in text.splitlines() if line.strip())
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


def tool_step(name: str, data: dict, root: str) -> str:
    def path(value):
        value = str(value or "")
        return value[len(root) + 1:] if root and value.startswith(root + "/") else value

    if name == "Read":
        return f"Read {path(data.get('file_path'))}"
    if name in ("Edit", "MultiEdit", "Write", "NotebookEdit"):
        verb = "Write" if name == "Write" else "Edit"
        return f"{verb} {path(data.get('file_path') or data.get('notebook_path'))}"
    if name == "Bash":
        return "Run: " + clip(data.get("command", ""), 300)
    if name == "Glob":
        return f"Find files: {data.get('pattern', '')}"
    if name == "Grep":
        where = path(data.get("path", ""))
        return f"Search: {clip(data.get('pattern', ''), 200)}" + (f" in {where}" if where else "")
    if name == "TodoWrite":
        todos = data.get("todos") or []
        return "Plan: " + "; ".join(clip(t.get("content", ""), 80) + (" ✓" if t.get("status") == "completed" else "")
                                    for t in todos)[:LINE]
    if name in ("WebFetch", "WebSearch"):
        return f"{name}: {clip(data.get('url') or data.get('query', ''), 200)}"
    if name == "Task":
        return "Delegate: " + clip(data.get("description", ""), 200)
    return f"Use {name}"


def describe(event: dict, root: str = "") -> list[str]:
    """Readable steps for one Claude Code stream-json event."""
    kind = event.get("type")
    if kind == "system" and event.get("subtype") == "init":
        return [f"Agent started ({event.get('model', 'model unknown')})"]
    if kind == "assistant":
        steps = []
        for part in (event.get("message") or {}).get("content") or []:
            if part.get("type") == "text" and part.get("text", "").strip():
                steps.append("Says: " + clip(part["text"]))
            elif part.get("type") == "tool_use":
                steps.append(tool_step(part.get("name", "?"), part.get("input") or {}, root))
        return steps
    if kind == "user":
        steps = []
        for part in (event.get("message") or {}).get("content") or []:
            if isinstance(part, dict) and part.get("type") == "tool_result" and part.get("is_error"):
                content = part.get("content")
                if isinstance(content, list):
                    content = " ".join(c.get("text", "") for c in content if isinstance(c, dict))
                steps.append("  ↳ failed: " + clip(content or "", 300))
        return steps
    if kind == "result":
        seconds = round((event.get("duration_ms") or 0) / 1000)
        outcome = "finished" if not event.get("is_error") else f"stopped ({event.get('subtype', 'error')})"
        return [f"Agent {outcome} after {event.get('num_turns', '?')} turns, {seconds // 60} min {seconds % 60} s"]
    return []


class AgentOutput:
    """Collects an agent's output while reporting it: JSON events become steps, plain lines pass through."""

    def __init__(self, say, root: str):
        self.say, self.root = say, root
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
                for step in describe(event, self.root):
                    self.say(step)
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
