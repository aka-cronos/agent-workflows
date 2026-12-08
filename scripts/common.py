"""Helpers shared by the workflow scripts: GitHub calls through `gh`, the
project's process file, path matching and step output."""

from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import sys
from typing import Iterable
from urllib.parse import quote

PROCESS_FILE = ".agents/process.json"
PROCESS_STATUSES = ("verify", "review/spec", "review/design", "review/interrogate", "risk")
REQUIRED_STATUSES = ("verify", "review/spec", "review/design", "risk")
GREEN_CONCLUSIONS = {"success", "neutral", "skipped"}

ZONE_LABELS = {
    "zone:money": ("b60205", "Touches code that moves money"),
    "zone:access": ("d93f0b", "Touches auth, permissions or tokens"),
    "zone:migrations": ("5319e7", "Touches the database schema or migrations"),
    "zone:ui": ("1d76db", "Changes what the user sees"),
}
EXEMPT_LABEL = ("exempt", "c2e0c6", "Dependency update or docs only: no agent review")
OWNER_EXEMPT_LABEL = ("owner-exempt", "0e8a16", "Owner override: skip agent review checks")


class GhError(RuntimeError):
    def __init__(self, args: list[str], code: int, stderr: str):
        super().__init__(f"gh {' '.join(args)} failed ({code}): {stderr.strip()}")
        self.stderr = stderr

    @property
    def not_found(self) -> bool:
        return "HTTP 404" in self.stderr

    @property
    def unprocessable(self) -> bool:
        return "HTTP 422" in self.stderr


def gh(*args: str, stdin: str | None = None) -> str:
    result = subprocess.run(["gh", *args], input=stdin, capture_output=True, text=True)
    if result.returncode != 0:
        raise GhError(list(args), result.returncode, result.stderr)
    return result.stdout


def api(path: str, method: str = "GET", body: dict | None = None, accept: str | None = None):
    args = ["api", path, "-X", method]
    if accept:
        args += ["-H", f"Accept: {accept}"]
    if body is not None:
        args += ["--input", "-"]
    out = gh(*args, stdin=json.dumps(body) if body is not None else None)
    if accept and "diff" in accept:
        return out
    return json.loads(out) if out.strip() else None


def api_list(path: str, key: str | None = None) -> list:
    """Every item of a paginated list endpoint. `key` names the array when the
    endpoint wraps it in an object (check runs, compare files)."""
    sep = "&" if "?" in path else "?"
    pages = json.loads(gh("api", f"{path}{sep}per_page=100", "--paginate", "--slurp"))
    items: list = []
    for page in pages:
        items.extend(page[key] if key else page)
    return items


def graphql(query: str, **variables) -> dict:
    args = ["api", "graphql", "-f", f"query={query}"]
    for name, value in variables.items():
        flag = "-F" if isinstance(value, int) else "-f"
        args += [flag, f"{name}={value}"]
    return json.loads(gh(*args))["data"]


def env(name: str) -> str:
    value = os.environ.get(name, "")
    if not value:
        sys.exit(f"missing environment variable {name}")
    return value


def load_process(repo: str, ref: str) -> dict | None:
    """The project's process file at `ref`, or None when the project has none."""
    try:
        data = api(f"repos/{repo}/contents/{PROCESS_FILE}?ref={quote(ref, safe='')}")
    except GhError as error:
        if error.not_found:
            return None
        raise
    return json.loads(base64.b64decode(data["content"]))


def _segment_regex(segment: str) -> str:
    out, i = "", 0
    while i < len(segment):
        char = segment[i]
        if char == "\\" and i + 1 < len(segment):
            out += re.escape(segment[i + 1])
            i += 2
            continue
        if char == "*":
            while i + 1 < len(segment) and segment[i + 1] == "*":
                i += 1
            out += "[^/]*"
        elif char == "?":
            out += "[^/]"
        elif char == "[":
            close = segment.find("]", i + 2)
            if close == -1:
                out += re.escape(char)
            else:
                body = segment[i + 1:close]
                if body.startswith("!"):
                    body = "^" + body[1:]
                out += "[" + body.replace("\\", "\\\\") + "]"
                i = close
        else:
            out += re.escape(char)
        i += 1
    return out


def compile_pattern(pattern: str) -> tuple[bool, bool, re.Pattern] | None:
    """(negated, directory only, regex) for one gitignore-style pattern, or None
    for a blank line or a comment."""
    pattern = pattern.strip()
    if not pattern or pattern.startswith("#"):
        return None
    negated = pattern.startswith("!")
    if negated:
        pattern = pattern[1:]
    elif pattern.startswith("\\"):
        pattern = pattern[1:]
    directory_only = pattern.endswith("/")
    pattern = pattern.rstrip("/")
    anchored = "/" in pattern
    segments = pattern.lstrip("/").split("/")
    body = ""
    for index, segment in enumerate(segments):
        last = index == len(segments) - 1
        if segment == "**":
            body += ".+" if last else "(?:.+/)?"
        else:
            body += _segment_regex(segment) + ("" if last else "/")
    prefix = "" if anchored else "(?:.+/)?"
    return negated, directory_only, re.compile(f"^{prefix}{body}$")


def match_paths(patterns: Iterable[str], paths: Iterable[str]) -> set[str]:
    """Paths matched by gitignore-style patterns (`**`, `*`, `?`, `[...]`, a
    trailing `/`, `!` negation, a slash anchoring to the root).

    Unlike `.gitignore`, the last pattern that matches a file decides, even when
    an earlier one matched a folder above it: `src/components/**` followed by
    `!src/**/*.test.tsx` leaves out tests at any depth."""
    compiled = [c for c in (compile_pattern(p) for p in patterns if p) if c]
    if not compiled:
        return set()
    matched = set()
    for path in (p for p in paths if p):
        parts = path.split("/")
        folders = ["/".join(parts[:n]) for n in range(1, len(parts))]
        decided = False
        for negated, directory_only, regex in compiled:
            hit = any(regex.match(folder) for folder in folders)
            if not hit and not directory_only:
                hit = bool(regex.match(path))
            if hit:
                decided = not negated
        if decided:
            matched.add(path)
    return matched


def latest_statuses(repo: str, sha: str) -> dict[str, dict]:
    """The newest commit status per context on `sha`."""
    latest: dict[str, dict] = {}
    for status in api_list(f"repos/{repo}/commits/{sha}/statuses"):
        latest.setdefault(status["context"], status)
    return latest


def set_status(repo: str, sha: str, context: str, state: str, description: str,
               target_url: str | None = None) -> None:
    body = {"state": state, "context": context, "description": description[:140]}
    if target_url:
        body["target_url"] = target_url
    api(f"repos/{repo}/statuses/{sha}", method="POST", body=body)


def checks_state(repo: str, sha: str) -> str:
    """`green` when every check run on `sha` finished well, `pending` while one
    still runs, `red` otherwise (also when there is none)."""
    runs = api_list(f"repos/{repo}/commits/{sha}/check-runs", key="check_runs")
    return summarize_checks(runs)


def summarize_checks(runs: list[dict]) -> str:
    if not runs:
        return "red"
    if any(run["status"] != "completed" for run in runs):
        return "pending"
    if all(run["conclusion"] in GREEN_CONCLUSIONS for run in runs):
        return "green"
    return "red"


def open_prs_for_sha(repo: str, sha: str) -> list[dict]:
    pulls = api(f"repos/{repo}/commits/{sha}/pulls") or []
    return [p for p in pulls if p["state"] == "open" and p["head"]["sha"] == sha]


def ensure_label(repo: str, name: str, color: str, description: str) -> None:
    try:
        api(f"repos/{repo}/labels", method="POST",
            body={"name": name, "color": color, "description": description})
    except GhError as error:
        if not error.unprocessable:
            raise


def log(message: str) -> None:
    print(message, flush=True)


def summary(lines: Iterable[str]) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    text = "\n".join(lines) + "\n"
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(text)
    else:
        print(text)
