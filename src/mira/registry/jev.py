"""Optional TypeSafe screening. Only local code maps scores back to records."""

from __future__ import annotations

import os
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx

POOL_SIZE = 24
THRESHOLD = 0.5
SEARCH = "Does this decision govern or directly apply to the request, even if phrased differently?"
CONFLICT = "Could the proposed change contradict, narrow or reverse this decision?"
_workers = ThreadPoolExecutor(max_workers=4, thread_name_prefix="jev")
_slots = threading.BoundedSemaphore(4)


def _path() -> Path:
    return Path(os.environ.get("MIRA_INDEX_DIR", "/data/indexes")) / ".jev-key"


def key() -> str:
    try:
        return _path().read_text(encoding="ascii").strip()
    except (OSError, UnicodeError):
        return ""


def save(value: str) -> None:
    """Atomic rotation on the private runtime volume. Disable removes the key."""
    path = _path()
    if not value:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        try:
            tmp.write(value.encode("ascii"))
            tmp.close()
            os.replace(tmp.name, path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)


def request_scores(
    token: str, state: str, instruction: str, texts: list[str], timeout: float
) -> list[float]:
    questions = {
        f"d{i}": {"type": "noul", "instructions": {"question": instruction, "decision": text}}
        for i, text in enumerate(texts)
    }
    response = httpx.post(
        "https://api.typesafe.ai/v1/systemone",
        headers={"Authorization": f"Bearer {token}"},
        json={"model": "jev-latest", "state": state[:2000], "questions": questions},
        timeout=timeout,
    )
    response.raise_for_status()
    answers = response.json()["answers"]
    scores = []
    for name in questions:
        answer = answers[name]
        score = answer["noul"]
        if answer["type"] != "noul" or type(score) not in (int, float) or not 0 <= score <= 1:
            raise ValueError("Invalid Jev score")
        scores.append(float(score))
    return scores


def excerpt(row: dict) -> str:
    return "\n".join(str(row.get(k) or "") for k in ("title", "summary", "body"))[:1000]


def rank(token: str, state: str, instruction: str, public: list[dict], budget: float) -> list[str]:
    """Fail back as a unit. Bound wall time even if a socket keeps trickling data."""
    if not public or budget <= 0 or not _slots.acquire(blocking=False):
        return []
    try:
        future = _workers.submit(
            request_scores, token, state, instruction, [excerpt(r) for r in public], budget
        )
    except RuntimeError:
        _slots.release()
        return []
    future.add_done_callback(lambda _: _slots.release())
    try:
        scores = future.result(timeout=budget)
    except (TimeoutError, httpx.HTTPError, ValueError, LookupError, TypeError):
        return []
    return [
        public[i]["id"]
        for i in sorted(range(len(scores)), key=scores.__getitem__, reverse=True)
        if scores[i] >= THRESHOLD
    ]
