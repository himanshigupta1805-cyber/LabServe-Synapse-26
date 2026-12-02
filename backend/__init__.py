"""LabServe backend package."""

# Some managed Windows machines block the UUID dependency's compiled extension.
from backend.uuid_compat import install_uuid_fallback_if_native_extension_is_blocked
from backend.ormsgpack_compat import install_ormsgpack_placeholder_if_native_extension_is_blocked

install_uuid_fallback_if_native_extension_is_blocked()
install_ormsgpack_placeholder_if_native_extension_is_blocked()
