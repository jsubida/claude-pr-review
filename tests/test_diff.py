from pr_review.diff import FilePatch, commentable_lines, render_diff, render_patch, validate_comments

PATCH = """@@ -10,5 +10,6 @@ def handler(event):
     user = load(event)
-    log.info(user.email)
+    log.info("loaded user %s", user.id)
+    audit(user.id)
     return user

\\ No newline at end of file"""


def fp(path="app/handler.py", patch=PATCH, **kw):
    return FilePatch.from_api({"filename": path, "status": "modified", "additions": 2, "deletions": 1, "patch": patch, **kw})


def test_commentable_lines():
    right, left = commentable_lines(PATCH)
    assert right == {10, 11, 12, 13, 14}
    assert left == {10, 11, 12, 13}


def test_render_patch_labels_lines():
    out = render_patch(PATCH).splitlines()
    assert out[0].startswith("@@ -10,5 +10,6 @@")
    assert out[1].startswith("R10") and "user = load(event)" in out[1]
    assert out[2].startswith("L11") and "-    log.info(user.email)" in out[2]
    assert out[3].startswith("R11") and "+    log.info" in out[3]
    assert out[4].startswith("R12")
    assert out[5].startswith("R13") and "return user" in out[5]
    assert out[-1].startswith("\\")


def test_render_diff_budget_and_excluded():
    big = "@@ -1,1 +1,2000 @@\n" + "\n".join(f"+line {i}" for i in range(2000))
    files = [fp("a.py", big), fp("data.csv"), fp("b.py")]
    files[1].excluded = True
    text, clipped = render_diff(files, max_chars=6000)
    assert "### data.csv" in text and "excluded from review" in text
    assert "a.py" in clipped  # truncated per-file
    assert "### b.py" in text


def test_validate_comments_anchoring_and_severity():
    files = [fp()]
    comments = [
        {"path": "app/handler.py", "line": 11, "side": "RIGHT", "severity": "major", "title": "t1", "body": "b1"},
        {"path": "./app/handler.py", "line": 11, "side": "LEFT", "severity": "critical", "title": "t2", "body": "b2"},
        {"path": "app/handler.py", "line": 99, "side": "RIGHT", "severity": "major", "title": "t3", "body": "b3"},
        {"path": "other.py", "line": 1, "side": "RIGHT", "severity": "major", "title": "t4", "body": "b4"},
        {"path": "app/handler.py", "line": 12, "side": "RIGHT", "severity": "nit", "title": "t5", "body": "b5"},
        {"path": "app/handler.py", "line": 13, "start_line": 11, "side": "RIGHT", "severity": "minor", "title": "t6", "body": "b6"},
    ]
    v = validate_comments(comments, files, min_severity="minor", max_inline=10)
    titles_inline = [c["body"].split("\n")[0] for c in v.inline]
    assert len(v.inline) == 3
    assert "Critical: t2" in titles_inline[0]  # sorted by severity
    assert {c["side"] for c in v.inline} == {"LEFT", "RIGHT"}
    multi = [c for c in v.inline if "t6" in c["body"]][0]
    assert multi["start_line"] == 11 and multi["start_side"] == "RIGHT"
    assert {c["title"] for c in v.unanchored} == {"t3", "t4"}  # nit dropped entirely


def test_validate_respects_max_inline_and_dotfiles():
    files = [fp(".github/workflows/ci.yml")]
    comments = [{"path": ".github/workflows/ci.yml", "line": n, "side": "RIGHT", "severity": "major", "title": f"t{n}", "body": "x"} for n in (10, 11, 12)]
    v = validate_comments(comments, files, min_severity="nit", max_inline=2)
    assert len(v.inline) == 2 and len(v.unanchored) == 1
    assert v.inline[0]["path"] == ".github/workflows/ci.yml"
