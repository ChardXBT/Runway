from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from runway.intelligence.atomic_export import write_text_atomically


def write_json(path: Path, payload: object) -> Path:
    write_text_atomically(
        path,
        json.dumps(payload, indent=2, sort_keys=True, default=str) + "\n",
        temporary_prefix="runway-report-",
    )
    return path


def write_holdout_marker(path: Path, payload: object) -> Path:
    """Preserve marker visibility even if writing its audit details fails.

    Existing holdout gates use presence, not valid JSON, to reject another run.
    This preserves that publication behavior, not a cross-process claim.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, indent=2, sort_keys=True, default=str) + "\n",
        encoding="utf-8",
    )
    return path


def write_markdown(path: Path, title: str, payload: dict[str, Any]) -> Path:
    lines = [f"# {title}", ""]
    for key, value in payload.items():
        label = key.replace("_", " ").title()
        if isinstance(value, (dict, list)):
            lines.extend(
                [
                    f"## {label}",
                    "",
                    "```json",
                    json.dumps(value, indent=2, sort_keys=True, default=str),
                    "```",
                    "",
                ]
            )
        else:
            lines.extend([f"- **{label}:** {value}", ""])
    write_text_atomically(
        path,
        "\n".join(lines).rstrip() + "\n",
        temporary_prefix="runway-report-",
    )
    return path
