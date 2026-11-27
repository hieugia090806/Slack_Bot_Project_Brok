"""Deprecated compatibility shim for permission helpers."""
from __future__ import annotations

import warnings

from src.permissions import check_access, get_allowed_spaces

warnings.warn(
    "src.policy is deprecated; import src.permissions",
    DeprecationWarning,
    stacklevel=2,
)

__all__ = ["get_allowed_spaces", "check_access"]
