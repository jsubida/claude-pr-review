"""Sandboxing for the review agent: path containment, checkout sanitizing, and secret redaction."""

from __future__ import annotations

import os
import re
import shutil
from pathlib import Path

DEFAULT_EXCLUDES = [
    # Generated / vendored
    "**/package-lock.json", "**/yarn.lock", "**/pnpm-lock.yaml", "**/poetry.lock", "**/uv.lock",
    "**/Cargo.lock", "**/Gemfile.lock", "**/composer.lock", "**/Podfile.lock", "**/go.sum",
    "**/*.min.js", "**/*.min.css", "**/*.map",
    "**/node_modules/**", "**/vendor/**", "**/dist/**", "**/build/**",
    # Data files (keep participant data and fixtures out of the API)
    "**/*.csv", "**/*.tsv", "**/*.parquet", "**/*.xlsx", "**/*.xls", "**/*.sav", "**/*.dta",
    "**/*.sqlite", "**/*.sqlite3", "**/*.db", "**/*.dump",
    # Secrets
    "**/.env", "**/.env.*", "**/*.pem", "**/*.key", "**/*.p12", "**/*.pfx", "**/id_rsa*",
]

_glob_cache: dict[str, re.Pattern] = {}


def _glob_to_regex(pattern: str) -> re.Pattern:
    """Translate a gitignore-ish glob (supports **, *, ?) into a regex over POSIX paths."""
    if pattern in _glob_cache:
        return _glob_cache[pattern]
    p = pattern.strip().lstrip("/")
    i, out = 0, []
    while i < len(p):
        if p.startswith("**/", i):
            out.append(r"(?:.*/)?")
            i += 3
        elif p.startswith("**", i):
            out.append(r".*")
            i += 2
        elif p[i] == "*":
            out.append(r"[^/]*")
            i += 1
        elif p[i] == "?":
            out.append(r"[^/]")
            i += 1
        else:
            out.append(re.escape(p[i]))
            i += 1
    rx = re.compile("^" + "".join(out) + "$")
    _glob_cache[pattern] = rx
    return rx


def normalize_path(path: str) -> str:
    """POSIX-style repo-relative path without a leading './' or '/'."""
    path = path.replace(os.sep, "/")
    while path.startswith("./"):
        path = path[2:]
    return path.lstrip("/")


def matches_any(path: str, patterns: list[str]) -> bool:
    path = normalize_path(path)
    return any(_glob_to_regex(p).match(path) for p in patterns if p.strip())


def sanitize_checkout(root: Path, excludes: list[str]) -> dict[str, int]:
    """Remove anything the agent must never see before it starts.

    - .git (history, remotes, any credential config)
    - every symlink (a PR could point one at /proc/self/environ or ~/.ssh)
    - files matching the exclude globs (data files, secrets, lockfiles)
    """
    stats = {"symlinks": 0, "excluded": 0}
    git_dir = root / ".git"
    if git_dir.is_symlink() or git_dir.is_file():
        git_dir.unlink()
    elif git_dir.is_dir():
        shutil.rmtree(git_dir)
    for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        d = Path(dirpath)
        for name in list(dirnames):
            full = d / name
            if full.is_symlink():
                full.unlink()
                dirnames.remove(name)
                stats["symlinks"] += 1
        for name in filenames:
            full = d / name
            rel = full.relative_to(root).as_posix()
            if full.is_symlink():
                full.unlink()
                stats["symlinks"] += 1
            elif matches_any(rel, excludes):
                full.unlink()
                stats["excluded"] += 1
    return stats


class PathGuard:
    """Default-deny policy for the agent's tool calls: only Read/Grep/Glob inside the checkout."""

    ALLOWED_TOOLS = {"Read", "Grep", "Glob"}

    def __init__(self, root: Path, excludes: list[str]):
        self.root = Path(os.path.realpath(root))
        self.excludes = excludes
        self.denials: list[str] = []

    def _inside(self, candidate: str | None) -> tuple[bool, str]:
        if not candidate:
            return True, ""
        expanded = os.path.expanduser(candidate)
        full = expanded if os.path.isabs(expanded) else os.path.join(self.root, expanded)
        real = Path(os.path.realpath(full))
        if real != self.root and self.root not in real.parents:
            return False, f"{candidate!r} is outside the repository checkout"
        rel = real.relative_to(self.root).as_posix() if real != self.root else ""
        if rel == ".git" or rel.startswith(".git/"):
            return False, "the .git directory is off-limits"
        if rel and matches_any(rel, self.excludes):
            return False, f"{rel!r} is excluded from review"
        return True, ""

    @staticmethod
    def _unsafe_pattern(pattern: str | None) -> bool:
        if not pattern:
            return False
        return pattern.startswith(("/", "~")) or ".." in pattern.split("/")

    def check(self, tool: str, tool_input: dict) -> str | None:
        """Return a denial reason, or None to allow."""
        reason: str | None = None
        if tool not in self.ALLOWED_TOOLS:
            reason = f"tool {tool!r} is not available to the reviewer"
        elif tool == "Read":
            ok, why = self._inside(tool_input.get("file_path") or "")
            if not tool_input.get("file_path"):
                ok, why = False, "file_path is required"
            reason = None if ok else why
        else:  # Grep / Glob
            ok, why = self._inside(tool_input.get("path"))
            if not ok:
                reason = why
            elif self._unsafe_pattern(tool_input.get("glob")) or (
                tool == "Glob" and self._unsafe_pattern(tool_input.get("pattern"))
            ):
                reason = "patterns must be relative to the repository"
        if reason:
            self.denials.append(f"{tool}: {reason}")
        return reason

    async def hook(self, input_data: dict, tool_use_id: str | None, context: dict) -> dict:
        reason = self.check(input_data.get("tool_name", ""), input_data.get("tool_input") or {})
        if reason is None:
            return {}
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": reason,
            }
        }


SECRET_PATTERNS = [
    re.compile(r"sk-ant-[A-Za-z0-9_\-]{16,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}"),  # JWTs (OIDC tokens)
]


class Redactor:
    def __init__(self, secrets: list[str]):
        self.literals = sorted({s for s in secrets if s and len(s) >= 8}, key=len, reverse=True)

    def __call__(self, text: str) -> str:
        for s in self.literals:
            text = text.replace(s, "[REDACTED]")
        for rx in SECRET_PATTERNS:
            text = rx.sub("[REDACTED]", text)
        return text
