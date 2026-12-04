import json
import os
import stat
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

import pytest

from pr_review import agent as agent_mod
from pr_review import federation as fed
from pr_review import main as m
from pr_review.agent import AgentResult

from .test_main import SHA, FakeGitHub, cfg  # noqa: F401  (fixtures/helpers)


@pytest.fixture
def oidc_server():
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            q = parse_qs(urlparse(self.path).query)
            calls.append({"auth": self.headers.get("Authorization"), "audience": q.get("audience", [""])[0]})
            n = len(calls)
            body = json.dumps({"value": f"eyJhbGciOiJSUzI1NiJ9.eyJqdGkiOiJ{n:04d}xxxx.signature{n:04d}xxxx"}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{srv.server_port}/token?api-version=2.0", calls
    srv.shutdown()


def test_writer_fetches_refreshes_and_cleans_up(tmp_path, oidc_server):
    url, calls = oidc_server
    path = tmp_path / "oidc.jwt"
    w = fed.OidcTokenWriter(url, "req-token", path, interval=0.05)
    w.start()
    first = path.read_text()
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    time.sleep(0.3)
    assert path.read_text() != first  # rotated
    w.stop()
    assert not path.exists()
    assert calls[0] == {"auth": "Bearer req-token", "audience": "https://api.anthropic.com"}
    assert len(calls) >= 3


def test_writer_requires_oidc_env(tmp_path, monkeypatch):
    monkeypatch.delenv("ACTIONS_ID_TOKEN_REQUEST_URL", raising=False)
    with pytest.raises(fed.FederationError, match="id-token: write"):
        fed.OidcTokenWriter.from_env(tmp_path / "x")


def test_apply_environment_removes_static_credentials(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-leftover")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "x")
    monkeypatch.setenv("ANTHROPIC_WORKSPACE_ID", "stale")
    c = fed.FederationConfig("fdrl_1", "org-uuid", "svac_1")
    fed.apply_environment(c, tmp_path / "t.jwt")
    assert "ANTHROPIC_API_KEY" not in os.environ and "ANTHROPIC_AUTH_TOKEN" not in os.environ
    assert "ANTHROPIC_WORKSPACE_ID" not in os.environ
    assert os.environ["ANTHROPIC_FEDERATION_RULE_ID"] == "fdrl_1"
    assert os.environ["ANTHROPIC_IDENTITY_TOKEN_FILE"].endswith("t.jwt")
    for name in fed.FEDERATION_ENV:
        monkeypatch.delenv(name, raising=False)


def fcfg(tmp_path, **kw):
    return cfg(tmp_path, anthropic_key="", federation=fed.FederationConfig("fdrl_1", "org-uuid", "svac_1"), **kw)


def test_resolve_federation(tmp_path, monkeypatch):
    ev = {"pull_request": {"number": 7, "head": {"repo": {"full_name": "o/r"}}}}
    monkeypatch.delenv("ACTIONS_ID_TOKEN_REQUEST_URL", raising=False)
    monkeypatch.delenv("ACTIONS_ID_TOKEN_REQUEST_TOKEN", raising=False)
    r = m.resolve(fcfg(tmp_path), "pull_request", ev, FakeGitHub())
    assert not r.should_run and r.error and "id-token: write" in r.reason

    fork = {"pull_request": {"number": 7, "head": {"repo": {"full_name": "someone/r"}}}}
    r = m.resolve(fcfg(tmp_path), "pull_request", fork, FakeGitHub())
    assert not r.should_run and not r.error and "forks" in r.reason

    monkeypatch.setenv("ACTIONS_ID_TOKEN_REQUEST_URL", "http://x")
    monkeypatch.setenv("ACTIONS_ID_TOKEN_REQUEST_TOKEN", "y")
    r = m.resolve(fcfg(tmp_path), "pull_request", ev, FakeGitHub())
    assert r.should_run

    partial = cfg(tmp_path, anthropic_key="", federation=fed.FederationConfig("fdrl_1", "", "svac_1"))
    r = m.resolve(partial, "pull_request", ev, FakeGitHub())
    assert r.error and "organization-id" in r.reason


def test_run_with_federation(tmp_path, monkeypatch):
    monkeypatch.setenv("CPR_SCRATCH_CHECKOUT", "1")
    src = tmp_path / "src"
    src.mkdir()
    (src / "app.py").write_text("import os\nprint(os.environ)\nx = 1\n")
    gh = FakeGitHub()
    monkeypatch.setattr(m, "GitHub", lambda *a, **kw: gh)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-should-be-removed-0000000000")
    monkeypatch.setenv("ACTIONS_ID_TOKEN_REQUEST_URL", "http://x")
    monkeypatch.setenv("ACTIONS_ID_TOKEN_REQUEST_TOKEN", "y" * 40)

    events = []

    class FakeWriter:
        @classmethod
        def from_env(cls, path, interval=60.0):
            events.append(("from_env", os.environ.get("ACTIONS_ID_TOKEN_REQUEST_TOKEN")))
            inst = cls()
            inst.path = path
            return inst

        def start(self):
            self.path.write_text("eyJ.a.b")
            events.append("start")

        def stop(self):
            events.append("stop")

    monkeypatch.setattr(m, "OidcTokenWriter", FakeWriter)
    seen = {}

    async def run(prompt, cwd, guard, **kw):
        seen["env"] = {k: os.environ.get(k) for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_IDENTITY_TOKEN_FILE",
                                                      "ANTHROPIC_FEDERATION_RULE_ID", "ACTIONS_ID_TOKEN_REQUEST_TOKEN")}
        seen["token_file_readable_by_agent"] = guard.check("Read", {"file_path": os.environ["ANTHROPIC_IDENTITY_TOKEN_FILE"]})
        return AgentResult(review={"summary": "ok", "risk": "low", "comments": []}, subtype="success", cost_usd=0.01, turns=1)

    monkeypatch.setattr(agent_mod, "run_agent", run)
    assert m.cmd_run(fcfg(tmp_path, pr_number=5)) == 0
    assert events == [("from_env", "y" * 40), "start", "stop"]
    assert seen["env"]["ANTHROPIC_API_KEY"] is None
    assert seen["env"]["ANTHROPIC_FEDERATION_RULE_ID"] == "fdrl_1"
    assert seen["env"]["ACTIONS_ID_TOKEN_REQUEST_TOKEN"] is None  # scrubbed before the agent starts
    assert seen["token_file_readable_by_agent"]  # outside the checkout -> denied
    assert len(gh.reviews) == 1
    for name in fed.FEDERATION_ENV:
        monkeypatch.delenv(name, raising=False)


def test_jwt_redaction():
    from pr_review.guard import Redactor
    jwt = "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJyZXBvOm8vcjpwdWxsX3JlcXVlc3QifQ.c2lnbmF0dXJlc2lnbmF0dXJl"
    assert jwt not in Redactor([])(f"token={jwt}")
