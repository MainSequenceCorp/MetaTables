"""The one spelling of a coordinate value as an update-statistics key.

Update statistics are JSON, so their coordinate keys are strings. The API keys the
progress it reads from a table's rows, the client keys the progress it computes from a
frame, and a lookup keys the value it is given: all three spell a value with this
function, so each finds what the others stored (MetaTables #140). A key is the value's
JSON form: ``true``, ``null``, ``7``, a UUID's canonical text, a date in ISO 8601 and a
timestamp in UTC, ISO 8601 with ``Z``. A naive timestamp is read as UTC.
"""

from __future__ import annotations

import datetime
import json
from typing import Any

import numpy as np


def statistics_key(value: Any) -> str:
    """Spell ``value``, a coordinate's value in one dimension, as a statistics key."""
    if isinstance(value, str):
        return value
    if isinstance(value, np.generic):
        value = value.item()
    if isinstance(value, datetime.datetime):
        moment = (
            value.replace(tzinfo=datetime.UTC)
            if value.tzinfo is None
            else value.astimezone(datetime.UTC)
        )
        return moment.isoformat().replace("+00:00", "Z")
    if isinstance(value, datetime.date):
        return value.isoformat()
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float):
        try:
            return json.dumps(value, allow_nan=False)
        except (TypeError, ValueError):
            return str(value)
    return str(value)
