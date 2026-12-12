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


def write_text_atomically(
    destination: Path,
    content: str,
    *,
    temporary_prefix: str,
    sync_directory: bool = False,
) -> None:
    """Replace a file atomically and optionally sync its parent where supported.

    A parent sync error does not undo a completed replacement.
    """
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
        except BaseException as exc:
            try:
                os.close(descriptor)
            except OSError:
                exc.add_note("Could not close the temporary export descriptor.")
            raise
        try:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        except BaseException as exc:
            try:
                handle.close()
            except OSError:
                exc.add_note("Could not close the temporary export file.")
            raise
        else:
            handle.close()
        _replace_with_retry(temporary, destination)
    except BaseException as exc:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            exc.add_note("Could not remove the temporary export file.")
        raise
    if sync_directory:
        try:
            _fsync_directory(destination.parent)
        except OSError as exc:
            exc.add_note("The export was replaced; directory durability could not be confirmed.")
            raise
