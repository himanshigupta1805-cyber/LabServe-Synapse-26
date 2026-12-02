"""Restricted JSON serialization for local LangGraph checkpoints."""

from __future__ import annotations

import base64
import json
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID


_FORMAT = "labserve-json-v1"
_TAG = "$labserve"


def _pack(value: Any) -> Any:
    """Convert supported checkpoint values into explicit JSON-safe structures."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, dict):
        return {
            _TAG: "mapping",
            "items": [[_pack(key), _pack(item)] for key, item in value.items()],
        }
    if isinstance(value, list):
        return [_pack(item) for item in value]
    if isinstance(value, tuple):
        return {_TAG: "tuple", "items": [_pack(item) for item in value]}
    if isinstance(value, bytes):
        return {_TAG: "bytes", "value": base64.b64encode(value).decode("ascii")}
    if isinstance(value, UUID):
        return {_TAG: "uuid", "value": str(value)}
    if isinstance(value, datetime):
        return {_TAG: "datetime", "value": value.isoformat()}
    if isinstance(value, date):
        return {_TAG: "date", "value": value.isoformat()}
    if isinstance(value, time):
        return {_TAG: "time", "value": value.isoformat()}
    if isinstance(value, timedelta):
        return {
            _TAG: "timedelta",
            "value": [value.days, value.seconds, value.microseconds],
        }
    if isinstance(value, Path):
        return {_TAG: "path", "value": str(value)}
    if _is_interrupt(value):
        return {
            _TAG: "interrupt",
            "value": _pack(value.value),
            "id": value.id,
            "response_schema": _pack(value.response_schema),
        }
    raise TypeError(f"Unsupported checkpoint value: {type(value).__module__}.{type(value).__qualname__}")


def _is_interrupt(value: Any) -> bool:
    """Recognize only LangGraph's interrupt value, which is used for approvals."""
    return type(value).__module__ == "langgraph.types" and type(value).__name__ == "Interrupt"


def _unpack(value: Any) -> Any:
    """Restore JSON-safe values and only the known LangGraph interrupt type."""
    if isinstance(value, list):
        return [_unpack(item) for item in value]
    if not isinstance(value, dict):
        return value
    kind = value.get(_TAG)
    if kind == "mapping":
        return {_unpack(key): _unpack(item) for key, item in value["items"]}
    if kind == "tuple":
        return tuple(_unpack(item) for item in value["items"])
    if kind == "bytes":
        return base64.b64decode(value["value"], validate=True)
    if kind == "uuid":
        return UUID(value["value"])
    if kind == "datetime":
        return datetime.fromisoformat(value["value"])
    if kind == "date":
        return date.fromisoformat(value["value"])
    if kind == "time":
        return time.fromisoformat(value["value"])
    if kind == "timedelta":
        return timedelta(
            days=value["value"][0],
            seconds=value["value"][1],
            microseconds=value["value"][2],
        )
    if kind == "path":
        return Path(value["value"])
    if kind == "interrupt":
        from langgraph.types import Interrupt

        return Interrupt(
            value=_unpack(value["value"]),
            id=value["id"],
            response_schema=_unpack(value["response_schema"]),
        )
    return {key: _unpack(item) for key, item in value.items()}


class CheckpointJSONSerializer:
    """Implement LangGraph's typed serializer contract with a safe JSON payload."""

    def dumps_typed(self, obj: Any) -> tuple[str, bytes]:
        serialized = json.dumps(
            _pack(obj),
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        )
        return _FORMAT, serialized.encode("utf-8")

    def loads_typed(self, data: tuple[str, bytes]) -> Any:
        format_name, encoded = data
        if format_name != _FORMAT:
            raise ValueError(f"Unsupported checkpoint format: {format_name}")
        return _unpack(json.loads(encoded.decode("utf-8")))
