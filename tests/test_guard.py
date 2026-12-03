import asyncio
import os

from pr_review.guard import DEFAULT_EXCLUDES, PathGuard, Redactor, matches_any, sanitize_checkout


def test_glob_matching():
    assert matches_any("package-lock.json", DEFAULT_EXCLUDES)
    assert matches_any("web/package-lock.json", DEFAULT_EXCLUDES)
    assert matches_any("tests/fixtures/participants.csv", DEFAULT_EXCLUDES)
    assert matches_any("./config/.env.production", DEFAULT_EXCLUDES)
    assert matches_any("frontend/dist/app.js", DEFAULT_EXCLUDES)
    assert not matches_any("src/app.py", DEFAULT_EXCLUDES)
    assert not matches_any(".github/workflows/ci.yml", DEFAULT_EXCLUDES)
    assert matches_any("studies/wells/export.json", ["studies/**/export.json"])
    assert not matches_any("studies/export.jsonl", ["studies/**/export.json"])


def make_repo(tmp_path):
    root = tmp_path / "src"
    (root / "app").mkdir(parents=True)
    (root / "app" / "main.py").write_text("print('hi')\n")
    (root / "data").mkdir()
    (root / "data" / "people.csv").write_text("id,name\n1,Ana\n")
    (root / ".env").write_text("SECRET=1\n")
    (root / ".git").mkdir()
    (root / ".git" / "config").write_text("[http]\nextraheader = AUTHORIZATION: basic xyz\n")
    outside = tmp_path / "outside.txt"
    outside.write_text("secret")
    os.symlink(outside, root / "app" / "link.txt")
    os.symlink(tmp_path, root / "escape_dir")
    return root, outside


def test_sanitize_checkout(tmp_path):
    root, outside = make_repo(tmp_path)
    stats = sanitize_checkout(root, DEFAULT_EXCLUDES)
    assert not (root / ".git").exists()
    assert not (root / "app" / "link.txt").exists() and not (root / "escape_dir").exists()
    assert not (root / "data" / "people.csv").exists()
    assert not (root / ".env").exists()
    assert (root / "app" / "main.py").exists()
    assert outside.exists()  # never touched the symlink target
    assert stats == {"symlinks": 2, "excluded": 2}


def test_path_guard(tmp_path):
    root, _ = make_repo(tmp_path)
    g = PathGuard(root, DEFAULT_EXCLUDES)
    assert g.check("Read", {"file_path": str(root / "app" / "main.py")}) is None
    assert g.check("Read", {"file_path": "app/main.py"}) is None
    assert "outside" in g.check("Read", {"file_path": "/proc/self/environ"})
    assert "outside" in g.check("Read", {"file_path": "../outside.txt"})
    assert "outside" in g.check("Read", {"file_path": "app/link.txt"})  # symlink resolves outside
    assert ".git" in g.check("Read", {"file_path": ".git/config"})
    assert "excluded" in g.check("Read", {"file_path": "data/people.csv"})
    assert "required" in g.check("Read", {})
    assert g.check("Grep", {"pattern": "TODO"}) is None
    assert g.check("Grep", {"pattern": "x", "path": "/etc"}) is not None
    assert g.check("Grep", {"pattern": "x", "glob": "../**"}) is not None
    assert g.check("Glob", {"pattern": "**/*.py"}) is None
    assert g.check("Glob", {"pattern": "/home/**"}) is not None
    assert g.check("Glob", {"pattern": "~/.ssh/*"}) is not None
    assert "not available" in g.check("Bash", {"command": "env"})
    assert "not available" in g.check("WebFetch", {"url": "https://example.com"})
    assert len(g.denials) == 12


def test_hook_output_shape(tmp_path):
    root, _ = make_repo(tmp_path)
    g = PathGuard(root, DEFAULT_EXCLUDES)
    allow = asyncio.run(g.hook({"tool_name": "Read", "tool_input": {"file_path": "app/main.py"}}, "t1", {"signal": None}))
    deny = asyncio.run(g.hook({"tool_name": "Bash", "tool_input": {"command": "env"}}, "t2", {"signal": None}))
    assert allow == {}
    assert deny["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert deny["hookSpecificOutput"]["hookEventName"] == "PreToolUse"


def test_redactor():
    r = Redactor(["sk-ant-api03-SUPERSECRETVALUE1234", "ghs_abcdefghijklmnopqrstuvwxyz0123", ""])
    text = "key sk-ant-api03-SUPERSECRETVALUE1234 tok ghs_abcdefghijklmnopqrstuvwxyz0123 other sk-ant-xyzxyzxyzxyzxyzxyz99"
    out = r(text)
    assert "SUPERSECRET" not in out and "ghs_" not in out and "xyzxyz" not in out
    assert out.count("[REDACTED]") == 3
