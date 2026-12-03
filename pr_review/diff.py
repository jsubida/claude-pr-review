"""Parse GitHub PR file patches, render them for the model, and validate comment anchors."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .guard import normalize_path

HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(.*)$")


@dataclass
class FilePatch:
    path: str
    status: str  # added | modified | removed | renamed | copied | changed | unchanged
    additions: int
    deletions: int
    patch: str | None  # None for binary / too-large files
    previous_path: str | None = None
    excluded: bool = False
    right_lines: set[int] = field(default_factory=set)  # commentable lines on the new side
    left_lines: set[int] = field(default_factory=set)  # commentable lines on the old side

    @classmethod
    def from_api(cls, item: dict) -> "FilePatch":
        fp = cls(
            path=item["filename"],
            status=item.get("status", "modified"),
            additions=int(item.get("additions", 0)),
            deletions=int(item.get("deletions", 0)),
            patch=item.get("patch"),
            previous_path=item.get("previous_filename"),
        )
        if fp.patch:
            fp.right_lines, fp.left_lines = commentable_lines(fp.patch)
        return fp


def commentable_lines(patch: str) -> tuple[set[int], set[int]]:
    """Return (right, left) line numbers that GitHub accepts for review comments."""
    right: set[int] = set()
    left: set[int] = set()
    old = new = 0
    in_hunk = False
    for raw in patch.split("\n"):
        m = HUNK_RE.match(raw)
        if m:
            old, new = int(m.group(1)), int(m.group(3))
            in_hunk = True
            continue
        if not in_hunk or raw.startswith("\\"):  # "\ No newline at end of file"
            continue
        if raw.startswith("+"):
            right.add(new)
            new += 1
        elif raw.startswith("-"):
            left.add(old)
            old += 1
        else:  # context line (leading space, or empty line inside a hunk)
            right.add(new)
            left.add(old)
            new += 1
            old += 1
    return right, left


def render_patch(patch: str) -> str:
    """Annotate each diff line with the number the model must use when commenting.

    R<n> = line n on the new side (added or unchanged), L<n> = line n on the old side (deleted).
    """
    out: list[str] = []
    old = new = 0
    in_hunk = False
    for raw in patch.split("\n"):
        m = HUNK_RE.match(raw)
        if m:
            old, new = int(m.group(1)), int(m.group(3))
            in_hunk = True
            out.append(raw)
            continue
        if not in_hunk:
            out.append(raw)
            continue
        if raw.startswith("\\"):
            out.append(raw)
        elif raw.startswith("+"):
            out.append(f"R{new:<5} +{raw[1:]}")
            new += 1
        elif raw.startswith("-"):
            out.append(f"L{old:<5} -{raw[1:]}")
            old += 1
        else:
            out.append(f"R{new:<5}  {raw[1:] if raw.startswith(' ') else raw}")
            new += 1
            old += 1
    return "\n".join(out)


def render_diff(files: list[FilePatch], max_chars: int) -> tuple[str, list[str]]:
    """Render all non-excluded patches within a character budget.

    Returns (rendered_text, paths_whose_diff_was_omitted_or_truncated).
    """
    per_file_cap = max(2_000, int(max_chars * 0.4))
    used = 0
    parts: list[str] = []
    clipped: list[str] = []
    for f in files:
        header = f"### {f.path} ({f.status}, +{f.additions} -{f.deletions})"
        if f.previous_path and f.previous_path != f.path:
            header += f" (renamed from {f.previous_path})"
        if f.excluded:
            parts.append(f"{header}\n[excluded from review by configuration]")
            continue
        if not f.patch:
            parts.append(f"{header}\n[no textual diff: binary, empty, or too large for the API]")
            continue
        body = render_patch(f.patch)
        if len(body) > per_file_cap:
            body = body[:per_file_cap] + "\n[... diff truncated; use Read to see the full file ...]"
            clipped.append(f.path)
        if used + len(body) > max_chars:
            parts.append(f"{header}\n[diff omitted to stay within budget; use Read to inspect this file]")
            clipped.append(f.path)
            continue
        used += len(body)
        parts.append(f"{header}\n```diff\n{body}\n```")
    return "\n\n".join(parts), clipped


SEVERITY_ORDER = {"nit": 0, "minor": 1, "major": 2, "critical": 3}


@dataclass
class ValidatedComments:
    inline: list[dict]
    unanchored: list[dict]


def validate_comments(
    comments: list[dict],
    files: list[FilePatch],
    min_severity: str,
    max_inline: int,
) -> ValidatedComments:
    """Keep comments GitHub will accept; move the rest to the review body."""
    by_path = {f.path: f for f in files if not f.excluded}
    floor = SEVERITY_ORDER.get(min_severity, 1)
    inline: list[dict] = []
    unanchored: list[dict] = []

    ranked = sorted(
        (c for c in comments if SEVERITY_ORDER.get(str(c.get("severity")), 1) >= floor),
        key=lambda c: -SEVERITY_ORDER.get(str(c.get("severity")), 1),
    )
    for c in ranked:
        f = by_path.get(normalize_path(str(c.get("path", ""))))
        side = "LEFT" if str(c.get("side", "RIGHT")).upper() == "LEFT" else "RIGHT"
        try:
            line = int(c.get("line"))
        except (TypeError, ValueError):
            unanchored.append(c)
            continue
        valid = (f.left_lines if side == "LEFT" else f.right_lines) if f else set()
        if not f or line not in valid or len(inline) >= max_inline:
            unanchored.append(c)
            continue
        entry = {"path": f.path, "line": line, "side": side, "body": format_comment(c)}
        start = c.get("start_line")
        if isinstance(start, int) and start < line and all(n in valid for n in range(start, line)):
            entry["start_line"] = start
            entry["start_side"] = side
        inline.append(entry)
    return ValidatedComments(inline=inline, unanchored=unanchored)


SEVERITY_LABEL = {
    "critical": "🔴 Critical",
    "major": "🟠 Major",
    "minor": "🟡 Minor",
    "nit": "⚪ Nit",
}


def format_comment(c: dict) -> str:
    label = SEVERITY_LABEL.get(str(c.get("severity")), "🟡 Minor")
    title = str(c.get("title", "")).strip()
    body = str(c.get("body", "")).strip()
    return f"**{label}: {title}**\n\n{body}" if title else f"**{label}**\n\n{body}"
