"""Shared pytest fixtures for the shell-0 suite.

Isolation model. These tools are deliberately unsandboxed and have real side
effects, so the suite must keep itself hermetic:

  * Audit is OFF by default (and redirected into tmp_path when on). Left on, the
    read/grep/search logging would write the query text into access.log and then
    grep/search would walk that log and match its own query - self-contamination.
    Tests that assert on audit output request the `audit_on` fixture.
  * The persistent python worker and the module-level asyncio locks are recreated
    per test. pytest-asyncio gives each test function its own event loop; a lock
    or subprocess bound to a previous (now-closed) loop would otherwise raise
    "bound to a different event loop" the second time it is touched. Recreating
    them at setup - before this test's loop starts - lets each bind fresh.
"""
import asyncio
import shutil
import struct
import sys
import zlib
from datetime import datetime
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

# Windows needs the Proactor loop for asyncio subprocesses (the python worker,
# the js/terminal children, and the stdio client all spawn processes; the
# Selector loop raises NotImplementedError on subprocess transports).
if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

import tools.filesystem as filesystem
import tools.python_runner as python_runner
import tools.js_runner as js_runner
import tools.terminal_exec as terminal_exec

NODE = shutil.which("node")
AUDIT_MODULES = (filesystem, python_runner, js_runner, terminal_exec)


@pytest.fixture(autouse=True)
def isolate_audit(tmp_path, monkeypatch):
    """Redirect every tool's forensic audit into this test's tmp dir, OFF by default.

    Returned so `audit_on` (and audit-behaviour tests) can read the logs back.
    """
    fs_audit = tmp_path / "fs_audit"
    exec_audit = tmp_path / "exec_audit"
    monkeypatch.setattr(filesystem, "AUDIT_ROOT", fs_audit)
    monkeypatch.setattr(filesystem, "AUDIT_SESSION_DIR", None)
    monkeypatch.setattr(filesystem, "AUDIT_DISABLED", True)
    for mod in (python_runner, js_runner, terminal_exec):
        monkeypatch.setattr(mod, "EXEC_AUDIT_ROOT", exec_audit)
        monkeypatch.setattr(mod, "EXEC_AUDIT_SESSION_DIR", None)
        monkeypatch.setattr(mod, "AUDIT_DISABLED", True)
    for mod in AUDIT_MODULES:
        monkeypatch.setattr(mod, "_audit_size", None)
        monkeypatch.setattr(mod, "_audit_last_scan", float("-inf"))
        monkeypatch.setattr(mod, "_audit_worker", None)
    yield {"fs_audit": fs_audit, "exec_audit": exec_audit}
    # A prune thread must not outlive its test and scan the next test's audit root.
    for mod in AUDIT_MODULES:
        if mod._audit_worker is not None:
            mod._audit_worker.join(10)


@pytest.fixture
def audit_on(isolate_audit, monkeypatch):
    """Enable the forensic audit (still redirected to tmp) for audit-behaviour tests."""
    for mod in (filesystem, python_runner, js_runner, terminal_exec):
        monkeypatch.setattr(mod, "AUDIT_DISABLED", False)
    return isolate_audit


class _FrozenClock(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 1, 1, 12, 0, 0, 123456)


@pytest.fixture
def frozen_clock(monkeypatch):
    """Stop the clock, so any number of audit events land in one clock tick every time."""
    for mod in (filesystem, python_runner, js_runner, terminal_exec):
        monkeypatch.setattr(mod, "datetime", _FrozenClock)


@pytest.fixture(autouse=True)
def _fresh_async_primitives(monkeypatch):
    """Recreate loop-bound globals per test, and kill the worker between tests."""
    monkeypatch.setattr(python_runner, "_worker_lock", asyncio.Lock())
    monkeypatch.setattr(js_runner, "_JS_STATE_LOCK", asyncio.Lock())
    python_runner._reset_worker()
    yield
    python_runner._reset_worker()


def _png_bytes(width, height, rgb=(200, 30, 30)):
    """A valid solid-color RGB PNG, built without Pillow so no-Pillow paths can be tested too."""
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    rows = b"".join(b"\x00" + bytes(rgb) * width for _ in range(height))
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")


@pytest.fixture
def png_bytes():
    return _png_bytes


@pytest.fixture
def workdir(tmp_path, monkeypatch):
    """chdir into an isolated dir. js_exec writes its state file and temp scripts
    into os.getcwd(), so js tests must run from a throwaway cwd."""
    d = tmp_path / "work"
    d.mkdir()
    monkeypatch.chdir(d)
    return d
