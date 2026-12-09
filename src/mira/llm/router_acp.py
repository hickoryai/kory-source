"""Deprecated alias of :mod:`mira.llm.kory`.

``import mira.llm.router_acp`` returns the same module object as
``mira.llm.kory``, so patches and context variables are shared.
"""

from __future__ import annotations

import sys

from mira.legacy_names import warn_deprecated
from mira.llm import kory

warn_deprecated("mira.llm.router_acp", "mira.llm.kory")
sys.modules[__name__] = kory
