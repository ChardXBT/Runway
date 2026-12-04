from __future__ import annotations

import os
import tempfile
import time
from pathlib import Path

_REPLACE_MAX_ATTEMPTS = 8
_REPLACE_INITIAL_BACKOFF_SECONDS = 0.01
_REPLACE_MAX_BACKOFF_SECONDS = 0.25


def _replace_with_retry(temporary: Path, destination: Path) -> None:
    for attempt in range(1, _REPLACE_MAX_ATTEMPTS + 1):
        try:
            os.replace(temporary, destination)
            return
        except PermissionError:
            if attempt >= _REPLACE_MAX_ATTEMPTS:
                raise
            backoff = min(
                _REPLACE_INITIAL_BACKOFF_SECONDS * (2 ** (attempt - 1)),
                _REPLACE_MAX_BACKOFF_SECONDS,
            )
            time.sleep(backoff)


def write_text_atomically(destination: Path, content: str, *, temporary_prefix: str) -> None:
    """Write text through a flushed, fsynced sibling temporary file and rename it."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        dir=destination.parent,
        prefix=temporary_prefix,
        suffix=".tmp",
    )
    temporary = Path(temporary_name)
    try:
        try:
            handle = os.fdopen(descriptor, "w", encoding="utf-8")
        except BaseException:
            os.close(descriptor)
            raise
        with handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        _replace_with_retry(temporary, destination)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
