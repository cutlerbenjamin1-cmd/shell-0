"""python_exec fresh=true: one call in its own throwaway interpreter.

The default worker is shared by every caller, so imports (sys.modules),
sys.path, cwd, env and globals carry over between calls. fresh=true runs the
call in a new interpreter that loads modules from disk, shares nothing in
either direction, exits normally afterwards (atexit, flushes), and is killed
on timeout or if it lingers past a short grace period.
"""
import asyncio
import time

import pytest

import tools.python_runner as pymod


@pytest.fixture
def spawned(monkeypatch):
    """Record every worker process python_runner starts (shared and fresh)."""
    procs = []
    real_spawn = pymod._spawn_worker

    async def recording_spawn():
        proc = await real_spawn()
        procs.append(proc)
        return proc

    monkeypatch.setattr(pymod, "_spawn_worker", recording_spawn)
    return procs


def _write(path, text):
    path.write_text(text, encoding="utf-8")
    return path


@pytest.mark.regression
async def test_fresh_does_not_see_shared_state():
    await pymod.exec_python("shared_only = 1")
    r = await pymod.exec_python("'shared_only' in globals()", fresh=True)
    assert r["success"] is True and r["result"] is False
    r = await pymod.exec_python("shared_only")
    assert r["result"] == 1  # the shared worker kept its state


@pytest.mark.regression
async def test_fresh_state_does_not_leak():
    r = await pymod.exec_python("fresh_only = 1", fresh=True)
    assert r["success"] is True
    r = await pymod.exec_python("'fresh_only' in globals()")
    assert r["result"] is False  # nothing leaks into the shared worker
    r = await pymod.exec_python("fresh_only", fresh=True)
    assert r["success"] is False and r["error"]["type"] == "NameError"  # nor into the next fresh call


@pytest.mark.regression
async def test_fresh_reimports_module_edited_on_disk(tmp_path):
    # REGRESSION: the shared worker serves the copy cached in sys.modules, so an
    # edited project module came back stale. fresh=true reads it from disk. (2026-12-12)
    mod = _write(tmp_path / "shell0_stale_probe.py", "VERSION = 1\n")
    code = f"import sys; sys.path.insert(0, {str(tmp_path)!r}); import shell0_stale_probe; shell0_stale_probe.VERSION"
    assert (await pymod.exec_python(code))["result"] == 1
    _write(mod, "VERSION = 2  # edited\n")
    assert (await pymod.exec_python(code))["result"] == 1  # shared: still the cached copy (documented)
    assert (await pymod.exec_python(code, fresh=True))["result"] == 2


@pytest.mark.regression
async def test_fresh_avoids_same_named_module_from_another_caller(tmp_path):
    # REGRESSION: caller A imported its collide_mod into the shared worker; caller
    # B's own package then got A's module from sys.modules and failed with
    # AttributeError. fresh=true gives B its own interpreter. (2026-12-12)
    pkg_a, pkg_b = tmp_path / "pkg_a", tmp_path / "pkg_b"
    pkg_a.mkdir()
    pkg_b.mkdir()
    _write(pkg_a / "collide_mod.py", "WHO = 'A'\n")
    _write(pkg_b / "collide_mod.py", "WHO = 'B'\n\n\ndef norm_text(s):\n    return ' '.join(s.split()).lower()\n")
    _write(pkg_b / "uses_collide.py", "import collide_mod\n\n\ndef run():\n    return collide_mod.norm_text('  Hello   World ')\n")
    code_a = f"import sys; sys.path.insert(0, {str(pkg_a)!r}); import collide_mod; collide_mod.WHO"
    code_b = f"import sys; sys.path.insert(0, {str(pkg_b)!r}); import uses_collide; uses_collide.run()"

    assert (await pymod.exec_python(code_a))["result"] == "A"
    shared = await pymod.exec_python(code_b)
    # The collision still happens in the shared worker by design; this proves the setup reproduces it.
    assert shared["success"] is False and shared["error"]["type"] == "AttributeError"
    r = await pymod.exec_python(code_b, fresh=True)
    assert r["success"] is True and r["result"] == "hello world"


async def test_fresh_does_not_wait_for_busy_shared_worker():
    slow = asyncio.create_task(pymod.exec_python("import time; time.sleep(4); print('slow')"))
    await asyncio.sleep(0.5)
    r = await pymod.exec_python("print('quick')", fresh=True)
    assert r["output"] == "quick\n"
    assert not slow.done()
    assert (await slow)["output"] == "slow\n"


async def test_fresh_worker_exits_normally(tmp_path, spawned):
    marker = tmp_path / "atexit.txt"
    code = (
        "import atexit\n"
        f"atexit.register(lambda: open({str(marker)!r}, 'w').write('atexit-ran'))\n"
        "print('done')"
    )
    r = await pymod.exec_python(code, fresh=True)
    assert r["output"] == "done\n"
    assert spawned[-1].returncode == 0
    assert marker.read_text() == "atexit-ran"


async def test_fresh_worker_that_lingers_is_killed(monkeypatch, spawned):
    monkeypatch.setattr(pymod, "_FRESH_EXIT_GRACE", 1.0)
    t0 = time.perf_counter()
    r = await pymod.exec_python(
        "import threading, time; threading.Thread(target=time.sleep, args=(60,)).start(); print('ok')",
        fresh=True,
    )
    assert r["output"] == "ok\n"
    assert spawned[-1].returncode is not None
    assert time.perf_counter() - t0 < 15


async def test_fresh_timeout_kills_only_that_worker(monkeypatch, spawned):
    await pymod.exec_python("survivor = 1")
    monkeypatch.setattr(pymod, "EXECUTION_TIMEOUT_SECONDS", 2)
    r = await pymod.exec_python("import time; time.sleep(30)", fresh=True)
    assert r["success"] is False and r["error"]["type"] == "Timeout"
    assert "persistent state" not in r["output"]  # the shared worker was not touched
    assert spawned[-1].returncode is not None
    assert (await pymod.exec_python("survivor"))["result"] == 1


async def test_fresh_error_shape_matches_shared():
    r = await pymod.exec_python("print('before'); raise KeyError('k')", fresh=True)
    assert set(r) == {"success", "error", "output", "stderr"}
    assert r["error"]["type"] == "KeyError"
    assert r["output"].startswith("before\n") and "Traceback" in r["output"]


async def test_fresh_leaves_no_process_behind(spawned):
    for _ in range(3):
        await pymod.exec_python("1 + 1", fresh=True)
    assert len(spawned) == 3
    assert all(p.returncode is not None for p in spawned)


async def test_fresh_is_audited(audit_on):
    await pymod.exec_python("x_fresh_audit = 1", fresh=True)
    records = list(audit_on["exec_audit"].rglob("*_python_ok.py"))
    assert len(records) == 1 and "x_fresh_audit = 1" in records[0].read_text(encoding="utf-8")


async def test_fresh_extended_imports():
    pytest.importorskip("numpy")
    r = await pymod.exec_python("int(np.arange(4).sum())", extended_imports=True, fresh=True)
    assert r["result"] == 6
