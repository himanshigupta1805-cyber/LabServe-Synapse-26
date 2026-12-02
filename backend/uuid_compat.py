"""Pure-Python UUIDv7 fallback for Windows environments blocking native extensions."""

from __future__ import annotations

import importlib
import secrets
import sys
import time
import types
from uuid import UUID


def _uuid7(timestamp: int | None = None, nanos: int | None = None) -> UUID:
    """Create an RFC 9562 UUIDv7 using the standard library and secure randomness."""
    now_ns = time.time_ns() if timestamp is None else timestamp * 1_000_000_000 + (nanos or 0)
    timestamp_ms = (now_ns // 1_000_000) & ((1 << 48) - 1)
    random_bits = secrets.randbits(74)
    random_a = random_bits >> 62
    random_b = random_bits & ((1 << 62) - 1)
    value = (timestamp_ms << 80) | (0x7 << 76) | (random_a << 64) | (0b10 << 62) | random_b
    return UUID(int=value)


def install_uuid_fallback_if_native_extension_is_blocked() -> None:
    """Provide only LangChain Core's UUIDv7 entry point when its compiled module is blocked."""
    try:
        importlib.import_module("uuid_utils.compat")
        return
    except (ImportError, OSError):
        sys.modules.pop("uuid_utils.compat", None)
        sys.modules.pop("uuid_utils", None)

    package = types.ModuleType("uuid_utils")
    package.__path__ = []
    compatibility = types.ModuleType("uuid_utils.compat")
    compatibility.uuid7 = _uuid7
    package.compat = compatibility
    sys.modules["uuid_utils"] = package
    sys.modules["uuid_utils.compat"] = compatibility
