# shell-0 test suite

Regression + coverage tests for the four tools (`fs`, `python_exec`, `js_exec`,
`terminal`) and the MCP server that wraps them. shell-0 is unsandboxed and shipped
publicly - the tools have real blast radius - so their behaviour needs to be
pinned down and kept pinned.

## Running

```bash
# from the repo root, in a venv
pip install -e ".[test]"

pytest                    # full automated sweep
pytest -m regression      # only the named regressions (bugs we have actually hit)
pytest tests/test_fs.py   # a single tool
pytest -k edit            # by name

python manual.py          # interactive: drive the real server over stdio by hand
python manual.py --audit-tmp   # ...with the forensic audit redirected to a temp dir
```

`js_exec` tests skip automatically when Node.js isn't on `PATH`, and image tests that
need Pillow skip when it isn't installed (the `test` extra includes it). The
no-Pillow image paths are always tested.

## The three layers

1. **Coverage** - every action and mode of every tool, happy path + edges + error
   paths, called in-process (`await tools.filesystem.fs(...)`). Fast and precise.
2. **Regression** (`-m regression`) - one test per bug we have actually hit, each
   tagged `@pytest.mark.regression` beside a `# REGRESSION:` note citing the
   incident. See the table below.
3. **Integration** (`test_server_integration.py`, parts of `test_regression.py`) -
   drives the real `server.py` over live MCP stdio through `stdio_driver.py`,
   exercising what the in-process layer skips: schema registration, dispatch,
   output truncation, surrogate scrubbing, JSON-RPC framing. `manual.py` uses the
   same driver, so hand-testing and the smoke tests hit the identical surface.

## Hermetic by design

The tools can write anywhere and run anything, so the suite fences *itself* in
(see `conftest.py`):

- every test runs under a per-test `tmp_path`; nothing touches real paths;
- the forensic audit is redirected into `tmp_path` and **off by default** - left
  on, `grep`/`search` would match the query text that audit logs into
  `access.log` and contaminate their own results. Audit-behaviour tests opt back
  in with the `audit_on` fixture;
- `js_exec` writes its state file and temp scripts into `cwd`, so js tests run
  from a throwaway dir (`workdir` fixture);
- the persistent python worker and the module-level `asyncio.Lock`s are recreated
  per test - pytest-asyncio uses a fresh event loop per test, and a lock or
  subprocess bound to a closed loop would otherwise error on Windows;
- terminal tests use only boring commands (`echo`, a `python -c` one-liner, a
  controlled sleeper) - never anything destructive. `shell='wsl'` tests skip when
  there's no working WSL distro, and only start short commands and throwaway
  sleeps; nothing runs `wsl --shutdown` or `--terminate`.

## Regression provenance

Each guard maps to a real incident. Don't delete one because it "looks trivial" -
read the incident first.

| Guard | Test | Incident |
|-------|------|----------|
| No-output terminal command returns fast (doesn't hang) | `test_terminal.py::test_no_output_command_returns_quickly` + `test_regression.py::test_no_output_command_returns_over_stdio` | 2025-11-30: the child inherited the MCP stdin (the JSON-RPC channel) and hung forever; fixed with `stdin=DEVNULL`. Only fully reproduces over stdio. |
| `python -c` on success returns | `test_terminal.py::test_python_dash_c_returns` | Same bug - this was the canonical repro. |
| Timeout returns cleanly + kills the process tree | `test_terminal.py::test_timeout_returns_clean` | 2025-12-21 audit: `proc.kill` killed only the shell, not its children. Now `taskkill /T /F`. |
| Sequential multi-edit stays clean | `test_fs.py::test_edit_multiple_sequential` | 2025-11-30: multiple edits duplicated / overwrote code (off-by-one). |
| A failing edit in a batch writes nothing | `test_fs.py::test_edit_all_or_nothing_on_failure` | Same era: half-applied edits left broken syntax. `edit` is now all-or-nothing + atomic. |
| `replace_lines` with `limit=0` errors | `test_fs.py::test_replace_lines_requires_positive_limit` | 2025-12-08: `limit=0` silently acted as insert and corrupted files. |
| Overwrite is atomic (no temp litter) | `test_fs.py::test_overwrite_atomic_no_tmp_litter` | Audit: non-atomic overwrite risked corruption on crash. Now `mkstemp` + `os.replace`. |
| `rmdir` refuses drive roots / home | `test_fs.py::test_rmdir_refuses_danger_path` | Audit: the tool's only guardrail once covered `C:` only; now all drive roots + home. |
| Autofix keeps valid code verbatim | `test_fs.py::test_autofix_preserves_inline_backticks` | Repair-only-if-broken: a ``` sequence inside a string literal must not be stripped. |
| Python state persists; timeout resets it | `test_python_exec.py::test_persistent_state_across_calls` + `::test_timeout_kills_and_resets_state` | Worker design: reused for state, really killed (not nudged) on timeout. |
| Python worker crash recovers | `test_python_exec.py::test_worker_crash_recovers` | Hard exit (`os._exit` / OOM) must report cleanly and respawn a fresh worker. |
| Raw fd-1 writes don't corrupt the protocol | `test_python_exec.py::test_fd1_write_does_not_corrupt_protocol` | Worker reserves fd 1 for the newline-JSON protocol and redirects user fd-1 writes to fd 2. |
| Python printed text comes back once | `test_python_exec.py::test_printed_text_returned_once` + `::test_error_carries_traceback_once` | 2026-12-12: the response carried the printed text twice (`stdout` and `output`) and a failure's traceback twice (`error.traceback` and `output`), so the 15,000-char response cap fit only about 7,000 printed chars. Text now travels once, in `output`; `error` is `{type, message}`. |
| A cancelled Python call can't answer the next caller | `test_python_exec.py::test_cancelled_call_does_not_answer_the_next_caller` | 2026-12-12: a call cancelled mid-run left the shared worker busy with it, so the next caller read the cancelled call's reply. Any exception or cancellation now resets the worker. |
| shell-0's own modules can't shadow user imports | `test_python_exec.py::test_worker_sys_path_excludes_tools_dir` | 2026-12-12: the worker ran as a script, so `tools/` was `sys.path[0]` and `import terminal_exec` (or a user module of the same name) got shell-0's own file. The worker now starts with `-P` (Python 3.11+). |
| `python_exec(fresh=true)` isolates a call | `test_python_exec_fresh.py::test_fresh_reimports_module_edited_on_disk` + `::test_fresh_avoids_same_named_module_from_another_caller` + `::test_fresh_does_not_see_shared_state` + `::test_fresh_state_does_not_leak` | 2026-12-12: the shared worker serves modules cached in `sys.modules`, so an edited project module came back stale, and one caller's package picked up another caller's same-named module (`AttributeError` for a function that exists on disk). `fresh=true` runs the call in a throwaway interpreter; the shared default keeps that behaviour by design. |
| Concurrent `js_exec` doesn't corrupt state | `test_js_exec.py::test_concurrent_state_no_corruption` | 2026-07-13: concurrent calls raced the shared on-disk state file; an `asyncio.Lock` now serializes them. |
| `js_exec` writes an audit record | `test_js_exec.py::test_audit_written_on_success_and_error` | 2026-07-13: js_exec had zero audit logging while python/terminal were audited. |
| Lone surrogates don't crash serialization | `test_regression.py::test_sanitize_surrogates_survives_lone_surrogate` | `_sanitize_surrogates` used `surrogateescape`, which *itself* raised on a lone surrogate - **caught and fixed while writing this suite**. |
| Oversized output stays valid JSON | `test_regression.py::test_truncate_output_keeps_valid_json_envelope` + `test_server_integration.py::test_output_truncation_over_stdio` | The server caps serialized output; it must trim to a valid envelope, not break framing. |
| `edit` rollback report is honest | `test_fs.py::test_edit_rollback_report_is_honest` | commit 84efe0e: a partial-fail batch rolled back atomically but still reported `changes_made:true` + an applied-looking diff + edits marked "applied". Report now matches disk truth (`written:false`, edits relabeled `rolled_back`). |
| Background timeout defaults to 600s, not 120s | `test_terminal.py::test_timeout_defaults_bg_600_fg_120` | commit 84efe0e: `timeout` defaulted to 120 and that value was passed to the bg collector, silently killing long background jobs at 120s. Now Optional -> 600 bg / 120 fg. |
| `write` with omitted content is rejected, not truncating | `test_fs.py::test_write_omitted_content_is_rejected` | 2026-07-16 audit: `content` defaulted to `""`, defeating the `is None` guard, so a forgotten payload truncated the target to empty. Default is now `None`. |
| A rejected write leaves no phantom audit snapshot | `test_fs.py::test_rejected_write_leaves_no_phantom_audit` | 2026-07-16 audit: the before-state log fired *before* the guards, recording a "write happened" snapshot for a write then rejected (syntax error / path conflict / `replace_lines` limit<=0) that never hit disk. |
| Audit size cap holds + never deletes the live session | `test_fs.py::test_audit_prune_caps_single_process_growth` | 2026-07-16 audit: the cap pruned only at the first write, so one long-lived process grew unbounded. Every audit write is now counted, a count over the cap triggers a prune at file granularity, and the prune must never delete its own current session dir (a bug briefly introduced and caught during the 2026-07-16 fix). |
| Audit writes never rescan the log folder | `test_fs.py::test_audit_writes_never_rescan_the_folder` | 2026-11-26: every audited call walked and stat'd the whole audit folder on the event loop, and once over the cap deleted one file per full rescan. With thousands of small logs that cost hundreds of milliseconds per call, and minutes per call once the folder was full. Writers now keep a running byte count; only a background thread scans, when the count passes the cap or every 10 minutes. |
| `list(include_metadata)` survives a bad entry | `test_fs.py::test_list_metadata_survives_bad_entry` | 2026-07-16 audit: one entry whose `stat()` raised (broken symlink / Windows reparse point / OneDrive placeholder) failed the entire listing. Bad entries now report inline. |
| `_kill_proc` is async (never blocks the event loop) | `test_terminal.py::test_kill_proc_is_a_coroutine` | 2026-07-16 audit: `subprocess.run(taskkill, timeout=5)` ran inline in async code, stalling the single-threaded loop (every in-flight MCP call) up to 5s per kill. Now offloaded via `asyncio.to_thread`. |
| Background launch is audited immediately | `test_terminal.py::test_background_launch_is_audited_immediately` | 2026-07-16 audit: bg tasks were logged only at completion/kill, so a crash mid-task left no trace the task ever ran. The launch is now logged synchronously. |
| `copy`/`move` snapshot an overwritten destination | `test_fs.py::test_copy_overwrite_snapshots_destination` + `::test_move_overwrite_snapshots_destination` | 2026-07-16 audit: `shutil.copy2`/`shutil.move` silently overwrite an existing destination file with no guardrail of their own; unlike `write_file`'s overwrite mode, nothing snapshotted what was about to be clobbered. Now both do. |
| `append`/`insert` writes are audited | `test_fs.py::test_append_and_insert_are_audited` | 2026-07-16 audit: only `overwrite`/`replace_lines` were snapshotted; `append`/`insert` changed a file's contents with zero audit trail. |
| `head`/`tail` stream instead of loading the whole file | `test_fs.py::test_head_tail_stream_large_file` | 2026-07-16 audit: both called `f.readlines()` on the entire file regardless of size, defeating the point of a head/tail tool for a file too big to read in full. Now streamed - `head` stops after N lines, `tail` keeps a bounded deque. |
| Chunked `read` actually streams | `test_fs.py::test_chunked_read_streams_not_whole_file` | 2026-07-16 audit: the code comment claimed chunked (`offset`/`limit`) reads "allow larger files since we're not loading all at once", but the implementation `readlines()`'d the whole file regardless of `limit`. Now genuinely streamed. |
| `js_exec` timeout kills the whole process tree | `test_js_exec.py::test_timeout_kills_process_tree` | 2026-07-16 audit: a timeout only killed the node process itself (`proc.kill()`), leaving anything it spawned (`child_process.spawn`) orphaned. Now mirrors `terminal_exec`'s tree-kill. |
| Truncated output preserves the `error` field | `test_regression.py::test_truncate_output_preserves_error_field` | 2026-07-16 audit: the smart truncator's field list omitted `"error"`, so a failing call with an oversized string error fell straight to the metadata-only fallback envelope (which also excludes `error`) - the failure reason was silently dropped instead of trimmed. |
| Valid content is written as sent | `test_fs.py::test_write_keeps_text_as_sent` | 2026-11-04: generic-text autofix had no parser, so it split one-liners at a literal `\n`, rewrote typographic punctuation, and turned valid JS invalid. Repairs are now `.py`/`.json` only and parse-gated. |
| Files keep their line endings and encoding | `test_fs.py` byte fidelity section | 2026-11-04: text-mode I/O turned every write and edit on Windows into CRLF (a one-word edit flipped a whole LF file, and the diff hid it), CRLF in `new_text` became CR CR LF, and UTF-16/Latin-1 files read as mojibake or refused edits. |
| `edit` is exact and refuses ambiguity | `test_fs.py::test_edit_does_not_reindent_new_text` + `::test_edit_ambiguous_match_fails_and_writes_nothing` | 2026-11-04: `edit` re-indented `new_text`, which made dedenting impossible, and silently replaced the first of several matches. |
| `cmd.exe` refuses multi-line commands | `test_terminal.py::test_cmd_refuses_multi_line_and_runs_nothing` | 2026-11-04: `cmd /c` stops at the first line break and still exits 0, so the rest silently never ran and the call reported success. |
| Output survives decoding | `test_terminal.py::test_decode_output` + `::test_decode_output_falls_back_per_line_to_oem` + `::test_python_child_prints_non_ascii` + `::test_first_line_indent_kept` | 2026-11-04: UTF-8 with `errors="replace"` destroyed OEM code page bytes, `wsl.exe` output arrived as UTF-16 with NULs, Python children crashed printing non-ASCII to the pipe, and `strip()` removed the first line's indent. |
| `shell='wsl'` has no quoting layer and can't hit other work | `test_terminal.py` shell='wsl' section | 2026-11-04: cmd -> wsl -> bash mangled quotes and `%VAR%`. Scripts now go over stdin, deadlines are enforced in Linux, and stops signal only that task's marker because other work shares the VM. |
| A detached child doesn't hold the call open | `test_terminal.py::test_detached_grandchild_does_not_hold_the_call` | 2026-12-09: a process the command left running (`start`, `Start-Process`) inherited the stdout pipe and held the call open until the timeout. Child output now goes to spool files in the temp folder, and the call returns when the shell exits. |
| A command outlives a killed server | `test_terminal.py::test_command_outlives_a_killed_server` | 2026-12-06: the server was restarted mid-call, and the running command died at its next write to the dead server's pipe: a 10,000-file copy stopped at 2,327. With spool files it runs on. |
| Timeouts keep what was printed | `test_terminal.py::test_timeout_keeps_printed_output_and_kills_the_tree` + `::test_bg_timeout_keeps_output_and_kills_the_tree` | 2026-12-08: a command that hung after printing 40 lines came back with only the timeout error. |
| `bg_status` shows a running job's output | `test_terminal.py::test_bg_status_shows_the_tail_while_running` | 2026-12-08: a running background job showed no output until it ended. It now shows the last 8 KB, cut at a line start. |
| ANSI output isn't decoded as OEM | `test_terminal.py::test_decode_output_tells_ansi_from_oem` | 2026-12-12: `python -I` ignores `PYTHONUTF8` and prints in the ANSI code page, which came back as OEM mojibake (`–` as `û`). Each non-UTF-8 line is now decoded as whichever code page reads as text. |
| Esc kills the command; a shutdown doesn't | `test_terminal.py::test_cancelled_call_kills_the_process_tree` + `::test_mcp_client_cancel_kills_the_process_tree` + `::test_server_shutdown_leaves_the_command_running` | 2026-12-12: a call interrupted with Esc ran on to completion, and the agent carried on believing nothing had run. A client cancel now kills the process tree like a timeout; a server shutdown leaves the command running. |
| Oversized output keeps its data | `test_regression.py::test_truncate_output_keeps_nested_data` + `::test_truncate_output_keeps_grep_matches_structured` + `::test_real_grep_through_the_cap` | 2026-11-04: a response over the cap with no top-level text field came back as `success:true` with no data, and grep/search results collapsed into a single preview string. |
| Truncation marker can't be misread | `test_regression.py::test_truncate_marker_reports_the_real_line_number` | 2026-11-04: "resume offset <char position>" read as a value for `fs read`'s line-based `offset`. |
| Audit entries survive one clock tick | `test_fs.py::test_audit_keeps_every_snapshot_in_one_clock_tick` + `::test_audit_never_overwrites_an_existing_file` + `test_audit_keeps_every_record_in_one_clock_tick` in `test_terminal.py`, `test_python_exec.py`, `test_js_exec.py` | 2026-11-04: audit files were named from a timestamp and opened with `"w"`, so two events in one clock tick (about 15ms on Windows) shared a name and the second erased the first. Names now carry a sequence number, and `"x"` refuses to overwrite. |
| `write` reports the file's size after the write | `test_fs_grep_read_write.py::test_write_size_is_the_file_size_after_the_write` | 2026-12-12: `append` reported the appended fragment's size as `size`, which read as if the file had been overwritten. It now reports the final size plus `appended_bytes`. |
| grep names each file once | `test_fs_grep_read_write.py::test_grep_single_file_names_the_file_once` + `::test_grep_directory_names_each_file_on_its_first_match` | 2026-12-12: every match repeated the full path, so a 60-hit grep of one long-named file spent most of the 15K response on it and got trimmed. |
| Long lines can be searched and read | `test_fs_grep_read_write.py::test_grep_cuts_a_long_line_around_the_match` + `::test_read_char_paging_walks_a_huge_line` | 2026-12-12: `max_line_length` kept the head of the line and `read` paged by lines only, so a file stored as one huge line could not be searched or read past the first chunk. grep now cuts a window around the match with its `col`, and `read` takes `char_offset`/`char_limit`. |
| Invisible characters don't slip in silently | `test_fs_grep_read_write.py::test_edit_warns_when_it_adds_an_invisible_character` + `::test_write_warns_only_about_characters_the_file_lacked` | 2026-12-08: an escape meant as source text arrived in `new_text` as the bidi control character itself and was written without a word; most diffs show nothing. `edit` and `write` now warn with code point, name and line. |
| Directory grep skips dependency dirs and binaries | `test_fs_grep_read_write.py::test_grep_skips_default_dirs_and_binary_files` | 2026-12-12: a repo-wide grep walked `.venv` and `__pycache__`, and `.pyc` and site-packages hits crowded out the real ones under the response cap. |
| `write` knows what a big or UTF-16 file already held | `test_fs_grep_read_write.py::test_write_knows_what_a_big_or_utf16_file_already_held` | 2026-12-12: the invisible-character check compared against the audit copy of the old file, a placeholder over 1 MB that also decoded UTF-16 as UTF-8, so writes warned about characters the file already had. It now compares against the file decoded the way `read` decodes it. |
| grep searches UTF-16 files | `test_fs_grep_read_write.py::test_grep_reads_utf16_files_by_their_bom` | 2026-12-12: grep decoded every file as UTF-8, so a BOM-marked UTF-16 file (what PowerShell writes) was searched but could never match. It now picks the codec from the BOM, like `read`. |
| A subagent's background task doesn't wake the main session | `test_terminal.py::test_wake_hook_ignores_a_subagents_background_task` | 2026-12-12: hooks also fire inside subagents, so a subagent's background job woke the main session, which never started it. The hook now exits quietly when its input carries `agent_id`. |

## Adding tests

- New behaviour -> add to the matching `test_<tool>.py`.
- Fixing a bug -> add a test tagged `@pytest.mark.regression` with a `# REGRESSION:`
  note citing what broke, and add a row to the table. If it only reproduces over
  the wire, put it in `test_regression.py` / `test_server_integration.py`.
- Assert against ground truth (the filesystem, the returned payload) rather than
  the tool's own echoed values.
