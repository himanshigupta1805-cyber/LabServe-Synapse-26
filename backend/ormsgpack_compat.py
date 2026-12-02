"""Keep LangGraph importable when Windows blocks ormsgpack's native extension."""

from __future__ import annotations

import importlib
import sys
import types


def install_ormsgpack_placeholder_if_native_extension_is_blocked() -> None:
    """Supply import-time symbols; LabServe uses its own safe JSON checkpoint serializer."""
    try:
        importlib.import_module("ormsgpack")
        return
    except (ImportError, OSError):
        sys.modules.pop("ormsgpack", None)

    module = types.ModuleType("ormsgpack")
    module.OPT_NON_STR_KEYS = 1
    module.OPT_PASSTHROUGH_DATACLASS = 2
    module.OPT_PASSTHROUGH_DATETIME = 4
    module.OPT_PASSTHROUGH_ENUM = 8
    module.OPT_PASSTHROUGH_UUID = 16
    module.OPT_REPLACE_SURROGATES = 32
    module.MsgpackEncodeError = type("MsgpackEncodeError", (ValueError,), {})

    def native_codec_unavailable(*args: object, **kwargs: object) -> None:
        raise RuntimeError("The blocked ormsgpack codec is not used by LabServe checkpoints.")

    module.packb = native_codec_unavailable
    module.unpackb = native_codec_unavailable
    module.Ext = type("Ext", (), {})
    sys.modules["ormsgpack"] = module
