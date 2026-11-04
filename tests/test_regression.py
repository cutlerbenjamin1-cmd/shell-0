"""Named regressions with no natural per-tool home: the server output-hardening
helpers, plus the flagship terminal-hang repro in its true habitat (live stdio).

Most regressions live beside the tool they guard (search the suite for
"REGRESSION:"); this file covers the server layer and the one bug that only
fully reproduces over the wire. See tests/README.md for the provenance table.
"""
import asyncio
import inspect
import json

import pytest

import server
import tools.filesystem as fsmod
import tools.terminal_exec as termmod
from stdio_driver import call, connect

pytestmark = pytest.mark.regression


def test_sanitize_surrogates_survives_lone_surrogate():
    # REGRESSION: a lone UTF-16 surrogate in tool output raised
    # PydanticSerializationError and killed the whole response. It must be
    # scrubbed to a valid, UTF-8-encodable payload.
    payload = {"success": True, "content": "bad\ud83d-surrogate", "nested": ["\udc00x"]}
    cleaned = server._sanitize_surrogates(payload)
    # must not raise:
    json.dumps(cleaned, ensure_ascii=False).encode("utf-8")


def test_truncate_output_keeps_valid_json_envelope():
    # REGRESSION: oversized output must be trimmed to a valid JSON envelope under
    # the cap, not blow up the caller's context or corrupt framing.
    big = {"success": True, "output": "Z" * 200_000}
    out = server._truncate_output(big, tool_name="python_exec")
    encoded = json.dumps(out, ensure_ascii=False)
    assert len(encoded) <= server.OUTPUT_MAX_CHARS
    assert out.get("success") is True


def test_truncate_output_preserves_error_field():
    # REGRESSION: the smart truncator's field list didn't include "error", so a
    # failing call with an oversized *string* error (a huge traceback, stderr
    # echoed into the field) fell straight to the metadata-only fallback
    # envelope, which also excludes "error" - the actual failure reason was
    # silently dropped instead of trimmed. (audit 2026-07-16)
    big = {"success": False, "error": "E" * 200_000}
    out = server._truncate_output(big, tool_name="terminal")
    encoded = json.dumps(out, ensure_ascii=False)
    assert len(encoded) <= server.OUTPUT_MAX_CHARS
    assert out.get("success") is False
    assert "error" in out and "E" in out["error"]


def _grep_payload(count=400, capped=False):
    return {
        "success": True, "root": "/x", "pattern": "_", "regex": False, "ignore_case": False,
        "matches": [{"file": "/x/a.py", "line": i, "content": f"line {i} " + "y" * 150} for i in range(count)],
        "count": count, "files_matched": 1, "files_searched": 7, "truncated": capped,
    }


def _fits(out):
    return len(json.dumps(out, ensure_ascii=False)) <= server.OUTPUT_MAX_CHARS


def test_truncate_output_keeps_nested_data():
    # REGRESSION: a response over the cap with no top-level text field or results
    # list came back as success:true with no data at all. Nested data now survives
    # as a preview of the raw JSON. (2026-11-04)
    big = {"success": True, "title": "THE-TITLE", "rows": [{"v": f"row {i} " * 50} for i in range(100)]}
    out = server._truncate_output(big)
    assert out["truncated"] is True
    assert "THE-TITLE" in out["preview"]
    assert "raw JSON" in out["note"]
    assert "offset/limit" not in out["note"]


def test_truncate_output_keeps_grep_matches_structured():
    # REGRESSION: grep and search results over the cap collapsed into one preview
    # string and lost the fields needed to narrow the query. (2026-11-04)
    out = server._truncate_output(_grep_payload(), tool_name="fs")
    assert "preview" not in out
    assert out["matches"][3]["content"] == "line 3 " + "y" * 150
    assert len(out["matches"]) > 50
    assert f"{len(out['matches'])} of 400 results shown" in out["note"]
    assert "may be more" not in out["note"]
    for key, value in (("pattern", "_"), ("root", "/x"), ("count", 400), ("files_matched", 1), ("files_searched", 7)):
        assert out[key] == value
    assert _fits(out)


def test_truncate_output_reports_the_search_own_limit():
    out = server._truncate_output(_grep_payload(capped=True), tool_name="fs")
    assert "may be more" in out["note"]


@pytest.mark.parametrize("key", ["matches", "items", "results"])
def test_truncate_output_packs_short_entries_under_the_cap(key):
    # The +2 separator allowance matters most on long lists of short strings.
    big = {"success": True, key: [f"/dir/file_{i}.py" for i in range(5000)], "count": 5000}
    out = server._truncate_output(big, tool_name="fs")
    assert out[key][0] == "/dir/file_0.py"
    assert "of 5000 results shown" in out["note"]
    assert _fits(out)


@pytest.mark.parametrize("big", [
    {"success": True, "matches": [{"content": "MARKER" + "z" * 40000}], "count": 1},
    {"success": True, "items": [], "other": [{"v": "MARKER" + "y" * 40000}]},
    {"success": True, "result": "ok", "rows": [{"v": "MARKER" + "z" * 40000}]},
])
def test_truncate_output_previews_data_that_will_not_pack(big):
    out = server._truncate_output(big)
    assert "MARKER" in out["preview"]
    assert _fits(out)


def test_truncate_output_content_field_keeps_offset_note():
    # Quotes double when serialized, so this stays over the cap after the field is trimmed.
    big = {"success": True, "content": "".join(f'line {i} "q"\n' for i in range(5000)), "path": "p"}
    out = server._truncate_output(big, tool_name="fs")
    assert "offset/limit" in out["note"]
    assert out["path"] == "p"


def test_truncate_marker_reports_the_real_line_number():
    # REGRESSION: the marker said "resume offset <char position>", which reads as a
    # value for fs read's line-based offset. It now states chars and lines. (2026-11-04)
    text = "".join(f"line {i}\n" for i in range(5000))
    out, was_truncated, info = server._truncate_content_field(text, 5000)
    assert was_truncated
    line = text.count("\n", 0, info["head_end"]) + 1
    assert f"line {line:,} of this output" in out
    assert "resume offset" not in out


async def test_real_grep_through_the_cap():
    raw = await fsmod.fs(action="grep", path=fsmod.__file__, pattern="_", max_results=400, max_line_length=80)
    assert raw["count"] == 400
    assert not _fits(raw)
    out = server._truncate_output(raw, tool_name="fs")
    assert "preview" not in out
    assert out["matches"] == raw["matches"][:len(out["matches"])]
    assert len(out["matches"]) > 50
    assert "may be more" in out["note"]
    assert _fits(out)


def test_tool_schemas_describe_current_behaviour():
    # REGRESSION: the fs description promised autofixing that corrupted files, and the
    # schema advertised preserve_indentation. Schemas must match the code. (2026-11-04)
    tools = {t.name: t for t in server._TOOL_REGISTRY.get_schemas()}
    fs = tools["fs"]
    assert "Auto-fixes" not in fs.description
    assert "replace_all" in fs.description
    assert "preserve_indentation" not in fs.inputSchema["properties"]
    terminal = tools["terminal"]
    assert terminal.inputSchema["properties"]["shell"]["enum"] == ["default", "wsl"]
    parameters = inspect.signature(termmod.terminal_exec).parameters
    assert set(terminal.inputSchema["properties"]) <= set(parameters)


async def test_no_output_command_returns_over_stdio(tmp_path):
    # REGRESSION (the original bug in its habitat): a no-output command run
    # through the live MCP stdio server must return, not hang. This is the truest
    # repro - the child once inherited the JSON-RPC stdin over stdio.
    # (session 4c9451c7, 2025-11-30)
    env = {"FS_AUDIT_ROOT": str(tmp_path / "a"), "EXEC_AUDIT_ROOT": str(tmp_path / "b")}
    async with connect(env=env, cwd=str(tmp_path)) as session:
        r = await asyncio.wait_for(call(session, "terminal", {"command": "cd ."}), timeout=30)
    assert r["success"] is True
    assert "completed" in r["output"].lower()
