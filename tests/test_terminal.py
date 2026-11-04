"""Coverage + regression tests for the terminal tool (tools/terminal_exec.py).

Commands are kept intentionally boring (echo / python one-liners / a controlled
sleeper) - the tool is unsandboxed, so the suite must never run anything
destructive.
"""
import asyncio
import shutil
import subprocess
import sys
import time
from pathlib import Path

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
    codec = termmod._get_oem_codec()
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
