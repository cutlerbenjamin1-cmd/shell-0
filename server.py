"""
shell-0 - an MCP server for unsandboxed local system access.

Four tools. Full system access. No guardrails:

  fs           filesystem: read/write/edit/grep/diff/hash/tree/... (50MB read cap)
  python_exec  run Python with the full stdlib + whatever is installed
  js_exec      run JavaScript in a real Node.js process
  terminal     run shell commands (cmd.exe on Windows, bash on Unix)

Every fs and exec operation is recorded to a rolling forensic audit (on by
default) so any write, edit, delete, or command stays recoverable. Point it
elsewhere with FS_AUDIT_ROOT / EXEC_AUDIT_ROOT, or turn it off with
SHELL0_AUDIT_DISABLE=1. See the README.

Transport: stdio.
"""

import sys
import os

# Make the bundled `tools` package importable when this file is run directly.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import json
import time
import asyncio
import logging
import tempfile
import traceback
from typing import Dict, List, Any, Callable

# ======================================================
#                    CONFIG
# ======================================================
DEBUG_MODE = os.getenv("MCP_DEBUG", "false").lower() == "true"

# Hard cap on serialized tool output to keep a single result from blowing up
# the caller's context. Override with OUTPUT_MAX_CHARS.
OUTPUT_MAX_CHARS = int(os.getenv("OUTPUT_MAX_CHARS", "15000"))

# Keep third-party libraries from scribbling on stderr (stdio transport shares it).
for _name in ("httpx", "httpcore"):
    _l = logging.getLogger(_name)
    _l.handlers.clear()
    _l.setLevel(logging.ERROR)
    _l.propagate = False

# Windows: line-buffer stdout so JSON-RPC frames flush cleanly.
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(line_buffering=True)


def log(msg: str):
    """Stderr logging, gated behind MCP_DEBUG."""
    if DEBUG_MODE:
        sys.stderr.write(f"[shell-0] {msg}\n")
        sys.stderr.flush()


# ======================================================
#                    MCP IMPORTS
# ======================================================
from mcp.server import Server, InitializationOptions, NotificationOptions
from mcp.server.stdio import stdio_server
from mcp.types import Tool, TextContent, ImageContent

# SDK cancellation race fix (upstream #2416): cancel() and respond() race across
# tasks on the _completed flag, and the assert in respond() can crash the server
# when a CancelledNotification lands after the handler already finished. Patch it
# here so it survives pip upgrades instead of editing site-packages.
from mcp.shared.session import RequestResponder as _RP

_original_respond = _RP.respond


async def _safe_respond(self, response):
    if self._completed:
        log(f"respond() skipped for request {self.request_id} - already completed (race with cancel)")
        return
    return await _original_respond(self, response)


_RP.respond = _safe_respond

_original_cancel = _RP.cancel


async def _safe_cancel(self):
    if hasattr(self, "_cancel_scope"):
        self._cancel_scope.cancel()
    if self._completed:
        log(f"cancel() skipped for request {self.request_id} - already responded")
        return
    return await _original_cancel(self)


_RP.cancel = _safe_cancel


# ======================================================
#                    TOOL IMPORTS
# ======================================================
import tools.filesystem as filesystem
import tools.python_runner as python_runner
import tools.js_runner as js_runner
import tools.terminal_exec as terminal_exec


# ======================================================
#                    TOOL REGISTRY
# ======================================================
class ToolRegistry:
    def __init__(self):
        self._tools: Dict[str, Dict[str, Any]] = {}

    def register(self, name: str, func: Callable, description: str, input_schema: Dict[str, Any]) -> None:
        self._tools[name] = {
            "function": func,
            "schema": Tool(name=name, description=description, inputSchema=input_schema),
        }

    def get_schemas(self) -> List[Tool]:
        return [t["schema"] for t in self._tools.values()]

    def get_dispatch_map(self) -> Dict[str, Callable]:
        return {name: t["function"] for name, t in self._tools.items()}

    def keys(self) -> List[str]:
        return list(self._tools.keys())

    def __len__(self) -> int:
        return len(self._tools)

    def __contains__(self, name: str) -> bool:
        return name in self._tools


_TOOL_REGISTRY = ToolRegistry()


# ======================================================
#                    REGISTRATIONS
# ======================================================
_TOOL_REGISTRY.register(
    name="python_exec",
    func=python_runner.exec_python,
    description=(
        "Execute Python code with full system access. Returns {success, output, stderr, result, error}: "
        "output is the printed text (plus the traceback on failure), result the last expression's value, "
        "error {type, message}. "
        "Use for: data processing, file operations, API calls, system automation, any Python task. "
        "Prefer over js_exec unless JS-specific features needed. "
        "UNLOCKED: all imports, file I/O, network access. "
        "By default code runs in ONE persistent worker shared by every caller, other agents included: "
        "variables, imported modules (sys.modules), sys.path, cwd and env carry over between calls, so an import "
        "can return a stale copy of an edited file or a same-named module someone else loaded. "
        "A timeout or crash kills that worker and resets its state. "
        "fresh=true runs the call in a new, throwaway interpreter instead (nothing shared or kept; costs "
        "interpreter startup plus imports): use it when importing your own or project modules. "
        "Limits: 30s timeout (PYTHON_EXEC_TIMEOUT env), 100k chars, 2k lines, 20k AST nodes; "
        "output past ~14K chars (OUTPUT_MAX_CHARS) comes back as head + tail."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "code": {
                "type": "string",
                "description": "Python source code. Use print() for output. Last expression value returned in 'result'."
            },
            "extended_imports": {
                "type": "boolean",
                "description": "Pre-import numpy/pandas if available. Default: false."
            },
            "fresh": {
                "type": "boolean",
                "description": "Run in a new, throwaway interpreter instead of the shared worker: modules load from disk, nothing carries over to or from other calls. Default: false."
            }
        },
        "required": ["code"]
    }
)

_TOOL_REGISTRY.register(
    name="fs",
    func=filesystem.fs,
    description=(
        "Full shell filesystem access (UNSANDBOXED, 50MB read limit). Use for all file operations. "
        "Doesn't encounter race conditions with file watchers. "
        "grep contains all the functionality of bash + powershell filesystem search. "
        "Writes content as given and keeps an existing file's line endings and encoding; new files get exactly what's sent, except .bat/.cmd which use CRLF. "
        "Only .py and .json get repairs, and only when they don't parse. read reports line_endings and encoding when they aren't LF/UTF-8. "
        "Responses over about 15K chars get cut, so read large files in chunks with offset/limit; page through very long lines with char_offset/char_limit "
        "(follow next_char_offset; a cut read's _truncation_resume_offset works as char_offset). "
        "read on .png/.jpg/.jpeg/.gif/.webp/.bmp/.tif/.tiff/.ico returns the image itself, sized to vision limits (tall images as up to 6 slices). "
        "Actions: read, write, edit, delete, copy, move, mkdir, rmdir, list, tree, search, grep, stat, diff, hash, touch, head, tail, duplicates. "
        "edit: [{old_text, new_text, replace_all}], exact text with no re-indenting; fails if old_text matches more than once unless replace_all is set. "
        "write's size is the file size after the write (append adds appended_bytes). "
        "edit and write warn when they add invisible/control characters (C0/C1, zero-width, bidi, BOM) that weren't there before: "
        "a \\u061c in a call can arrive as the character itself and \\\\u061c as two backslashes, so spell escapes another way "
        "(Python: \\U0000061c or \\N{ARABIC LETTER MARK}). "
        "grep: substring search (regex=true for regex) in a file or directory. Matches are {line, content}, with file only on the first match from each file. "
        "A line over max_line_length is cut to a window around the match, marked with ellipses, and gets col, the match's 1-based char column "
        "(read with offset=line, char_offset=col-1 lands on it). "
        "A directory grep skips binary files and doesn't descend into .git/.venv/venv/node_modules/__pycache__ (exclude_dirs changes that; [] searches everything); "
        "dirs_skipped / files_skipped say when something was left out. "
        "diff: compare files/strings. hash: SHA256/MD5 checksums. duplicates: find duplicate files by hash."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["read", "write", "edit", "delete", "copy", "move", "mkdir", "rmdir", "list", "tree", "search", "grep", "stat", "diff", "hash", "touch", "head", "tail", "duplicates"]},
            "path": {"type": "string"},
            "content": {"type": "string"},
            "destination": {"type": "string"},
            "pattern": {"type": "string"},
            "recursive": {"type": "boolean", "description": "For rmdir: recurse into non-empty directories."},
            "confirm": {"type": "boolean", "description": "For rmdir: confirm deleting a directory that contains more than 50 items."},
            "include_metadata": {"type": "boolean", "description": "For list: include size, type, and mtime for each entry."},
            "offset": {"type": "number", "description": "Starting line (1-based) for read chunk or write insert/replace"},
            "limit": {"type": "number", "description": "Lines to read (0=all) or lines to replace in replace_lines mode"},
            "char_offset": {"type": "number", "description": "For read: chars to skip within the lines offset/limit select (a line break counts as 1)"},
            "char_limit": {"type": "number", "description": "For read: max chars to return (0=all); the response has next_char_offset while more remains"},
            "mode": {"type": "string", "enum": ["overwrite", "append", "insert", "replace_lines"], "description": "Write mode (default: overwrite)"},
            "edits": {"type": "array", "description": "For edit: [{old_text, new_text, replace_all}, ...]. A line break in old_text matches LF or CRLF. The batch is all-or-nothing.", "items": {"type": "object"}},
            "dry_run": {"type": "boolean", "description": "For edit: preview diff without writing"},
            "max_depth": {"type": "number", "description": "For grep: max directory depth"},
            "max_results": {"type": "number", "description": "For grep: max matches"},
            "file_pattern": {"type": "string", "description": "For grep: file glob (*.py)"},
            "exclude_dirs": {"type": "array", "items": {"type": "string"}, "description": "For grep: directory names/globs not to descend into (default .git, .venv, venv, node_modules, __pycache__; [] = none)"},
            "ignore_case": {"type": "boolean", "description": "For grep: case-insensitive search (default: false)"},
            "regex": {"type": "boolean", "description": "For grep: treat pattern as regex instead of substring (default: false)"},
            "context_lines": {"type": "number", "description": "For grep/diff: lines of context (default: 0/3)"},
            "max_line_length": {"type": "number", "description": "For grep: max chars per line in output (default: 500, 0=no cap); longer lines are cut to a window around the match"},
            "path_a": {"type": "string", "description": "For diff: first file path"},
            "path_b": {"type": "string", "description": "For diff: second file path"},
            "content_a": {"type": "string", "description": "For diff: first content string"},
            "content_b": {"type": "string", "description": "For diff: second content string"},
            "output_format": {"type": "string", "enum": ["unified", "context", "ndiff"], "description": "For diff: output format (default: unified)"},
            "algorithms": {"type": "array", "items": {"type": "string"}, "description": "For hash: list of algorithms (md5, sha1, sha256, sha512)"},
            "create_parents": {"type": "boolean", "description": "For touch: create parent dirs (default: true)"},
            "lines": {"type": "number", "description": "For head/tail: number of lines (default: 10)"},
            "algorithm": {"type": "string", "description": "For duplicates: hash algorithm (default: sha256)"},
            "min_size": {"type": "number", "description": "For duplicates: min file size in bytes (default: 1)"}
        },
        "required": ["action"]
    }
)

_TOOL_REGISTRY.register(
    name="terminal",
    func=terminal_exec.terminal_exec,
    description=(
        "Execute shell commands. Returns {success, output, exit_code, duration_seconds}. "
        "Use for: git, npm, pip, system commands, anything requiring shell. "
        "UNRESTRICTED - full privileges, no sandboxing. "
        "Windows: cmd.exe, Unix: bash. cmd.exe refuses multi-line commands, because it would only run the first line. "
        "On Windows, shell='wsl' runs the command as a bash script in WSL without going through cmd, so quoting, % and multi-line scripts are safe; timeouts and bg_kill stop only that command's own processes. "
        "Process tree is KILLED at timeout (hard max 600s) and the error comes with the output printed so far; default 120s foreground / 600s background. "
        "stdin is empty (NUL on Windows, /dev/null elsewhere), so nothing waits for input; on Windows `timeout /t N` fails: wait with `powershell Start-Sleep N`. "
        "The call returns when the shell exits: what it leaves running (start, Start-Process, `cmd &`, GUI apps) keeps going, but its later output is not captured. "
        "Output goes to files in the temp folder's shell0-terminal directory, not pipes, so a running command survives the server dying (unless the client kills the server's whole process tree). "
        "On Windows, non-UTF-8 output is decoded per line as the ANSI or OEM code page, whichever reads as text. "
        "Background: run_in_background=true returns task_id and pid; pass timeout=600 for long jobs. bg_status shows the output tail while it runs; bg_kill/bg_list manage. "
        "If the optional hooks/terminal-bg-wake.py asyncRewake hook is configured in Claude Code (see the README), a background task that ends wakes the session with its status and exit code only: read the output with bg_status. A task you bg_kill stays quiet. "
        "Without that hook background tasks end SILENTLY: poll bg_status or arm a Monitor on the pid, or make a foreground call: in the main conversation Claude Code moves a call still running at 120 s to the background and notifies when it ends (subagent calls just block). "
        "In Claude Code, several calls in one message run one after another, not in parallel. "
        "Cancelling a foreground call (Esc) kills the command's process tree like a timeout; whatever it already did stays done. A server shutdown does not kill it. "
        "For jobs >600s launch detached via 'powershell Start-Process -WindowStyle Hidden' and self-log to a file. "
        "For file ops prefer fs; for Python prefer python_exec."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "command": {
                "type": "string",
                "description": "Shell command to execute. Supports pipes, redirects, chaining (&&, ||)."
            },
            "cwd": {"type": "string", "description": "Working directory. Default: current dir. With shell='wsl' it can be a Windows or Linux path."},
            "shell": {"type": "string", "enum": ["default", "wsl"], "description": "'default' is cmd.exe on Windows and bash elsewhere. 'wsl' (Windows only) runs bash inside WSL with no cmd quoting in between."},
            "timeout": {"type": "number", "description": "Seconds before the process tree is KILLED; the output so far comes back with the error. Default: 120 foreground / 600 background. Max: 600. For >600s jobs launch detached via 'powershell Start-Process -WindowStyle Hidden' and log to a file."},
            "run_in_background": {"type": "boolean", "description": "Run command in background, return task_id immediately. Without the wake hook it ends silently: poll bg_status or arm a Monitor. Default: false."},
            "bg_status": {"type": "string", "description": "Get status/output of a background task by task_id (the output tail while it runs)."},
            "bg_kill": {"type": "string", "description": "Kill a running background task by task_id."},
            "bg_list": {"type": "boolean", "description": "List all background tasks with status. Set true."},
            "description": {"type": "string", "description": "Brief description for logging (e.g., 'Install deps')."}
        }
    }
)

_TOOL_REGISTRY.register(
    name="js_exec",
    func=js_runner.exec_js,
    description=(
        "Execute JavaScript code in a full Node.js environment. "
        "Returns an object with keys: success (bool), output (combined stdout/stderr), "
        "stdout, stderr, exitCode, and outputTruncated (bool if output exceeded 100KB). "
        "Use this tool when: (1) manipulating JSON data where JavaScript's native "
        "handling is cleaner than Python, (2) testing algorithms where JS syntax "
        "is preferred, (3) using npm packages not available in Python, (4) working "
        "with Node.js-specific APIs. "
        "Do NOT use this tool when: (1) generating visualizations - Node.js has no "
        "DOM, canvas, or browser APIs (use python_exec with matplotlib instead), "
        "(2) the task is equally achievable in Python (prefer python_exec for consistency). "
        "The tool provides persistent state across calls via a `state` object that "
        "is automatically loaded from and saved to .shell0_js_state.json in the working "
        "directory. Assign values to `state.myKey` to persist them between invocations. "
        "Limitations: 30-second default timeout (configurable up to 600s), 100K character "
        "source limit, 2000 line limit, 100KB output cap. On timeout the process is killed. "
        "Syntax errors return in stderr with line numbers. Requires Node.js on PATH."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "code": {
                "type": "string",
                "description": (
                    "JavaScript source code to execute. Supports require(), async/await, "
                    "and ES6+ syntax. Use console.log() for output. Access persistent state "
                    "via the `state` object (auto-loaded/saved). Example: "
                    "`const data = require('fs').readFileSync('file.json'); console.log(JSON.parse(data));`"
                )
            },
            "timeout": {
                "type": "number",
                "description": "Execution timeout in seconds. Default: 30. Maximum: 600."
            }
        },
        "required": ["code"]
    }
)

TOOL_REGISTRY = _TOOL_REGISTRY.get_dispatch_map()
log(f"Registered {len(TOOL_REGISTRY)} tools: {list(TOOL_REGISTRY.keys())}")


# ======================================================
#                    OUTPUT HYGIENE
# ======================================================
# Tools whose outputs bypass the OUTPUT_MAX_CHARS cap. Use sparingly.
TRUNCATION_EXEMPT_TOOLS = set()


def _truncate_content_field(content: str, max_chars: int) -> tuple:
    """
    Truncate a content/output string, keeping head and tail for context.
    Returns (truncated_content, was_truncated, trunc_info).
    """
    if len(content) <= max_chars:
        return content, False, None

    total = len(content)
    head_size = int(max_chars * 0.6)
    tail_size = max_chars - head_size - 150  # Room for marker with offset info

    head = content[:head_size]
    tail = content[-tail_size:] if tail_size > 0 else ""

    tail_start = total - tail_size if tail_size > 0 else total
    omitted = total - head_size - (tail_size if tail_size > 0 else 0)
    head_end_line = content.count("\n", 0, head_size) + 1
    marker = (
        f"\n\n... [{omitted:,} chars omitted | "
        f"showing 0:{head_size:,} + {tail_start:,}:{total:,} | "
        f"head ends at char {head_size:,}, line {head_end_line:,} of this output] ...\n\n"
    )

    trunc_info = {
        "head_end": head_size,
        "tail_start": tail_start,
        "total_chars": total,
        "chars_omitted": omitted,
    }
    return head + marker + tail, True, trunc_info


def _sanitize_surrogates(obj):
    """
    Recursively replace surrogate characters (U+D800-U+DFFF) that can't be
    encoded to UTF-8. These cause PydanticSerializationError when MCP serializes.
    """
    if isinstance(obj, str):
        # errors="replace" drops any surrogate (lone high like \ud83d or the
        # \udcXX smuggled-byte range); surrogateescape would itself raise on the
        # lone surrogates this function exists to scrub.
        return obj.encode("utf-8", errors="replace").decode("utf-8", errors="replace")
    elif isinstance(obj, dict):
        return {k: _sanitize_surrogates(v) for k, v in obj.items()}
    elif isinstance(obj, list):
        return [_sanitize_surrogates(item) for item in obj]
    return obj


def _truncate_output(payload: dict, tool_name: str = "") -> dict:
    """
    Truncate output if serialized JSON exceeds OUTPUT_MAX_CHARS, preserving valid
    JSON. Prefers trimming large 'content'/'output' fields; falls back to an
    aggressive metadata-only envelope. Tools in TRUNCATION_EXEMPT_TOOLS bypass.
    """
    if tool_name in TRUNCATION_EXEMPT_TOOLS:
        return payload

    text = json.dumps(payload, ensure_ascii=False)
    if len(text) <= OUTPUT_MAX_CHARS:
        return payload

    actual_len = len(text)
    log(f"[WARN] Output truncated: {actual_len} -> ~{OUTPUT_MAX_CHARS} chars")

    # "error" included so a failing call with a huge error string (a giant
    # traceback, stderr echoed into the error field) gets truncated like any
    # other oversized field, instead of silently vanishing: it isn't in the
    # fallback envelope's key allowlist below, so without this a truncated
    # failure would report only a generic "Response too large" note and lose
    # the actual failure reason entirely.
    content_fields = ["content", "output", "result", "data", "text", "error"]
    max_field_chars = OUTPUT_MAX_CHARS - 500  # Leave room for metadata

    for field in content_fields:
        if field in payload and isinstance(payload[field], str):
            field_len = len(payload[field])
            if field_len > max_field_chars:
                truncated_content, was_truncated, trunc_info = _truncate_content_field(
                    payload[field], max_field_chars
                )
                if was_truncated:
                    payload = payload.copy()
                    payload[field] = truncated_content
                    payload["_truncated_field"] = field
                    payload["_original_field_size"] = field_len
                    if trunc_info:
                        payload["_truncation_resume_offset"] = trunc_info["head_end"]
                        payload["_truncation_gap"] = f"{trunc_info['head_end']}-{trunc_info['tail_start']}"

                    new_text = json.dumps(payload, ensure_ascii=False)
                    if len(new_text) <= OUTPUT_MAX_CHARS:
                        return payload

    # Fallback: aggressive truncation to a metadata-only envelope.
    truncated_payload = {
        "success": payload.get("success", True),
        "truncated": True,
        "original_size": actual_len,
        "max_size": OUTPUT_MAX_CHARS,
    }
    for key in ["path", "root", "action", "mode", "exit_code", "total_lines", "size", "query", "pattern", "count", "files_matched", "files_searched"]:
        if key in payload:
            truncated_payload[key] = payload[key]

    # List results (grep, search, list): keep them structured, fitting as many as the budget allows.
    list_key = next((k for k in ("results", "items", "matches") if isinstance(payload.get(k), list) and payload[k]), None)
    if list_key:
        all_results = payload[list_key]
        envelope = truncated_payload.copy()
        envelope[list_key] = []
        envelope["note"] = ""
        budget = OUTPUT_MAX_CHARS - len(json.dumps(envelope, ensure_ascii=False)) - 200

        fitted = []
        used = 0
        for r in all_results:
            # +2 for the ", " separator, which adds up over a long list of short entries.
            entry_size = len(json.dumps(r, ensure_ascii=False)) + 2
            if used + entry_size > budget:
                break
            fitted.append(r)
            used += entry_size

        # Nothing fitted means a single oversized entry, which the preview below still covers.
        if fitted:
            truncated_payload[list_key] = fitted
            total = len(all_results)
            shown = len(fitted)
            if shown < total:
                truncated_payload["note"] = f"{shown} of {total} results shown (trimmed to fit {OUTPUT_MAX_CHARS} char limit)."
                # grep sets truncated itself when it hits max_results, so the total above isn't the real total.
                if payload.get("truncated") is True:
                    truncated_payload["note"] += " The search also stopped at its own result limit, so there may be more."
            return truncated_payload

    current_text = json.dumps(payload, ensure_ascii=False)
    content_text = next(
        (payload[f] for f in content_fields if isinstance(payload.get(f), str) and len(payload[f]) * 2 >= len(current_text)),
        None,
    )
    truncated_payload["note"] = (
        "Response too large. preview holds the head and tail of the raw JSON."
        if content_text is None
        else "Response too large. Use offset/limit for chunked reads."
    )
    envelope_size = len(json.dumps(truncated_payload, ensure_ascii=False))
    available_chars = OUTPUT_MAX_CHARS - envelope_size - 100

    if available_chars > 500:
        # When no top-level text field holds most of the data it's nested, so preview the JSON instead.
        preview, _, _ = _truncate_content_field(current_text if content_text is None else content_text, available_chars)
        truncated_payload["preview"] = preview

    return truncated_payload


# ======================================================
#                    MCP SERVER
# ======================================================
server = Server("shell-0")


@server.list_tools()
async def list_tools():
    return _TOOL_REGISTRY.get_schemas()


@server.call_tool()
async def call_tool(name: str, args: dict):
    if name not in TOOL_REGISTRY:
        return [TextContent(type="text", text=json.dumps({"success": False, "error": f"Unknown tool: {name}"}))]

    log(f"Running: {name} args={args}")
    start = time.time()
    try:
        result = await TOOL_REGISTRY[name](**args)
    except Exception as e:
        log(f"ERROR in {name}: {e}")
        if DEBUG_MODE:
            log(traceback.format_exc())
        return [TextContent(type="text", text=json.dumps({"success": False, "error": str(e)}))]

    log(f"Completed: {name} in {time.time() - start:.3f}s")
    payload = result if isinstance(result, dict) else {"success": True, "result": result}
    # Images travel as MCP image blocks; left in the JSON they would be truncated base64 text.
    images = payload.pop(filesystem.IMAGES_KEY, None)
    payload = _truncate_output(payload, tool_name=name)
    payload = _sanitize_surrogates(payload)
    content = [TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))]
    if images:
        content += [ImageContent(type="image", data=img["data"], mimeType=img["mime_type"]) for img in images]
    return content


# ======================================================
#                    MAIN
# ======================================================
async def main():
    capabilities = server.get_capabilities(NotificationOptions(), {})
    init = InitializationOptions(server_name="shell-0", server_version="0.2.0", capabilities=capabilities)
    log("Starting stdio server...")
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, init)


def run():
    """Console-script entry point (sync wrapper around the async server)."""
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log("Shutting down...")
    except Exception as e:
        err_path = os.path.join(tempfile.gettempdir(), "shell0_mcp_error.log")
        with open(err_path, "a", encoding="utf-8") as f:
            f.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {e}\n")
            f.write(traceback.format_exc() + "\n")
        sys.exit(1)


if __name__ == "__main__":
    run()
