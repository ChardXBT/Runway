from __future__ import annotations

import os
import tempfile
import time
from pathlib import Path

_REPLACE_ATTEMPTS = 5
_REPLACE_BACKOFF_SECONDS = 0.05


def write_text_atomically(destination: Path, content: str, *, temporary_prefix: str) -> None:
    """Write text through a sibling temporary file and atomically rename it."""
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


def _replace_with_retry(source: Path, destination: Path) -> None:
    """Rename over the target, retrying transient ``PermissionError`` reader locks.

    On Windows ``os.replace`` can fail with ``PermissionError`` while another
    process still holds the destination open for reading; a short backoff lets
    the reader finish before the final attempt raises.
    """
    for attempt in range(_REPLACE_ATTEMPTS):
        try:
            os.replace(source, destination)
            return
        except PermissionError:
            if attempt + 1 == _REPLACE_ATTEMPTS:
                raise
            time.sleep(_REPLACE_BACKOFF_SECONDS * (attempt + 1))
