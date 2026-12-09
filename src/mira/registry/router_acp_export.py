"""Deprecated alias of :mod:`mira.registry.kory_export`."""

from __future__ import annotations

import sys

from mira.legacy_names import warn_deprecated
from mira.registry import kory_export

warn_deprecated("mira.registry.router_acp_export", "mira.registry.kory_export")
sys.modules[__name__] = kory_export
