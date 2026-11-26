"""Coverage + regression tests for the fs tool (tools/filesystem.py).

Every test verifies against the filesystem itself (the ground truth) wherever a
side effect exists, and against the returned payload for read-only actions.
"""
import base64
import hashlib
import io
from pathlib import Path

import pytest

import tools.filesystem as fsmod


# ------------------------------- read / write -------------------------------

async def test_write_then_read_roundtrip(tmp_path):
    p = tmp_path / "a.txt"
    r = await fsmod.fs(action="write", path=str(p), content="hello world\n")
    assert r["success"] is True
    r = await fsmod.fs(action="read", path=str(p))
    assert r["success"] is True
    assert r["content"] == "hello world\n"
    assert r["total_lines"] == 1


async def test_read_missing_file(tmp_path):
    r = await fsmod.fs(action="read", path=str(tmp_path / "nope.txt"))
    assert r["success"] is False
    assert "not found" in r["error"].lower()


async def test_read_offset_limit(tmp_path):
    p = tmp_path / "multi.txt"
    p.write_text("l1\nl2\nl3\nl4\n", encoding="utf-8")
    r = await fsmod.fs(action="read", path=str(p), offset=2, limit=2)
    assert r["success"] is True
    assert r["content"] == "l2\nl3\n"
    assert r["offset"] == 2
    assert r["lines_returned"] == 2
    assert r["has_more"] is True


async def test_write_append(tmp_path):
    p = tmp_path / "b.txt"
    await fsmod.fs(action="write", path=str(p), content="one\n")
    await fsmod.fs(action="write", path=str(p), content="two\n", mode="append")
    assert p.read_text(encoding="utf-8") == "one\ntwo\n"


async def test_write_insert(tmp_path):
    p = tmp_path / "c.txt"
    p.write_text("a\nb\nc\n", encoding="utf-8")
    await fsmod.fs(action="write", path=str(p), content="X\n", mode="insert", offset=2)
    assert p.read_text(encoding="utf-8") == "a\nX\nb\nc\n"


async def test_write_replace_lines(tmp_path):
    p = tmp_path / "d.txt"
    p.write_text("a\nb\nc\n", encoding="utf-8")
    r = await fsmod.fs(action="write", path=str(p), content="B\n",
                       mode="replace_lines", offset=2, limit=1)
    assert r["success"] is True
    assert p.read_text(encoding="utf-8") == "a\nB\nc\n"


@pytest.mark.regression
async def test_replace_lines_requires_positive_limit(tmp_path):
    # REGRESSION: replace_lines + limit=0 once silently acted as insert; it must
    # now hard-error rather than corrupt the file. (session 624fdb76, 2025-12-08)
    p = tmp_path / "e.txt"
    p.write_text("a\nb\nc\n", encoding="utf-8")
    r = await fsmod.fs(action="write", path=str(p), content="X\n",
                       mode="replace_lines", offset=1, limit=0)
    assert r["success"] is False
    assert "limit > 0" in r["error"]
    assert p.read_text(encoding="utf-8") == "a\nb\nc\n"  # untouched


@pytest.mark.regression
async def test_overwrite_atomic_no_tmp_litter(tmp_path):
    # REGRESSION: overwrite must be atomic (temp + os.replace) and leave no
    # partial/temp files behind. (audit 8df5b5e1: non-atomic overwrite = corruption)
    p = tmp_path / "atomic.txt"
    await fsmod.fs(action="write", path=str(p), content="v1\n")
    await fsmod.fs(action="write", path=str(p), content="v2 longer content\n")
    assert p.read_text(encoding="utf-8") == "v2 longer content\n"
    leftovers = [f.name for f in tmp_path.iterdir() if f.is_file() and f.name != "atomic.txt"]
    assert leftovers == [], f"unexpected temp litter: {leftovers}"


# ---------------------------------- edit ------------------------------------

async def test_edit_single(tmp_path):
    p = tmp_path / "s.py"
    p.write_text("x = 1\ny = 2\n", encoding="utf-8")
    r = await fsmod.fs(action="edit", path=str(p),
                       edits=[{"old_text": "x = 1", "new_text": "x = 42"}])
    assert r["success"] is True
    assert r["edits_applied"] == 1
    assert p.read_text(encoding="utf-8") == "x = 42\ny = 2\n"


@pytest.mark.regression
async def test_edit_multiple_sequential(tmp_path):
    # REGRESSION: multiple edits once duplicated / overwrote code (off-by-1).
    # They must apply cleanly in sequence. (session 4c9451c7, 2025-11-30)
    p = tmp_path / "m.py"
    p.write_text("a = 1\nb = 2\nc = 3\n", encoding="utf-8")
    r = await fsmod.fs(action="edit", path=str(p), edits=[
        {"old_text": "a = 1", "new_text": "a = 10"},
        {"old_text": "c = 3", "new_text": "c = 30"},
    ])
    assert r["success"] is True
    assert r["edits_applied"] == 2
    assert p.read_text(encoding="utf-8") == "a = 10\nb = 2\nc = 30\n"


@pytest.mark.regression
async def test_edit_all_or_nothing_on_failure(tmp_path):
    # REGRESSION: one failing edit in a batch must leave the file byte-for-byte
    # untouched (atomic all-or-nothing), never half-applied. (session 4c9451c7)
    p = tmp_path / "f.py"
    original = "a = 1\nb = 2\n"
    p.write_text(original, encoding="utf-8")
    r = await fsmod.fs(action="edit", path=str(p), edits=[
        {"old_text": "a = 1", "new_text": "a = 10"},
        {"old_text": "NOPE_not_present", "new_text": "whatever"},
    ])
    assert r["success"] is False
    assert r["edits_failed"] == 1
    assert p.read_text(encoding="utf-8") == original


async def test_edit_dry_run_writes_nothing(tmp_path):
    p = tmp_path / "dr.py"
    p.write_text("x = 1\n", encoding="utf-8")
    r = await fsmod.fs(action="edit", path=str(p),
                       edits=[{"old_text": "x = 1", "new_text": "x = 2"}], dry_run=True)
    assert r["success"] is True
    assert r["dry_run"] is True
    assert r["changes_made"] is True
    assert r["diff"]
    assert p.read_text(encoding="utf-8") == "x = 1\n"


async def test_edit_text_not_found(tmp_path):
    p = tmp_path / "nf.py"
    p.write_text("x = 1\n", encoding="utf-8")
    r = await fsmod.fs(action="edit", path=str(p),
                       edits=[{"old_text": "zzz", "new_text": "q"}])
    assert r["success"] is False
    assert r["edits_failed"] == 1
    assert p.read_text(encoding="utf-8") == "x = 1\n"


@pytest.mark.regression
async def test_edit_ambiguous_match_fails_and_writes_nothing(tmp_path):
    # REGRESSION: edit silently replaced the first of several matches, so it could
    # change the wrong occurrence. It now fails and names the lines. (2026-11-04)
    p = tmp_path / "dup.txt"
    p.write_bytes(b"dup\ndup\nkeep\n")
    r = await fsmod.fs(action="edit", path=str(p),
                       edits=[{"old_text": "dup", "new_text": "X"}])
    assert r["success"] is False
    assert "2 times" in r["match_results"][0]["reason"]
    assert "[1, 2]" in r["match_results"][0]["reason"]
    assert p.read_bytes() == b"dup\ndup\nkeep\n"


async def test_edit_replace_all(tmp_path):
    p = tmp_path / "dup.txt"
    p.write_bytes(b"dup\ndup\nkeep\n")
    r = await fsmod.fs(action="edit", path=str(p),
                       edits=[{"old_text": "dup", "new_text": "X", "replace_all": True}])
    assert r["success"] is True
    assert r["match_results"][0]["replacements"] == 2
    assert p.read_bytes() == b"X\nX\nkeep\n"


async def test_edit_missing_file(tmp_path):
    r = await fsmod.fs(action="edit", path=str(tmp_path / "ghost.txt"),
                       edits=[{"old_text": "a", "new_text": "b"}])
    assert r["success"] is False
    assert "not found" in r["error"].lower()


@pytest.mark.regression
async def test_edit_does_not_reindent_new_text(tmp_path):
    # REGRESSION: edit re-indented new_text to match old_text, which made dedenting
    # impossible. new_text now lands exactly as sent. (2026-11-04)
    p = tmp_path / "ind.txt"
    p.write_bytes(b"class A:\n    keep = 1\n    other = 2\n")
    r = await fsmod.fs(action="edit", path=str(p),
                       edits=[{"old_text": "    keep = 1\n", "new_text": "top_level = 1\n"}])
    assert r["success"] is True
    assert p.read_bytes() == b"class A:\ntop_level = 1\n    other = 2\n"


# ----------------------- delete / copy / move / dirs ------------------------

async def test_delete_file(tmp_path):
    p = tmp_path / "del.txt"
    p.write_text("bye\n", encoding="utf-8")
    r = await fsmod.fs(action="delete", path=str(p))
    assert r["success"] is True
    assert not p.exists()


async def test_copy_file(tmp_path):
    src = tmp_path / "src.txt"
    src.write_text("data\n", encoding="utf-8")
    dst = tmp_path / "dst.txt"
    r = await fsmod.fs(action="copy", path=str(src), destination=str(dst))
    assert r["success"] is True
    assert dst.read_text(encoding="utf-8") == "data\n"
    assert src.exists()


async def test_move_file(tmp_path):
    src = tmp_path / "mv.txt"
    src.write_text("x\n", encoding="utf-8")
    dst = tmp_path / "moved.txt"
    r = await fsmod.fs(action="move", path=str(src), destination=str(dst))
    assert r["success"] is True
    assert dst.exists() and not src.exists()


async def test_mkdir_and_rmdir(tmp_path):
    d = tmp_path / "newdir"
    r = await fsmod.fs(action="mkdir", path=str(d))
    assert r["success"] is True and d.is_dir()
    r = await fsmod.fs(action="rmdir", path=str(d))
    assert r["success"] is True and not d.exists()


@pytest.mark.regression
async def test_rmdir_refuses_danger_path():
    # REGRESSION: rmdir must refuse drive roots / home - the only guardrail in an
    # otherwise unsandboxed tool. (audit 8df5b5e1: guard once only covered C:.)
    # Home is guaranteed to be in the danger list; the refusal happens before any
    # deletion, and a non-recursive rmdir of a non-empty dir would fail anyway.
    r = await fsmod.fs(action="rmdir", path=str(Path.home()))
    assert r["success"] is False


# --------------------------- list / tree / search ---------------------------

async def test_list_directory(tmp_path):
    (tmp_path / "f1.txt").write_text("a", encoding="utf-8")
    (tmp_path / "sub").mkdir()
    r = await fsmod.fs(action="list", path=str(tmp_path))
    assert r["success"] is True
    assert "f1.txt" in r["items"] and "sub" in r["items"]


async def test_list_directory_metadata(tmp_path):
    (tmp_path / "f1.txt").write_text("abc", encoding="utf-8")
    r = await fsmod.fs(action="list", path=str(tmp_path), include_metadata=True)
    assert r["success"] is True
    entry = next(e for e in r["items"] if e["name"] == "f1.txt")
    assert entry["type"] == "file"
    assert entry["size"] == 3


async def test_tree(tmp_path):
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "leaf.txt").write_text("x", encoding="utf-8")
    r = await fsmod.fs(action="tree", path=str(tmp_path))
    assert r["success"] is True
    assert "sub" in r["tree"][""]["directories"]
    assert "leaf.txt" in r["tree"]["sub"]["files"]


async def test_search_files_glob(tmp_path):
    (tmp_path / "keep.py").write_text("x", encoding="utf-8")
    (tmp_path / "skip.txt").write_text("x", encoding="utf-8")
    r = await fsmod.fs(action="search", path=str(tmp_path), pattern="*.py")
    assert r["success"] is True
    names = [Path(m).name for m in r["matches"]]
    assert "keep.py" in names and "skip.txt" not in names


# ----------------------------------- grep -----------------------------------

async def test_grep_substring(tmp_path):
    (tmp_path / "g.txt").write_text("alpha\nbeta\ngamma\n", encoding="utf-8")
    r = await fsmod.fs(action="grep", path=str(tmp_path), pattern="beta")
    assert r["success"] is True
    assert r["count"] == 1
    assert r["matches"][0]["content"] == "beta"
    assert r["matches"][0]["line"] == 2


async def test_grep_regex(tmp_path):
    (tmp_path / "g.txt").write_text("cat\ncot\ncut\n", encoding="utf-8")
    r = await fsmod.fs(action="grep", path=str(tmp_path), pattern="c.t", regex=True)
    assert r["success"] is True
    assert r["count"] == 3


async def test_grep_ignore_case(tmp_path):
    (tmp_path / "g.txt").write_text("Hello\nhello\nHELLO\n", encoding="utf-8")
    r = await fsmod.fs(action="grep", path=str(tmp_path), pattern="hello", ignore_case=True)
    assert r["count"] == 3


async def test_grep_file_pattern(tmp_path):
    (tmp_path / "a.py").write_text("target\n", encoding="utf-8")
    (tmp_path / "a.md").write_text("target\n", encoding="utf-8")
    r = await fsmod.fs(action="grep", path=str(tmp_path), pattern="target", file_pattern="*.py")
    assert r["count"] == 1
    assert r["matches"][0]["file"].endswith("a.py")


async def test_grep_context_lines(tmp_path):
    (tmp_path / "g.txt").write_text("l1\nl2\nHIT\nl4\nl5\n", encoding="utf-8")
    r = await fsmod.fs(action="grep", path=str(tmp_path), pattern="HIT", context_lines=1)
    m = r["matches"][0]
    assert m["before"] == ["2: l2"]
    assert m["after"] == ["4: l4"]


async def test_grep_invalid_regex(tmp_path):
    (tmp_path / "g.txt").write_text("x\n", encoding="utf-8")
    r = await fsmod.fs(action="grep", path=str(tmp_path), pattern="(unclosed", regex=True)
    assert r["success"] is False
    assert "regex" in r["error"].lower()


# --------------------- stat / diff / hash / touch / etc ---------------------

async def test_stat_file(tmp_path):
    p = tmp_path / "st.txt"
    p.write_text("abcde", encoding="utf-8")
    r = await fsmod.fs(action="stat", path=str(p))
    assert r["success"] is True and r["exists"] is True
    assert r["is_file"] is True and r["is_dir"] is False
    assert r["size"] == 5


async def test_stat_missing(tmp_path):
    r = await fsmod.fs(action="stat", path=str(tmp_path / "ghost"))
    assert r["success"] is True and r["exists"] is False


async def test_diff_strings(tmp_path):
    r = await fsmod.fs(action="diff", content_a="a\nb\n", content_b="a\nc\n")
    assert r["success"] is True
    assert r["changed"] is True
    assert r["added_lines"] == 1 and r["removed_lines"] == 1


async def test_diff_files(tmp_path):
    a = tmp_path / "a.txt"
    a.write_text("one\n", encoding="utf-8")
    b = tmp_path / "b.txt"
    b.write_text("two\n", encoding="utf-8")
    r = await fsmod.fs(action="diff", path_a=str(a), path_b=str(b))
    assert r["success"] is True and r["changed"] is True


async def test_hash_known_value(tmp_path):
    p = tmp_path / "h.txt"
    p.write_bytes(b"abc")
    r = await fsmod.fs(action="hash", path=str(p), algorithms=["sha256", "md5"])
    assert r["success"] is True
    assert r["hashes"]["sha256"] == hashlib.sha256(b"abc").hexdigest()
    assert r["hashes"]["md5"] == hashlib.md5(b"abc").hexdigest()


async def test_hash_unknown_algo(tmp_path):
    p = tmp_path / "h.txt"
    p.write_bytes(b"abc")
    r = await fsmod.fs(action="hash", path=str(p), algorithms=["crc32"])
    assert r["success"] is False


async def test_touch_creates_file_and_parents(tmp_path):
    p = tmp_path / "sub" / "t.txt"
    r = await fsmod.fs(action="touch", path=str(p))
    assert r["success"] is True and p.exists()
    assert r["created"] is True


async def test_head_and_tail(tmp_path):
    p = tmp_path / "lines.txt"
    p.write_text("".join(f"l{i}\n" for i in range(1, 11)), encoding="utf-8")
    r = await fsmod.fs(action="head", path=str(p), lines=3)
    assert r["content"] == "l1\nl2\nl3\n"
    r = await fsmod.fs(action="tail", path=str(p), lines=2)
    assert r["content"] == "l9\nl10\n"


async def test_duplicates(tmp_path):
    (tmp_path / "x1.bin").write_bytes(b"identical-content")
    (tmp_path / "x2.bin").write_bytes(b"identical-content")
    (tmp_path / "y.bin").write_bytes(b"unique")
    r = await fsmod.fs(action="duplicates", path=str(tmp_path))
    assert r["success"] is True
    assert r["duplicate_groups"] == 1
    dup_files = {Path(f).name for g in r["duplicates"] for f in g["files"]}
    assert dup_files == {"x1.bin", "x2.bin"}


# --------------------------------- autofix ----------------------------------

async def test_autofix_strips_code_fence(tmp_path):
    p = tmp_path / "fenced.py"
    r = await fsmod.fs(action="write", path=str(p), content="```python\nx = 1\n```\n")
    assert r["success"] is True
    assert p.read_text(encoding="utf-8") == "x = 1\n"


@pytest.mark.regression
@pytest.mark.parametrize("name,content", [
    ("quotes.txt", "He said “hello” and it’s fine\n"),
    ("path.txt", "C:\\new\\table\\readme.md"),
    ("printf.sh", 'printf "a\\nb"'),
    ("typography.md", "“curly” ‘single’ — em – en … ellipsis\n"),
    ("string.js", 'const s = "“hi” — there…";\n'),
    ("Makefile", "“x”\\n"),
    ("valid.json", '{"msg": "“hi” — there", "text": "line1\\nline2"}\n'),
    ("valid.py", 's = "“hi” — there"\n'),
])
async def test_write_keeps_text_as_sent(tmp_path, name, content):
    # REGRESSION: generic-text autofix had no parser, so it split one-liners at a
    # literal \n and rewrote typographic punctuation, which turned valid JS invalid
    # and made curly quotes unwritable. Valid content now lands as sent. (2026-11-04)
    p = tmp_path / name
    r = await fsmod.fs(action="write", path=str(p), content=content)
    assert r["success"] is True
    assert "autofix_applied" not in r
    assert p.read_bytes() == content.encode("utf-8")


@pytest.mark.parametrize("name,content,expected", [
    ("broken.py", "print(“hi”)\n", b'print("hi")\n'),
    ("broken.json", "{“a”: 1}\n", b'{"a": 1}\n'),
])
async def test_autofix_repairs_what_does_not_parse(tmp_path, name, content, expected):
    p = tmp_path / name
    r = await fsmod.fs(action="write", path=str(p), content=content)
    assert r["success"] is True
    assert "autofix_applied" in r
    assert p.read_bytes() == expected


async def test_broken_python_is_rejected_and_broken_json_written_as_given(tmp_path):
    py = tmp_path / "bad.py"
    r = await fsmod.fs(action="write", path=str(py), content="def (:\n")
    assert r["success"] is False
    assert not py.exists()
    js = tmp_path / "bad.json"
    r = await fsmod.fs(action="write", path=str(js), content="{nope\n")
    assert r["success"] is True
    assert js.read_bytes() == b"{nope\n"


@pytest.mark.regression
async def test_autofix_preserves_inline_backticks(tmp_path):
    # REGRESSION: repair-only-if-broken. Valid python NOT starting with a fence
    # must survive verbatim, including a ``` sequence inside a string literal.
    p = tmp_path / "keep.py"
    content = 's = "```"\nprint(s)\n'
    r = await fsmod.fs(action="write", path=str(p), content=content)
    assert r["success"] is True
    assert p.read_text(encoding="utf-8") == content


async def test_write_rejects_broken_python(tmp_path):
    p = tmp_path / "broken.py"
    r = await fsmod.fs(action="write", path=str(p), content="def f(:\n    pass\n")
    assert r["success"] is False
    assert not p.exists()


# ------------------------------ misc dispatch -------------------------------

async def test_unknown_action():
    r = await fsmod.fs(action="frobnicate")
    assert r["success"] is False
    assert "Unknown action" in r["error"]


# --------------------------------- audit ------------------------------------

async def test_audit_snapshots_before_state(tmp_path, audit_on):
    # Forensic audit records previous contents before a destructive write, so any
    # overwrite is recoverable.
    fs_audit = audit_on["fs_audit"]
    p = tmp_path / "doc.txt"
    await fsmod.fs(action="write", path=str(p), content="ORIGINAL\n")
    await fsmod.fs(action="write", path=str(p), content="REPLACED\n")
    snaps = list(fs_audit.rglob("*write*"))
    assert snaps, "no write snapshots recorded"
    blob = "\n".join(s.read_text(encoding="utf-8", errors="replace") for s in snaps)
    assert "ORIGINAL" in blob
    assert p.read_text(encoding="utf-8") == "REPLACED\n"


# ---------------------- 2026-07-16 audit pass regressions -------------------

@pytest.mark.regression
async def test_write_omitted_content_is_rejected(tmp_path):
    # REGRESSION: `fs(action="write")` with content omitted once truncated the
    # target to empty - the `content` default of "" defeated the `is None` guard
    # meant to catch a forgotten payload. Omitting content must error and leave
    # the file byte-for-byte intact; an explicit "" is still a valid empty write.
    # (audit 2026-07-16)
    p = tmp_path / "keep.txt"
    p.write_text("IMPORTANT\n", encoding="utf-8")
    r = await fsmod.fs(action="write", path=str(p))  # content omitted entirely
    assert r["success"] is False
    assert "content required" in r["error"].lower()
    assert p.read_text(encoding="utf-8") == "IMPORTANT\n"  # NOT truncated
    # an explicit empty string remains a legitimate "make this file empty" write
    r = await fsmod.fs(action="write", path=str(p), content="")
    assert r["success"] is True
    assert p.read_text(encoding="utf-8") == ""


@pytest.mark.regression
async def test_edit_rollback_report_is_honest(tmp_path):
    # REGRESSION: a partial-fail edit batch already rolled back atomically, but
    # the response claimed changes_made:true with a full applied-looking diff and
    # match_results marking edits "applied" - all lies, since nothing hit disk.
    # The report must match disk truth. (commit 84efe0e)
    p = tmp_path / "r.py"
    original = "a = 1\nb = 2\n"
    p.write_text(original, encoding="utf-8")
    r = await fsmod.fs(action="edit", path=str(p), edits=[
        {"old_text": "a = 1", "new_text": "a = 10"},      # would match
        {"old_text": "NOT_PRESENT", "new_text": "q"},      # fails -> whole batch rolls back
    ])
    assert r["success"] is False
    assert r["written"] is False
    assert r["changes_made"] is False
    assert r["diff"] == ""
    assert "warning" in r and "ROLLED BACK" in r["warning"]
    statuses = {m["status"] for m in r["match_results"]}
    assert "applied" not in statuses          # the matched edit was relabeled
    assert "rolled_back" in statuses
    assert p.read_text(encoding="utf-8") == original


@pytest.mark.regression
async def test_list_metadata_survives_bad_entry(tmp_path, monkeypatch):
    # REGRESSION: list(include_metadata=True) once failed the ENTIRE listing if a
    # single entry's stat() raised (broken symlink / Windows reparse point /
    # OneDrive placeholder). A bad entry must be reported inline, not be fatal.
    # (audit 2026-07-16)
    (tmp_path / "good.txt").write_text("x", encoding="utf-8")
    (tmp_path / "broken.txt").write_text("y", encoding="utf-8")

    real_stat = Path.stat
    def flaky_stat(self, *a, **k):
        if self.name == "broken.txt":
            raise OSError("simulated unreadable entry")
        return real_stat(self, *a, **k)
    monkeypatch.setattr(fsmod.Path, "stat", flaky_stat)

    r = await fsmod.fs(action="list", path=str(tmp_path), include_metadata=True)
    assert r["success"] is True
    by_name = {e["name"]: e for e in r["items"]}
    assert by_name["good.txt"]["type"] == "file"
    assert "error" in by_name["broken.txt"]     # bad entry reported, not fatal


async def test_duplicates_sha512(tmp_path):
    # sha512 must be an accepted algorithm (parity with hash_file's set; it was
    # missing from find_duplicates' map). (audit 2026-07-16)
    (tmp_path / "a.bin").write_bytes(b"identical")
    (tmp_path / "b.bin").write_bytes(b"identical")
    r = await fsmod.fs(action="duplicates", path=str(tmp_path), algorithm="sha512")
    assert r["success"] is True
    assert r["duplicate_groups"] == 1


def test_all_exports_every_public_action():
    # __all__ once omitted 6 of the 20 public helpers (diff/hash/touch/head/tail/
    # find_duplicates), so `from tools.filesystem import *` silently dropped them.
    # (audit 2026-07-16)
    for name in ("diff_content", "hash_file", "touch_file",
                 "head_file", "tail_file", "find_duplicates"):
        assert name in fsmod.__all__


@pytest.mark.regression
async def test_rejected_write_leaves_no_phantom_audit(tmp_path, audit_on):
    # REGRESSION: write_file logged a "write happened" before-state snapshot even
    # when the write was then rejected (syntax error, path conflict, or a
    # replace_lines limit<=0) and nothing touched disk - a phantom forensic entry
    # for a write that never occurred. The log now fires only after the guards.
    # (audit 2026-07-16)
    fs_audit = audit_on["fs_audit"]
    def write_snaps():
        return list(fs_audit.rglob("*write*"))

    good = tmp_path / "ok.txt"
    await fsmod.fs(action="write", path=str(good), content="v1\n")
    await fsmod.fs(action="write", path=str(good), content="v2\n")
    assert write_snaps(), "a real overwrite must record a before-state snapshot"
    base = len(write_snaps())

    # syntax-error write on a .py file: rejected before disk, no new snapshot
    r = await fsmod.fs(action="write", path=str(tmp_path / "bad.py"),
                       content="def broken(:\n    pass\n")
    assert r["success"] is False
    assert len(write_snaps()) == base

    # replace_lines with limit<=0: rejected before disk, no new snapshot
    r = await fsmod.fs(action="write", path=str(good), content="X\n", mode="replace_lines")
    assert r["success"] is False
    assert len(write_snaps()) == base
    assert good.read_text(encoding="utf-8") == "v2\n"  # untouched by the rejects


@pytest.mark.regression
async def test_audit_prune_caps_single_process_growth(tmp_path, audit_on, monkeypatch):
    # REGRESSION: one process's own growth must be held to the cap without deleting its live session dir.
    fs_audit = audit_on["fs_audit"]
    monkeypatch.setattr(fsmod, "AUDIT_MAX_SIZE_MB", 1)   # 1 MB cap
    monkeypatch.setattr(fsmod, "_AUDIT_MIN_RESCAN", 0.0)
    # Prune inline rather than on its thread, so the assertions below are deterministic.
    monkeypatch.setattr(fsmod, "_start_audit_prune", fsmod._rescan_and_prune_audit)

    payload = "A" * 50_000
    target = tmp_path / "churn.txt"

    def folder_bytes():
        return sum(f.stat().st_size for f in fs_audit.rglob("*") if f.is_file())

    # 40 * ~50KB before-snapshots = ~2MB if never pruned; the cap must hold it down
    for i in range(40):
        await fsmod.fs(action="write", path=str(target), content=payload + str(i))

    cap = 1 * 1024 * 1024
    assert folder_bytes() <= cap, "audit folder grew past the cap"
    assert fsmod._audit_size == folder_bytes(), "running count drifted from what is on disk"
    # the current session survived and still holds records => audit still working
    sess = fsmod.AUDIT_SESSION_DIR
    assert sess is not None and sess.exists()
    assert any(f.is_file() for f in sess.iterdir())


@pytest.mark.regression
async def test_audit_writes_never_rescan_the_folder(tmp_path, audit_on, monkeypatch):
    # REGRESSION: every audited call walked the whole audit folder, which stalled the server once it filled.
    scans = []
    real = fsmod._rescan_and_prune_audit
    monkeypatch.setattr(fsmod, "_start_audit_prune", lambda: (scans.append(1), real()))
    p = tmp_path / "f.txt"
    for i in range(50):
        await fsmod.fs(action="write", path=str(p), content=str(i))
        await fsmod.fs(action="read", path=str(p))
    assert len(scans) == 1, "under the cap, only the first write's baseline scan may run"
    on_disk = sum(f.stat().st_size for f in audit_on["fs_audit"].rglob("*") if f.is_file())
    assert fsmod._audit_size == on_disk


@pytest.mark.regression
async def test_copy_overwrite_snapshots_destination(tmp_path, audit_on):
    # REGRESSION: copy silently overwrote an existing destination file with no
    # audit trail - the one thing write_file's overwrite mode already guarded
    # against. copy must snapshot the clobbered content first. (audit 2026-07-16)
    src = tmp_path / "src.txt"
    dst = tmp_path / "dst.txt"
    src.write_text("new\n", encoding="utf-8")
    dst.write_text("OLD-TO-RECOVER\n", encoding="utf-8")
    r = await fsmod.fs(action="copy", path=str(src), destination=str(dst))
    assert r["success"] is True
    audited = list(audit_on["fs_audit"].rglob("*copy-overwrite*"))
    assert audited, "no audit snapshot for a copy that overwrote a destination file"
    assert "OLD-TO-RECOVER" in audited[0].read_text(encoding="utf-8")


@pytest.mark.regression
async def test_move_overwrite_snapshots_destination(tmp_path, audit_on):
    # REGRESSION: move silently overwrote an existing destination file (via
    # os.rename on POSIX or copy+unlink on Windows) with no audit trail.
    # (audit 2026-07-16)
    src = tmp_path / "src2.txt"
    dst = tmp_path / "dst2.txt"
    src.write_text("moved-in\n", encoding="utf-8")
    dst.write_text("DESTROYED-BY-MOVE\n", encoding="utf-8")
    r = await fsmod.fs(action="move", path=str(src), destination=str(dst))
    assert r["success"] is True
    audited = list(audit_on["fs_audit"].rglob("*move-overwrite*"))
    assert audited, "no audit snapshot for a move that overwrote a destination file"
    assert "DESTROYED-BY-MOVE" in audited[0].read_text(encoding="utf-8")


@pytest.mark.regression
async def test_append_and_insert_are_audited(tmp_path, audit_on):
    # REGRESSION: only overwrite/replace_lines were snapshotted; append/insert
    # changed a file's contents with zero audit trail. (audit 2026-07-16)
    p = tmp_path / "log.txt"
    p.write_text("base\n", encoding="utf-8")
    await fsmod.fs(action="write", path=str(p), content="more\n", mode="append")
    await fsmod.fs(action="write", path=str(p), content="top\n", mode="insert", offset=1)
    # audit filenames don't encode the write mode (always "..._write_<name>"),
    # so assert on count: before this fix, append/insert produced zero entries.
    audits = list(audit_on["fs_audit"].rglob("*_write_log.txt"))
    assert len(audits) == 2, audits
    assert "base" in audits[0].read_text(encoding="utf-8")


@pytest.mark.regression
async def test_head_tail_stream_large_file(tmp_path):
    # REGRESSION: head/tail called f.readlines() on the whole file regardless
    # of size, defeating the entire point of a head/tail tool for a file too
    # big to read in full. Now streamed: head stops after N lines, tail keeps
    # only a bounded deque. (audit 2026-07-16)
    p = tmp_path / "big.txt"
    with open(p, "w", encoding="utf-8") as f:
        for i in range(1, 50_001):
            f.write(f"line{i}\n")

    h = await fsmod.fs(action="head", path=str(p), lines=3)
    assert h["content"] == "line1\nline2\nline3\n"
    assert h["total_lines"] == 50_000
    assert h["has_more"] is True

    t = await fsmod.fs(action="tail", path=str(p), lines=3)
    assert t["content"] == "line49998\nline49999\nline50000\n"
    assert t["total_lines"] == 50_000
    assert t["start_line"] == 49998

    t0 = await fsmod.fs(action="tail", path=str(p), lines=0)
    assert t0["content"] == "" and t0["lines_returned"] == 0


@pytest.mark.regression
async def test_chunked_read_streams_not_whole_file(tmp_path):
    # REGRESSION: read_file's own comment claimed chunked (offset/limit) reads
    # "allow larger files since we're not loading all at once", but the
    # implementation called f.readlines() on the entire file regardless of
    # limit. Now actually streamed. (audit 2026-07-16)
    p = tmp_path / "chunked.txt"
    with open(p, "w", encoding="utf-8") as f:
        for i in range(1, 20_001):
            f.write(f"row{i}\n")

    r = await fsmod.fs(action="read", path=str(p), offset=10_000, limit=3)
    assert r["content"] == "row10000\nrow10001\nrow10002\n"
    assert r["total_lines"] == 20_000
    assert r["offset"] == 10_000
    assert r["has_more"] is True


# ------------------------------- byte fidelity -------------------------------
# REGRESSION for this whole section: text-mode I/O turned every write and edit on
# Windows into CRLF (a one-word edit flipped a whole LF file, and the diff hid it),
# CRLF in new_text became CR CR LF, appends left mixed endings, and UTF-16/Latin-1
# files read as mojibake or refused edits. Files are now handled as bytes. (2026-11-04)

UTF16_BOM = b"\xff\xfe"


def _utf16(text):
    return UTF16_BOM + text.encode("utf-16-le")


@pytest.mark.regression
@pytest.mark.parametrize("name,content,expected", [
    ("lf.sh", "#!/bin/bash\necho hi\n", b"#!/bin/bash\necho hi\n"),
    ("crlf.txt", "a\r\nb\r\n", b"a\r\nb\r\n"),
    ("none.txt", "no newline", b"no newline"),
    ("a.bat", "@echo off\necho hi\n", b"@echo off\r\necho hi\r\n"),
    ("a.cmd", "@echo off\r\n", b"@echo off\r\n"),
])
async def test_new_file_bytes(tmp_path, name, content, expected):
    p = tmp_path / name
    r = await fsmod.fs(action="write", path=str(p), content=content)
    assert r["success"] is True
    assert p.read_bytes() == expected
    assert r["size"] == len(expected)


@pytest.mark.regression
@pytest.mark.parametrize("existing,content,expected", [
    (b"old\nfile\n", "new\ntext\n", b"new\ntext\n"),
    (b"old\r\nfile\r\n", "new\ntext\n", b"new\r\ntext\r\n"),
    (b"old\r\nfile\r\n", "new\r\ntext\r\n", b"new\r\ntext\r\n"),
    (_utf16("old\r\n"), "日本\n", _utf16("日本\r\n")),
    (b"\xef\xbb\xbfold\n", "new\n", b"\xef\xbb\xbfnew\n"),
    ("café\n".encode("latin-1"), "thé\n", "thé\n".encode("latin-1")),
])
async def test_overwrite_keeps_line_endings_and_encoding(tmp_path, existing, content, expected):
    p = tmp_path / "a.txt"
    p.write_bytes(existing)
    r = await fsmod.fs(action="write", path=str(p), content=content)
    assert r["success"] is True
    assert p.read_bytes() == expected


@pytest.mark.regression
async def test_overwrite_upgrades_latin1_that_cannot_fit(tmp_path):
    p = tmp_path / "a.txt"
    p.write_bytes("café\n".encode("latin-1"))
    r = await fsmod.fs(action="write", path=str(p), content="日本\n")
    assert r["success"] is True
    assert "encoding_changed" in r
    assert p.read_bytes() == "日本\n".encode("utf-8")


@pytest.mark.regression
@pytest.mark.parametrize("existing,content,expected", [
    (b"one\ntwo\n", "three\n", b"one\ntwo\nthree\n"),
    (b"one\r\n", "two\n", b"one\r\ntwo\r\n"),
    (_utf16("one\r\n"), "two\n", _utf16("one\r\ntwo\r\n")),
])
async def test_append_matches_the_file(tmp_path, existing, content, expected):
    p = tmp_path / "a.txt"
    p.write_bytes(existing)
    r = await fsmod.fs(action="write", path=str(p), content=content, mode="append")
    assert r["success"] is True
    assert p.read_bytes() == expected


@pytest.mark.regression
async def test_append_refuses_what_latin1_cannot_hold(tmp_path):
    p = tmp_path / "a.txt"
    original = "café\n".encode("latin-1")
    p.write_bytes(original)
    r = await fsmod.fs(action="write", path=str(p), content="日本\n", mode="append")
    assert r["success"] is False
    assert p.read_bytes() == original


@pytest.mark.regression
@pytest.mark.parametrize("existing,kwargs,expected", [
    (b"one\nthree\n", {"content": "two", "mode": "insert", "offset": 2}, b"one\ntwo\nthree\n"),
    (b"one\r\nthree\r\n", {"content": "two\n", "mode": "insert", "offset": 2}, b"one\r\ntwo\r\nthree\r\n"),
    (b"one\r\nx\r\nthree\r\n", {"content": "two\n", "mode": "replace_lines", "offset": 2, "limit": 1}, b"one\r\ntwo\r\nthree\r\n"),
    (b"one\ntwo", {"content": "three\n", "mode": "insert", "offset": 3}, b"one\ntwo\nthree\n"),
    (b"a\x0cb\nc\n", {"content": "new\n", "mode": "insert", "offset": 2}, b"a\x0cb\nnew\nc\n"),
    (_utf16("one\r\ntwo\r\n"), {"content": "mid\n", "mode": "insert", "offset": 2}, _utf16("one\r\nmid\r\ntwo\r\n")),
])
async def test_line_modes_keep_bytes(tmp_path, existing, kwargs, expected):
    p = tmp_path / "a.txt"
    p.write_bytes(existing)
    r = await fsmod.fs(action="write", path=str(p), **kwargs)
    assert r["success"] is True
    assert p.read_bytes() == expected


@pytest.mark.regression
@pytest.mark.parametrize("existing,old,new,expected", [
    (b"alpha\nbeta\ngamma\n", "alpha", "ALPHA", b"ALPHA\nbeta\ngamma\n"),
    (b"alpha\r\nbeta\r\n", "alpha", "ALPHA", b"ALPHA\r\nbeta\r\n"),
    (b"alpha\r\nbeta\ngamma\r\n", "beta", "BETA", b"alpha\r\nBETA\ngamma\r\n"),
    (b"one\r\ntwo\r\nthree\r\n", "one\ntwo\n", "1\n2\n", b"1\r\n2\r\nthree\r\n"),
    (b"one\ntwo\n", "one\r\ntwo", "1\r\n2", b"1\n2\n"),
    (b"x\r\ny\r\n", "x", "a\nb", b"a\r\nb\r\ny\r\n"),
    (b"foo\r\nbar\r\n", "bar", "x\r\ny", b"foo\r\nx\r\ny\r\n"),
    (b"alpha\nbeta", "alpha", "ALPHA", b"ALPHA\nbeta"),
    (b"a.c abc\n", "a.c", r"\1 \g<0> $1", b"\\1 \\g<0> $1 abc\n"),
    (b"\xef\xbb\xbfalpha\n", "alpha", "ALPHA", b"\xef\xbb\xbfALPHA\n"),
    (_utf16("alpha\r\nbeta\r\n"), "beta", "日本", _utf16("alpha\r\n日本\r\n")),
    ("café alpha\nbeta\n".encode("latin-1"), "beta", "BETA", "café alpha\nBETA\n".encode("latin-1")),
])
async def test_edit_changes_only_the_match(tmp_path, existing, old, new, expected):
    p = tmp_path / "a.txt"
    p.write_bytes(existing)
    r = await fsmod.fs(action="edit", path=str(p), edits=[{"old_text": old, "new_text": new}])
    assert r["success"] is True, r
    assert p.read_bytes() == expected


@pytest.mark.regression
@pytest.mark.parametrize("original,old,new", [
    ("café\n".encode("latin-1"), "caf", "日本"),
    (b"abc\x00def\n", "abc", "x"),
])
async def test_edit_refuses_what_it_cannot_round_trip(tmp_path, original, old, new):
    p = tmp_path / "a.bin"
    p.write_bytes(original)
    r = await fsmod.fs(action="edit", path=str(p), edits=[{"old_text": old, "new_text": new}])
    assert r["success"] is False
    assert p.read_bytes() == original


@pytest.mark.regression
async def test_edit_diff_has_no_carriage_return_noise(tmp_path):
    p = tmp_path / "a.txt"
    p.write_bytes(b"alpha\r\nbeta\r\n")
    r = await fsmod.fs(action="edit", path=str(p), edits=[{"old_text": "alpha", "new_text": "ALPHA"}])
    assert "\r" not in r["diff"]
    assert "-alpha\n+ALPHA\n" in r["diff"]


@pytest.mark.regression
@pytest.mark.parametrize("data,content,encoding,line_endings", [
    (_utf16("alpha\r\nbeta\r\n"), "alpha\nbeta\n", "utf-16-le", "crlf"),
    ("café\n".encode("latin-1"), "café\n", "latin-1", None),
    (b"a\r\nb\n", "a\nb\n", None, "mixed"),
    (b"a\nb\n", "a\nb\n", None, None),
])
async def test_read_decodes_and_reports(tmp_path, data, content, encoding, line_endings):
    p = tmp_path / "a.txt"
    p.write_bytes(data)
    r = await fsmod.fs(action="read", path=str(p))
    assert r["content"] == content
    assert r.get("encoding") == encoding
    assert r.get("line_endings") == line_endings


@pytest.mark.regression
async def test_head_and_tail_read_utf16(tmp_path):
    p = tmp_path / "a.txt"
    p.write_bytes(_utf16("one\r\ntwo\r\nthree\r\n"))
    assert (await fsmod.fs(action="head", path=str(p), lines=1))["content"] == "one\n"
    assert (await fsmod.fs(action="tail", path=str(p), lines=1))["content"] == "three\n"


@pytest.mark.regression
async def test_diff_flags_line_endings_only_change(tmp_path):
    a = tmp_path / "a.txt"
    b = tmp_path / "b.txt"
    a.write_bytes(b"x\ny\n")
    b.write_bytes(b"x\r\ny\r\n")
    r = await fsmod.fs(action="diff", path_a=str(a), path_b=str(b))
    assert r["changed"] is False
    assert "line endings" in r["note"]


# ------------------------------ audit file names ------------------------------

@pytest.mark.regression
async def test_audit_keeps_every_snapshot_in_one_clock_tick(tmp_path, audit_on, frozen_clock):
    # REGRESSION: a snapshot was named from a timestamp, the action and the file name, so
    # two writes in one clock tick (about 15ms on Windows) shared a name and the second
    # erased the first, losing the contents the audit exists to keep. This is also what
    # made test_append_and_insert_are_audited flaky. (2026-11-04)
    p = tmp_path / "log.txt"
    p.write_bytes(b"0\n")
    for i in range(1, 6):
        await fsmod.fs(action="write", path=str(p), content=f"{i}\n", mode="append")
    snaps = sorted(audit_on["fs_audit"].rglob("*_write_log.txt"))
    assert len(snaps) == 5
    # Name order must be write order: each snapshot holds one more line than the last.
    for count, snap in enumerate(snaps, start=1):
        before = snap.read_text(encoding="utf-8").split("=\n\n", 1)[1]
        assert before == "".join(f"{n}\n" for n in range(count))


@pytest.mark.regression
def test_audit_never_overwrites_an_existing_file(tmp_path, frozen_clock, monkeypatch):
    # The sequence number restarts in each process, and two servers started in the same
    # second share a session folder, so a name can already be taken. (2026-11-04)
    monkeypatch.setattr(fsmod, "_audit_seq", iter([0, 0, 1]))
    with fsmod._open_new_audit_file(tmp_path, "a.txt") as f:
        f.write("first")
    with fsmod._open_new_audit_file(tmp_path, "a.txt") as f:
        f.write("second")
    assert sorted(p.read_text(encoding="utf-8") for p in tmp_path.iterdir()) == ["first", "second"]


# ---------------------------------- images -----------------------------------

def _open_sent(img):
    from PIL import Image
    return Image.open(io.BytesIO(base64.b64decode(img["data"])))


async def test_read_image_returns_image_blocks(tmp_path, png_bytes):
    pytest.importorskip("PIL")
    p = tmp_path / "pic.png"
    p.write_bytes(png_bytes(300, 200))
    r = await fsmod.fs(action="read", path=str(p))
    assert r["success"] is True and "content" not in r
    assert r["image"] == {"format": "PNG", "width": 300, "height": 200,
                          "sent_width": 300, "sent_height": 200, "slices": 1}
    [img] = r[fsmod.IMAGES_KEY]
    assert img["mime_type"] == "image/png"
    assert _open_sent(img).size == (300, 200)


async def test_read_large_image_is_fitted_to_vision_limits(tmp_path, png_bytes):
    pytest.importorskip("PIL")
    p = tmp_path / "big.png"
    p.write_bytes(png_bytes(4000, 3000))
    r = await fsmod.fs(action="read", path=str(p))
    meta = r["image"]
    assert (meta["width"], meta["height"]) == (4000, 3000)
    assert max(meta["sent_width"], meta["sent_height"]) <= fsmod.IMAGE_MAX_EDGE
    assert meta["sent_width"] * meta["sent_height"] <= fsmod.IMAGE_MAX_PIXELS
    [img] = r[fsmod.IMAGES_KEY]
    assert _open_sent(img).size == (meta["sent_width"], meta["sent_height"])


async def test_read_tall_image_comes_back_in_slices(tmp_path, png_bytes):
    pytest.importorskip("PIL")
    p = tmp_path / "page.png"
    p.write_bytes(png_bytes(1000, 6000))
    r = await fsmod.fs(action="read", path=str(p))
    slices = [_open_sent(img) for img in r[fsmod.IMAGES_KEY]]
    assert 1 < len(slices) <= fsmod.IMAGE_MAX_SLICES
    assert len(slices) == r["image"]["slices"]
    assert all(s.width == r["image"]["sent_width"] for s in slices)
    assert all(s.height <= fsmod.IMAGE_MAX_EDGE and s.width * s.height <= fsmod.IMAGE_MAX_PIXELS for s in slices)
    assert sum(s.height for s in slices) == r["image"]["sent_height"]


async def test_read_jpeg_stays_jpeg(tmp_path):
    Image = pytest.importorskip("PIL.Image")
    p = tmp_path / "photo.jpg"
    Image.new("RGB", (640, 480), (10, 120, 200)).save(p, "JPEG")
    r = await fsmod.fs(action="read", path=str(p))
    assert r[fsmod.IMAGES_KEY][0]["mime_type"] == "image/jpeg"


async def test_read_corrupt_image_fails_cleanly(tmp_path):
    pytest.importorskip("PIL")
    p = tmp_path / "broken.png"
    p.write_bytes(b"not an image at all")
    r = await fsmod.fs(action="read", path=str(p))
    assert r["success"] is False and r["error"]


async def test_read_image_without_pillow_sends_it_unchanged(tmp_path, png_bytes, monkeypatch):
    monkeypatch.setattr(fsmod, "Image", None)
    raw = png_bytes(64, 48)
    p = tmp_path / "small.png"
    p.write_bytes(raw)
    r = await fsmod.fs(action="read", path=str(p))
    assert r["success"] is True and r["image"]["resized"] is False
    [img] = r[fsmod.IMAGES_KEY]
    assert img["mime_type"] == "image/png"
    assert base64.b64decode(img["data"]) == raw


async def test_read_image_without_pillow_says_what_is_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(fsmod, "Image", None)
    bmp = tmp_path / "old.bmp"
    bmp.write_bytes(b"BM" + b"\0" * 64)
    huge = tmp_path / "huge.png"
    huge.write_bytes(b"\x89PNG" + b"\0" * (fsmod.IMAGE_MAX_BYTES + 1))
    for p in (bmp, huge):
        r = await fsmod.fs(action="read", path=str(p))
        assert r["success"] is False
        assert "pip install pillow" in r["error"]
