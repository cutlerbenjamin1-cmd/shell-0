"""Optional Claude Code hook for shell-0: wakes the session when a terminal run_in_background task ends.

Register it as a PostToolUse hook with asyncRewake on shell-0's terminal tool (see the README). It runs after a
call that started a background task, waits for the bg-<task_id>.json record terminal_exec writes when the task ends,
then exits 2 with a one-line status on stderr, which wakes the session. The record holds the status, exit code,
duration and command only, never the output: read that with terminal(bg_status=...). A task stopped with bg_kill
ends quietly. Standard library only.
"""
import json
import re
import sys
import tempfile
import time
from pathlib import Path

# Must match SPOOL_DIR in tools/terminal_exec.py; both resolve the same temp folder for the same user.
SPOOL_DIR = Path(tempfile.gettempdir()) / "shell0-terminal"
WAIT_LIMIT = 630  # under the hook's 660 s timeout; the tool caps a task at 600 s
TASK_ID = re.compile(r'\\*"task_id\\*"\s*:\s*\\*"([0-9a-f]{8})')


def main() -> int:
    try:
        data = json.load(sys.stdin)
    except ValueError:
        return 0
    # A subagent's call: the wake would land in the main session, which didn't start the task.
    if data.get("agent_id"):
        return 0
    if (data.get("tool_input") or {}).get("run_in_background") is not True:
        return 0
    found = TASK_ID.search(json.dumps(data.get("tool_response", "")))
    if not found:
        return 0
    task_id = found.group(1)
    marker = SPOOL_DIR / f"bg-{task_id}.json"
    deadline = time.time() + WAIT_LIMIT
    while time.time() < deadline:
        try:
            record = json.loads(marker.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            time.sleep(1)
            continue
        if record.get("status") == "killed":
            return 0
        sys.stderr.write(
            f"[terminal bg] task {task_id} {record.get('status')} (exit {record.get('exit_code')}) "
            f"after {record.get('seconds')} s: {record.get('command')}\n"
            f"Read its output with terminal(bg_status='{task_id}').\n"
        )
        return 2
    sys.stderr.write(
        f"[terminal bg] task {task_id}: no completion record after {WAIT_LIMIT} s "
        f"(server restarted?). Check terminal(bg_status='{task_id}').\n"
    )
    return 2


if __name__ == "__main__":
    sys.exit(main())
