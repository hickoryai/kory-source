"""What a person approves when older decisions of theirs become Personal, or come back.

The registry works these texts out itself, from the exact set of changes, so that an
approval of anything else approves nothing (``Registry.backfill_scope``).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from typing import Any

_BOUND = ("decision_id", "revision", "words", "shown", "owner", "scope_before")


def sha(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def digest(candidates: Iterable[dict]) -> str:
    """Names one exact set of changes. It stays the same after they are applied."""
    return sha(sorted([str(row[key]) for key in _BOUND] for row in candidates))


def apply_text(run: str) -> str:
    """What the owner of the candidates with the digest ``run`` records to approve them."""
    return f"Approve scope backfill {run}"


def undo_text(run: str) -> str:
    return f"Approve scope backfill undo {run}"
