"""Send metrics to the Datadog Agent that already receives this process's traces.

Metrics follow the tracing switch (``MIRA_DATADOG_TRACING``): while it is off,
nothing is sent. The address is ``DD_DOGSTATSD_URL`` when set, else the host in
``DD_AGENT_HOST`` or ``DD_TRACE_AGENT_URL`` with ``DD_DOGSTATSD_PORT`` (8125).

Metrics travel as UDP datagrams, so a slow or missing Agent never delays the
caller. A failed send is dropped.
"""

from __future__ import annotations

import logging
import os
import re
import socket
from collections.abc import Iterable, Mapping
from urllib.parse import urlsplit

from mira.tracing import datadog

logger = logging.getLogger(__name__)

DEFAULT_PORT = 8125
# One Ethernet frame. The Agent drops a datagram cut by the network.
_MAX_DATAGRAM = 1400
_TAG_VALUE = re.compile(r"[^A-Za-z0-9_./\-]")

# (name, value, type, tags): type "c" is a counter, "d" a distribution.
Metric = tuple[str, int, str, Mapping[str, str]]


def _address() -> tuple[str, int] | None:
    raw = os.environ.get("DD_DOGSTATSD_URL", "").strip()
    try:
        if raw:
            parts = urlsplit(raw if "://" in raw else f"udp://{raw}")
            if parts.scheme != "udp" or not parts.hostname:
                return None
            return parts.hostname, parts.port or DEFAULT_PORT
        host = os.environ.get("DD_AGENT_HOST", "").strip()
        if not host:
            host = urlsplit(os.environ.get("DD_TRACE_AGENT_URL", "").strip()).hostname or ""
        port = int(os.environ.get("DD_DOGSTATSD_PORT", "").strip() or DEFAULT_PORT)
    except ValueError:
        return None
    return (host, port) if host else None


def _line(metric: Metric) -> str:
    name, value, kind, tags = metric
    shared = {
        "env": os.environ.get("DD_ENV", ""),
        "service": os.environ.get("DD_SERVICE", ""),
        "version": os.environ.get("DD_VERSION", ""),
    }
    pairs = [
        f"{key}:{_TAG_VALUE.sub('_', text)[:96]}"
        for key, text in {**shared, **tags}.items()
        if text
    ]
    # Plain digits: a short float format would round a count over a million.
    return f"{name}:{value}|{kind}" + (f"|#{','.join(pairs)}" if pairs else "")


def _datagrams(lines: Iterable[str]) -> list[bytes]:
    packets: list[bytes] = []
    for line in lines:
        data = line.encode()
        if packets and len(packets[-1]) + 1 + len(data) <= _MAX_DATAGRAM:
            packets[-1] += b"\n" + data
        else:
            packets.append(data)
    return packets


def send(metrics: Iterable[Metric]) -> bool:
    """Send ``metrics``. False when metrics are off or have no address. Never raises."""
    if not datadog.requested():
        return False
    address = _address()
    if address is None:
        return False
    try:
        info = socket.getaddrinfo(*address, type=socket.SOCK_DGRAM)[0]
        with socket.socket(info[0], socket.SOCK_DGRAM) as sock:
            sock.setblocking(False)
            for packet in _datagrams(_line(metric) for metric in metrics):
                sock.sendto(packet, info[4])
    except Exception:
        logger.debug("metrics not sent", exc_info=True)
        return False
    return True
