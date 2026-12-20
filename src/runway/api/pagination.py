"""Shared validation for integer values bound into SQLite queries."""

from __future__ import annotations

from typing import Annotated, TypeAlias

from fastapi import Query

SQLITE_INT64_MAX = 2**63 - 1

SQLiteNonNegativeInt64Query: TypeAlias = Annotated[int, Query(ge=0, le=SQLITE_INT64_MAX)]
