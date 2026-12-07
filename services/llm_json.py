"""Read the JSON object a model was asked to return."""
from __future__ import annotations

import json
from typing import Any, Dict, Optional


def parse_json_object(content: str) -> Optional[Dict[str, Any]]:
    """The first ``{...}`` object in ``content``, or None.

    Tolerates ```json fences and prose before or after the object, which
    models add despite being told not to.
    """
    if not content:
        return None
    text = content.strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:]
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        value = json.loads(text[start : end + 1])
    except Exception:
        return None
    return value if isinstance(value, dict) else None
