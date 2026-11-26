"""
Terminal execution tool - unrestricted shell command execution.
Simple asyncio subprocess with proper stdin isolation.
"""
import asyncio
import contextlib
import itertools
import math
import platform
import re
import shlex
import signal
import subprocess
import threading
import time
import os
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

# ============================================================
#   AUDIT LOGGING
# ============================================================

# Audit is ON by default. Repo-relative path so it never writes outside the repo.
# Relocate with EXEC_AUDIT_ROOT; disable entirely with SHELL0_AUDIT_DISABLE=1.
_DEFAULT_EXEC_AUDIT_ROOT = Path(__file__).resolve().parent.parent / "data" / "exec_audit"
AUDIT_DISABLED = os.getenv("SHELL0_AUDIT_DISABLE", "").strip().lower() in ("1", "true", "yes", "on")
EXEC_AUDIT_ROOT = Path(os.getenv("EXEC_AUDIT_ROOT", str(_DEFAULT_EXEC_AUDIT_ROOT)))
EXEC_AUDIT_MAX_SIZE_MB = int(os.getenv("EXEC_AUDIT_MAX_MB", "50"))
EXEC_AUDIT_SESSION_DIR: Optional[Path] = None

# Writers keep a running byte count; only a background thread ever scans the folder.
_AUDIT_PRUNE_TO = 0.9         # prune down to this fraction of the cap
_AUDIT_MIN_RESCAN = 30.0      # seconds between rescans while over the cap
_AUDIT_RESYNC = 600.0         # rescan at least this often; the other exec tools share the folder
_audit_lock = threading.RLock()
_audit_size: Optional[int] = None
_audit_last_scan = float("-inf")
_audit_worker: Optional[threading.Thread] = None


def _get_exec_audit_session_dir() -> Path:
    """Current session's audit dir; re-created if another process pruned it while empty."""
    global EXEC_AUDIT_SESSION_DIR
    if EXEC_AUDIT_SESSION_DIR is None:
        EXEC_AUDIT_SESSION_DIR = EXEC_AUDIT_ROOT / datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    EXEC_AUDIT_SESSION_DIR.mkdir(parents=True, exist_ok=True)
    return EXEC_AUDIT_SESSION_DIR


def _note_audit_write(nbytes: int) -> None:
    """Count bytes written; start a background rescan when over the cap or stale."""
    global _audit_size
    with _audit_lock:
        if _audit_size is not None:
            _audit_size += nbytes
        since = time.monotonic() - _audit_last_scan
        due = (_audit_size is None
               or (_audit_size > EXEC_AUDIT_MAX_SIZE_MB * 1024 * 1024 and since >= _AUDIT_MIN_RESCAN)
               or since >= _AUDIT_RESYNC)
        if due and (_audit_worker is None or not _audit_worker.is_alive()):
            _start_audit_prune()


def _start_audit_prune() -> None:
    global _audit_worker
    _audit_worker = threading.Thread(target=_rescan_and_prune_audit, name="terminal-audit-prune", daemon=True)
    _audit_worker.start()


def _rescan_and_prune_audit() -> None:
    """Scan the folder once; if over the cap, delete oldest files (never the newest) down to 90%."""
    global _audit_size, _audit_last_scan
    try:
        files, total, stack = [], 0, [str(EXEC_AUDIT_ROOT)]
        while stack:
            try:
                with os.scandir(stack.pop()) as it:
                    for e in it:
                        try:
                            if e.is_dir(follow_symlinks=False):
                                stack.append(e.path)
                            elif e.is_file(follow_symlinks=False):
                                st = e.stat(follow_symlinks=False)
                                files.append((st.st_mtime, st.st_size, e.path))
                                total += st.st_size
                        except OSError:
                            pass
            except OSError:
                pass
        max_bytes = EXEC_AUDIT_MAX_SIZE_MB * 1024 * 1024
        if total > max_bytes and len(files) > 1:
            files.sort()
            emptied = set()
            for _, size, path in files[:-1]:
                if total <= max_bytes * _AUDIT_PRUNE_TO:
                    break
                try:
                    os.unlink(path)
                    total -= size
                    emptied.add(os.path.dirname(path))
                except OSError:
                    pass
            keep = {os.path.normcase(os.path.abspath(p)) for p in (EXEC_AUDIT_ROOT, EXEC_AUDIT_SESSION_DIR) if p}
            for d in emptied:
                if os.path.normcase(os.path.abspath(d)) not in keep:
                    with contextlib.suppress(OSError):
                        os.rmdir(d)  # only succeeds if the prune left it empty
    except Exception:
        total = None  # housekeeping must never break the tool; the next resync retries
    with _audit_lock:
        _audit_last_scan = time.monotonic()
        if total is not None:
            _audit_size = total
        elif _audit_size is None:
            _audit_size = 0


_audit_seq = itertools.count()


@contextlib.contextmanager
def _open_new_audit_file(session_dir: Path, suffix: str, **open_kwargs):
    """Open a new audit file; its size is counted on close."""
    # Exclusive create: a clock tick can hold several events, and "w" would erase all but the last.
    timestamp = datetime.now().strftime("%H-%M-%S_%f")
    while True:
        try:
            f = open(session_dir / f"{timestamp}_{next(_audit_seq):06d}_{suffix}", "x", encoding="utf-8", **open_kwargs)
            break
        except FileExistsError:
            pass
    try:
        yield f
    finally:
        size = 0
        try:
            f.flush()
            size = os.fstat(f.fileno()).st_size
        except (OSError, ValueError):
            pass
        f.close()
        _note_audit_write(size)


def _log_terminal_exec(command: str, cwd: Optional[str] = None, success: bool = True, 
                       exit_code: int = 0, output: str = "", error: str = "",
                       shell: str = "default") -> None:
    """Log terminal command execution to audit."""
    if AUDIT_DISABLED:
        return
    try:
        session_dir = _get_exec_audit_session_dir()
        status = "ok" if success else "err"
        # Use .sh extension for shell commands
        with _open_new_audit_file(session_dir, f"terminal_{status}.sh") as f:
            f.write(f"# AUDIT: Terminal execution\n")
            f.write(f"# Timestamp: {datetime.now().isoformat()}\n")
            f.write(f"# CWD: {cwd or 'default'}\n")
            f.write(f"# Shell: {shell}\n")
            f.write(f"# Success: {success}\n")
            f.write(f"# Exit code: {exit_code}\n")
            if error:
                f.write(f"# Error: {error}\n")
            f.write(f"# {'='*70}\n\n")
            f.write(command)
            if output:
                f.write(f"\n\n# {'='*70}\n# OUTPUT:\n# {'='*70}\n")
                # Prefix each line with # to keep it as comment
                for line in output.split('\n')[:50]:  # Limit output lines
                    f.write(f"# {line}\n")
    except Exception:
        pass  # Don't fail execution due to audit logging


# ============================================================
#   BACKGROUND TASKS
# ============================================================

MAX_BACKGROUND_TASKS = 10
MAX_BG_OUTPUT_BYTES = 1_048_576  # 1MB
BG_CLEANUP_AGE = 1800  # 30 min


@dataclass
class BackgroundTask:
    task_id: str
    command: str
    cwd: Optional[str]
    status: str  # running / completed / failed / timeout / killed
    start_time: float
    output: str = ""
    end_time: Optional[float] = None
    exit_code: Optional[int] = None
    proc: Any = field(default=None, repr=False)
    _collector: Any = field(default=None, repr=False)
    marker: Optional[str] = None
    stdin_data: Optional[bytes] = None
    shell: str = "default"


BACKGROUND_TASKS: Dict[str, BackgroundTask] = {}


def _bg_cleanup() -> None:
    """Purge completed background tasks older than BG_CLEANUP_AGE."""
    now = time.time()
    expired = [
        tid for tid, t in BACKGROUND_TASKS.items()
        if t.status != "running" and t.end_time and (now - t.end_time) > BG_CLEANUP_AGE
    ]
    for tid in expired:
        del BACKGROUND_TASKS[tid]


async def _kill_proc(proc: asyncio.subprocess.Process) -> None:
    """Kill a process, handling process trees on both platforms.

    taskkill runs off the event loop (asyncio.to_thread) - this used to call
    the blocking subprocess.run directly, which stalled the whole single-
    threaded event loop (and every other in-flight MCP tool call) for up to
    its 5s timeout on every foreground timeout and every bg_kill.

    On POSIX, SIGKILL can't be caught or forwarded, so killing only the shell
    process (proc.kill()) never gives it a chance to propagate the signal to
    anything it forked (pipelines, `cmd &` background jobs). The shell is
    spawned with start_new_session=True precisely so it has its own process
    group here to kill as a unit, mirroring the Windows taskkill /T behavior.
    """
    if platform.system() == "Windows" and proc.pid:
        try:
            await asyncio.to_thread(
                subprocess.run,
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                capture_output=True, timeout=5,
            )
        except Exception:
            pass
    elif proc.pid:
        try:
            pgid = os.getpgid(proc.pid)
            os.killpg(pgid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass
    try:
        proc.kill()
    except ProcessLookupError:
        pass


# ============================================================
#   WSL ROUTE
# ============================================================

# Linux enforces the deadline itself, so Windows only steps in if wsl.exe hangs.
WSL_TIMEOUT_GRACE_SECONDS = 10
# 124 is `timeout`'s own exit code; 137 means its -k follow-up SIGKILL fired.
WSL_TIMEOUT_EXIT_CODES = (124, 137)
# $(cat) takes the script from stdin, then </dev/null keeps children from reading it.
WSL_WRAPPER = 'exec timeout -k 5 {seconds}s bash -c "$(cat)" {marker} </dev/null'
_WINDOWS_PATH = re.compile(r"^([A-Za-z]:[\\/]|\\\\)")


def _wsl_invocation(command: str, cwd: Optional[str], timeout: float, marker: str) -> tuple:
    """Build wsl.exe's arguments and script. The script goes over stdin so nothing has to survive shell quoting."""
    script = command.replace("\r\n", "\n")
    args: List[str] = []
    if cwd:
        if _WINDOWS_PATH.match(cwd):
            # wsl --cd falls back to / when the directory is missing, so the command would run in the wrong place.
            if not os.path.isdir(cwd):
                raise ValueError(f"Working directory not found: {cwd}")
            args += ["--cd", cwd]
        else:
            if cwd == "~":
                target = '"$HOME"'
            elif cwd.startswith("~/"):
                target = '"$HOME"/' + shlex.quote(cwd[2:])
            else:
                target = shlex.quote(cwd)
            script = f"cd -- {target} || exit 1\n{script}"
    args += ["-e", "bash", "-lc", WSL_WRAPPER.format(seconds=math.ceil(timeout), marker=marker)]
    return args, script.encode("utf-8")


async def _signal_wsl_task(marker: str) -> None:
    """Signal only this task's processes. Other work shares the WSL VM, so never wsl --terminate or --shutdown."""
    # The bracket keeps the pattern from matching a command line that merely contains the pattern text.
    pattern = f"[{marker[0]}]{marker[1:]}"
    try:
        proc = await asyncio.create_subprocess_exec(
            "wsl.exe", "-e", "pkill", "-TERM", "-f", pattern,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        await asyncio.wait_for(proc.wait(), timeout=10)
    except Exception:
        pass


async def _stop_proc(proc: asyncio.subprocess.Process, marker: Optional[str] = None) -> None:
    """Stop a process. WSL tasks get their marker signalled and only the wsl.exe client killed, with no taskkill /T."""
    if marker is None:
        await _kill_proc(proc)
        return
    await _signal_wsl_task(marker)
    try:
        proc.kill()
    except OSError:
        pass


def _wsl_deadline_hit(marker: Optional[str], exit_code: Optional[int], elapsed: float, timeout: float) -> bool:
    return marker is not None and exit_code in WSL_TIMEOUT_EXIT_CODES and elapsed >= timeout


# ============================================================
#   SPAWNING AND OUTPUT
# ============================================================

_oem_codec: Optional[str] = None


def _get_oem_codec() -> str:
    global _oem_codec
    if _oem_codec is None:
        try:
            import ctypes
            _oem_codec = f"cp{ctypes.windll.kernel32.GetOEMCP()}"
            "".encode(_oem_codec)
        except Exception:
            _oem_codec = "cp437"
    return _oem_codec


def _decode_output(data: bytes) -> str:
    """Decode process output, which on Windows can be UTF-8, the OEM code page, or UTF-16."""
    if not data:
        return ""
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return data.decode("utf-16", errors="replace")

    # wsl.exe and some Windows tools write UTF-16LE with no BOM, which puts a NUL in nearly every odd position.
    odd_bytes = data[:1024][1::2]
    if len(odd_bytes) >= 2 and odd_bytes.count(0) >= len(odd_bytes) * 0.8:
        return data[:len(data) - len(data) % 2].decode("utf-16-le", errors="replace")

    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        pass
    if platform.system() != "Windows":
        return data.decode("utf-8", errors="replace")

    # Per line, since one stream can mix UTF-8 programs with cmd builtins that write the OEM code page.
    decoded = []
    for line in data.split(b"\n"):
        try:
            decoded.append(line.decode("utf-8"))
        except UnicodeDecodeError:
            decoded.append(line.decode(_get_oem_codec(), errors="replace"))
    return "\n".join(decoded)


def _build_output(stdout: bytes, stderr: bytes, success: bool) -> str:
    # Only trailing line breaks go: leading whitespace is the first line's indentation.
    out = _decode_output(stdout).rstrip("\r\n")
    err = _decode_output(stderr).rstrip("\r\n")
    output = out if out.strip() else ""
    if err.strip():
        output += ("\n\n[stderr]:\n" if output else "[stderr]:\n") + err
    return output or f"[Command completed {'successfully' if success else 'with errors'}]"


def _child_env() -> Dict[str, str]:
    """Default children to UTF-8 so what they print survives the trip back."""
    env = dict(os.environ)
    env.setdefault("PYTHONUTF8", "1")
    env.setdefault("WSL_UTF8", "1")
    return env


async def _spawn(command: str, cwd: Optional[str], wsl_args: Optional[List[str]] = None) -> asyncio.subprocess.Process:
    if wsl_args is not None:
        return await asyncio.create_subprocess_exec(
            "wsl.exe", *wsl_args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=_child_env(),
            creationflags=subprocess.CREATE_NO_WINDOW,
        )

    # CRITICAL: stdin=DEVNULL prevents child from inheriting parent's stdin
    # which is the MCP JSON-RPC channel. Without this, Python subprocesses
    # hang because they interfere with MCP communication during initialization.
    if platform.system() == "Windows":
        return await asyncio.create_subprocess_shell(
            command,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=cwd,
            env=_child_env(),
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    return await asyncio.create_subprocess_shell(
        command,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        executable="/bin/bash",
        cwd=cwd,
        env=_child_env(),
        start_new_session=True,
    )


def _cap_output(text: str) -> str:
    """Cap output to MAX_BG_OUTPUT_BYTES, keeping the tail."""
    encoded = text.encode("utf-8", errors="replace")
    if len(encoded) <= MAX_BG_OUTPUT_BYTES:
        return text
    trimmed = encoded[-MAX_BG_OUTPUT_BYTES:]
    omitted = len(encoded) - MAX_BG_OUTPUT_BYTES
    return f"[truncated: {omitted} bytes omitted]\n" + trimmed.decode("utf-8", errors="replace")


async def _bg_collector(task: BackgroundTask, timeout: float) -> None:
    """Collect output from a background process."""
    try:
        grace = WSL_TIMEOUT_GRACE_SECONDS if task.marker else 0
        stdout, stderr = await asyncio.wait_for(task.proc.communicate(task.stdin_data), timeout=timeout + grace)
        task.exit_code = task.proc.returncode
        task.status = "completed" if task.exit_code == 0 else "failed"
        task.output = _cap_output(_build_output(stdout, stderr, task.exit_code == 0))
        if _wsl_deadline_hit(task.marker, task.exit_code, time.time() - task.start_time, timeout):
            task.status = "timeout"
            task.output = f"[Background task timed out after {timeout}s]\n{task.output}"

    except asyncio.TimeoutError:
        await _stop_proc(task.proc, task.marker)
        await task.proc.wait()
        task.status = "timeout"
        task.exit_code = -1
        task.output = f"[Background task timed out after {timeout}s]"

    except Exception as e:
        task.status = "failed"
        task.exit_code = -1
        task.output = f"[Background collector error: {e}]"

    task.end_time = time.time()
    _log_terminal_exec(
        task.command, cwd=task.cwd,
        success=(task.status == "completed"),
        exit_code=task.exit_code if task.exit_code is not None else -1,
        output=task.output[:2000],
        shell=task.shell,
    )


async def terminal_exec(
    command: str = "",
    cwd: Optional[str] = None,
    timeout: Optional[float] = None,
    run_in_background: bool = False,
    bg_status: str = "",
    bg_kill: str = "",
    bg_list: bool = False,
    description: str = "",  # ignored, kept for API compat
    shell: str = "default",
) -> Dict:
    """Execute shell commands, with background task management."""
    _bg_cleanup()
    
    if bg_list:
        return _do_bg_list()
    if bg_status:
        return _do_bg_status(bg_status)
    if bg_kill:
        return await _do_bg_kill(bg_kill)
    
    if not command or not isinstance(command, str):
        return {"success": False, "error": "Command must be a non-empty string."}

    if shell not in ("default", "wsl"):
        return {"success": False, "error": f"Unknown shell: {shell}. Valid: default, wsl."}
    is_windows = platform.system() == "Windows"
    if shell == "wsl" and not is_windows:
        return {"success": False, "error": "shell='wsl' is only available on Windows."}
    if shell == "default" and is_windows:
        command = command.strip("\r\n")
        if not command:
            return {"success": False, "error": "Command must be a non-empty string."}
        # cmd /c stops at the first line break and still exits 0, so the rest would silently never run.
        if "\n" in command or "\r" in command:
            return {
                "success": False,
                "error": (
                    "Not run: cmd.exe only executes the first line of a multi-line command. "
                    "Join commands with &&, use shell='wsl' for bash, python_exec for Python, or a script file."
                ),
                "command": command,
                "cwd": cwd,
            }

    start = time.time()
    # Foreground defaults to 120s; background defaults to the 600s ceiling so
    # long jobs aren't silently killed at the foreground default.
    if timeout is None:
        timeout = 600.0 if run_in_background else 120.0
    timeout = min(max(timeout, 1), 600)

    marker = None
    wsl_args = None
    stdin_data = None
    if shell == "wsl":
        marker = f"shell0-{uuid.uuid4().hex[:12]}"
        try:
            wsl_args, stdin_data = _wsl_invocation(command, cwd, timeout, marker)
        except ValueError as e:
            return {"success": False, "error": str(e), "command": command, "cwd": cwd, "shell": shell}

    if run_in_background:
        running = sum(1 for t in BACKGROUND_TASKS.values() if t.status == "running")
        if running >= MAX_BACKGROUND_TASKS:
            return {"success": False, "error": f"Max {MAX_BACKGROUND_TASKS} concurrent background tasks."}
        
        try:
            proc = await _spawn(command, cwd, wsl_args)
        except Exception as e:
            return {"success": False, "error": f"Failed to spawn background task: {e}"}
        
        task_id = uuid.uuid4().hex[:8]
        task = BackgroundTask(
            task_id=task_id, command=command, cwd=cwd,
            status="running", start_time=start, proc=proc,
            marker=marker, stdin_data=stdin_data, shell=shell,
        )
        task._collector = asyncio.create_task(_bg_collector(task, timeout))
        BACKGROUND_TASKS[task_id] = task
        # Log the launch itself, not just completion/kill - otherwise a
        # background task that's still running when the process dies (crash,
        # restart) leaves no audit trace that it ever ran.
        _log_terminal_exec(
            command, cwd=cwd, success=True, exit_code=-1,
            output=f"[Background task {task_id} started, pid={proc.pid}. This entry "
                   "records the launch only; completion/kill is logged separately.]",
            shell=shell,
        )
        return {
            "success": True, "background": True, "task_id": task_id,
            "command": command, "cwd": cwd, "pid": proc.pid,
            "shell": shell,
            "message": f"Running in background. Check with terminal(bg_status='{task_id}').",
        }
    
    try:
        proc = await _spawn(command, cwd, wsl_args)

        try:
            grace = WSL_TIMEOUT_GRACE_SECONDS if marker else 0
            stdout, stderr = await asyncio.wait_for(proc.communicate(stdin_data), timeout=timeout + grace)
            exit_code = proc.returncode
        except asyncio.TimeoutError:
            await _stop_proc(proc, marker)
            await proc.wait()
            _log_terminal_exec(command, cwd=cwd, success=False, error=f"Timeout after {timeout}s", shell=shell)
            return {
                "success": False,
                "error": f"Command timed out after {timeout}s",
                "command": command,
                "cwd": cwd,
                "duration_seconds": time.time() - start,
            }
        
        duration = time.time() - start
        success = exit_code == 0
        output = _build_output(stdout, stderr, success)
        _log_terminal_exec(command, cwd=cwd, success=success, exit_code=exit_code, output=output, shell=shell)

        result = {
            "success": success,
            "command": command,
            "cwd": cwd,
            "exit_code": exit_code,
            "output": output,
            "duration_seconds": duration,
        }
        if shell == "wsl":
            result["shell"] = shell
        if _wsl_deadline_hit(marker, exit_code, duration, timeout):
            result["error"] = f"Command timed out after {timeout}s"
        return result
    
    except Exception as e:
        _log_terminal_exec(command, cwd=cwd, success=False, error=str(e))
        return {
            "success": False,
            "error": str(e),
            "command": command,
            "cwd": cwd,
        }


# ============================================================
#   BACKGROUND TASK MANAGEMENT
# ============================================================

def _do_bg_status(task_id: str) -> Dict:
    """Get status and output of a background task."""
    task = BACKGROUND_TASKS.get(task_id)
    if not task:
        return {"success": False, "error": f"No background task with id '{task_id}'."}
    
    result = {
        "success": True,
        "task_id": task.task_id,
        "command": task.command,
        "status": task.status,
        "elapsed_seconds": round((task.end_time or time.time()) - task.start_time, 1),
    }
    if task.status != "running":
        result["exit_code"] = task.exit_code
        result["output"] = task.output
    else:
        result["pid"] = task.proc.pid if task.proc else None
    return result


async def _do_bg_kill(task_id: str) -> Dict:
    """Kill a running background task."""
    task = BACKGROUND_TASKS.get(task_id)
    if not task:
        return {"success": False, "error": f"No background task with id '{task_id}'."}
    if task.status != "running":
        return {"success": False, "error": f"Task '{task_id}' is already {task.status}."}
    
    await _stop_proc(task.proc, task.marker)
    task.status = "killed"
    task.end_time = time.time()
    task.exit_code = -9
    task.output = "[Killed by user]"
    if task._collector and not task._collector.done():
        task._collector.cancel()
    _log_terminal_exec(task.command, cwd=task.cwd, success=False, error="Killed by user")
    return {"success": True, "task_id": task_id, "status": "killed"}


def _do_bg_list() -> Dict:
    """List all background tasks."""
    tasks = []
    for t in BACKGROUND_TASKS.values():
        tasks.append({
            "task_id": t.task_id,
            "command": t.command[:80],
            "status": t.status,
            "elapsed_seconds": round((t.end_time or time.time()) - t.start_time, 1),
        })
    return {"success": True, "count": len(tasks), "tasks": tasks}
