"""Coverage + regression tests for python_exec (tools/python_runner.py + worker).

The worker is a persistent subprocess; conftest resets it between tests, so state
that must persist within a test survives across calls, but never leaks across
tests. fresh=true (a throwaway interpreter per call) is covered in
test_python_exec_fresh.py.
"""
import asyncio
import json
import os
import sys

import pytest

import server
import tools.python_runner as pymod


async def test_stdout_capture():
    r = await pymod.exec_python("print('hi there')")
    assert r["success"] is True
    assert "hi there" in r["output"]


async def test_last_expression_result():
    r = await pymod.exec_python("21 * 2")
    assert r["success"] is True
    assert r["result"] == 42


async def test_error_is_structured():
    r = await pymod.exec_python("1 / 0")
    assert r["success"] is False
    assert r["error"]["type"] == "ZeroDivisionError"
    assert "Traceback (most recent call last)" in r["output"]


async def test_syntax_error_reported_not_crash():
    r = await pymod.exec_python("def broken(:\n    pass")
    assert r["success"] is False
    # a following call still works -> the server did not fall over
    r2 = await pymod.exec_python("1 + 1")
    assert r2["result"] == 2


@pytest.mark.regression
async def test_persistent_state_across_calls():
    r1 = await pymod.exec_python("counter = 5")
    assert r1["success"] is True
    r2 = await pymod.exec_python("counter += 10\ncounter")
    assert r2["success"] is True
    assert r2["result"] == 15


async def test_stderr_captured():
    r = await pymod.exec_python("import sys; sys.stderr.write('warn!')")
    assert r["success"] is True
    assert "warn!" in r["stderr"]


async def test_result_jsonable_container():
    r = await pymod.exec_python("{'a': 1, 'b': [1, 2, 3]}")
    assert r["success"] is True
    assert r["result"] == {"a": 1, "b": [1, 2, 3]}


async def test_extended_imports_absent_is_not_an_error():
    # extended_imports pre-imports numpy/pandas only if present; missing must be
    # silently ignored, not raise.
    r = await pymod.exec_python("print('ok')", extended_imports=True)
    assert r["success"] is True


async def test_resource_limit_too_many_lines():
    code = "\n".join("x = 1" for _ in range(2001))
    r = await pymod.exec_python(code)
    assert r["success"] is False
    blob = ((r.get("error") or {}).get("message", "") + r.get("output", "")).lower()
    assert "lines" in blob or "limit" in blob


async def test_resource_limit_source_too_large():
    code = "x = '" + ("a" * 100_001) + "'"
    r = await pymod.exec_python(code)
    assert r["success"] is False


@pytest.mark.regression
async def test_timeout_kills_and_resets_state(monkeypatch):
    # REGRESSION: a timeout must actually kill the worker (real kill, not a thread
    # nudge) and reset persistent state on the next call. (python_runner design)
    monkeypatch.setattr(pymod, "EXECUTION_TIMEOUT_SECONDS", 2)
    await pymod.exec_python("survivor = 123")
    r = await pymod.exec_python("import time; time.sleep(30)")
    assert r["success"] is False
    blob = ((r.get("error") or {}).get("message", "") + r.get("output", "")).lower()
    assert "timeout" in blob or "time" in blob
    r2 = await pymod.exec_python("'survivor' in dir()")
    assert r2["result"] is False


@pytest.mark.regression
async def test_worker_crash_recovers():
    # REGRESSION: a hard worker exit (os._exit / OOM) must be reported cleanly and
    # the next call must respawn a fresh worker. (_python_worker)
    r = await pymod.exec_python("import os; os._exit(0)")
    assert r["success"] is False
    r2 = await pymod.exec_python("1 + 1")
    assert r2["success"] is True
    assert r2["result"] == 2


@pytest.mark.regression
async def test_fd1_write_does_not_corrupt_protocol():
    # REGRESSION: user code writing raw bytes to fd 1 must not corrupt the
    # newline-JSON worker protocol (the worker redirects fd 1 to fd 2). (_python_worker)
    r = await pymod.exec_python("import os; os.write(1, b'raw-bytes'); print('after')")
    assert r["success"] is True
    assert "after" in r["output"]


@pytest.mark.regression
async def test_printed_text_returned_once():
    # REGRESSION: the response carried the printed text twice ("stdout" and
    # "output"), so the 15,000-char response cap fit only ~7,000 printed chars
    # before print('x' * 9000) was cut. It now travels once, in "output". (2026-12-12)
    r = await pymod.exec_python("print('x' * 9000)")
    assert set(r) == {"success", "output", "stderr", "result"}
    assert r["output"] == "x" * 9000 + "\n"
    capped = server._truncate_output(dict(r), tool_name="python_exec")
    assert capped == r  # fits under the default cap untouched


async def test_result_not_repeated_in_output():
    r = await pymod.exec_python("print('shown'); {'a': [1, 2], 'b': 'café'}")
    assert r["result"] == {"a": [1, 2], "b": "café"}
    assert r["output"] == "shown\n"


@pytest.mark.regression
async def test_error_carries_traceback_once():
    # REGRESSION: a failure returned the traceback twice (error.traceback and
    # output) plus the printed text twice. Now: error is {type, message}; output
    # is the printed text followed by the traceback, once. (2026-12-12)
    r = await pymod.exec_python("print('before')\ndef f():\n    return 1 / 0\nf()")
    assert set(r) == {"success", "error", "output", "stderr"}
    assert r["error"] == {"type": "ZeroDivisionError", "message": "division by zero"}
    assert r["output"].startswith("before\n")
    assert "line 3, in f" in r["output"]
    assert json.dumps(r).count("Traceback (most recent call last)") == 1


async def test_syntax_error_output_points_at_user_code():
    r = await pymod.exec_python("def broken(:\n    pass")
    assert r["error"]["type"] == "SyntaxError"
    assert "<python_exec>" in r["output"] and "^" in r["output"]
    assert "python_runner" not in r["output"]  # no runner frames, only the submitted code's line


async def test_large_output_with_error_keeps_traceback_under_cap():
    # The server cap trims "output" head + tail, so the traceback at the end survives.
    r = await pymod.exec_python("print('y' * 30000)\nraise ValueError('boom')")
    capped = server._truncate_output(dict(r), tool_name="python_exec")
    assert capped["_truncated_field"] == "output"
    assert "ValueError: boom" in capped["output"]
    assert capped["error"]["type"] == "ValueError"
    assert len(json.dumps(capped, ensure_ascii=False)) <= server.OUTPUT_MAX_CHARS


@pytest.mark.regression
async def test_cancelled_call_does_not_answer_the_next_caller():
    # REGRESSION: cancelling a call mid-run left the shared worker busy with it,
    # so the next caller read the cancelled call's reply. A cancelled call now
    # resets the worker. (2026-12-12)
    task = asyncio.create_task(pymod.exec_python("import time; time.sleep(1.5); print('late')"))
    await asyncio.sleep(0.5)
    task.cancel()
    (res,) = await asyncio.gather(task, return_exceptions=True)
    assert isinstance(res, asyncio.CancelledError)
    r = await pymod.exec_python("print('next')")
    assert r["output"] == "next\n"


@pytest.mark.regression
@pytest.mark.skipif(sys.version_info < (3, 11), reason="python -P needs 3.11+")
@pytest.mark.parametrize("fresh", [False, True])
async def test_worker_sys_path_excludes_tools_dir(fresh):
    # REGRESSION: the worker ran as a script, so tools/ was sys.path[0] and
    # shell-0's own modules there shadowed same-named user imports. (2026-12-12)
    tools_dir = os.path.dirname(os.path.abspath(pymod.__file__))
    code = (
        "import os, sys, importlib.util\n"
        f"tools_dir = os.path.normcase({tools_dir!r})\n"
        "[any(os.path.normcase(os.path.abspath(p or os.getcwd())) == tools_dir for p in sys.path),"
        " importlib.util.find_spec('terminal_exec') is None]"
    )
    r = await pymod.exec_python(code, fresh=fresh)
    assert r["result"] == [False, True]


@pytest.mark.regression
def test_audit_keeps_every_record_in_one_clock_tick(audit_on, frozen_clock):
    # REGRESSION: runs finishing in one clock tick with the same status shared a record
    # name, and only the last survived. (2026-11-04)
    for i in range(3):
        pymod._log_python_exec(f"x = {i}")
    records = sorted(audit_on["exec_audit"].rglob("*_python_ok.py"))
    assert [f"x = {i}" in r.read_text(encoding="utf-8") for i, r in enumerate(records)] == [True] * 3
