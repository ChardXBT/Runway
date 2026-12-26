# Atomic export failure stages

Verified commit: `87fab20321d691d219f8acb558f5763b34b139f0` on `main`.

Source: `src/runway/intelligence/atomic_export.py` — `write_text_atomically`, `_replace_with_retry`, `_fsync_directory`.
Tests: `tests/unit/test_atomic_export.py`.

## Summary

`write_text_atomically` writes content to a temporary sibling file in the destination's parent directory, fsyncs the file, atomically replaces the destination via `os.replace`, and optionally fsyncs the parent directory. An export error leaves **new contents visible at the destination** in exactly one stage: a post-replacement directory-sync failure when `sync_directory=True` on a non-Windows platform. Every other failure occurs before `os.replace` completes and leaves the destination unchanged.

## Failure timeline

Stages are listed in execution order. Each row assumes the named operation fails and all prior operations succeeded.

| Stage | Code path | Destination visibility | Temporary file state | Primary exception | Notes |
|---|---|---|---|---|---|
| 0. Parent mkdir | `destination.parent.mkdir(parents=True, exist_ok=True)` | Unchanged (prior content or absent) | Not created | `OSError` from `mkdir` | **Pre-replacement.** This call is outside the outer `try/except`; the exception propagates with no temp file to clean up. Source: `atomic_export.py`, `write_text_atomically` body. Success path covered by `test_export_creates_missing_parent_for_new_output`. No test for mkdir failure. |
| 1. Descriptor open | `tempfile.mkstemp(dir=destination.parent, prefix=temporary_prefix, suffix=".tmp")` | Unchanged | Created by `mkstemp` (file exists, raw descriptor open) | `OSError` from `mkstemp` | **Pre-replacement.** `mkstemp` is outside the outer `try/except`. If it raises after creating the file, the temp file would be orphaned because `temporary` is never assigned and the cleanup block is never entered. In practice `mkstemp` uses `O_CREAT|O_EXCL` and is atomic. Source: `atomic_export.py`, `write_text_atomically` body. No direct test for `mkstemp` failure. |
| 2. fdopen (descriptor wrap) | `os.fdopen(descriptor, "w", encoding="utf-8")` | Unchanged | Created; cleaned up by outer except | `OSError` from `fdopen` | **Pre-replacement.** If `fdopen` fails, the code closes the raw descriptor (`os.close(descriptor)`) in an inner `try/except OSError`, adds a note on secondary failure, then re-raises. The outer `except BaseException` unlinks the temp file. Source: `atomic_export.py`, inner `try/except` around `os.fdopen`. Test: `test_export_fdopen_failure_closes_descriptor_and_cleans_temporary` — verifies descriptor closed, temp removed, destination absent. |
| 3. Write | `handle.write(content)` | Unchanged | Created with partial content; cleaned up by outer except | `OSError` from `write` | **Pre-replacement.** If write fails, the code attempts `handle.close()` in an inner `try/except OSError`, adds a note on close failure, then re-raises. The outer except unlinks the temp file. Source: `atomic_export.py`, inner `try/except` around write/flush/fsync. Test: `test_export_write_interruption_preserves_final_path_and_cleans_temporary` — verifies prior content preserved (or destination absent), temp removed, descriptor closed. Parametrized over existing/absent destination. |
| 4. Flush | `handle.flush()` | Unchanged | Created; cleaned up by outer except | `OSError` from `flush` | **Pre-replacement.** Same `except` block as write failure. No direct test for flush-only failure; covered by the same code path as the write failure test. |
| 5. File fsync | `os.fsync(handle.fileno())` | Unchanged | Created with full content (fsynced); cleaned up by outer except | `OSError` from `fsync` | **Pre-replacement.** Same `except` block as write failure. The file content is durable on disk but never replaces the destination. Source: `atomic_export.py`, `os.fsync(handle.fileno())` inside the inner `try`. Test: `test_export_fsync_failure_preserves_final_path_and_cleans_temporary` — verifies prior content preserved, temp removed. Ordering confirmed by `test_export_fsyncs_file_before_replace_and_directory_after` (fsync event before replace event). |
| 6. Close (success path) | `handle.close()` in `else` branch | Unchanged | Created with full content; cleaned up by outer except | `OSError` from `close` | **Pre-replacement.** If close fails after successful write/flush/fsync, the exception propagates to the outer `except BaseException`, which unlinks the temp file. Unlike the inner-except close (stage 3–5), the `else`-branch close has **no** inner `try/except OSError` wrapper; a close-failure note is not added at this level. Source: `atomic_export.py`, `else: handle.close()`. **No direct test** for close failure in the `else` branch — unverified assumption. |
| 7. Replace | `_replace_with_retry(temporary, destination)` → `os.replace` | Unchanged (if replace fails); new content (if replace succeeds) | Cleaned up by outer except (if replace fails); renamed away (if replace succeeds) | `PermissionError` (Windows retry-exhausted), `TimeoutError`, `OSError`, etc. | **Pre-replacement if replace fails.** If replace fails, the outer except unlinks the temp file and re-raises. If replace succeeds, execution continues to stage 9. See Windows and non-Windows traces below. Tests: `test_export_replace_failure_allows_complete_retry` (non-PermissionError `TimeoutError` propagates immediately, prior content preserved, retry succeeds); `test_export_windows_replace_permission_error_is_raised_after_retries` (5 PermissionErrors, prior content preserved, temp removed); `test_export_windows_replace_permission_error_retries_until_success` (2 PermissionErrors then success, new content visible). |
| 8. Temp cleanup (on any pre-replacement failure) | `temporary.unlink(missing_ok=True)` in outer `except BaseException` | Unchanged | Removed (if unlink succeeds); leftover `.tmp` file (if unlink fails) | Original exception preserved; note added if unlink fails with `OSError` | **Pre-replacement.** If cleanup fails with `OSError`, the note `"Could not remove the temporary export file."` is added and the original exception is re-raised. The primary exception is **not** masked by an `OSError` from cleanup. See cleanup masking risk below. Test: `test_temp_cleanup_failure_keeps_the_original_write_error` — verifies `caught.value is primary`, notes list equals `["Could not remove the temporary export file."]`, prior content preserved. |
| 9. Directory sync (optional, post-replacement) | `_fsync_directory(destination.parent)` | **NEW CONTENT VISIBLE** | No temp file (renamed to destination) | `OSError` from directory `os.fsync` | **Post-replacement durability error.** Only runs when `sync_directory=True` and replace (stage 7) already succeeded. The new content is visible at the destination and remains visible after the error. The exception is raised with note `"The export was replaced; directory durability could not be confirmed."`. On Windows (`sys.platform == "win32"`), `_fsync_directory` returns immediately without opening or fsyncing the directory, so this stage cannot fail on Windows. Test: `test_directory_sync_failure_reports_file_was_already_replaced` — verifies `output.read_text() == "new complete export\n"`, notes list equals `["The export was replaced; directory durability could not be confirmed."]`, `list(tmp_path.iterdir()) == [output]`. Default-off confirmed by `test_existing_exports_do_not_depend_on_directory_sync`. |

## When new contents become visible

New contents are visible at the destination **only after `os.replace` succeeds** (stage 7). The only error that can occur after that point is the optional directory sync (stage 9). Therefore:

- **`sync_directory=False` (default):** No error can leave new contents visible. Once replace succeeds, the function returns without error. If replace fails, the destination is unchanged.
- **`sync_directory=True` on non-Windows:** A directory `fsync` failure after a successful replace raises an `OSError`, but new contents are already visible and remain visible.
- **`sync_directory=True` on Windows:** `_fsync_directory` returns immediately (`if sys.platform == "win32": return`); no post-replacement error is possible.

No production caller in the verified commit passes `sync_directory=True` (source-derived from `src/runway/evaluation/reports.py` `write_json` and `write_markdown`, which omit the argument). The `src/runway/intelligence/profile.py` file is truncated in the provided source; the assumption that it also omits `sync_directory` is based on test behavior in `tests/unit/test_profile_atomic_reports.py`, which does not pass `sync_directory=True`.

## Windows transient permission failure trace

When `sys.platform == "win32"`, `_replace_with_retry` retries `os.replace` on `PermissionError`:

| Attempt (0-indexed) | Action on `PermissionError` | Sleep before next attempt | Outcome |
|---|---|---|---|
| 0 | Caught, not last | `0.05 * 2^0 = 0.05` s | Retry |
| 1 | Caught, not last | `0.05 * 2^1 = 0.10` s | Retry |
| 2 | Caught, not last | `0.05 * 2^2 = 0.20` s | Retry |
| 3 | Caught, not last | `0.05 * 2^3 = 0.40` s | Retry |
| 4 | Re-raised | — | Outer except unlinks temp file; exception propagates |

Only `PermissionError` is caught by the `except PermissionError` clause. Any other exception (e.g., `TimeoutError`, `OSError` that is not `PermissionError`) propagates immediately without retry.

Source: `_replace_with_retry` in `src/runway/intelligence/atomic_export.py`; constants `_REPLACE_ATTEMPTS = 5`, `_REPLACE_RETRY_BASE_DELAY_SECONDS = 0.05`.

Tests:
- `test_export_windows_replace_permission_error_retries_until_success` — 2 `PermissionError` failures, succeeds on attempt 3; 2 sleep delays with `0 < delays[0] < delays[1]`; destination has new content; no temp leftovers.
- `test_export_windows_replace_permission_error_is_raised_after_retries` — 5 `PermissionError` failures; 4 sleep delays with `delays[0] < delays[-1]`; destination retains prior content; temp file cleaned up.

If the permission lock is transient and resolves before attempt 5, replace succeeds and new content is visible at the destination with no error. If the permission persists through all 5 attempts, the `PermissionError` is re-raised, the temp file is cleaned up (stage 8), and the destination retains its prior content or is absent.

## Non-Windows replace trace

When `sys.platform != "win32"`, `_replace_with_retry` calls `os.replace(source, destination)` exactly once with no retry:

```
os.replace(temporary, destination)
  → success → return
  → failure → raise immediately → outer except unlinks temp → re-raise
```

On failure, the outer `except BaseException` unlinks the temp file and re-raises the original exception. The destination retains its prior content or is absent.

Source: `_replace_with_retry` in `src/runway/intelligence/atomic_export.py`, `if sys.platform != "win32": os.replace(source, destination); return`.

Test: `test_export_replace_failure_allows_complete_retry` — `os.replace` raises `TimeoutError` on first call; destination retains prior content; temp file cleaned up; a second `write_text_atomically` call succeeds and replaces content.

On non-Windows, `_fsync_directory` opens the parent directory with `os.open(path, os.O_RDONLY | os.O_DIRECTORY)` and calls `os.fsync(descriptor)`. This is the only platform where the post-replacement directory sync failure (stage 9) can occur.

Source: `_fsync_directory` in `src/runway/intelligence/atomic_export.py`.

Test: `test_export_fsyncs_file_before_replace_and_directory_after` — on non-Windows, asserts a second `fsync` event appears after the `replace` event; on Windows, no second `fsync` event is expected.

## Cleanup failure masking risk

When any pre-replacement stage (2–7) fails, the outer `except BaseException` attempts `temporary.unlink(missing_ok=True)`. If this unlink fails with `OSError`, the code adds the note `"Could not remove the temporary export file."` and re-raises the **original** exception. The primary exception type and message are preserved.

Two risks remain:

1. **Leftover temp file with new or partial content.** The temp file (named `{temporary_prefix}*.tmp`) remains on disk. It contains either partial content (stages 3–4) or full content (stages 5–6). Operators or monitoring that scan the export directory may mistake this for a successful or partial export. The destination file itself is unchanged. The test `test_temp_cleanup_failure_keeps_the_original_write_error` verifies the primary exception is preserved and manually cleans up leftovers at the end.

2. **Non-`OSError` cleanup failure would mask the primary exception (unverified).** The cleanup `try/except` only catches `OSError`. If `Path.unlink` were to raise a non-`OSError` exception (e.g., `KeyboardInterrupt` during unlink), that exception would propagate and replace the original exception in the call stack. `Path.unlink` is documented to raise `OSError` subclasses, so this is a theoretical concern, not a verified behavior. The same pattern (`except OSError` around cleanup) applies to `os.close(descriptor)` in the fdopen-failure path and `handle.close()` in the write/flush/fsync-failure path.

Source: outer `except BaseException` in `write_text_atomically`, `src/runway/intelligence/atomic_export.py`.

Test: `test_temp_cleanup_failure_keeps_the_original_write_error` — primary is `OSError("simulated write failure")` from `os.fsync`; cleanup `PermissionError("simulated cleanup lock")` from `Path.unlink`; asserts `caught.value is primary`, `caught.value.__notes__ == ["Could not remove the temporary export file."]`, destination unchanged.

## Post-replacement vs pre-replacement

| Category | Stages | Destination after error | Temp file after error | New content visible at destination? |
|---|---|---|---|---|
| Pre-replacement failure | 0–8 | Unchanged (prior content or absent) | Cleaned up (or leftover if cleanup fails) | No |
| Post-replacement durability error | 9 | New content visible | N/A (temp was renamed to destination) | **Yes** |

The distinction is structural: stages 0–8 are inside the outer `try/except BaseException` block that unlinks the temp file on failure. Stage 9 is **outside** that block — the temp file has already been renamed to the destination by `os.replace`, so there is nothing to clean up, and the new content is already visible.

Source: `write_text_atomically` in `src/runway/intelligence/atomic_export.py` — the `if sync_directory:` block follows the outer `try/except` block.

Tests:
- `test_directory_sync_failure_reports_file_was_already_replaced` — post-replacement: `output.read_text() == "new complete export\n"`, `list(tmp_path.iterdir()) == [output]` (no temp file), notes include `"The export was replaced; directory durability could not be confirmed."`.
- `test_export_fsync_failure_preserves_final_path_and_cleans_temporary` — pre-replacement: `output.read_text() == "complete prior export\n"`, no temp leftovers.
- `test_export_write_interruption_preserves_final_path_and_cleans_temporary` — pre-replacement: prior content preserved (or destination absent), no temp leftovers.
- `test_concurrent_reader_never_sees_partial_export` — pre-replacement guarantee under concurrency: a reader only observes complete prior or complete new content, never partial.

## Contrast: non-atomic holdout marker

`write_holdout_marker` in `src/runway/evaluation/reports.py` deliberately uses `path.write_text` directly rather than `write_text_atomically`. Its docstring states: "Preserve marker visibility even if writing its audit details fails." A partial write can leave truncated content at the destination (test: `test_failed_holdout_marker_write_still_blocks_a_second_scoring_attempt` in `tests/unit/test_evaluation_report_writes.py` — marker has `b"{"` after interruption). This is a separate code path and is not covered by the failure timeline above.

## Source citations

| Conclusion | Source path | Symbol / test |
|---|---|---|
| Temp file created in `destination.parent` | `src/runway/intelligence/atomic_export.py` | `write_text_atomically`, `tempfile.mkstemp(dir=destination.parent, ...)` |
| fdopen failure closes descriptor and cleans temp | `src/runway/intelligence/atomic_export.py` | `write_text_atomically`, inner `try/except` around `os.fdopen` |
| | `tests/unit/test_atomic_export.py` | `test_export_fdopen_failure_closes_descriptor_and_cleans_temporary` |
| Write failure preserves destination and cleans temp | `src/runway/intelligence/atomic_export.py` | `write_text_atomically`, inner `try/except` around `handle.write/flush/fsync` |
| | `tests/unit/test_atomic_export.py` | `test_export_write_interruption_preserves_final_path_and_cleans_temporary` |
| File fsync occurs before replace | `src/runway/intelligence/atomic_export.py` | `write_text_atomically`, `os.fsync(handle.fileno())` before `_replace_with_retry` |
| | `tests/unit/test_atomic_export.py` | `test_export_fsyncs_file_before_replace_and_directory_after` |
| Fsync failure preserves destination and cleans temp | `src/runway/intelligence/atomic_export.py` | `write_text_atomically`, same inner `try/except` |
| | `tests/unit/test_atomic_export.py` | `test_export_fsync_failure_preserves_final_path_and_cleans_temporary` |
| Replace retries on Windows `PermissionError` only | `src/runway/intelligence/atomic_export.py` | `_replace_with_retry`, `except PermissionError`; `_REPLACE_ATTEMPTS = 5`, `_REPLACE_RETRY_BASE_DELAY_SECONDS = 0.05` |
| | `tests/unit/test_atomic_export.py` | `test_export_windows_replace_permission_error_retries_until_success`; `test_export_windows_replace_permission_error_is_raised_after_retries` |
| Non-`PermissionError` replace failure propagates immediately | `src/runway/intelligence/atomic_export.py` | `_replace_with_retry`, only `PermissionError` caught |
| | `tests/unit/test_atomic_export.py` | `test_export_replace_failure_allows_complete_retry` (uses `TimeoutError`) |
| Non-Windows replace has no retry | `src/runway/intelligence/atomic_export.py` | `_replace_with_retry`, `if sys.platform != "win32": os.replace(source, destination); return` |
| Directory sync is optional and off by default | `src/runway/intelligence/atomic_export.py` | `write_text_atomically`, `sync_directory: bool = False` |
| | `tests/unit/test_atomic_export.py` | `test_existing_exports_do_not_depend_on_directory_sync` |
| Directory sync failure leaves new content visible | `src/runway/intelligence/atomic_export.py` | `write_text_atomically`, `if sync_directory:` block after outer `try/except` |
| | `tests/unit/test_atomic_export.py` | `test_directory_sync_failure_reports_file_was_already_replaced` |
| Directory sync is no-op on Windows | `src/runway/intelligence/atomic_export.py` | `_fsync_directory`, `if sys.platform == "win32": return` |
| Cleanup failure preserves primary exception, adds note | `src/runway/intelligence/atomic_export.py` | `write_text_atomically`, outer `except BaseException`, `exc.add_note("Could not remove the temporary export file.")` |
| | `tests/unit/test_atomic_export.py` | `test_temp_cleanup_failure_keeps_the_original_write_error` |
| Post-replacement block is outside temp-cleanup try/except | `src/runway/intelligence/atomic_export.py` | `write_text_atomically`, `if sync_directory:` after `except BaseException` block |
| Concurrent reader never sees partial content | `tests/unit/test_atomic_export.py` | `test_concurrent_reader_never_sees_partial_export`; `test_concurrent_exports_never_leave_partial_or_temporary_output` |
| Callers use default `sync_directory=False` | `src/runway/evaluation/reports.py` | `write_json`, `write_markdown` (no `sync_directory` argument) |
| `write_holdout_marker` does not use atomic export | `src/runway/evaluation/reports.py` | `write_holdout_marker`, uses `path.write_text` directly |
| Holdout marker can leave partial content | `tests/unit/test_evaluation_report_writes.py` | `test_failed_holdout_marker_write_still_blocks_a_second_scoring_attempt` |

## Unverified assumptions

1. **`handle.close()` failure in the `else` branch (stage 6).** No test directly exercises a close failure after successful write/flush/fsync. The behavior (outer `except BaseException` unlinks temp file, destination unchanged, no close-failure note at this level) is inferred from the code structure in `src/runway/intelligence/atomic_export.py`.

2. **`tempfile.mkstemp` failure does not leave a temp file (stage 1).** `mkstemp` uses `O_CREAT|O_EXCL` and is designed to be atomic. If it raises, the temp file should not exist. This is not directly tested and is inferred from the `tempfile` module contract.

3. **`Path.unlink` and `os.close` only raise `OSError` subclasses.** The cleanup `except OSError` blocks would not catch a non-`OSError` exception, which would mask the primary exception. `Path.unlink` and `os.close` are documented to raise `OSError`, but this is not verified for all platforms or Python implementations.

4. **No production caller passes `sync_directory=True`.** Verified for `src/runway/evaluation/reports.py` (`write_json`, `write_markdown`). The `src/runway/intelligence/profile.py` file is truncated in the provided source; the assumption is based on test behavior in `tests/unit/test_profile_atomic_reports.py`, which does not pass `sync_directory=True`.

5. **`mkdir` failure (stage 0) propagates with no temp file.** The `mkdir` call is outside the outer `try/except`, so if it fails, no temp file exists and no cleanup runs. No test exercises `mkdir` failure directly.
