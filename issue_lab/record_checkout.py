"""Refresh a private GitHub checkout and publish its record files as one snapshot."""
import base64
import os
import re
import subprocess
from pathlib import PurePosixPath, PureWindowsPath


def record_path(path):
    return (isinstance(path, str) and path and not PureWindowsPath(path).drive
            and all(part.lower() not in ("", ".", "..", ".git") for part in path.split("/"))
            and not any(char in path for char in "\\:\x00\n\r#?")
            and PurePosixPath(path).suffix.lower() in (".md", ".markdown"))


def catalog_path(path):
    """The changelog (Markdown) or test catalog (JSON) a checkout also carries."""
    return record_path(path) or (isinstance(path, str) and record_path(path[:-5] + ".md") and path.lower().endswith(".json"))


def fetch_records(directory, checkout, paths, extras=()):
    if not isinstance(checkout, dict):
        raise ValueError("record_checkout must be a JSON object")
    repo = checkout.get("repo", "")
    branch = checkout.get("branch", "main")
    if not isinstance(repo, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo) or any(
        part in (".", "..") for part in repo.split("/")
    ):
        raise ValueError("record_checkout.repo must be a GitHub owner/repository")
    if not isinstance(branch, str) or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_./-]*", branch):
        raise ValueError("record_checkout.branch must be a Git branch name")
    if not all(record_path(path) for path in paths):
        raise ValueError("Checkout records need repository-relative Markdown paths")
    if not all(catalog_path(path) for path in extras):
        raise ValueError("The changelog and test catalog need repository-relative Markdown or JSON paths")
    paths = set(paths) | set(extras)
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    token = env.get("BOARD_RECORDS_GITHUB_TOKEN")
    options = ["-c", "http.followRedirects=false"]
    if token:
        # Keep the credential out of URLs, command arguments, output and the checkout config.
        password = base64.b64encode(f"x-access-token:{token}".encode()).decode("ascii")
        env["AIBOARD_GIT_HEADER"] = f"Authorization: Basic {password}"
        options += ["--config-env=http.https://github.com/.extraHeader=AIBOARD_GIT_HEADER",
                    "-c", "credential.helper="]

    def git(*args):
        return subprocess.run(
            ["git", *options, *args], cwd=directory, env=env, check=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120,
        ).stdout

    directory.mkdir(parents=True, exist_ok=True)
    if not (directory / "HEAD").is_file():
        git("init", "--bare")
    url = f"https://github.com/{repo}.git"
    git("fetch", "--depth=1", "--no-tags", url, f"refs/heads/{branch}")
    commit = git("rev-parse", "FETCH_HEAD").decode().strip()
    if not paths:
        return commit, {}
    entries = git("--literal-pathspecs", "ls-tree", "-z", "-r", commit, "--", *sorted(paths))
    files = {}
    for entry in entries.split(b"\0"):
        if not entry:
            continue
        metadata, name = entry.split(b"\t", 1)
        mode, _, oid = metadata.split()
        path = name.decode("utf-8")
        if path not in paths or mode not in (b"100644", b"100755"):
            continue
        blob = oid.decode("ascii")
        if int(git("cat-file", "-s", blob)) > 4_000_000:
            raise ValueError(f"Checkout file exceeds 4 MB: {path}")
        files[path] = git("cat-file", "blob", blob).decode("utf-8")
    return commit, files
