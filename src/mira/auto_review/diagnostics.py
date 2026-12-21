"""Bounded failure reasons for the automatic-review work protocol."""

import re

RELAY_FAILURE_STATES = frozenset(
    {
        "bad_request",
        "empty_response",
        "model_mismatch",
        "router_failed",
        "seat_exhausted",
        "timeout",
        "unauthorized",
        "workstation_outage",
    }
)
TRANSPORT_FAILURE_REASONS = frozenset(
    {"transport_timeout", "transport_connect", "transport_protocol", "transport_error"}
)
_HTTP_REASON = re.compile(r"http_[45][0-9]{2}(?::([a-z_]{1,24}))?")


def validated_failure_reason(value: object) -> str:
    """Keep only known transport categories and HTTP status/relay state pairs."""
    if not isinstance(value, str):
        return ""
    if value in TRANSPORT_FAILURE_REASONS:
        return value
    match = _HTTP_REASON.fullmatch(value)
    if match and (match[1] is None or match[1] in RELAY_FAILURE_STATES):
        return value
    return ""
