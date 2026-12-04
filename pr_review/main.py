"""Entry points: `resolve` (decide whether to run, find the PR) and `run` (review and post)."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import textwrap
import uuid
from dataclasses import dataclass
from pathlib import Path

from .diff import FilePatch, render_diff, validate_comments
from .federation import FederationConfig, FederationError, OidcTokenWriter, apply_environment, oidc_available
from .github import GitHub, GitHubError
from .guard import DEFAULT_EXCLUDES, PathGuard, Redactor, matches_any, sanitize_checkout

TRUSTED_ASSOCIATIONS = {"OWNER", "MEMBER", "COLLABORATOR"}
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
SECRET_ENV = ["CPR_GITHUB_TOKEN", "GITHUB_TOKEN", "GH_TOKEN", "ACTIONS_RUNTIME_TOKEN",
              "ACTIONS_ID_TOKEN_REQUEST_TOKEN", "ACTIONS_ID_TOKEN_REQUEST_URL"]


def _bool(value: str | None, default: bool = False) -> bool:
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _lines(value: str | None) -> list[str]:
    return [ln.strip() for ln in (value or "").replace(",", "\n").splitlines() if ln.strip()]


@dataclass
class Config:
    repo: str
    github_token: str
    anthropic_key: str
    model: str = "claude-sonnet-5-5"
    effort: str = "medium"
    max_turns: int = 30
    max_budget_usd: float = 1.0
    max_diff_chars: int = 150_000
    excludes: list[str] | None = None
    instructions: str = ""
    instructions_file: str = ".github/claude-review.md"
    trigger_phrase: str = "/claude-review"
    review_drafts: bool = False
    min_severity: str = "minor"
    max_comments: int = 25
    dry_run: bool = False
    pr_number: int | None = None
    src_dir: Path = Path("_claude_review_src")
    state_file: Path = Path(os.environ.get("RUNNER_TEMP", "/tmp")) / "claude-pr-review.json"
    federation: FederationConfig | None = None

    @property
    def auth_mode(self) -> str:
        if self.federation and self.federation.configured:
            return "federation"
        return "api-key" if self.anthropic_key else "none"

    @classmethod
    def from_env(cls) -> "Config":
        e = os.environ
        excludes = (DEFAULT_EXCLUDES if _bool(e.get("CPR_DEFAULT_EXCLUDES"), True) else []) + _lines(e.get("CPR_EXCLUDE"))
        pr = e.get("CPR_PR_NUMBER", "").strip()
        return cls(
            repo=e.get("GITHUB_REPOSITORY", ""),
            github_token=e.get("CPR_GITHUB_TOKEN") or e.get("GITHUB_TOKEN", ""),
            anthropic_key=e.get("ANTHROPIC_API_KEY", ""),
            model=e.get("CPR_MODEL") or cls.model,
            effort=(e.get("CPR_EFFORT") or cls.effort).strip().lower(),
            max_turns=int(e.get("CPR_MAX_TURNS") or cls.max_turns),
            max_budget_usd=float(e.get("CPR_MAX_BUDGET_USD") or cls.max_budget_usd),
            max_diff_chars=int(e.get("CPR_MAX_DIFF_CHARS") or cls.max_diff_chars),
            excludes=excludes,
            instructions=e.get("CPR_INSTRUCTIONS", ""),
            instructions_file=e.get("CPR_INSTRUCTIONS_FILE", cls.instructions_file),
            trigger_phrase=e.get("CPR_TRIGGER_PHRASE") or cls.trigger_phrase,
            review_drafts=_bool(e.get("CPR_REVIEW_DRAFTS")),
            min_severity=(e.get("CPR_MIN_SEVERITY") or cls.min_severity).lower(),
            max_comments=int(e.get("CPR_MAX_COMMENTS") or cls.max_comments),
            dry_run=_bool(e.get("CPR_DRY_RUN")),
            pr_number=int(pr) if pr.isdigit() else None,
            src_dir=Path(e.get("CPR_SRC_DIR") or cls.src_dir),
            federation=FederationConfig(
                rule_id=e.get("CPR_FEDERATION_RULE_ID", "").strip(),
                organization_id=e.get("CPR_ORGANIZATION_ID", "").strip(),
                service_account_id=e.get("CPR_SERVICE_ACCOUNT_ID", "").strip(),
                workspace_id=e.get("CPR_WORKSPACE_ID", "").strip(),
            ),
        )


# --------------------------------------------------------------------------- outputs


def set_output(name: str, value: str) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    if not path:
        print(f"[output] {name}={value}")
        return
    with open(path, "a", encoding="utf-8") as fh:
        if "\n" in value:
            delim = f"EOF_{uuid.uuid4().hex}"
            fh.write(f"{name}<<{delim}\n{value}\n{delim}\n")
        else:
            fh.write(f"{name}={value}\n")


def step_summary(markdown: str) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(markdown + "\n")


def notice(msg: str) -> None:
    print(f"::notice title=claude-pr-review::{msg}")


# --------------------------------------------------------------------------- resolve


@dataclass
class Resolution:
    should_run: bool
    reason: str = ""
    pr_number: int | None = None
    head_sha: str = ""
    comment_id: int | None = None
    extra_instructions: str = ""
    error: bool = False  # misconfiguration: fail the job instead of skipping quietly


def resolve(cfg: Config, event_name: str, event: dict, gh: GitHub | None) -> Resolution:
    """Decide whether this event should trigger a review and which PR/commit to review."""
    fed = cfg.federation
    if fed and fed.configured:
        if fed.missing():
            return Resolution(False, "federation-rule-id is set but these inputs are empty: " + ", ".join(fed.missing()),
                              error=True)
        if not oidc_available():
            head = ((event.get("pull_request") or {}).get("head") or {}).get("repo") or {}
            if head.get("full_name") and head.get("full_name") != cfg.repo:
                return Resolution(False, "pull requests from forks can't get a GitHub OIDC token; "
                                         f"a maintainer can comment `{cfg.trigger_phrase}` instead")
            return Resolution(False, "federation is configured but the job has no GitHub OIDC token: add "
                                     "`permissions: id-token: write` to the workflow", error=True)
    elif not (cfg.anthropic_key or os.environ.get("CPR_HAS_KEY") == "true"):
        return Resolution(False, "no Claude credentials: ANTHROPIC_API_KEY is empty and federation isn't configured "
                                 "(secrets are not passed to pull requests from forks; "
                                 f"a maintainer can comment `{cfg.trigger_phrase}` instead)")

    if cfg.pr_number:  # explicit override, e.g. workflow_dispatch
        number, manual, extra, comment_id = cfg.pr_number, True, "", None
    elif event_name in {"pull_request", "pull_request_target"}:
        pr = event.get("pull_request") or {}
        number, manual, extra, comment_id = pr.get("number"), False, "", None
        if pr.get("draft") and not cfg.review_drafts:
            return Resolution(False, "draft PR (comment the trigger phrase or mark ready for review)")
    elif event_name == "issue_comment":
        issue = event.get("issue") or {}
        comment = event.get("comment") or {}
        if "pull_request" not in issue:
            return Resolution(False, "comment is not on a pull request")
        body = (comment.get("body") or "").strip()
        if not body.lower().startswith(cfg.trigger_phrase.lower()):
            return Resolution(False, "comment does not start with the trigger phrase")
        if comment.get("author_association") not in TRUSTED_ASSOCIATIONS:
            return Resolution(False, f"{comment.get('user', {}).get('login')} is not an owner, member or collaborator")
        number, manual = issue.get("number"), True
        extra, comment_id = body[len(cfg.trigger_phrase):].strip(), comment.get("id")
    else:
        return Resolution(False, f"unsupported event {event_name!r}")

    if not number:
        return Resolution(False, "could not determine the pull request number")
    if gh is None:
        return Resolution(False, "no GitHub client")
    pr = gh.pull(int(number))
    if pr.get("state") != "open":
        return Resolution(False, f"PR #{number} is {pr.get('state')}")
    if pr.get("draft") and not cfg.review_drafts and not manual:
        return Resolution(False, "draft PR")
    sha = pr["head"]["sha"]
    if not SHA_RE.match(sha):
        return Resolution(False, f"unexpected head sha {sha!r}")
    return Resolution(True, "ok", int(number), sha, comment_id, extra)


def cmd_resolve(cfg: Config) -> int:
    event_name = os.environ.get("GITHUB_EVENT_NAME", "")
    event_path = os.environ.get("GITHUB_EVENT_PATH")
    event = json.loads(Path(event_path).read_text()) if event_path and Path(event_path).exists() else {}
    gh = GitHub(cfg.github_token, cfg.repo) if cfg.github_token else None
    try:
        res = resolve(cfg, event_name, event, gh)
    except GitHubError as e:
        res = Resolution(False, str(e))
    set_output("should-run", "true" if res.should_run else "false")
    set_output("pr-number", str(res.pr_number or ""))
    set_output("head-sha", res.head_sha)
    set_output("skipped-reason", "" if res.should_run else res.reason)
    cfg.state_file.write_text(json.dumps(res.__dict__))
    if res.error:
        print(f"::error title=claude-pr-review::{res.reason}")
        return 1
    if not res.should_run:
        notice(f"Skipping review: {res.reason}")
        return 0
    print(f"Reviewing PR #{res.pr_number} at {res.head_sha[:12]} (auth: {cfg.auth_mode})")
    if res.comment_id and gh:
        try:
            gh.react_to_comment(res.comment_id, "eyes")
        except GitHubError as e:
            print(f"(could not add reaction: {e})")
    return 0


# --------------------------------------------------------------------------- run


def compose_body(review: dict, unanchored: list[dict], footer: str) -> str:
    risk = str(review.get("risk", "")).lower()
    icon = {"low": "🟢", "medium": "🟡", "high": "🔴"}.get(risk, "⚪")
    parts = [f"### Claude review: {icon} {risk or 'unrated'} risk", "", str(review.get("summary", "")).strip()]
    if unanchored:
        parts += ["", f"<details><summary>More findings ({len(unanchored)}) that couldn't be attached to diff lines</summary>", ""]
        for c in unanchored:
            where = f"`{c.get('path', '?')}`" + (f" line {c.get('line')}" if c.get("line") else "")
            if not c.get("severity"):  # already formatted (fallback after GitHub rejected inline comments)
                parts.append(f"- {where}:\n\n" + textwrap.indent(str(c.get("body", "")).strip(), "  "))
                continue
            title = f"**{c['title']}**: " if c.get("title") else ""
            parts.append(f"- **{str(c['severity']).title()}** {where}: {title}{str(c.get('body', '')).strip()}")
        parts += ["", "</details>"]
    parts += ["", f"<sub>{footer}</sub>"]
    return "\n".join(parts)


def scrub_environment() -> None:
    for name in SECRET_ENV:
        os.environ.pop(name, None)


def cmd_run(cfg: Config) -> int:
    from .agent import build_prompt, run_agent  # lazy: needs claude_agent_sdk

    state = json.loads(cfg.state_file.read_text()) if cfg.state_file.exists() else {}
    number = cfg.pr_number or state.get("pr_number")
    if not number:
        print("No PR to review (run `resolve` first or set CPR_PR_NUMBER).")
        return 1
    redact = Redactor([cfg.anthropic_key, cfg.github_token, os.environ.get("ACTIONS_ID_TOKEN_REQUEST_TOKEN", "")])
    gh = GitHub(cfg.github_token, cfg.repo)
    pr = gh.pull(int(number))
    head_sha = pr["head"]["sha"]
    if state.get("head_sha") and state["head_sha"] != head_sha:
        print(f"Note: PR head moved from {state['head_sha'][:12]} to {head_sha[:12]} since checkout; "
              "comments will be anchored to the checked-out commit.")
        head_sha = state["head_sha"]

    excludes = cfg.excludes or []
    files = [FilePatch.from_api(f) for f in gh.pull_files(int(number))]
    for f in files:
        f.excluded = matches_any(f.path, excludes)
    reviewable = [f for f in files if not f.excluded and f.patch]
    if not reviewable:
        notice("Nothing reviewable in this PR (all files excluded, binary, or empty).")
        set_output("comments-posted", "0")
        set_output("cost-usd", "0")
        return 0

    diff_text, clipped = render_diff(files, cfg.max_diff_chars)
    instructions = cfg.instructions
    if cfg.instructions_file:
        repo_rules = gh.file_at(cfg.instructions_file, pr["base"]["sha"])  # base branch: PR can't rewrite its own rules
        if repo_rules:
            instructions = f"{repo_rules}\n\n{instructions}".strip()
    if state.get("extra_instructions"):
        instructions = f"{instructions}\n\nRequested in the trigger comment: {state['extra_instructions']}".strip()

    src = cfg.src_dir.resolve()
    if not src.is_dir():
        print(f"Checkout directory {src} not found.")
        return 1
    if os.environ.get("GITHUB_ACTIONS") != "true" and os.environ.get("CPR_SCRATCH_CHECKOUT") != "1":
        print(f"Refusing to run outside GitHub Actions: the bot deletes .git, symlinks and excluded files in {src}. "
              "Point CPR_SRC_DIR at a throwaway clone and set CPR_SCRATCH_CHECKOUT=1.")
        return 1
    stats = sanitize_checkout(src, excludes)
    print(f"Sanitized checkout: removed {stats['symlinks']} symlinks and {stats['excluded']} excluded files")

    prompt = build_prompt(pr, diff_text, [f.path for f in files], clipped, instructions)
    print(f"Prompt: {len(prompt):,} chars across {len(reviewable)} reviewable files; model={cfg.model} effort={cfg.effort}")

    guard = PathGuard(src, excludes)
    writer: OidcTokenWriter | None = None
    if cfg.auth_mode == "federation":
        token_file = cfg.state_file.parent / "claude-pr-review-oidc.jwt"  # outside the checkout
        try:
            writer = OidcTokenWriter.from_env(token_file)
            writer.start()
        except (FederationError, OSError) as e:
            print(f"::error title=claude-pr-review::Could not get a GitHub OIDC token: {redact(str(e))}")
            return 1
        apply_environment(cfg.federation, token_file)
        print("Authenticating with Workload Identity Federation (no API key)")
    scrub_environment()
    effort = None if cfg.effort in {"none", "default"} else cfg.effort  # omit for models without effort support
    try:
        result = asyncio.run(run_agent(
            prompt, src, guard,
            model=cfg.model, effort=effort, max_turns=cfg.max_turns, max_budget_usd=cfg.max_budget_usd,
        ))
    finally:
        if writer:
            writer.stop()
    cost = f"${result.cost_usd:.2f}" if result.cost_usd is not None else "cost n/a"
    footer = (f"claude-pr-review · {cfg.model} · effort {cfg.effort} · {cost} · {result.turns} turns · "
              f"{len(result.tool_calls)} file lookups · {head_sha[:7]}")
    if guard.denials:
        print("Denied tool calls:\n  " + "\n  ".join(guard.denials))

    if result.review is None and result.subtype not in {"error_max_budget_usd", "error_max_turns"}:
        detail = "; ".join(result.errors) or result.text or "no structured review returned"
        if cfg.auth_mode == "federation" and re.search(r"auth|401|credential", detail, re.I):
            detail += (" | Federation hint: open Claude Console > Workload identity > Authentication history for the "
                       "deny reason (match_subject_prefix usually means the rule's subject doesn't match this event).")
        print(f"::error title=claude-pr-review::Review failed ({result.subtype}): {redact(detail)[:500]}")
        step_summary(f"## Claude PR review: #{number}\n\nFailed: `{result.subtype}`. {redact(detail)[:500]}\n")
        set_output("cost-usd", f"{result.cost_usd or 0:.4f}")
        set_output("comments-posted", "0")
        return 1

    if result.review is None:
        why = {
            "error_max_budget_usd": f"it hit the budget cap (${cfg.max_budget_usd:.2f}); raise `max-budget-usd` to allow more",
            "error_max_turns": f"it hit the turn limit ({cfg.max_turns}); raise `max-turns` to allow more",
        }.get(result.subtype, f"the agent ended with `{result.subtype}`")
        body = f"### Claude review: incomplete\n\nThe review stopped because {why}.\n\n<sub>{footer}</sub>"
        if result.errors:
            print("Agent errors: " + "; ".join(result.errors))
        review_comments: list[dict] = []
        unanchored: list[dict] = []
    else:
        validated = validate_comments(result.review.get("comments") or [], files, cfg.min_severity, cfg.max_comments)
        review_comments, unanchored = validated.inline, validated.unanchored
        body = compose_body(result.review, unanchored, footer)

    body = redact(body)
    if len(body) > 60_000:  # GitHub caps review bodies at 65,536 characters
        body = body[:60_000] + "\n\n…(truncated)"
    for c in review_comments:
        c["body"] = redact(c["body"])

    set_output("cost-usd", f"{result.cost_usd or 0:.4f}")
    set_output("comments-posted", str(len(review_comments)))
    step_summary(f"## Claude PR review: #{number}\n\n- Model: `{cfg.model}` (effort {cfg.effort}), auth: {cfg.auth_mode}\n"
                 f"- Cost: {cost}, {result.turns} turns, result `{result.subtype}`\n"
                 f"- Inline comments: {len(review_comments)}, other findings: {len(unanchored)}\n")

    if cfg.dry_run:
        print("--- DRY RUN: review not posted ---")
        print(body)
        for c in review_comments:
            print(f"\n[{c['path']}:{c.get('start_line', c['line'])}-{c['line']} {c['side']}]\n{c['body']}")
        return 0

    try:
        gh.create_review(int(number), head_sha, body, review_comments)
    except GitHubError as e:
        if e.status != 422 or not review_comments:
            raise
        print(f"GitHub rejected inline comments ({e}); posting them in the review body instead.")
        moved = [{"path": c["path"], "line": c["line"], "severity": "", "title": "", "body": c["body"]} for c in review_comments]
        body = redact(compose_body(result.review or {"summary": body}, unanchored + moved, footer))
        gh.create_review(int(number), head_sha, body, [])
        set_output("comments-posted", "0")
    print(f"Posted review on PR #{number}: {len(review_comments)} inline comments, {cost}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="pr_review")
    parser.add_argument("command", choices=["resolve", "run"])
    args = parser.parse_args(argv)
    cfg = Config.from_env()
    if not cfg.repo:
        print("GITHUB_REPOSITORY is not set")
        return 1
    return cmd_resolve(cfg) if args.command == "resolve" else cmd_run(cfg)


if __name__ == "__main__":
    sys.exit(main())
