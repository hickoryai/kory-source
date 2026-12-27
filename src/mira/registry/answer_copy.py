"""Copy and measure a large tool answer without holding up other threads.

``json.dumps`` and ``json.loads`` hold the interpreter lock for one whole call,
also on a worker thread. Over an answer of 200 MB that stopped every request on
the server for seconds. The functions here handle an answer in small pieces, so
other threads run in between.

Most of such an answer is one source's rows repeated for each decision that
cites the source. :class:`SharedRow` marks a row that many places hold as one
object. Each function here handles it once.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from itertools import islice
from typing import Any

_PLAIN = (str, int, float, bool, type(None))
# Members measured between two looks at the deadline.
_CHUNK = 256


class SharedRow(dict):
    """A row that many places in one answer hold as the same object.

    Only for facts about a source (who wrote it, which revision). It must have no
    field that ``wording.Redactor`` changes, as a reader's view is worked out once.
    """


def json_copy(value: Any, _shared: dict[int, SharedRow] | None = None) -> Any:
    """``json.loads(json.dumps(value, default=str))`` in small pieces.

    A :class:`SharedRow` stays one object in the copy.
    """
    if type(value) in _PLAIN:
        return value
    shared = {} if _shared is None else _shared
    if isinstance(value, dict):
        if isinstance(value, SharedRow):
            if id(value) not in shared:
                shared[id(value)] = SharedRow(_copy_dict(value, shared))
            return shared[id(value)]
        return _copy_dict(value, shared)
    if isinstance(value, list | tuple):
        return [json_copy(item, shared) for item in value]
    return json.loads(json.dumps(value, default=str))


def _copy_dict(value: dict, shared: dict[int, SharedRow]) -> dict:
    return {
        key if type(key) is str else next(iter(json.loads(json.dumps({key: 0})))): json_copy(
            item, shared
        )
        for key, item in value.items()
    }


def json_sizes(
    value: Any,
    check: Callable[[], None] = lambda: None,
    _shared: dict[int, tuple[int, int]] | None = None,
) -> tuple[int, int]:
    """The bytes of ``value`` as compact JSON, and as that JSON inside a JSON string.

    A tool reply holds its answer both ways: ``structuredContent`` is UTF-8 JSON
    and ``content[0].text`` is ASCII JSON as a string. ``check`` runs before each
    piece and stops the work by raising.
    """
    check()
    if not isinstance(value, dict | list | tuple):
        return _piece(value)
    shared = {} if _shared is None else _shared
    if isinstance(value, SharedRow) and id(value) in shared:
        return shared[id(value)]
    body = text = 2 + max(0, len(value) - 1)  # The brackets and the commas.
    for count, chunk in enumerate(_chunks(value)):
        if count:
            check()
        items = chunk.values() if isinstance(chunk, dict) else chunk
        if all(type(item) in _PLAIN for item in items):
            chunk_body, chunk_text = _piece(chunk)
            extra = 2 + len(chunk) - 1  # Its own brackets and commas, counted above.
            body += chunk_body - extra
            text += chunk_text - extra
            continue
        for item in items:
            item_body, item_text = json_sizes(item, check, shared)
            body += item_body
            text += item_text
        if isinstance(chunk, dict):
            for key in chunk:
                key_body, key_text = _piece({key: 0})
                body += key_body - 3  # Without the braces and the zero.
                text += key_text - 3
    if isinstance(value, SharedRow):
        shared[id(value)] = (body, text)
    return body, text


def _chunks(value: dict | list | tuple) -> Iterator[dict | list]:
    """``value`` in parts of the same kind, of at most ``_CHUNK`` members."""
    if isinstance(value, dict):
        pairs = iter(value.items())
        while part := dict(islice(pairs, _CHUNK)):
            yield part
    else:
        for start in range(0, len(value), _CHUNK):
            yield list(value[start : start + _CHUNK])


def _piece(value: Any) -> tuple[int, int]:
    text = json.dumps(value, default=str, separators=(",", ":"))
    body = len(text)
    if "\\u" in text:
        raw = json.dumps(value, default=str, separators=(",", ":"), ensure_ascii=False)
        body = len(raw.encode("utf-8", "surrogatepass"))
    return body, len(text) + text.count('"') + text.count("\\")
