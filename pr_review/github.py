"""Minimal GitHub REST client (stdlib only)."""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request


class GitHubError(RuntimeError):
    def __init__(self, status: int, message: str):
        super().__init__(f"GitHub API {status}: {message}")
        self.status = status


class GitHub:
    def __init__(self, token: str, repo: str, api_url: str | None = None):
        self.token = token
        self.repo = repo
        self.api_url = (api_url or os.environ.get("GITHUB_API_URL") or "https://api.github.com").rstrip("/")

    def request(self, method: str, path: str, body: dict | None = None, accept: str | None = None):
        url = path if path.startswith("http") else f"{self.api_url}{path}"
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Authorization", f"Bearer {self.token}")
        req.add_header("Accept", accept or "application/vnd.github+json")
        req.add_header("X-GitHub-Api-Version", "2022-11-28")
        req.add_header("User-Agent", "claude-pr-review")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                raw = resp.read()
                if accept and "raw" in accept:
                    return raw.decode("utf-8", errors="replace")
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", errors="replace")[:2000]
            try:
                parsed = json.loads(detail)
                detail = parsed.get("message", detail)
                if parsed.get("errors"):
                    detail += f" {parsed['errors']}"
            except ValueError:
                pass
            raise GitHubError(e.code, detail) from None

    # --- endpoints -------------------------------------------------------

    def pull(self, number: int) -> dict:
        return self.request("GET", f"/repos/{self.repo}/pulls/{number}")

    def pull_files(self, number: int, limit: int = 3000) -> list[dict]:
        files: list[dict] = []
        page = 1
        while len(files) < limit:
            batch = self.request("GET", f"/repos/{self.repo}/pulls/{number}/files?per_page=100&page={page}")
            if not batch:
                break
            files.extend(batch)
            if len(batch) < 100:
                break
            page += 1
        return files[:limit]

    def file_at(self, path: str, ref: str) -> str | None:
        quoted = urllib.parse.quote(path.lstrip("/"))
        try:
            return self.request(
                "GET",
                f"/repos/{self.repo}/contents/{quoted}?ref={urllib.parse.quote(ref)}",
                accept="application/vnd.github.raw+json",
            )
        except GitHubError as e:
            if e.status == 404:
                return None
            raise

    def create_review(self, number: int, commit_id: str, body: str, comments: list[dict]) -> dict:
        payload: dict = {"commit_id": commit_id, "event": "COMMENT", "body": body}
        if comments:
            payload["comments"] = comments
        return self.request("POST", f"/repos/{self.repo}/pulls/{number}/reviews", payload)

    def react_to_comment(self, comment_id: int, content: str = "eyes") -> None:
        self.request(
            "POST", f"/repos/{self.repo}/issues/comments/{comment_id}/reactions", {"content": content}
        )
