"""Tests for what fs reports back: write sizes, grep output on long lines and many
matches, read char paging, warnings about invisible characters, and the
directories and binary files a directory grep leaves out.

Every non-ASCII or control character is built with chr(), so this file stays
plain ASCII and its intent survives any editor or diff viewer.
"""
from pathlib import Path

import pytest

import tools.filesystem as fsmod
from stdio_driver import call, connect

BACKSLASH = chr(92)
ELLIPSIS = chr(0x2026)
ARABIC_LETTER_MARK = chr(0x061C)
ZERO_WIDTH_SPACE = chr(0x200B)
RTL_MARK = chr(0x200F)
RTL_OVERRIDE = chr(0x202E)
LTR_ISOLATE = chr(0x2066)
BOM = chr(0xFEFF)
DOTTED_CAPITAL_I = chr(0x0130)
TAB = chr(9)
ESC = chr(0x1B)
NUL = chr(0)


# ------------------------------- write sizes --------------------------------

@pytest.mark.regression
async def test_write_size_is_the_file_size_after_the_write(tmp_path):
    # REGRESSION: append reported the appended fragment's size as "size", which read
    # like the file had been overwritten. (2026-12-12)
    p = tmp_path / "sizes.txt"
    r = await fsmod.fs(action="write", path=str(p), content="x" * 99 + "\n")
    assert r["size"] == p.stat().st_size == 100
    r = await fsmod.fs(action="write", path=str(p), content="y" * 49 + "\n", mode="append")
    assert r["size"] == p.stat().st_size == 150
    assert r["appended_bytes"] == 50
    r = await fsmod.fs(action="write", path=str(p), content="ins\n", mode="insert", offset=2)
    assert r["size"] == p.stat().st_size == 154
    r = await fsmod.fs(action="write", path=str(p), content="rep\n", mode="replace_lines", offset=1, limit=1)
    assert r["size"] == p.stat().st_size == 58


async def test_appended_bytes_count_the_converted_line_endings(tmp_path):
    p = tmp_path / "crlf.txt"
    p.write_bytes(b"a\r\nb\r\n")
    r = await fsmod.fs(action="write", path=str(p), content="c\nd\n", mode="append")
    assert p.read_bytes() == b"a\r\nb\r\nc\r\nd\r\n"
    assert r["appended_bytes"] == 6
    assert r["size"] == 12


# ------------------------------- grep output --------------------------------

@pytest.mark.regression
async def test_grep_single_file_names_the_file_once(tmp_path):
    # REGRESSION: the full path was repeated in every match and ate most of the
    # response budget, so a 60-hit grep of one file got trimmed. (2026-12-12)
    p = tmp_path / "one.txt"
    p.write_text("".join(f"hit {i}\n" for i in range(20)), encoding="utf-8")
    r = await fsmod.fs(action="grep", path=str(p), pattern="hit")
    assert r["count"] == 20
    assert r["file"] == str(p)
    assert all("file" not in m for m in r["matches"])
    assert [m["line"] for m in r["matches"]] == list(range(1, 21))


@pytest.mark.regression
async def test_grep_directory_names_each_file_on_its_first_match(tmp_path):
    # REGRESSION: same path repetition in a directory grep. (2026-12-12)
    d = tmp_path / "grepdir"
    (d / "sub").mkdir(parents=True)
    (d / "a.py").write_text("alpha\nbeta hit\ngamma hit\n", encoding="utf-8")
    (d / "sub" / "b.py").write_text("hit one\nnope\nhit two\nhit three\n", encoding="utf-8")
    (d / "c.txt").write_text("hit but filtered\n", encoding="utf-8")
    r = await fsmod.fs(action="grep", path=str(d), pattern="hit", file_pattern="*.py")
    assert r["count"] == 5 and r["files_matched"] == 2
    assert "file" in r["matches"][0]
    named = [m["file"] for m in r["matches"] if "file" in m]
    assert len(named) == len(set(named)) == 2
    # Carrying the last file forward recovers every (file, line) pair.
    current, pairs = None, []
    for m in r["matches"]:
        current = m.get("file", current)
        pairs.append((Path(current).name, m["line"]))
    assert sorted(pairs) == [("a.py", 2), ("a.py", 3), ("b.py", 1), ("b.py", 3), ("b.py", 4)]
    r = await fsmod.fs(action="grep", path=str(d), pattern="hit", file_pattern="*.py", max_results=3)
    assert r["count"] == 3 and r["truncated"] is True


# ------------------------------- long lines ---------------------------------

def _long_line_file(tmp_path):
    p = tmp_path / "long.txt"
    p.write_text("short first line\n" + "a" * 5000 + "Needle" + "b" * 5000 + "\nlast\n", encoding="utf-8")
    return p


@pytest.mark.regression
async def test_grep_cuts_a_long_line_around_the_match(tmp_path):
    # REGRESSION: max_line_length kept the head of the line, so a match further in
    # never showed and a one-line file could not be searched. (2026-12-12)
    p = _long_line_file(tmp_path)
    r = await fsmod.fs(action="grep", path=str(p), pattern="Needle", max_line_length=200)
    m = r["matches"][0]
    assert m["line"] == 2
    assert "Needle" in m["content"]
    assert m["col"] == 5001
    assert m["content"].startswith(ELLIPSIS) and m["content"].endswith(ELLIPSIS)
    assert len(m["content"]) == 202
    rr = await fsmod.fs(action="read", path=str(p), offset=m["line"], limit=1, char_offset=m["col"] - 1, char_limit=6)
    assert rr["content"] == "Needle"


@pytest.mark.parametrize("kwargs", [
    {"pattern": "NEEDLE", "ignore_case": True},
    {"pattern": "Need[l]e", "regex": True},
])
async def test_grep_col_is_right_for_every_matcher(tmp_path, kwargs):
    p = _long_line_file(tmp_path)
    r = await fsmod.fs(action="grep", path=str(p), max_line_length=200, **kwargs)
    assert r["matches"][0]["col"] == 5001


async def test_grep_ignore_case_col_survives_lower_changing_the_length(tmp_path):
    # str.lower() turns U+0130 into two chars, so the lowered index can't be used as is
    p = tmp_path / "dotted.txt"
    p.write_text(DOTTED_CAPITAL_I * 300 + "Needle" + "z" * 300 + "\n", encoding="utf-8")
    r = await fsmod.fs(action="grep", path=str(p), pattern="needle", ignore_case=True, max_line_length=50)
    assert r["count"] == 1
    assert r["matches"][0]["col"] == 301
    assert "Needle" in r["matches"][0]["content"]


async def test_grep_max_line_length_zero_means_no_cap(tmp_path):
    p = _long_line_file(tmp_path)
    r = await fsmod.fs(action="grep", path=str(p), pattern="Needle", max_line_length=0)
    m = r["matches"][0]
    assert len(m["content"]) == 10006
    assert "col" not in m


async def test_grep_window_clamps_at_the_line_end(tmp_path):
    p = tmp_path / "end.txt"
    p.write_text("".join(f"w{i:06d} " for i in range(2000)) + "\n", encoding="utf-8")
    r = await fsmod.fs(action="grep", path=str(p), pattern="w001999", max_line_length=40)
    content = r["matches"][0]["content"]
    assert "w001999" in content
    assert content.startswith(ELLIPSIS) and not content.endswith(ELLIPSIS)


async def test_grep_context_lines_are_capped_too(tmp_path):
    p = tmp_path / "ctx.txt"
    p.write_text("x" * 300 + "\nneedle\n" + "y" * 300 + "\n", encoding="utf-8")
    r = await fsmod.fs(action="grep", path=str(p), pattern="needle", context_lines=1, max_line_length=50)
    m = r["matches"][0]
    assert m["before"] == ["1: " + "x" * 50 + ELLIPSIS]
    assert m["after"] == ["3: " + "y" * 50 + ELLIPSIS]


async def test_grep_col_agrees_with_read_on_a_bom_file(tmp_path):
    p = tmp_path / "bom.txt"
    word = "w" + chr(0xF6) + "rld"
    p.write_bytes(("h" + chr(0xE9) + "llo " + word + " and more text here\n").encode("utf-8-sig"))
    r = await fsmod.fs(action="grep", path=str(p), pattern=word, max_line_length=5)
    m = r["matches"][0]
    rr = await fsmod.fs(action="read", path=str(p), char_offset=m["col"] - 1, char_limit=len(word))
    assert rr["content"] == word


@pytest.mark.regression
async def test_grep_reads_utf16_files_by_their_bom(tmp_path):
    # REGRESSION: grep decoded every file as UTF-8, so a UTF-16 file was searched but never matched. (2026-12-12)
    (tmp_path / "le.txt").write_bytes(b"\xff\xfe" + "first\r\nneedle here\r\n".encode("utf-16-le"))
    (tmp_path / "be.txt").write_bytes(b"\xfe\xff" + "needle on top\n".encode("utf-16-be"))
    r = await fsmod.fs(action="grep", path=str(tmp_path / "le.txt"), pattern="needle")
    assert [(m["line"], m["content"]) for m in r["matches"]] == [(2, "needle here")]
    r = await fsmod.fs(action="grep", path=str(tmp_path), pattern="needle")
    assert sorted(Path(f).name for f in _matched_files(r)) == ["be.txt", "le.txt"]
    p = tmp_path / "long16.txt"
    p.write_bytes(b"\xff\xfe" + ("x" * 40 + " needle tail\n").encode("utf-16-le"))
    m = (await fsmod.fs(action="grep", path=str(p), pattern="needle", max_line_length=5))["matches"][0]
    rr = await fsmod.fs(action="read", path=str(p), char_offset=m["col"] - 1, char_limit=6)
    assert rr["content"] == "needle"


async def test_grep_single_file_over_the_size_cap_says_it_was_skipped(tmp_path):
    p = tmp_path / "big.txt"
    p.write_bytes(b"z" * (fsmod.GREP_MAX_FILE_BYTES + 10))
    r = await fsmod.fs(action="grep", path=str(p), pattern="z")
    assert r["success"] is True
    assert r["count"] == 0 and r["files_searched"] == 0
    assert "2MB" in r["note"]


# ----------------------------- read char paging -----------------------------

@pytest.mark.regression
async def test_read_char_paging_walks_a_huge_line(tmp_path):
    # REGRESSION: offset/limit count lines, so a file stored as one huge line could
    # not be read past the response cap. (2026-12-12)
    big = "".join(f"w{i:06d} " for i in range(40000))  # 320,000 chars on one line
    p = tmp_path / "huge_line.txt"
    p.write_bytes(("head\r\n" + big + "\r\ntail\r\n").encode("utf-8"))
    expected = "head\n" + big + "\ntail\n"
    pages, off = [], 0
    for _ in range(100):
        r = await fsmod.fs(action="read", path=str(p), char_offset=off, char_limit=10000)
        pages.append(r["content"])
        if "next_char_offset" not in r:
            break
        assert r["has_more"] is True
        assert r["next_char_offset"] == off + len(r["content"])
        off = r["next_char_offset"]
    assert "".join(pages) == expected
    assert len(pages) == 33 and max(map(len, pages)) <= 10000
    assert r["total_chars"] == len(expected)
    assert r["has_more"] is False
    assert r["line_endings"] == "crlf"


async def test_read_char_paging_stays_inside_the_selected_lines(tmp_path):
    p = tmp_path / "sel.txt"
    p.write_text("first\n" + "".join(f"w{i:06d} " for i in range(100)) + "\nlast\n", encoding="utf-8")
    r = await fsmod.fs(action="read", path=str(p), offset=2, limit=1, char_offset=8, char_limit=8)
    assert r["content"] == "w000001 "
    assert r["char_offset"] == 8
    assert r["total_chars"] == 801
    assert r["next_char_offset"] == 16
    r = await fsmod.fs(action="read", path=str(p), char_offset=10 ** 9, char_limit=10)
    assert r["content"] == ""
    assert "next_char_offset" not in r


async def test_plain_reads_carry_no_char_paging_keys(tmp_path):
    p = tmp_path / "plain.txt"
    p.write_text("l1\nl2\nl3\n", encoding="utf-8")
    r = await fsmod.fs(action="read", path=str(p), offset=2, limit=1)
    assert r["content"] == "l2\n"
    assert not {"char_offset", "total_chars", "next_char_offset"} & set(r)


async def test_read_with_char_limit_is_not_held_to_the_whole_file_cap(tmp_path, monkeypatch):
    p = tmp_path / "capped.txt"
    p.write_text("0123456789" * 50, encoding="utf-8")
    monkeypatch.setattr(fsmod, "MAX_READ_BYTES", 100)
    r = await fsmod.fs(action="read", path=str(p))
    assert r["success"] is False
    assert "char_limit" in r["error"]
    r = await fsmod.fs(action="read", path=str(p), char_offset=495, char_limit=10)
    assert r["success"] is True
    assert r["content"] == "56789"


# --------------------------- invisible characters ---------------------------

def _crlf_py(tmp_path):
    p = tmp_path / "bidi.py"
    p.write_bytes(('A = "a"\r\nB = "b"\r\nC = "zw' + ZERO_WIDTH_SPACE + '"\r\n').encode("utf-8"))
    return p


@pytest.mark.regression
async def test_edit_warns_when_it_adds_an_invisible_character(tmp_path):
    # REGRESSION: an escape meant as source text in new_text reached the file as a
    # bidi control character, and nothing said so. (2026-12-08)
    p = _crlf_py(tmp_path)
    r = await fsmod.fs(action="edit", path=str(p), edits=[
        {"old_text": 'B = "b"', "new_text": 'B = "b' + ARABIC_LETTER_MARK + '"'},
    ])
    assert r["success"] is True and r["written"] is True
    assert ARABIC_LETTER_MARK in p.read_text(encoding="utf-8")
    assert p.read_bytes().count(b"\r\n") == 3
    warning = r["warning"]
    assert "U+061C ARABIC LETTER MARK on line 2" in warning
    assert BACKSLASH + "u061c" in warning and BACKSLASH + "U0000061c" in warning
    assert not fsmod._INVISIBLE_RE.search(warning)


async def test_edit_does_not_warn_about_a_character_old_text_had(tmp_path):
    p = _crlf_py(tmp_path)
    r = await fsmod.fs(action="edit", path=str(p), edits=[
        {"old_text": 'C = "zw' + ZERO_WIDTH_SPACE + '"', "new_text": 'C = "zw' + ZERO_WIDTH_SPACE + '!"'},
    ])
    assert r["success"] is True
    assert "warning" not in r


async def test_edit_does_not_flag_tabs(tmp_path):
    p = _crlf_py(tmp_path)
    r = await fsmod.fs(action="edit", path=str(p), edits=[{"old_text": 'A = "a"', "new_text": 'A = "a' + TAB + 'b"'}])
    assert r["success"] is True
    assert "warning" not in r


async def test_edit_dry_run_warns_and_writes_nothing(tmp_path):
    p = _crlf_py(tmp_path)
    before = p.read_bytes()
    r = await fsmod.fs(action="edit", path=str(p), dry_run=True, edits=[
        {"old_text": 'A = "a"', "new_text": 'A = "' + ESC + '[0m"\nD = "' + RTL_OVERRIDE + '"'},
    ])
    assert p.read_bytes() == before
    warning = r["warning"]
    assert "would add" in warning
    assert "U+001B control character on line 1" in warning
    assert "U+202E RIGHT-TO-LEFT OVERRIDE on line 2" in warning


async def test_rolled_back_edit_keeps_the_rollback_warning(tmp_path):
    p = _crlf_py(tmp_path)
    before = p.read_bytes()
    r = await fsmod.fs(action="edit", path=str(p), edits=[
        {"old_text": 'A = "a"', "new_text": 'A = "' + RTL_MARK + '"'},
        {"old_text": "NOT THERE", "new_text": "x"},
    ])
    assert r["success"] is False
    assert r["warning"].startswith("ROLLED BACK")
    assert p.read_bytes() == before


@pytest.mark.regression
async def test_write_warns_only_about_characters_the_file_lacked(tmp_path):
    # REGRESSION: same silent invisible characters, through write. (2026-12-08)
    p = tmp_path / "w.txt"
    r = await fsmod.fs(action="write", path=str(p), content="one\ntwo" + BOM + "\nthree\n")
    assert "U+FEFF ZERO WIDTH NO-BREAK SPACE on line 2" in r["warning"]
    r = await fsmod.fs(action="write", path=str(p), content="one\ntwo" + BOM + "\nthree changed\n")
    assert "warning" not in r
    r = await fsmod.fs(action="write", path=str(p), content="four" + LTR_ISOLATE + "\n", mode="append")
    assert "U+2066 LEFT-TO-RIGHT ISOLATE on line 4" in r["warning"]
    r = await fsmod.fs(action="write", path=str(p), content="ins" + NUL + "\n", mode="insert", offset=2)
    assert "U+0000 control character on line 2" in r["warning"]
    r = await fsmod.fs(action="write", path=str(p), content="plain\r\ntext" + TAB + "\n", mode="overwrite")
    assert "warning" not in r


@pytest.mark.regression
async def test_write_knows_what_a_big_or_utf16_file_already_held(tmp_path):
    # REGRESSION: write compared against the audit copy, a placeholder over 1 MB that also misreads
    # UTF-16, so it warned about characters the file already had. (2026-12-12)
    form_feed = chr(12)
    big = tmp_path / "big.txt"
    big.write_bytes(b"a\n" * 600_000 + ("page" + form_feed + "break\n").encode())
    r = await fsmod.fs(action="write", path=str(big), content="more" + form_feed + "\n", mode="append")
    assert "warning" not in r
    r = await fsmod.fs(action="write", path=str(big), content="new" + form_feed + "\n")
    assert "warning" not in r
    u16 = tmp_path / "u16.txt"
    u16.write_bytes(b"\xff\xfe" + ("one" + ZERO_WIDTH_SPACE + "\r\n").encode("utf-16-le"))
    r = await fsmod.fs(action="write", path=str(u16), content="one" + ZERO_WIDTH_SPACE + " changed\n")
    assert "warning" not in r
    assert u16.read_bytes().startswith(b"\xff\xfe")
    r = await fsmod.fs(action="write", path=str(u16), content="two" + RTL_MARK + "\n")
    assert "U+200F" in r["warning"]


# -------------------- grep: excluded dirs and binary files --------------------

def _exclude_tree(root):
    (root / "src" / "__pycache__").mkdir(parents=True)
    (root / "node_modules" / "pkg").mkdir(parents=True)
    (root / "src" / "a.py").write_text("needle here\n", encoding="utf-8")
    (root / "node_modules" / "pkg" / "b.js").write_text("needle in deps\n", encoding="utf-8")
    (root / "src" / "__pycache__" / "a.cpython-312.pyc").write_bytes(b"\x00\x01needle\x00")
    (root / "src" / "blob.bin").write_bytes(b"needle\x00\x00binary")
    return root


def _matched_files(r):
    return sorted(m["file"] for m in r["matches"] if "file" in m)


@pytest.mark.regression
async def test_grep_skips_default_dirs_and_binary_files(tmp_path):
    # REGRESSION: a repo-wide grep walked .venv and __pycache__, and .pyc and
    # site-packages hits crowded out the real ones. (2026-12-12)
    root = _exclude_tree(tmp_path / "tree")
    r = await fsmod.fs(action="grep", path=str(root), pattern="needle")
    assert _matched_files(r) == [str(root / "src" / "a.py")]
    assert r["dirs_skipped"] == 2  # node_modules, __pycache__
    assert r["exclude_dirs"] == list(fsmod.GREP_EXCLUDE_DIRS)
    assert r["files_skipped"] == 1  # blob.bin
    assert r["files_searched"] == 1


async def test_grep_reports_no_skips_when_nothing_was_skipped(tmp_path):
    (tmp_path / "plain.txt").write_text("needle\n", encoding="utf-8")
    r = await fsmod.fs(action="grep", path=str(tmp_path), pattern="needle")
    assert r["count"] == 1
    assert not {"dirs_skipped", "exclude_dirs", "files_skipped"} & set(r)


async def test_grep_exclude_dirs_empty_list_searches_every_dir(tmp_path):
    root = _exclude_tree(tmp_path / "tree")
    r = await fsmod.fs(action="grep", path=str(root), pattern="needle", exclude_dirs=[])
    assert _matched_files(r) == sorted([str(root / "node_modules" / "pkg" / "b.js"), str(root / "src" / "a.py")])
    assert "dirs_skipped" not in r
    assert r["files_skipped"] == 2  # binaries are still skipped: the .pyc and blob.bin


async def test_grep_exclude_dirs_override_is_a_case_insensitive_glob(tmp_path):
    root = _exclude_tree(tmp_path / "tree")
    r = await fsmod.fs(action="grep", path=str(root), pattern="needle", exclude_dirs=["NODE_*"])
    assert r["dirs_skipped"] == 1
    assert r["exclude_dirs"] == ["node_*"]
    assert _matched_files(r) == [str(root / "src" / "a.py")]
    assert r["files_skipped"] == 2  # __pycache__ is walked now, and its .pyc is skipped as binary


async def test_grep_never_excludes_the_path_it_was_given(tmp_path):
    root = _exclude_tree(tmp_path / "tree")
    r = await fsmod.fs(action="grep", path=str(root / "node_modules"), pattern="needle")
    assert r["count"] == 1


async def test_grep_searches_a_binary_file_named_directly(tmp_path):
    root = _exclude_tree(tmp_path / "tree")
    r = await fsmod.fs(action="grep", path=str(root / "src" / "blob.bin"), pattern="needle")
    assert r["count"] == 1


# ------------------------------ over MCP stdio ------------------------------

async def test_new_fs_arguments_reach_the_tool_over_stdio(tmp_path):
    root = _exclude_tree(tmp_path / "tree")
    long_file = _long_line_file(tmp_path)
    env = {"FS_AUDIT_ROOT": str(tmp_path / "fsaud"), "EXEC_AUDIT_ROOT": str(tmp_path / "execaud")}
    async with connect(env=env, cwd=str(tmp_path)) as session:
        tools = await session.list_tools()
        props = next(t for t in tools.tools if t.name == "fs").inputSchema["properties"]
        grep = await call(session, "fs", {"action": "grep", "path": str(root), "pattern": "needle", "exclude_dirs": []})
        read = await call(session, "fs", {"action": "read", "path": str(long_file), "offset": 2, "limit": 1,
                                          "char_offset": 5000, "char_limit": 6})
    assert {"exclude_dirs", "char_offset", "char_limit"} <= set(props)
    assert grep["count"] == 2
    assert "dirs_skipped" not in grep
    assert read["content"] == "Needle"
