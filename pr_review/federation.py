"""Workload Identity Federation: keep a fresh GitHub OIDC token on disk for the Claude CLI.

The CLI reads ANTHROPIC_IDENTITY_TOKEN_FILE and exchanges the JWT for a short-lived Anthropic
token, re-reading the file on every refresh. GitHub's OIDC tokens live about 5 minutes and each
one can be exchanged only once (jti), so a background thread writes a new token every minute.
"""

from __future__ import annotations

import json
import os
import threading
import urllib.request
from dataclasses import dataclass
from pathlib import Path

AUDIENCE = "https://api.anthropic.com"
FEDERATION_ENV = (
    "ANTHROPIC_FEDERATION_RULE_ID",
    "ANTHROPIC_ORGANIZATION_ID",
    "ANTHROPIC_SERVICE_ACCOUNT_ID",
    "ANTHROPIC_WORKSPACE_ID",
    "ANTHROPIC_IDENTITY_TOKEN_FILE",
)


class FederationError(RuntimeError):
    pass


@dataclass
class FederationConfig:
    rule_id: str
    organization_id: str
    service_account_id: str
    workspace_id: str = ""

    @property
    def configured(self) -> bool:
        return bool(self.rule_id)

    def missing(self) -> list[str]:
        names = {"federation-rule-id": self.rule_id, "organization-id": self.organization_id,
                 "service-account-id": self.service_account_id}
        return [k for k, v in names.items() if not v]


def oidc_available() -> bool:
    return bool(os.environ.get("ACTIONS_ID_TOKEN_REQUEST_URL") and os.environ.get("ACTIONS_ID_TOKEN_REQUEST_TOKEN"))


class OidcTokenWriter:
    """Fetches GitHub OIDC tokens and keeps the newest one in a private file."""

    def __init__(self, request_url: str, request_token: str, path: Path, interval: float = 60.0):
        self._url = request_url
        self._token = request_token
        self.path = path
        self.interval = interval
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.last_error: str | None = None

    @classmethod
    def from_env(cls, path: Path, interval: float = 60.0) -> "OidcTokenWriter":
        url = os.environ.get("ACTIONS_ID_TOKEN_REQUEST_URL", "")
        token = os.environ.get("ACTIONS_ID_TOKEN_REQUEST_TOKEN", "")
        if not (url and token):
            raise FederationError(
                "GitHub didn't provide an OIDC token. Add `permissions: id-token: write` to the workflow "
                "(fork pull requests never get one)."
            )
        return cls(url, token, path, interval)

    def fetch(self) -> str:
        sep = "&" if "?" in self._url else "?"
        req = urllib.request.Request(f"{self._url}{sep}audience={AUDIENCE}")
        req.add_header("Authorization", f"Bearer {self._token}")
        req.add_header("Accept", "application/json")
        with urllib.request.urlopen(req, timeout=30) as resp:
            value = json.loads(resp.read()).get("value", "")
        if not value or value.count(".") != 2:
            raise FederationError("GitHub returned an unexpected OIDC token response")
        return value

    def write_once(self) -> None:
        jwt = self.fetch()
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(jwt)
        os.replace(tmp, self.path)  # atomic: the CLI never reads a half-written token

    def _loop(self) -> None:
        while not self._stop.wait(self.interval):
            try:
                self.write_once()
                self.last_error = None
            except Exception as e:  # keep the previous token; the CLI may still have time on it
                self.last_error = str(e)
                print(f"(OIDC token refresh failed: {e})", flush=True)

    def start(self) -> None:
        self.write_once()  # fail fast before the agent starts
        self._thread = threading.Thread(target=self._loop, name="oidc-token-writer", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass


def apply_environment(cfg: FederationConfig, token_file: Path) -> None:
    """Point the CLI at federation, and make sure no static credential outranks it."""
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_PROFILE"):
        os.environ.pop(name, None)  # these sit above federation in credential precedence
    os.environ["ANTHROPIC_FEDERATION_RULE_ID"] = cfg.rule_id
    os.environ["ANTHROPIC_ORGANIZATION_ID"] = cfg.organization_id
    os.environ["ANTHROPIC_SERVICE_ACCOUNT_ID"] = cfg.service_account_id
    if cfg.workspace_id:
        os.environ["ANTHROPIC_WORKSPACE_ID"] = cfg.workspace_id
    else:
        os.environ.pop("ANTHROPIC_WORKSPACE_ID", None)
    os.environ["ANTHROPIC_IDENTITY_TOKEN_FILE"] = str(token_file)
