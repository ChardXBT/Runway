from __future__ import annotations

import json


def metadata_dict(raw: str | None) -> dict[str, object]:
    try:
        value = json.loads(raw or "{}")
    except (TypeError, json.JSONDecodeError):
        return {}
    if not isinstance(value, dict):
        return {}
    return {str(key): item for key, item in value.items()}
