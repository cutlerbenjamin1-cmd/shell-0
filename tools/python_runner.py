"""
Python execution tool - unlocked execution with resource guards.

User code runs in a persistent worker subprocess (tools/_python_worker.py), not
inline on the server's event loop. That buys three things the old inline runner
could not: a real kill on timeout (SIGKILL, not a best-effort thread nudge),
isolation from the server's stdout / asyncio loop, and module-level state that
persists across calls (the worker is reused, and shared by every caller;
fresh=True gives one call its own throwaway worker). Accident-guards (source-size and
AST-complexity limits) run here in the parent before code is handed to the
worker; a hard memory cap is applied inside the worker on POSIX (RLIMIT_AS).
These guards are seatbelts against runaway model output, not a security sandbox
- this tool intentionally allows all imports and file access.
"""
import os
import sys
import json
import asyncio
import subprocess
import contextlib
import traceback
import ast
import itertools
import platform
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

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
    _audit_worker = threading.Thread(target=_rescan_and_prune_audit, name="python-audit-prune", daemon=True)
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


def _log_python_exec(code: str, success: bool = True, error: str = "") -> None:
    """Log Python code execution to audit."""
    if AUDIT_DISABLED:
        return
    try:
        session_dir = _get_exec_audit_session_dir()
        status = "ok" if success else "err"
        with _open_new_audit_file(session_dir, f"python_{status}.py") as f:
            f.write(f"# AUDIT: Python execution\n")
            f.write(f"# Timestamp: {datetime.now().isoformat()}\n")
            f.write(f"# Success: {success}\n")
            if error:
                f.write(f"# Error: {error}\n")
            f.write(f"# {'='*70}\n\n")
            f.write(code)
    except Exception:
        pass  # Don't fail execution due to audit logging

# ============================================================
#   RESOURCE LIMITS (accident guards, not a sandbox)
# ============================================================

MAX_SOURCE_CHARS = 100_000     # 100k chars
MAX_SOURCE_LINES = 2_000       # 2k lines
MAX_AST_NODES    = 20_000      # 20k nodes
MAX_AST_DEPTH    = 100         # depth limit
EXECUTION_TIMEOUT_SECONDS = max(1, int(os.getenv("PYTHON_EXEC_TIMEOUT", "30")))  # 30s default
# PYTHON_EXEC_MAX_MEMORY (8GB default, POSIX/RLIMIT_AS only) is read and
# enforced entirely inside the worker (_python_worker.py) - not here, since
# the limit applies to the worker's own process, not this parent.


class ResourceLimitError(Exception):
    """Raised when code exceeds resource limits."""
    pass


def _check_source_limits(code: str) -> None:
    """Pre-parse sanity checks on raw source size."""
    if len(code) > MAX_SOURCE_CHARS:
        raise ResourceLimitError(
            f"Source too large ({len(code)} chars > {MAX_SOURCE_CHARS} limit)."
        )
    line_count = code.count("\n") + 1
    if line_count > MAX_SOURCE_LINES:
        raise ResourceLimitError(
            f"Too many lines ({line_count} > {MAX_SOURCE_LINES} limit)."
        )


def _ast_depth_iterative(node) -> int:
    """Compute max depth of an AST tree using an explicit stack."""
    max_depth = 0
    stack = [(node, 0)]
    while stack:
        current, depth = stack.pop()
        max_depth = max(max_depth, depth)
        if not hasattr(current, "_fields"):
            continue
        for name in current._fields:
            child = getattr(current, name)
            if isinstance(child, ast.AST):
                stack.append((child, depth + 1))
            elif isinstance(child, list):
                for item in child:
                    if isinstance(item, ast.AST):
                        stack.append((item, depth + 1))
    return max_depth


def _check_ast_limits(module: ast.AST) -> None:
    """Enforce AST-level resource constraints."""
    node_count = sum(1 for _ in ast.walk(module))
    if node_count > MAX_AST_NODES:
        raise ResourceLimitError(
            f"Code too complex ({node_count} AST nodes > {MAX_AST_NODES} limit)."
        )

    try:
        depth = _ast_depth_iterative(module)
        if depth > MAX_AST_DEPTH:
            raise ResourceLimitError(
                f"Code too deeply nested (depth {depth} > {MAX_AST_DEPTH} limit)."
            )
    except RecursionError:
        raise ResourceLimitError("Code structure too deeply nested.")

# ============================================================
#   AUTO-FIXER FOR MALFORMED PYTHON
# ============================================================

def _maybe_unwrap_quotes(code: str) -> str:
    if code.startswith(("'''", '"""')) and code.endswith(("'''", '"""')):
        return code[3:-3]
    if (code.startswith('"') and code.endswith('"')) or (code.startswith("'") and code.endswith("'")):
        return code[1:-1]
    return code


# Recognized fence language tags. Only these get stripped as a language line -
# anything else after ``` is treated as code (a bare `@dataclass` or `pass` on
# the first line must survive). Keep in sync with filesystem.py.
_FENCE_LANGS = {
    "python", "py", "python3", "javascript", "js", "typescript", "ts",
    "json", "yaml", "yml", "bash", "sh", "shell", "zsh", "powershell",
    "ps1", "bat", "cmd", "html", "css", "xml", "toml", "ini", "text",
    "txt", "plaintext", "markdown", "md", "jsx", "tsx", "sql", "c", "cpp",
    "csharp", "java", "rust", "go", "diff", "console",
}


def _strip_code_fences(code: str) -> str:
    """Strip markdown code fences from model output, preserving internal indentation."""
    if not isinstance(code, str):
        return code

    # Only strip if content actually has code fences
    test = code.strip()
    if not (test.startswith("```") or (test.startswith("`") and test.endswith("`"))):
        return code  # No fences, return as-is preserving all whitespace

    # Has fences - process them
    if test.startswith("```"):
        inner = test[3:].lstrip()  # Remove ``` and any space before language
        if "\n" in inner:
            first_line, rest = inner.split("\n", 1)
            lang = first_line.strip().lower()
            if lang in _FENCE_LANGS:
                inner = rest
        if inner.rstrip().endswith("```"):
            inner = inner.rstrip()[:-3]
        return inner  # Preserve internal indentation

    # Single backtick case (inline code) - exactly one pair, so code that
    # merely starts and ends with template-literal-style backticks survives
    if test.startswith("`") and test.endswith("`") and test.count("`") == 2:
        return test[1:-1]

    return code


def _parses(code: str) -> bool:
    try:
        ast.parse(code, mode="exec")
        return True
    except Exception:
        return False


def _auto_fix(code: str) -> str:
    """
    Repair-only-if-broken, keep-only-if-verified (same contract as the
    filesystem.py autofixer). Code that already parses passes through
    untouched, with one exception: a module that is nothing but a single
    multi-line string literal is almost certainly quote-wrapped code, so it
    gets unwrapped if the inner text parses. Broken code gets fence-stripping
    then quote-unwrapping; a fix is kept only if the result parses.

    NOTE: Python source deliberately gets no true/false/null -> True/False/None
    coercion. Bare true/false/null parse fine as names, and rewriting them
    would corrupt those tokens inside string and triple-quoted literals; a
    parse gate would never trigger it anyway.
    """
    if not isinstance(code, str):
        return code

    if _parses(code):
        try:
            module = ast.parse(code, mode="exec")
            if (len(module.body) == 1
                    and isinstance(module.body[0], ast.Expr)
                    and isinstance(module.body[0].value, ast.Constant)
                    and isinstance(module.body[0].value.value, str)
                    and "\n" in module.body[0].value.value
                    and _parses(module.body[0].value.value)):
                return module.body[0].value.value
        except Exception:
            pass
        return code

    candidate = _strip_code_fences(code)
    if candidate != code and _parses(candidate):
        return candidate

    candidate = _maybe_unwrap_quotes(code)
    if candidate != code and _parses(candidate):
        return candidate

    return code

# ============================================================
#   ERROR PAYLOAD HELPERS
# ============================================================

class Timeout(Exception):
    pass


def _build_error_payload(exc, output: str = "") -> dict:
    return {
        "success": False,
        "error": {"type": exc.__class__.__name__, "message": str(exc)},
        "output": output or str(exc),
        "stderr": "",
    }


def _map_worker_response(resp: dict) -> dict:
    # Text goes out once, in "output": the server's size cap trims that field head+tail, keeping a traceback tail.
    if resp.get("ok"):
        return {
            "success": True,
            "output": resp.get("stdout", ""),
            "stderr": resp.get("stderr", ""),
            "result": resp.get("result"),
        }
    return {
        "success": False,
        "error": {"type": resp.get("error_type", "Error"), "message": resp.get("error_message", "")},
        "output": resp.get("output", ""),
        "stderr": resp.get("stderr", ""),
    }

# ============================================================
#   PERSISTENT EXECUTION WORKER (subprocess)
# ============================================================

_WORKER_SCRIPT = str(Path(__file__).resolve().parent / "_python_worker.py")
# -P keeps tools/ (the script's dir) off the worker's sys.path, so shell-0's own modules there
# (filesystem.py, terminal_exec.py, ...) can't shadow a user's import of the same name.
_WORKER_ARGS = ("-u", "-P") if sys.version_info >= (3, 11) else ("-u",)
_READLINE_LIMIT = 256 * 1024 * 1024   # allow large single-line JSON responses
_WORKER_START_TIMEOUT = 30.0
_FRESH_EXIT_GRACE = 5.0           # fresh worker: time to exit normally (atexit, flushes) before a kill

_worker = None                    # asyncio.subprocess.Process | None
_worker_lock = asyncio.Lock()     # serialize access to the single reused worker


def _is_windows() -> bool:
    return platform.system().lower().startswith("win")


async def _spawn_worker():
    kwargs = {}
    if _is_windows():
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    proc = await asyncio.create_subprocess_exec(
        sys.executable, *_WORKER_ARGS, _WORKER_SCRIPT,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        cwd=os.getcwd(),
        env=env,
        limit=_READLINE_LIMIT,
        **kwargs,
    )
    try:
        line = await asyncio.wait_for(proc.stdout.readline(), timeout=_WORKER_START_TIMEOUT)
    except asyncio.TimeoutError:
        with contextlib.suppress(Exception):
            proc.kill()
        raise RuntimeError("python_exec worker did not signal ready in time")
    if not line:
        raise RuntimeError("python_exec worker exited before signaling ready")
    msg = json.loads(line.decode("utf-8", errors="replace"))
    if not msg.get("ready"):
        with contextlib.suppress(Exception):
            proc.kill()
        raise RuntimeError(f"python_exec worker failed to start: {msg}")
    return proc


async def _ensure_worker():
    global _worker
    if _worker is None or _worker.returncode is not None:
        _worker = await _spawn_worker()
    return _worker


async def _await_proc_exit(proc) -> None:
    with contextlib.suppress(Exception):
        await asyncio.wait_for(proc.wait(), timeout=5.0)


def _reset_worker() -> None:
    global _worker
    proc = _worker
    _worker = None
    if proc is None:
        return
    with contextlib.suppress(Exception):
        proc.kill()
    # Drain the killed process on the running loop so its pipes close cleanly
    # (avoids asyncio "Event loop is closed" transport GC warnings on shutdown).
    with contextlib.suppress(RuntimeError):
        asyncio.get_running_loop().create_task(_await_proc_exit(proc))


async def _roundtrip(proc, request: bytes, reset_note: str) -> dict:
    """Send one request to a worker and read its reply; any raise means the worker must be discarded."""
    try:
        proc.stdin.write(request)
        await proc.stdin.drain()
    except Exception as exc:
        raise RuntimeError(f"python_exec worker write failed: {exc}{reset_note}") from exc
    try:
        line = await asyncio.wait_for(proc.stdout.readline(), timeout=float(EXECUTION_TIMEOUT_SECONDS))
    except asyncio.TimeoutError:
        raise Timeout(
            f"Timeout: Execution exceeded limit ({EXECUTION_TIMEOUT_SECONDS}s). "
            f"The Python worker was terminated{reset_note}."
        ) from None
    except Exception as exc:
        raise RuntimeError(f"python_exec worker read failed: {exc}{reset_note}") from exc
    if not line:
        raise RuntimeError(f"python_exec worker exited unexpectedly (crash, OOM, or os._exit){reset_note}.")
    try:
        resp = json.loads(line.decode("utf-8", errors="replace"))
    except Exception as exc:
        raise RuntimeError(f"malformed worker response: {exc}{reset_note}") from exc
    if not isinstance(resp, dict):
        raise RuntimeError(f"malformed worker response: {line[:200]!r}{reset_note}")
    return resp


async def _exec_shared(request: bytes) -> dict:
    async with _worker_lock:
        try:
            worker = await _ensure_worker()
            return await _roundtrip(worker, request, "; persistent state was reset")
        except BaseException:
            # Cancellation included: a worker still busy with an abandoned request would answer the next caller.
            _reset_worker()
            raise


async def _exec_fresh(request: bytes) -> dict:
    proc = await _spawn_worker()
    try:
        resp = await _roundtrip(proc, request, "")
        # EOF on stdin ends the worker loop, so the interpreter exits normally (atexit, file flushes).
        with contextlib.suppress(Exception):
            proc.stdin.close()
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(proc.wait(), timeout=_FRESH_EXIT_GRACE)
        return resp
    finally:
        if proc.returncode is None:
            with contextlib.suppress(Exception):
                proc.kill()
            await _await_proc_exit(proc)

# ============================================================
#   MAIN EXECUTOR (async)
# ============================================================

async def exec_python(code: str, extended_imports: bool = False, fresh: bool = False) -> dict:
    """
    Execute Python code in the shared persistent worker, or in a throwaway one.

    The shared worker is reused by every caller, so module-level variables,
    imports (sys.modules), sys.path, cwd and env persist across calls - and
    across agents. A timeout kills it for real; its state resets on the next
    call. fresh=True spawns a new interpreter for this call only (nothing is
    shared or kept) and does not wait for the shared worker's lock.

    Args:
        code: Python source. Use print() for output; the last expression's
              value is returned in 'result'.
        extended_imports: pre-import numpy (np) and pandas (pd) if installed.
        fresh: run in a new, throwaway interpreter instead of the shared worker.

    Returns dict: {success, output, stderr, result} on success, or
    {success: False, error: {type, message}, output, stderr} on failure or
    timeout. output carries the printed text once (plus the traceback on failure).
    """
    original_code = code

    # Guard + normalize in the parent so there is a single audit point. (This
    # also fixes the old gap where AST-limit rejections skipped the audit.)
    try:
        code = _auto_fix(code)
        _check_source_limits(code)
        module = ast.parse(code, filename="<python_exec>", mode="exec")
        _check_ast_limits(module)
    except ResourceLimitError as exc:
        _log_python_exec(original_code, success=False, error=str(exc))
        return _build_error_payload(exc)
    except SyntaxError as exc:
        _log_python_exec(original_code, success=False, error=str(exc))
        return _build_error_payload(exc, "".join(traceback.format_exception_only(exc)))
    except Exception as exc:
        _log_python_exec(original_code, success=False, error=str(exc))
        return _build_error_payload(exc, traceback.format_exc())

    request = (json.dumps(
        {"code": code, "extended_imports": bool(extended_imports)},
        ensure_ascii=False,
    ) + "\n").encode("utf-8")

    try:
        resp = await (_exec_fresh(request) if fresh else _exec_shared(request))
    except Exception as exc:
        _log_python_exec(original_code, success=False, error=str(exc))
        return _build_error_payload(exc)

    payload = _map_worker_response(resp)
    _log_python_exec(original_code, success=payload["success"], error=payload.get("error", {}).get("message", ""))
    return payload
