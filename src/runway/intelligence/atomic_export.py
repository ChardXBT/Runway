from __future__ import annotations

import os
import sys
import tempfile
import time
from pathlib import Path

_REPLACE_ATTEMPTS = 5
_REPLACE_RETRY_BASE_DELAY_SECONDS = 0.05


def _fsync_directory(path: Path) -> None:
    if sys.platform == "win32":
        return
    flags = os.O_RDONLY
    if hasattr(os, "O_DIRECTORY"):
        flags |= os.O_DIRECTORY
    descriptor = os.open(path, flags)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _replace_with_retry(source: Path, destination: Path) -> None:
    if sys.platform != "win32":
        os.replace(source, destination)
        return

    for attempt in range(_REPLACE_ATTEMPTS):
        try:
            os.replace(source, destination)
            return
        except PermissionError:
            if attempt == _REPLACE_ATTEMPTS - 1:
                raise
            time.sleep(_REPLACE_RETRY_BASE_DELAY_SECONDS * (2**attempt))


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
    _fsync_directory(destination.parent)
