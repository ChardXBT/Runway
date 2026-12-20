from __future__ import annotations

from typing import Annotated

from pydantic import Field

SQLITE_INT64_MAX = 9223372036854775807

DatabaseId = Annotated[int, Field(ge=1, le=SQLITE_INT64_MAX)]


def validate_database_id(value: int, *, name: str) -> int:
    if not 1 <= value <= SQLITE_INT64_MAX:
        raise ValueError(
            f"{name} must be a positive integer within SQLite's signed 64-bit integer range"
        )
    return value
