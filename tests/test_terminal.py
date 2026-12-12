"""Coverage + regression tests for the terminal tool (tools/terminal_exec.py).

Commands are kept intentionally boring (echo / python one-liners / a controlled
sleeper) - the tool is unsandboxed, so the suite must never run anything
destructive.
"""
import asyncio
import contextlib
import importlib.util
import json
import os
import re
import shutil
import signal
import site
import subprocess
import sys
import threading
import time
from pathlib import Path

import anyio
import pytest

import tools.terminal_exec as termmod

IS_WINDOWS = sys.platform == "win32"


def _wsl_works():
    if not IS_WINDOWS or not shutil.which("wsl.exe"):
        return False
    try:
        return subprocess.run(["wsl.exe", "-e", "true"], capture_output=True, timeout=60).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


windows_only = pytest.mark.skipif(not IS_WINDOWS, reason="cmd.exe or OEM code page behaviour")
posix_only = pytest.mark.skipif(IS_WINDOWS, reason="bash default shell behaviour")
needs_wsl = pytest.mark.skipif(not _wsl_works(), reason="needs a working WSL distro")


async def test_echo_output():
    r = await termmod.terminal_exec(command="echo hello123")
    assert r["success"] is True
    assert "hello123" in r["output"]


async def test_exit_code_nonzero():
    r = await termmod.terminal_exec(command="exit 3")
    assert r["success"] is False
    assert r["exit_code"] == 3


@pytest.mark.regression
async def test_no_output_command_returns_quickly():
    # REGRESSION: a successful command with no stdout once hung the invisible
    # terminal forever - the child inherited the MCP stdin (the JSON-RPC channel).
    # With stdin=DEVNULL it must return promptly with a completion sentinel.
    # (session 4c9451c7, 2025-11-30)
    start = time.time()
    r = await termmod.terminal_exec(command="cd .", timeout=30)
    assert r["success"] is True
    assert time.time() - start < 15
    assert "completed" in r["output"].lower()


@pytest.mark.regression
async def test_python_dash_c_returns():
    # REGRESSION: `python -c` on success was the canonical hang repro.
    r = await termmod.terminal_exec(command=f'"{sys.executable}" -c "print(2 + 2)"', timeout=30)
    assert r["success"] is True
    assert "4" in r["output"]


@pytest.mark.regression
async def test_timeout_returns_clean():
    # REGRESSION: a timeout must return a clean error and kill the process tree,
    # not hang. (audit 8df5b5e1: proc.kill once only killed the shell)
    start = time.time()
    r = await termmod.terminal_exec(
        command=f'"{sys.executable}" -c "import time; time.sleep(30)"', timeout=2
    )
    assert r["success"] is False
    assert "timed out" in r["error"].lower()
    assert time.time() - start < 15


async def test_cwd_is_respected(tmp_path):
    (tmp_path / "marker.txt").write_text("x", encoding="utf-8")
    r = await termmod.terminal_exec(
        command=f'"{sys.executable}" -c "import os; print(os.listdir())"',
        cwd=str(tmp_path),
    )
    assert r["success"] is True
    assert "marker.txt" in r["output"]


async def test_stderr_captured():
    r = await termmod.terminal_exec(command="echo errtext 1>&2")
    assert "errtext" in r["output"]
    assert "[stderr]" in r["output"]  # routed via the stderr channel, not stdout


async def test_background_task_lifecycle():
    r = await termmod.terminal_exec(
        command=f'"{sys.executable}" -c "import time; time.sleep(1); print(987654)"',
        run_in_background=True,
    )
    assert r["success"] is True and r["background"] is True
    tid = r["task_id"]

    status = {"status": "running"}
    for _ in range(50):
        status = await termmod.terminal_exec(bg_status=tid)
        if status["status"] != "running":
            break
        await asyncio.sleep(0.2)
    assert status["status"] == "completed"
    assert "987654" in status["output"]

    listing = await termmod.terminal_exec(bg_list=True)
    assert any(t["task_id"] == tid for t in listing["tasks"])


# ---------------------- 2026-07-16 audit pass regressions -------------------

def test_kill_proc_is_a_coroutine():
    # REGRESSION: _kill_proc once called blocking subprocess.run(taskkill) inline,
    # stalling the single-threaded event loop (every in-flight MCP tool call) for
    # up to its 5s timeout on every foreground timeout and every bg_kill. It must
    # be a coroutine that offloads taskkill to a thread. (audit 2026-07-16)
    assert asyncio.iscoroutinefunction(termmod._kill_proc)


@pytest.mark.regression
async def test_background_launch_is_audited_immediately(audit_on):
    # REGRESSION: background tasks were only audited at completion/kill, so a
    # server crash mid-task left zero trace the task ever ran. The launch itself
    # must be logged synchronously, before the task_id is returned. (audit 2026-07-16)
    exec_audit = audit_on["exec_audit"]
    r = await termmod.terminal_exec(
        command=f'"{sys.executable}" -c "import time; time.sleep(30)"',
        run_in_background=True,
    )
    assert r["success"] is True and r["background"] is True
    tid = r["task_id"]
    try:
        # the launch record exists NOW, long before the 30s sleeper could finish
        records = list(exec_audit.rglob("*terminal*"))
        blob = "\n".join(f.read_text(encoding="utf-8", errors="replace") for f in records)
        assert "Background task" in blob
        assert tid in blob
    finally:
        await termmod.terminal_exec(bg_kill=tid)


@pytest.mark.regression
async def test_timeout_defaults_bg_600_fg_120(monkeypatch):
    # REGRESSION: timeout defaulted to 120s and that same value was handed to the
    # background collector, so background jobs were silently killed at 120s. It is
    # now Optional and resolves to 600s background / 120s foreground. Both paths
    # funnel the resolved value into asyncio.wait_for, so capture it there - that
    # is the timeout that actually governs the process. (commit 84efe0e)
    seen = []
    real_wait_for = asyncio.wait_for

    async def spy_wait_for(aw, timeout=None, **kw):
        seen.append(timeout)
        return await real_wait_for(aw, timeout=timeout)
    monkeypatch.setattr(termmod.asyncio, "wait_for", spy_wait_for)

    # foreground, no explicit timeout -> resolves to 120
    r = await termmod.terminal_exec(command="echo fg_default")
    assert r["success"] is True
    assert 120 in seen

    # background, no explicit timeout -> the collector must get 600, never 120
    seen.clear()
    r = await termmod.terminal_exec(command="echo bg_default", run_in_background=True)
    assert r["success"] is True and r["background"] is True
    for _ in range(50):
        st = await termmod.terminal_exec(bg_status=r["task_id"])
        if st["status"] != "running":
            break
        await asyncio.sleep(0.1)
    assert 600 in seen
    assert 120 not in seen


# ------------------------- output and shell fidelity -------------------------

@windows_only
@pytest.mark.regression
async def test_cmd_refuses_multi_line_and_runs_nothing(tmp_path):
    # REGRESSION: cmd /c stops at the first line break and still exits 0, so the rest
    # of a multi-line command silently never ran and the call reported success. (2026-11-04)
    marker = tmp_path / "ran.txt"
    r = await termmod.terminal_exec(command=f'echo first > "{marker}"\necho second')
    assert r["success"] is False
    assert "first line" in r["error"]
    assert not marker.exists()


@posix_only
async def test_bash_still_runs_multi_line():
    r = await termmod.terminal_exec(command="echo one\necho two")
    assert r["success"] is True
    assert r["output"] == "one\ntwo"


async def test_trailing_newline_is_fine():
    r = await termmod.terminal_exec(command="echo hi\n")
    assert r["success"] is True
    assert r["output"].strip() == "hi"


@pytest.mark.regression
async def test_first_line_indent_kept():
    # REGRESSION: stdout.strip() removed the first line's indentation. (2026-11-04)
    r = await termmod.terminal_exec(
        command=f"\"{sys.executable}\" -c \"print('    first'); print('    second')\""
    )
    assert r["output"].replace("\r\n", "\n") == "    first\n    second"


@pytest.mark.regression
async def test_python_child_prints_non_ascii(monkeypatch):
    # REGRESSION: on Windows a Python child printing non-ASCII to the pipe crashed
    # with UnicodeEncodeError. Either variable below would hide the bug. (2026-11-04)
    monkeypatch.delenv("PYTHONUTF8", raising=False)
    monkeypatch.delenv("PYTHONIOENCODING", raising=False)
    r = await termmod.terminal_exec(command=f"\"{sys.executable}\" -c \"print('日本語 café — dash')\"")
    assert r["success"] is True, r
    assert r["output"] == "日本語 café — dash"


async def test_existing_utf8_choice_is_respected(monkeypatch):
    monkeypatch.setenv("PYTHONUTF8", "0")
    r = await termmod.terminal_exec(command=f"\"{sys.executable}\" -c \"import sys; print(sys.flags.utf8_mode)\"")
    assert r["output"] == "0"


@pytest.mark.regression
@pytest.mark.parametrize("data,expected", [
    (b"", ""),
    (b"ab", "ab"),
    ("日本語 café".encode("utf-8"), "日本語 café"),
    ("Ubuntu-24.04\r\n".encode("utf-16-le"), "Ubuntu-24.04\r\n"),
    ("hello".encode("utf-16"), "hello"),
])
def test_decode_output(data, expected):
    # REGRESSION: decoding as UTF-8 with errors="replace" destroyed OEM code page
    # bytes, and wsl.exe's UTF-16 output arrived full of NULs. (2026-11-04)
    assert termmod._decode_output(data) == expected


@windows_only
@pytest.mark.regression
def test_decode_output_falls_back_per_line_to_oem():
    codec = termmod._get_codec("OEMCP")
    assert termmod._decode_output("café\n".encode(codec)) == "café\n"
    data = "日本語\n".encode("utf-8") + "café\n".encode(codec) + "—\n".encode("utf-8")
    assert termmod._decode_output(data) == "日本語\ncafé\n—\n"


async def test_unknown_shell_rejected():
    r = await termmod.terminal_exec(command="echo x", shell="fish")
    assert r["success"] is False
    assert "Unknown shell" in r["error"]


@posix_only
async def test_wsl_shell_refused_off_windows():
    r = await termmod.terminal_exec(command="echo x", shell="wsl")
    assert r["success"] is False
    assert "only available on Windows" in r["error"]


# ------------------------------- shell='wsl' ---------------------------------
# REGRESSION for this section: going cmd -> wsl -> bash mangled quoting and %VAR%,
# and multi-line scripts were impossible. The script now goes to bash over stdin.
# (2026-11-04) Only short commands and throwaway sleeps with unique durations run here.

def _wsl(command, **kwargs):
    return termmod.terminal_exec(command=command, shell="wsl", **kwargs)


def test_wsl_is_never_shut_down():
    # WSL is one shared VM per machine, so stopping a task must never stop the VM.
    source = Path(termmod.__file__).read_text(encoding="utf-8")
    for forbidden in ('"--shutdown"', '"--terminate"', "'--shutdown'", "'--terminate'"):
        assert forbidden not in source


@needs_wsl
@pytest.mark.regression
async def test_wsl_quoting_and_percent_survive():
    r = await _wsl("""echo 'single $USER' `echo backtick` %OS% 100% a^b "x&y" 'p|q'""")
    assert r["success"] is True, r
    assert r["output"] == "single $USER backtick %OS% 100% a^b x&y p|q"


@needs_wsl
@pytest.mark.regression
@pytest.mark.parametrize("script,expected", [
    ("for i in 1 2; do\n  echo line $i\ndone\ncat <<'EOF'\nheredoc $USER \"q\"\nEOF\n", 'line 1\nline 2\nheredoc $USER "q"'),
    ("echo one\r\necho two\r\n", "one\ntwo"),
    ("cat\nread x\necho after", "after"),
    ("echo 日本語 café — dash", "日本語 café — dash"),
    ("printf '    indented\\n'", "    indented"),
    ("echo out; echo err >&2", "out\n\n[stderr]:\nerr"),
])
async def test_wsl_scripts_run_verbatim(script, expected):
    r = await _wsl(script)
    assert r["output"] == expected


@needs_wsl
async def test_wsl_exit_code():
    r = await _wsl("echo before; exit 7")
    assert r["success"] is False
    assert r["exit_code"] == 7
    assert r["output"] == "before"


@needs_wsl
@pytest.mark.regression
async def test_wsl_missing_cwd_does_not_run_the_command():
    # REGRESSION: wsl --cd silently falls back to / on a missing folder, so the
    # command would have run in the wrong place. (2026-11-04)
    linux = await _wsl("echo should-not-print", cwd="/no/such/it's here")
    assert linux["success"] is False
    assert "should-not-print" not in linux["output"]
    windows = await _wsl("echo should-not-print", cwd=r"C:\no\such\dir")
    assert windows["success"] is False
    assert "not found" in windows["error"]


@needs_wsl
async def test_wsl_cwd_forms(tmp_path):
    assert (await _wsl("pwd", cwd="/tmp"))["output"] == "/tmp"
    home = (await _wsl("echo $HOME"))["output"]
    assert (await _wsl("pwd", cwd="~"))["output"] == home
    assert (await _wsl("pwd", cwd=str(tmp_path)))["output"].startswith("/mnt/")
    # WSL holds a Windows folder for about 0.1s after exiting, which would fail tmp_path cleanup.
    await asyncio.sleep(0.5)


@needs_wsl
@pytest.mark.regression
async def test_wsl_deadline_returns_partial_output():
    start = time.time()
    r = await _wsl("echo started; sleep 31340; echo should-not-print", timeout=1)
    assert r["success"] is False
    assert "timed out" in r["error"]
    assert r["output"] == "started"
    assert r["exit_code"] == 124
    assert time.time() - start < 8
    assert (await _wsl("pgrep -fc '[s]leep 31340' || true"))["output"] == "0"


@needs_wsl
@pytest.mark.regression
async def test_wsl_bg_kill_stops_only_its_own_task():
    # REGRESSION guard: other work shares the VM, so killing one task must leave the rest running.
    bystander = await _wsl("sleep 31342", run_in_background=True, timeout=20)
    target = await _wsl("sleep 31343; echo should-not-print", run_in_background=True, timeout=60)
    await asyncio.sleep(1.5)
    try:
        killed = await termmod.terminal_exec(bg_kill=target["task_id"])
        assert killed["status"] == "killed"
        await asyncio.sleep(1.5)
        assert (await _wsl("pgrep -fc '[s]leep 31343' || true"))["output"] == "0"
        assert int((await _wsl("pgrep -fc '[s]leep 31342' || true"))["output"]) >= 1
        assert (await termmod.terminal_exec(bg_status=bystander["task_id"]))["status"] == "running"
    finally:
        await termmod.terminal_exec(bg_kill=bystander["task_id"])
        await asyncio.sleep(1)
    assert (await _wsl("pgrep -fc '[s]leep 31342' || true"))["output"] == "0"


@pytest.mark.regression
def test_audit_keeps_every_record_in_one_clock_tick(audit_on, frozen_clock):
    # REGRESSION: commands finishing in one clock tick with the same status shared a
    # record name, and only the last survived. (2026-11-04)
    for i in range(3):
        termmod._log_terminal_exec(f"echo {i}")
    records = sorted(audit_on["exec_audit"].rglob("*_terminal_ok.sh"))
    assert [f"echo {i}" in r.read_text(encoding="utf-8") for i, r in enumerate(records)] == [True] * 3


# ----------------- spool files, cancel and the wake hook (2026-12-12) -----------------
# Child output goes to files in SPOOL_DIR, not pipes. Each test gets its own SPOOL_DIR under
# tmp_path, and every background task a test starts ends inside that test.

REPO_ROOT = Path(__file__).resolve().parent.parent
HOOK = REPO_ROOT / "hooks" / "terminal-bg-wake.py"
_REAL_SPOOL_DIR = termmod.SPOOL_DIR

ansi_oem_437 = pytest.mark.skipif(
    not IS_WINDOWS or termmod._get_codec("ACP") != "cp1252" or termmod._get_codec("OEMCP") != "cp437",
    reason="cases are written for the cp1252 ANSI and cp437 OEM code pages",
)


@pytest.fixture(autouse=True)
def spool_dir(tmp_path, monkeypatch):
    """A per-test SPOOL_DIR, so spool files and done markers never touch the real temp folder."""
    d = tmp_path / "shell0-terminal"
    monkeypatch.setattr(termmod, "SPOOL_DIR", d)
    monkeypatch.setattr(termmod, "_spool_swept", False)
    monkeypatch.setattr(termmod, "_spool_leftovers", set())
    return d


def _pid_alive(pid: int) -> bool:
    if IS_WINDOWS:
        import ctypes
        from ctypes import wintypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = wintypes.DWORD()
            kernel32.GetExitCodeProcess(wintypes.HANDLE(handle), ctypes.byref(code))
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(wintypes.HANDLE(handle))
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _force_kill(pid: int) -> None:
    """Cleanup for a process a failing test left behind."""
    if IS_WINDOWS:
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True)
    else:
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGKILL)


def _pid_in(path: Path):
    with contextlib.suppress(OSError):
        text = path.read_text()
        if text.isdigit():
            return int(text)
    return None


async def _read_pid(path: Path, within: float = 15):
    deadline = time.time() + within
    while (pid := _pid_in(path)) is None and time.time() < deadline:
        await asyncio.sleep(0.05)
    return pid


async def _gone(pid: int, within: float) -> bool:
    deadline = time.time() + within
    while _pid_alive(pid):
        if time.time() > deadline:
            return False
        await asyncio.sleep(0.1)
    return True


async def _wait_file(path: Path, within: float) -> bool:
    deadline = time.time() + within
    while not path.exists():
        if time.time() > deadline:
            return False
        await asyncio.sleep(0.1)
    return True


async def _detached_cleanup_done(within: float = 10) -> None:
    """Let the kill that a cancel started in its own task finish before this test's loop closes."""
    deadline = time.time() + within
    while termmod._DETACHED and time.time() < deadline:
        await asyncio.sleep(0.05)


def _job(tmp_path: Path, tag: str, seconds: float):
    """A command whose Python process writes <tag>.started (its pid) at once and <tag>.done after `seconds`."""
    started, done = tmp_path / f"{tag}.started", tmp_path / f"{tag}.done"
    code = (f"import os, time, pathlib; pathlib.Path(r'{started}').write_text(str(os.getpid())); "
            f"time.sleep({seconds}); pathlib.Path(r'{done}').write_text('x')")
    return f'"{sys.executable}" -c "{code}"', started, done


async def _bg_wait(task_id: str, within: float = 30) -> dict:
    deadline = time.time() + within
    while True:
        status = await termmod.terminal_exec(bg_status=task_id)
        if status["status"] != "running" or time.time() > deadline:
            return status
        await asyncio.sleep(0.1)


async def _bg_stop(task_id: str) -> None:
    task = termmod.BACKGROUND_TASKS.get(task_id)
    if task is not None and task.status == "running":
        await termmod.terminal_exec(bg_kill=task_id)


@pytest.mark.regression
async def test_detached_grandchild_does_not_hold_the_call(tmp_path):
    # REGRESSION: a process the command left running (start, Start-Process, `cmd &`) inherited
    # the stdout pipe and held the call open until the timeout. Output now goes to files, so the
    # call returns when the shell itself exits. (2026-12-09)
    pid_file = tmp_path / "grandchild.pid"
    code = f"import os, time, pathlib; pathlib.Path(r'{pid_file}').write_text(str(os.getpid())); time.sleep(30)"
    launch = f'"{sys.executable}" -c "{code}"'
    command = f'start "" /b {launch} & echo launched' if IS_WINDOWS else f"{launch} & echo launched"
    start = time.time()
    r = await termmod.terminal_exec(command=command, timeout=60)
    elapsed = time.time() - start
    pid = await _read_pid(pid_file)
    try:
        assert r["success"] is True, r
        assert "launched" in r["output"]
        assert elapsed < 15, elapsed
        assert pid is not None and _pid_alive(pid)  # it keeps running; only its later output is lost
    finally:
        if pid:
            _force_kill(pid)


@pytest.mark.regression
async def test_timeout_keeps_printed_output_and_kills_the_tree():
    # REGRESSION: a command that hit its timeout came back with only the error, so what it had
    # printed before hanging was lost. (2026-12-08)
    r = await termmod.terminal_exec(
        command=f"\"{sys.executable}\" -u -c \"import os, time; print('pid', os.getpid(), flush=True); time.sleep(60)\"",
        timeout=3,
    )
    assert r["success"] is False and "timed out" in r["error"]
    found = re.search(r"pid (\d+)", r.get("output", ""))
    assert found, r
    assert await _gone(int(found.group(1)), within=10)


async def test_timeout_with_no_output_has_no_output_key():
    r = await termmod.terminal_exec(command=f'"{sys.executable}" -c "import time; time.sleep(60)"', timeout=2)
    assert "timed out" in r["error"]
    assert "output" not in r


@pytest.mark.regression
async def test_bg_status_shows_the_tail_while_running():
    # REGRESSION: bg_status of a running task showed no output until the task ended. (2026-12-08)
    r = await termmod.terminal_exec(
        command=f"\"{sys.executable}\" -u -c \"import time; [(print('line', i, flush=True), time.sleep(0.1)) for i in range(50)]\"",
        run_in_background=True, timeout=60,
    )
    task_id = r["task_id"]
    try:
        status = {}
        for _ in range(200):
            status = await termmod.terminal_exec(bg_status=task_id)
            if status["status"] != "running" or "line 3" in status.get("output", ""):
                break
            await asyncio.sleep(0.05)
        assert status["status"] == "running" and "line 3" in status["output"], status
        assert "pid" in status
        status = await _bg_wait(task_id)
        assert status["status"] == "completed" and "line 49" in status["output"], status
    finally:
        await _bg_stop(task_id)


async def test_bg_status_tail_is_capped_and_bg_kill_keeps_the_output():
    r = await termmod.terminal_exec(
        command=f"\"{sys.executable}\" -u -c \"import time; [print('x' * 99, n) for n in range(2000)]; print('end', flush=True); time.sleep(60)\"",
        run_in_background=True, timeout=120,
    )
    task_id = r["task_id"]
    try:
        status = {}
        for _ in range(300):
            status = await termmod.terminal_exec(bg_status=task_id)
            if "end" in status.get("output", ""):
                break
            await asyncio.sleep(0.05)
        out = status["output"]
        assert out.startswith("[truncated: ") and len(out) < termmod.BG_TAIL_BYTES + 200, out[:200]
        assert out.splitlines()[1].startswith("x" * 99)  # the tail starts on a whole line
        assert (await termmod.terminal_exec(bg_kill=task_id))["status"] == "killed"
        status = await termmod.terminal_exec(bg_status=task_id)
        assert status["output"].startswith("[Killed by user]\n") and "1999" in status["output"]
    finally:
        await _bg_stop(task_id)


async def test_bg_timeout_keeps_output_and_kills_the_tree():
    r = await termmod.terminal_exec(
        command=f"\"{sys.executable}\" -u -c \"import os, time; print('pid', os.getpid(), flush=True); time.sleep(60)\"",
        run_in_background=True, timeout=2,
    )
    status = await _bg_wait(r["task_id"])
    assert status["status"] == "timeout", status
    found = re.search(r"pid (\d+)", status["output"])
    assert found, status
    assert await _gone(int(found.group(1)), within=10)


@ansi_oem_437
@pytest.mark.regression
@pytest.mark.parametrize("data,expected", [
    (b"\x96 \x92 caf\xe9", "– ’ café"),  # ANSI, as `python -I` prints it
    (b"caf\x82 - ' ??????", "café - ' ??????"),  # OEM, as cmd's echo prints it
    (b"M\x81nchen", "München"),  # OEM; 0x81 is undefined in cp1252
    (b"M\xfcnchen", "München"),
    (b"na\xefve", "naïve"),
    (b"na\x8bve", "naïve"),
    (b"don\x92t", "don’t"),
    (b"\x93Hello\x94", "“Hello”"),
    (b"20\xb0C", "20°C"),
    (b"\x80100", "€100"),
    (b"a\xa4o", "año"),
    (b"a\xf1o", "año"),
    (b"\xb3   \xc3\xc4\xc4\xc4folder", "│   ├───folder"),  # OEM box drawing (tree)
    (b"caf\x82\r\n\x96 caf\xe9\r\nplain", "café\r\n– café\r\nplain"),  # one stream, both pages
])
def test_decode_output_tells_ansi_from_oem(data, expected):
    # REGRESSION: `python -I` ignores PYTHONUTF8 and prints in the ANSI code page, which came back
    # decoded as OEM mojibake ("–" as "û", "’" as "Æ") and misled two agents. (2026-12-12)
    assert termmod._decode_output(data) == expected


@ansi_oem_437
async def test_ansi_and_oem_writers_decode_live():
    r = await termmod.terminal_exec(command=f"\"{sys.executable}\" -I -c \"print('– ’ café')\"")
    assert r["output"] == "– ’ café"
    r = await termmod.terminal_exec(command="echo café naïve München")
    assert r["output"] == "café naïve München"


# --- Esc and shutdown: a cancel from the client kills the command, a server shutdown does not ---

@pytest.mark.regression
async def test_cancelled_call_kills_the_process_tree(tmp_path):
    # REGRESSION: a foreground call interrupted with Esc ran on to completion after the
    # cancel, and the agent carried on believing nothing had run. A cancel now kills the command's
    # process tree, like a timeout. With no MCP request in context, every cancel counts. (2026-12-12)
    command, started, done = _job(tmp_path, "cancel", 6)
    call = asyncio.ensure_future(termmod.terminal_exec(command=command, timeout=60))
    pid = await _read_pid(started)
    assert pid is not None
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    try:
        assert await _gone(pid, within=5)  # well before the job's own 6 s are up
        assert not done.exists()
    finally:
        await _detached_cleanup_done()
        _force_kill(pid)


async def _start_tool_call(client, command: str):
    with contextlib.suppress(Exception):  # the client gets "Request cancelled" back
        await client.call_tool("terminal", {"command": command, "timeout": 60})


@pytest.mark.regression
async def test_mcp_client_cancel_kills_the_process_tree(tmp_path):
    # The same regression through the real server: Esc makes the client send
    # notifications/cancelled for the request, and the command's tree must go with it.
    import server
    from mcp import types
    from mcp.shared.memory import create_connected_server_and_client_session

    command, started, done = _job(tmp_path, "esc", 6)
    pid = None
    try:
        async with create_connected_server_and_client_session(server.server) as client:
            async with anyio.create_task_group() as tg:
                request_id = client._request_id  # the id the next request gets
                tg.start_soon(_start_tool_call, client, command)
                pid = await _read_pid(started)
                assert pid is not None
                await client.send_notification(types.ClientNotification(types.CancelledNotification(
                    params=types.CancelledNotificationParams(requestId=request_id, reason="Esc"))))
                assert await _gone(pid, within=5)
                tg.cancel_scope.cancel()
        assert not done.exists()
    finally:
        await _detached_cleanup_done()
        if pid:
            _force_kill(pid)


@pytest.mark.regression
async def test_server_shutdown_leaves_the_command_running(tmp_path):
    # A server going down mid-call is not a cancel from the client: the command must run on, so a
    # restart can't leave a half-done job behind. Only a client cancel kills.
    import server
    from mcp.shared.memory import create_connected_server_and_client_session

    command, started, done = _job(tmp_path, "shutdown", 2)
    pid = None
    try:
        async with create_connected_server_and_client_session(server.server) as client:
            async with anyio.create_task_group() as tg:
                tg.start_soon(_start_tool_call, client, command)
                pid = await _read_pid(started)
                assert pid is not None
                tg.cancel_scope.cancel()
        # Leaving the session shut the server down with the call still in flight.
        assert await _wait_file(done, within=15)
    finally:
        if pid:
            _force_kill(pid)


def _read_line(stream, within: float):
    """readline with a deadline, so a server that never answers fails the test instead of hanging it."""
    box = []
    reader = threading.Thread(target=lambda: box.append(stream.readline()), daemon=True)
    reader.start()
    reader.join(within)
    return box[0] if box else b""


def _wait_file_sync(path: Path, within: float) -> bool:
    deadline = time.time() + within
    while not path.exists():
        if time.time() > deadline:
            return False
        time.sleep(0.1)
    return True


@pytest.mark.regression
@pytest.mark.parametrize("background", [False, True])
def test_command_outlives_a_killed_server(tmp_path, background):
    # REGRESSION: when the server process died (restarted to free RAM), a running command died
    # with it at its next write to the dead server's pipe: a 10,000-file copy stopped at 2,327.
    # Output now goes to files, so the command runs on. (2026-12-06)
    from mcp.types import LATEST_PROTOCOL_VERSION

    started, done = tmp_path / "job.started", tmp_path / "job.done"
    code = (f"import os, time, pathlib; pathlib.Path(r'{started}').write_text(str(os.getpid())); "
            f"[(print('tick', i, flush=True), time.sleep(0.2)) for i in range(15)]; "
            f"pathlib.Path(r'{done}').write_text('x')")
    command = f'"{sys.executable}" -u -c "{code}"'
    server_py = str(REPO_ROOT / "server.py")
    argv = [sys.executable, server_py]
    if IS_WINDOWS:
        # A venv's python.exe is a launcher with the real interpreter as its child. Start the real
        # one, so killing this pid kills the server and nothing else; -S plus addsitedir gives it
        # this environment's packages and no others.
        boot = ("import runpy, site, sys; "
                + "".join(f"site.addsitedir({d!r}); " for d in site.getsitepackages())
                + f"sys.argv = [{server_py!r}]; runpy.run_path(sys.argv[0], run_name='__main__')")
        argv = [getattr(sys, "_base_executable", sys.executable), "-S", "-c", boot]
    env = dict(os.environ, SHELL0_AUDIT_DISABLE="1", TMPDIR=str(tmp_path), TEMP=str(tmp_path), TMP=str(tmp_path))
    proc = subprocess.Popen(argv, cwd=str(tmp_path), env=env,
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

    def send(message):
        proc.stdin.write((json.dumps(message) + "\n").encode("utf-8"))
        proc.stdin.flush()

    try:
        send({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {
            "protocolVersion": LATEST_PROTOCOL_VERSION, "capabilities": {},
            "clientInfo": {"name": "shell-0-tests", "version": "0"}}})
        assert b'"result"' in _read_line(proc.stdout, 60)
        send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        send({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "terminal",
            "arguments": {"command": command, "timeout": 60, "run_in_background": background}}})
        assert _wait_file_sync(started, 30)
    finally:
        proc.kill()  # the server process only, not its tree
        proc.wait(10)
    pid = _pid_in(started)
    try:
        assert _wait_file_sync(done, 20)
    finally:
        if pid:
            _force_kill(pid)


# --- optional Claude Code wake hook (hooks/terminal-bg-wake.py) ---

def test_wake_hook_watches_the_folder_terminal_writes():
    spec = importlib.util.spec_from_file_location("terminal_bg_wake", HOOK)
    hook = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hook)
    assert hook.SPOOL_DIR == _REAL_SPOOL_DIR


async def test_background_end_writes_a_status_only_marker(spool_dir):
    # The wake hook reads this record. It must never carry output, which can hold text a model would act on.
    r = await termmod.terminal_exec(command=f'"{sys.executable}" -c "print(2 * 212121); raise SystemExit(3)"',
                                    run_in_background=True, timeout=60)
    status = await _bg_wait(r["task_id"])
    assert status["status"] == "failed" and "424242" in status["output"]
    record = json.loads((spool_dir / f"bg-{r['task_id']}.json").read_text(encoding="utf-8"))
    assert set(record) == {"task_id", "status", "exit_code", "seconds", "command"}
    assert record["status"] == "failed" and record["exit_code"] == 3
    assert "424242" not in json.dumps(record)
    assert not list(spool_dir.glob("bg-*.tmp"))


async def _run_hook(spool_dir: Path, tool_input: dict, tool_response, **extra) -> tuple:
    """Run the hook the way Claude Code does, with its temp folder pointed at this test's SPOOL_DIR parent."""
    temp = str(spool_dir.parent)
    env = dict(os.environ, TMPDIR=temp, TEMP=temp, TMP=temp)
    payload = {"hook_event_name": "PostToolUse", "tool_name": "mcp__shell-0__terminal",
               "tool_input": tool_input, "tool_response": tool_response, **extra}
    start = time.time()
    done = await asyncio.to_thread(subprocess.run, [sys.executable, str(HOOK)], input=json.dumps(payload).encode(),
                                   capture_output=True, env=env, timeout=60)
    return done.returncode, done.stderr.decode("utf-8", "replace"), time.time() - start


async def test_wake_hook_wakes_when_a_background_task_ends(spool_dir):
    # A foreground call is not its business: it exits 0 at once.
    rc, err, took = await _run_hook(spool_dir, {"command": "echo x"}, {"success": True, "output": "x"})
    assert rc == 0 and not err.strip() and took < 10

    # A finished task wakes the session (exit 2) with a status line only, never the output.
    r = await termmod.terminal_exec(command=f'"{sys.executable}" -c "import time; time.sleep(1); print(2 * 212121)"',
                                    run_in_background=True, timeout=60)
    blocks = [{"type": "text", "text": json.dumps(r)}]
    rc, err, _ = await _run_hook(spool_dir, {"command": "x", "run_in_background": True}, blocks)
    assert rc == 2, err
    assert f"task {r['task_id']} completed (exit 0)" in err and "bg_status" in err
    assert "424242" not in err

    r = await termmod.terminal_exec(command=f'"{sys.executable}" -c "raise SystemExit(3)"',
                                    run_in_background=True, timeout=60)
    rc, err, _ = await _run_hook(spool_dir, {"run_in_background": True}, r)
    assert rc == 2 and "failed (exit 3)" in err, err


@pytest.mark.regression
async def test_wake_hook_ignores_a_subagents_background_task(spool_dir):
    # REGRESSION: hooks also fire inside subagents, and their wake landed in the main session,
    # which never started the task. The input's agent_id marks a subagent's call. (2026-12-12)
    r = await termmod.terminal_exec(command=f'"{sys.executable}" -c "print(1)"', run_in_background=True, timeout=60)
    try:
        rc, err, took = await _run_hook(spool_dir, {"run_in_background": True}, r,
                                        agent_id="agent-a1b2", agent_type="general-purpose")
        assert rc == 0 and not err.strip() and took < 10, err
    finally:
        await _bg_stop(r["task_id"])


async def test_wake_hook_stays_quiet_for_a_killed_task(spool_dir):
    r = await termmod.terminal_exec(command=f'"{sys.executable}" -c "import time; time.sleep(60)"',
                                    run_in_background=True, timeout=60)
    try:
        hook = asyncio.ensure_future(_run_hook(spool_dir, {"run_in_background": True}, r))
        await asyncio.sleep(1)
        assert (await termmod.terminal_exec(bg_kill=r["task_id"]))["status"] == "killed"
        rc, err, _ = await hook
        assert rc == 0 and not err.strip(), err
    finally:
        await _bg_stop(r["task_id"])
