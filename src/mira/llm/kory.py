"""LLM provider that sends one prompt to a kory seat through the relay.

Public interface for later callers (indexing relink, reviews, the benchmark):

* ``KoryProvider`` implements ``LLMProviderProtocol``.
* ``complete``, ``complete_with_tools``, ``review``, and ``walkthrough``
  return a string.
* ``complete_agentic`` is a JSON tool-call adapter. Each step is
  one ordinary completion: the prompt carries the tool schemas and the whole
  call/result history. The seat answers with a batch of lookups,
  ``{"calls": [{"tool": name, "arguments": {...}}, ...]}``, or with its
  submission, ``{"tool": "submit_...", "arguments": {...}}``, alone. The
  provider checks each name and its arguments against the supplied schemas and
  returns an OpenAI-shaped assistant message with one tool call per valid
  lookup (or the submission). Invalid batch entries are not run; the message
  content names them, so the seat sees why in the next step. A reply with
  nothing usable returns no tool calls, so the engine falls back to one forced
  review. A decision pass (``submit_decisions`` is offered) has no such
  fallback: its unusable reply also returns ``rejected``, the text to send as
  the next message, and keeps the session open for it. Its prompts give the
  tools and the answer format before the messages as well as after them,
  because a seat may show the model only the ends of a long request.
  The seat never runs the tools: Mira's own executor answers ``read_file`` and ``grep_repo``.
* ``kory_conversations`` (off by default) keeps one relay session per
  agentic transcript: the first step sends the whole prompt with a fresh
  ``conversation_id``, and each later step of the same transcript sends only
  the messages added since. Other calls stay one-shot. A session is closed
  (``{conversation_id, close: true}``) when the transcript submits, gives an
  unusable reply (except in a decision pass), or its loop ends, and by
  ``close_conversations`` at the end of a review. A kept turn is never resent: the relay closes a session whose
  prompt failed and would reopen the id empty. A seat-busy or outage failure
  reopens once with the whole transcript; any other failure raises. A session
  idle longer than ``kory_conversation_idle_seconds`` is not reused.
  Every reply on a conversation must carry ``conversation: {id, opened}``:
  ``opened: true`` on the first turn and ``false`` after. A later turn that
  comes back ``opened: true`` (or without the field) ran without the
  transcript: it is discarded and logged as ``lost_context`` with
  ``session: "reopened_lost"``.
  A transcript gets one kept reopen in total, whatever ended its session: the
  whole transcript once under a fresh id, then only new messages again. If the
  reopened session is lost too, that step and every later one run as one-shot
  calls carrying the whole transcript, logged with
  ``session: "unkept_after_loss"``. The relay keeps a bounded number of
  sessions and drops the oldest idle one to open another, so reopening after
  every loss would let live reviews push each other out without end. An idle
  pause neither uses that reopen nor gives it back: once it is used, a session
  lost after the pause also goes on as one-shot calls. A second seat-busy or
  outage failure on kept turns raises, unless an idle pause came between.
  ``probe_conversations`` checks the relay supports it without using a seat.
* ``supports_tool_calling`` (native tool calling) and ``supports_temperature``
  are false. Ensemble sampling stays off.
* A model pin is a router candidate id (``grok/grok-4.6``). ``auto``,
  ``default``, ``router-default``, and ``kory-default`` (or the deprecated
  ``router-acp-default``) are unpinned.
  A pin that does not run raises ``kory_model_mismatch``. The provider
  never substitutes another model.
* The default transport is HTTP ``POST {kory_url}/api/agent/llm-complete``.
  Only a direct ``KoryProvider(config)`` uses it (the benchmark harness
  and its tests). The relay owns the kory router and its credentials. This
  module does not launch a provider binary and does not read session files.
* For that HTTP path, set ``kory_url``, ``kory_token``, and
  ``kory_session`` in config. Environment variables
  ``MIRA_KORY_URL``, ``MIRA_KORY_TOKEN``, and
  ``MIRA_KORY_SESSION`` apply only when the matching config field is
  unset. ``KORY_CODE_SESSION_ID`` is not read.
* ``relay=False`` sends only ``{"body", "timeout"}`` to the injected
  transport and never reads the relay URL, token, or session. The review API
  uses it to hand each call to the requester that submitted the job.
  Kory Source stores no relay for reviews.
* ``create_llm`` does not build this provider. It returns
  ``UnconfiguredSeatProvider``, which fails every completion with
  ``seat_provider_unconfigured``. Webhook reviews and indexing call
  ``refuse_unrequested_seat`` first so they fail before any GitHub write.
* ``job_llm`` is a context variable holding the running review job's
  requester-backed provider. The registry judge uses it during a job.
* ``attribution_key`` is a context variable the benchmark sets around one PR.
  ``call_log`` keeps the latest 256 logical completions (review and judge).
* ``call_observer`` is a context variable holding a callback. The review API
  sets it around one job so each job sees only its own completions, however
  many jobs share ``call_log``. A reply the provider cannot parse is reported
  as a ``bad_response`` entry after the ``ok`` transport entry.
  Every transport entry (``ok`` or a failure state) carries ``wall_s``:
  seconds from the first attempt to the outcome, retries included.
* ``saved_answers`` is a context variable holding the answers an earlier run of
  the same review request saved. A call whose model and full text match one takes
  it instead of asking. For an agentic step the full text is the whole
  transcript, whatever part of it a kept session would be sent. The call is
  logged as ``ok`` with ``attempts: 0`` and ``session: "saved_answer"``, and adds
  no usage. An answer is offered for a later run only after it passed every check
  and could be parsed. A call that a worker was still answering when the earlier
  run stopped is taken over: the first attempt names it (``take_over``) and the
  transport waits for that call. Its answer goes through every check of a new one.
* A final structured answer (``complete_with_tools``, ``review``,
  ``walkthrough``, and an agentic ``submit_*`` call) is the JSON object that
  ends the reply, bare or in a closing json fence, and it must carry the
  submission schema's required fields with the declared types. Text before
  it is narration from the same turn (the relay returns every message of the
  turn). A reply with no closing object (a plan), with text after the object
  (the seat had not finished), or whose object is not a submission is
  ``bad_response``. Such a reply
  gets ``repair_turns`` (one) more completion that quotes the rejected reply
  and asks for the final JSON. An automatic gate review that still has no
  answer moves to the next configured route with the original review prompt,
  and that route gets the same resubmission. Retry entries carry
  ``"turn": "repair"``. Exhaustion raises so the caller sees the failure.

Every logical call goes through the runtime-configured tracing adapter.
An unset ``LLM_OTLP_ENDPOINT``, a missing tracer, or a failed exporter raises
``kory_tracing_unavailable``. ``MIRA_KORY_ALLOW_UNTRACED=1`` is the
only untraced opt-out. Tests inject ``tracer`` and ``transport``.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import math
import os
import time
import uuid
from collections import deque
from collections.abc import Awaitable, Callable, Iterable
from contextvars import ContextVar
from dataclasses import dataclass
from functools import partial
from typing import Any, ClassVar
from urllib.parse import urlparse

import httpx

from mira.config import LLMConfig, _is_local_host
from mira.exceptions import (
    LLMError,
    NonRetriableLLMError,
    ResponseParseError,
    ReviewOutputExhausted,
    ReviewTurnTimeout,
    SendBudgetExceeded,
)
from mira.legacy_names import env as kory_env
from mira.legacy_names import is_kory_provider
from mira.llm.kory_model import ModelResolution, stable_selector, verified_resolution
from mira.llm.stable_model import unsupported_default
from mira.off_loop import finish
from mira.tracing.review_usage import note_resend

logger = logging.getLogger(__name__)

# ``router-acp-default`` is the deprecated spelling of ``kory-default``.
UNPINNED_MODELS = frozenset(
    {"", "auto", "default", "router-default", "kory-default", "router-acp-default"}
)
RETRYABLE_STATES = frozenset({"seat_exhausted", "workstation_outage"})
_CALL_LOG_LIMIT = 256
_STATE_CODE = {
    "seat_exhausted": "kory_seat_exhausted",
    "workstation_outage": "kory_workstation_outage",
    "model_mismatch": "kory_model_mismatch",
    "empty_response": "kory_empty_response",
    "timeout": "kory_timeout",
    "completed_timeout": "kory_timeout",
    "bad_response": "kory_bad_response",
    "lost_context": "kory_lost_context",
    "prompt_too_large": "kory_prompt_too_large",
}
_STATUS_KIND = {
    429: "seat_exhausted",
    503: "workstation_outage",
    409: "model_mismatch",
    504: "timeout",
    502: "router_failed",
}

attribution_key: ContextVar[str] = ContextVar("mira_kory_attribution", default="")
call_observer: ContextVar[Callable[[dict[str, Any]], None] | None] = ContextVar(
    "mira_kory_call_observer", default=None
)
job_llm: ContextVar[Any] = ContextVar("mira_kory_job_llm", default=None)
# A review job sets this to one stripped skill line. Completions prepend it.
# Close requests do not. The router removes the line before the model reads it.
review_skill_line: ContextVar[str | None] = ContextVar("mira_review_skill_line", default=None)
review_recovery_route: ContextVar[Callable[[tuple[str, ...]], str | None] | None] = ContextVar(
    "mira_review_recovery_route", default=None
)
_turn: ContextVar[str] = ContextVar("mira_kory_turn", default="")
_INVALID_OUTPUT_CODES = frozenset({"kory_empty_response", "kory_bad_response"})
_REJECTED_QUOTE_CHARS = 1_500
_DECISION_SUBMIT = "submit_decisions"
_tracing_ready = False
_monotonic = time.monotonic  # tests replace it
# The session (id, "new" | "kept" | "retry" | "unkept") for the completion.
# A timeout retry opens a fresh session and sends the complete transcript once.
# "unkept" is a transcript that also lost its reopened session: its id is not sent.
_conversation: ContextVar[tuple[str, str] | None] = ContextVar(
    "mira_kory_conversation", default=None
)
# Session id prefixes of a transcript that used its one kept reopen.
_REOPENED = "mira-reopened-"  # ``_Conversation.reopened``
_REOPEN_USED = "mira-reopen-used-"  # ``_Conversation.reopen_used``
# A kept turn that failed with one of these reopens once, with the full transcript.
# A lost context after that continues without a kept session.
_REOPEN_CODES = frozenset(
    {
        _STATE_CODE["seat_exhausted"],
        _STATE_CODE["workstation_outage"],
        _STATE_CODE["lost_context"],
    }
)
_CLOSE_TIMEOUT_SECONDS = 30


class SendBudget:
    """The most text one transcript may send to a model, resends included.

    The limit is twice the first prompt plus ``extra`` bytes, so one resend after
    a lost session fits. A call over it is refused before it is sent.
    """

    def __init__(self, extra: int) -> None:
        self.extra = extra
        self.limit = 0  # set by the first call
        self.sent = 0

    @property
    def left(self) -> int:
        return self.limit - self.sent

    def start(self, prompt: str) -> int:
        """Set the limit if ``prompt`` is the first one. Returns its size."""
        size = len(prompt.encode("utf-8", "surrogatepass"))
        if not self.limit:
            self.limit = 2 * size + self.extra
        return size

    def charge(self, prompt: str) -> None:
        size = self.start(prompt)
        if size > self.left:
            raise SendBudgetExceeded(
                f"{size} bytes to send, {self.left} left of {self.limit} allowed"
            )
        self.sent += size


# The budget of the calls made in this context. None is no limit.
send_budget: ContextVar[SendBudget | None] = ContextVar("mira_send_budget", default=None)


@dataclass(frozen=True)
class SavedAnswer:
    """One usable answer of an earlier run, under the key of its question."""

    key: str
    text: str
    actual_model: str


@dataclass(frozen=True)
class OpenCall:
    """One call of an earlier run whose answer no run has used.

    Its key also covers the routing line, because its model is not known yet.
    """

    key: str
    work_id: str
    conversation_id: str
    later_turn: bool  # its conversation already had an answered turn
    closed: bool = False  # a worker was given a close of its session


class SavedAnswers:
    """What earlier runs of one review request already asked.

    ``keep`` stores the key of an accepted answer: (work id, key). ``mark`` stores
    the question a later run can take a call over for: (work id, open key or "").
    ``excluded``
    says whether the review may not use a model now. ``open_calls`` can be taken
    over. ``lost`` holds the keys of calls that nobody answers any more.
    """

    def __init__(
        self,
        answers: Iterable[SavedAnswer] = (),
        *,
        keep: Callable[[str, str], None],
        mark: Callable[[str, str], None],
        excluded: Callable[[str], bool],
        open_calls: Iterable[OpenCall] = (),
        lost: Iterable[str] = (),
    ) -> None:
        self._answers: dict[str, list[SavedAnswer]] = {}
        for answer in answers:
            self._answers.setdefault(answer.key, []).append(answer)
        self._open: dict[str, list[OpenCall]] = {}
        for call in open_calls:
            self._open.setdefault(call.key, []).append(call)
        self._lost = list(lost)
        self._keep = keep
        self._mark = mark
        self._excluded = excluded
        self._resumed: set[int] = set()
        self.reused = 0
        self.asked = 0
        self.taken_over = 0
        self.asked_again = 0

    def take(self, key: str) -> SavedAnswer | None:
        """The oldest usable answer to this question. Each is given once."""
        if beside_review.get():
            return None
        waiting = self._answers.get(key, [])
        for index, answer in enumerate(waiting):
            if not self._excluded(answer.actual_model):
                self.reused += 1
                return waiting.pop(index)
        return None

    def take_over(self, key: str) -> OpenCall | None:
        """The oldest open call with this question. None means that it is asked now."""
        if waiting := self._open.get(key):
            self.taken_over += 1
            return waiting.pop(0)
        self.asked += 1
        if key in self._lost:
            self._lost.remove(key)
            self.asked_again += 1
        return None

    def unclaimed(self) -> list[OpenCall]:
        """The open calls whose question this run did not ask."""
        return [call for calls in self._open.values() for call in calls]

    async def close(self, work_id: str, open_key: str = "") -> None:
        """No later run takes this call over: its answer was used or rejected.

        ``open_key`` opens the call again when the run stops during the write,
        because the answer then never reached the review.
        """
        try:
            await finish(self._mark, work_id, "")
        except asyncio.CancelledError:
            if open_key:
                with contextlib.suppress(Exception):
                    await finish(self._mark, work_id, open_key)
            raise
        except Exception:
            logger.warning("call left open for a later run work=%s", work_id, exc_info=True)

    async def keep(self, work_id: str, key: str, open_key: str) -> None:
        """Offer an accepted answer to a later run. A failed write only loses that."""
        if beside_review.get():
            await self.close(work_id, open_key)
            return
        try:
            await asyncio.to_thread(self._keep, work_id, key)
        except Exception:
            logger.warning("answer not kept for a later run work=%s", work_id, exc_info=True)

    def note_step(self, messages: list, reused: bool) -> None:
        """Remember whether a transcript's last step came from an earlier run."""
        (self._resumed.add if reused else self._resumed.discard)(id(messages))

    def resumes(self, messages: list) -> bool:
        return id(messages) in self._resumed


# Set around the parts of a review that may use an earlier run's answers.
saved_answers: ContextVar[SavedAnswers | None] = ContextVar("mira_saved_answers", default=None)
# True in the decision check, which shares the provider with the review it runs beside.
# Its calls use and keep no finished answer, and stay out of the review's token total.
# They can still take over an open call.
beside_review: ContextVar[bool] = ContextVar("mira_beside_review", default=False)
# Decision turns give their caller a separate allowance to close a cancelled transcript.
caller_closes_cancelled_turn: ContextVar[bool] = ContextVar(
    "mira_caller_closes_cancelled_turn", default=False
)


def answer_key(model: str, text: str) -> str:
    """Names one question: the requested model and all the text, no routing line."""
    return hashlib.sha256(json.dumps([model, text]).encode()).hexdigest()


@dataclass
class _Answer:
    """One reply, and where it is stored."""

    raw: str
    usage: dict[str, Any] | None
    actual: str
    prompt: str  # what was sent, or the full text of a reused answer
    key: str = ""
    work_id: str = ""
    reused: bool = False
    open_key: str = ""  # names the question while its call is open


# The stored call that answered the current completion. The transport's payload
# names it; a list, so that a tracer running the call in its own task fills it.
_answered_by: ContextVar[list[str] | None] = ContextVar("mira_kory_answered_by", default=None)


@dataclass
class _Question:
    """What the transport needs to store a call for the next run, or take one over."""

    key: str
    taken: OpenCall | None  # cleared when the first attempt waits for it
    sent_again: bool = False  # the call taken over was no use, so a new one is sent
    unused: str = ""  # the work id of a reply that no completion has accepted yet


# The question the current completion asks, during an automatic review.
_question: ContextVar[_Question | None] = ContextVar("mira_kory_question", default=None)


@dataclass
class _Conversation:
    """One agentic transcript and the relay session that keeps it, if any."""

    id: str
    owner: int  # id() of the caller's transcript list
    attribution: str
    tools: tuple[str, ...]
    sent: list  # snapshot of the transcript the seat has seen
    last_reply: float
    actual_model: str = ""
    reopened: bool = False  # already this transcript's one reopen
    reopen_used: bool = False  # the transcript used its reopen before an idle pause
    kept: bool = True  # False once its reopen was lost too: each step sends everything


class RouterTransportError(Exception):
    """One failed HTTP attempt. ``kind`` is a visible completion state."""

    def __init__(
        self, message: str, *, kind: str = "router_failed", body: dict | None = None
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.body = body or {}


class _RouterCompletionError(NonRetriableLLMError):
    def __init__(
        self, code: str, *, actual: str, retry_conversation: bool = False, **kwargs: object
    ) -> None:
        super().__init__(code, actual=actual, **kwargs)
        self.actual = actual
        self.retry_conversation = retry_conversation


class _RouterTurnTimeout(_RouterCompletionError, ReviewTurnTimeout):
    """The relay confirmed that the timed-out turn has ended."""


def _import_tracing() -> tuple[Callable[..., None], Callable[..., Awaitable[Any]]]:
    from importlib import import_module

    module_name = os.environ.get("MIRA_TRACING_MODULE", "").strip()
    if not module_name:
        raise ImportError("MIRA_TRACING_MODULE is unset")
    module = import_module(module_name)
    return module.setup_otlp_tracing, module.traced_llm_call


def _note_span(
    requested: str, actual: str | None = None, resolution: ModelResolution | None = None
) -> None:
    try:
        from opentelemetry import trace
    except ImportError:
        return
    span = trace.get_current_span()
    try:
        span.set_attribute("gen_ai.request.model", actual or requested)
        span.set_attribute(
            "mira.metadata",
            json.dumps(
                {
                    "requested_model": requested,
                    "actual_model": actual or "",
                    **(resolution.fields() if resolution else {}),
                }
            ),
        )
    except Exception:
        logger.debug("router span attribute skipped", exc_info=True)


def _untraced_allowed() -> bool:
    return (kory_env("MIRA_KORY_ALLOW_UNTRACED") or "").strip() == "1"


def untraced_startup_warning(provider: str) -> str | None:
    """One line for the server log when kory calls will fail for tracing.

    Calls still fail closed one by one; this only says so at startup.
    """
    if not is_kory_provider(provider) or _untraced_allowed():
        return None
    if os.environ.get("LLM_OTLP_ENDPOINT", "").strip():
        return None
    return (
        "kory is the LLM provider but LLM_OTLP_ENDPOINT is unset: every "
        "kory call will fail with kory_tracing_unavailable. Set "
        "LLM_OTLP_ENDPOINT, or MIRA_KORY_ALLOW_UNTRACED=1 to run untraced."
    )


def _shared_tracer() -> Callable[..., Awaitable[Any]]:
    global _tracing_ready
    endpoint = os.environ.get("LLM_OTLP_ENDPOINT", "").strip()
    if not endpoint:
        raise LLMError(
            "kory_tracing_unavailable",
            detail="LLM_OTLP_ENDPOINT is unset",
        )
    try:
        setup_otlp_tracing, traced_llm_call = _import_tracing()
    except ImportError as exc:
        raise LLMError(
            "kory_tracing_unavailable",
            detail="runtime tracing adapter is unavailable",
        ) from exc
    if not _tracing_ready:
        try:
            setup_otlp_tracing(
                endpoint=endpoint,
                service_name="kory-source",
                token=os.environ.get("CLAUDE_OTEL_SHARED_TOKEN"),
                environment=os.environ.get("ENVIRONMENT") or None,
            )
        except Exception as exc:
            raise LLMError("kory_tracing_unavailable", detail=str(exc)[:300]) from exc
        _tracing_ready = True
    return traced_llm_call


def _checked_relay_url(url: str) -> str:
    parsed = urlparse(url)
    host = parsed.hostname or ""
    if parsed.scheme not in {"http", "https"} or not host:
        raise LLMError("kory_bad_response", detail="relay URL scheme or host is invalid")
    if parsed.scheme == "http" and not _is_local_host(host):
        raise LLMError(
            "kory_bad_response",
            detail=f"relay URL must be https or local http, got http://{host}",
        )
    return url.rstrip("/")


class KoryProvider:
    """One Mira completion per relay request. The relay opens the seat."""

    supports_json_mode: bool = True
    supports_tool_calling: bool = False
    supports_temperature: bool = False
    supports_max_tokens: bool = False
    call_log: ClassVar[deque[dict[str, Any]]] = deque(maxlen=_CALL_LOG_LIMIT)
    # A final answer must be only its JSON object. Subclasses with their own
    # frame (the benchmark judge) may keep the lenient extraction.
    strict_final_answer: ClassVar[bool] = True
    # Extra completions after an unusable final answer. Each is one seat call.
    repair_turns: ClassVar[int] = 1

    def __init__(
        self,
        config: LLMConfig,
        *,
        transport: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]] | None = None,
        tracer: Callable[..., Awaitable[Any]] | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
        relay: bool = True,
        allow_model_fallback: bool = False,
        use_unpinned_model: bool = False,
    ) -> None:
        self.config = config
        self._allow_model_fallback = allow_model_fallback
        self._use_unpinned_model = use_unpinned_model
        self._relay = relay
        self.total_prompt_tokens = 0
        self.total_completion_tokens = 0
        self._transport = transport or self._http_transport
        # Close requests skip the harness wrappers on _transport: no seat, no reply.
        self._base_transport = self._transport
        self._conversations: list[_Conversation] = []
        self._tracer = tracer
        self._sleep = sleep or asyncio.sleep

    @property
    def usage(self) -> dict[str, int]:
        return {
            "prompt_tokens": self.total_prompt_tokens,
            "completion_tokens": self.total_completion_tokens,
            "total_tokens": self.total_prompt_tokens + self.total_completion_tokens,
        }

    def count_tokens(self, text: str) -> int:
        return max(1, len(text) // 4) if text else 0

    def _requested_model(self) -> str:
        model = (self.config.model or "").strip()
        if model in {"", "auto", "default"}:
            return "auto"
        return model

    def _priority(self) -> str:
        return "interactive" if self.config.kory_priority == "interactive" else "review"

    def _relay_url(self) -> str:
        configured = self.config.kory_url
        raw = configured or kory_env("MIRA_KORY_URL") or "http://127.0.0.1:8790"
        return _checked_relay_url(raw)

    def _header_value(self, configured: str | None, env_name: str) -> str:
        if configured:
            return configured
        return kory_env(env_name) or ""

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        token = self._header_value(self.config.kory_token, "MIRA_KORY_TOKEN")
        session = self._header_value(self.config.kory_session, "MIRA_KORY_SESSION")
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if session:
            headers["X-Kory-Agent-Session"] = session
        return headers

    def _record(
        self,
        *,
        state: str,
        requested: str,
        actual: str,
        attempts: int,
        wall_s: float | None = None,
        session: str | None = None,
        resolution: ModelResolution | None = None,
    ) -> None:
        entry: dict[str, Any] = {
            "state": state,
            "requested_model": requested,
            "actual_model": actual,
            "attempts": attempts,
            "priority": self._priority(),
            "attribution": attribution_key.get(),
        }
        if resolution:
            entry.update(resolution.fields())
        if wall_s is not None:
            entry["wall_s"] = wall_s
        if _turn.get():
            entry["turn"] = _turn.get()
        conversation = _conversation.get()
        if conversation is not None and conversation[1] == "unkept":
            session = session or "unkept_after_loss"
        elif conversation is not None:
            entry["conversation"] = conversation[1]
        if session:
            entry["session"] = session
        self.call_log.append(entry)
        observer = call_observer.get()
        if observer is not None:
            observer(dict(entry))

    def _record_bad_response(self, actual: str = "unknown") -> None:
        self._record(
            state="bad_response",
            requested=self._requested_model(),
            actual=actual,
            attempts=1,
        )

    def _checked_json(self, raw: str) -> str:
        try:
            return self._extract_json_object(raw)
        except LLMError:
            self._record_bad_response()
            raise

    def _final_answer(self, raw: str, schema: dict | None = None) -> str:
        if not self.strict_final_answer:
            return self._extract_json_object(raw)
        answer = _closing_json_object(raw)
        if schema is not None:
            _check_arguments("final answer", json.loads(answer), schema)
        return answer

    def _repair_prompt(self, prompt: str, rejected: str, reason: LLMError) -> str:
        return (
            prompt
            + "\n\n"
            + _rejected_reply(
                rejected,
                reason,
                "Finish the task from the information above and reply with the final "
                "JSON object only.",
            )
        )

    async def _final_json(
        self,
        prompt: str,
        schema: dict | None = None,
        *,
        tool_name: str = "",
        gate_review: bool = False,
        rejected: tuple[str, str, LLMError] | None = None,
    ) -> str:
        """Validate the reply before returning it, and ask again when it is unusable.

        Each route line gets ``repair_turns`` resubmissions that quote the
        rejected reply. A gate review then moves to its next route line.
        ``rejected`` is a (model, reply, reason) the caller already received.
        """
        route = review_recovery_route.get() if gate_review else None
        current = prompt
        line = review_skill_line.get()
        tried: list[str] = []  # models rejected on earlier route lines
        on_line: list[str] = []  # models rejected on this one
        repairs = turn = 0
        if rejected is not None:
            model, reply, reason = rejected
            on_line.append(model)
            current = self._repair_prompt(prompt, reply, reason)
            repairs = turn = 1
        while True:
            token = _turn.set("repair") if turn else None
            skill_token = review_skill_line.set(line)
            try:
                raw: str | None = None
                actual = "unknown"
                try:
                    given = await self._saved_or_asked(current, partial(self._one_shot, current))
                    raw, actual = given.raw, given.actual
                    answer = self._final_answer(raw, schema)
                    if route is not None:
                        _validate_gate_review(json.loads(answer), schema or {})
                    if _readable(tool_name, answer, schema):
                        await self._keep(given)
                    else:
                        await self._use_once(given)
                    return answer
                except LLMError as exc:
                    if raw is not None:
                        await self._use_once(given, rejected=True)
                    if isinstance(exc, _RouterCompletionError):
                        if route is None or exc.code not in _INVALID_OUTPUT_CODES:
                            raise
                        actual = exc.actual
                    elif raw is not None and exc.code in _INVALID_OUTPUT_CODES:
                        self._record_bad_response(actual)
                    else:
                        raise
                    on_line.append(actual)
                    turn += 1
                    if repairs < self.repair_turns:
                        repairs += 1
                        logger.info("router answer unusable; asking model=%s again", actual)
                        current = self._repair_prompt(prompt, raw or "", exc)
                        continue
                    if route is None:
                        raise
                    tried += dict.fromkeys(on_line)
                    next_line = route(tuple(tried))
                    if next_line is None or next_line == line:
                        raise ReviewOutputExhausted(
                            exc.code, detail="no remaining gate route"
                        ) from exc
                    # The fallback receives the original task and its evidence.
                    # It must reach an independent review of the same diff.
                    logger.info("router gate answer unusable; retrying after model=%s", actual)
                    line, current, on_line, repairs = next_line, prompt, [], 0
            finally:
                review_skill_line.reset(skill_token)
                if token is not None:
                    _turn.reset(token)

    def _fail(
        self,
        state: str,
        *,
        requested: str,
        actual: str,
        detail: str,
        attempts: int,
        wall_s: float | None = None,
        session: str | None = None,
        retry_conversation: bool = False,
    ) -> NonRetriableLLMError:
        self._record(
            state=state,
            requested=requested,
            actual=actual,
            attempts=attempts,
            wall_s=wall_s,
            session=session,
        )
        code = _STATE_CODE.get(state, "kory_failed")
        error_type = _RouterTurnTimeout if state == "completed_timeout" else _RouterCompletionError
        return error_type(
            code,
            detail=detail[:500],
            requested=requested,
            actual=actual,
            retry_conversation=retry_conversation,
            seconds=self.config.kory_timeout_seconds if wall_s is None else round(wall_s),
        )

    async def _http_transport(self, request: dict[str, Any]) -> dict[str, Any]:
        timeout = httpx.Timeout(request["timeout"] + 30, connect=10.0)
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                response = await client.post(
                    request["url"], headers=request["headers"], json=request["body"]
                )
        except httpx.TimeoutException as exc:
            raise RouterTransportError("timed out", kind="timeout") from exc
        except httpx.TransportError as exc:
            raise RouterTransportError(str(exc), kind="workstation_outage") from exc
        try:
            payload = response.json()
        except Exception:
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        if response.status_code >= 400:
            state = str(
                payload.get("state") or _STATUS_KIND.get(response.status_code, "router_failed")
            )
            detail = str(payload.get("detail") or payload.get("error") or state)
            raise RouterTransportError(detail, kind=state, body=payload)
        return payload

    def _prompt_with_skill_line(self, prompt: str) -> str:
        line = review_skill_line.get()
        if not line or prompt.startswith(line):
            return prompt
        return f"{line}\n{prompt}"

    async def _post_once(self, prompt: str, requested: str) -> dict[str, Any]:
        prompt = self._prompt_with_skill_line(prompt)
        question = _question.get()
        await self._reject(question)  # a further attempt: the last reply was no use
        taken = question.taken if question is not None else None
        budget = send_budget.get()
        if budget is not None:
            if taken is None:
                budget.charge(prompt)
            else:
                budget.start(prompt)  # an earlier run sent it
        body = {
            "prompt": prompt,
            "model": requested,
            "priority": self._priority(),
            "timeout_seconds": self.config.kory_timeout_seconds,
        }
        conversation = _conversation.get()
        if conversation is not None:
            # An unkept step names no session, and stays on its transcript's model.
            if conversation[1] != "unkept":
                body["conversation_id"] = conversation[0]
        elif self._allow_model_fallback:
            body["allow_model_fallback"] = True
            if self._use_unpinned_model:
                body["model"] = "auto"
                body["requested_model"] = requested
        request: dict[str, Any] = {
            "body": body,
            "timeout": self.config.kory_timeout_seconds,
        }
        if question is not None:
            request["open_key"] = question.key
            if taken is not None:
                request["take_over"] = taken.work_id
                question.taken = None  # a further attempt sends a new call
                question.sent_again = True
            elif question.sent_again and (saved := saved_answers.get()) is not None:
                saved.asked += 1
                question.sent_again = False
        if self._relay:
            request["url"] = f"{self._relay_url()}/api/agent/llm-complete"
            request["headers"] = self._headers()
        return await self._transport(request)

    async def _complete_raw(self, prompt: str, requested: str) -> dict[str, Any]:
        unsupported_default(self.config, requested)
        started = _monotonic()

        def wall() -> float:
            # Seconds since the first attempt: retries and their backoff included.
            return round(_monotonic() - started, 3)

        attempts = 0
        resent_after_timeout = False
        conversation = _conversation.get()
        # The relay closes a session whose prompt failed, and the same id would
        # reopen empty: a kept turn is never resent. The caller reopens it whole.
        single_attempt = conversation is not None and conversation[1] in {"kept", "retry"}
        extra = 0 if single_attempt else self.config.kory_max_retries
        while True:
            attempts += 1
            try:
                payload = await self._post_once(prompt, requested)
            except RouterTransportError as exc:
                actual = str(exc.body.get("actual_model") or "unknown")
                if exc.kind == "completed_timeout":
                    # A kept delta needs the full transcript in a fresh
                    # conversation. One-shot prompts already hold it.
                    if not resent_after_timeout and (
                        conversation is None or conversation[1] == "unkept"
                    ):
                        resent_after_timeout = True
                        extra = 0
                        logger.info("timed-out review call ended; trying the same prompt once")
                        note_resend()
                        continue
                elif exc.kind in RETRYABLE_STATES and attempts <= extra:
                    logger.info(
                        "router completion retry state=%s requested=%s attempt=%s",
                        exc.kind,
                        requested,
                        attempts,
                    )
                    await self._sleep(0.2 * attempts)
                    note_resend()
                    continue
                raise self._fail(
                    exc.kind,
                    requested=requested,
                    actual=actual,
                    detail=str(exc),
                    attempts=attempts,
                    wall_s=wall(),
                    retry_conversation=(
                        exc.kind == "completed_timeout"
                        and conversation is not None
                        and conversation[1] != "unkept"
                    ),
                ) from exc
            if (question := _question.get()) is not None:
                question.unused = str(payload.get("work_id") or "")
            actual = str(payload.get("actual_model") or "unknown")
            text = str(payload.get("text") or "")
            pinned = requested not in UNPINNED_MODELS
            fallback_allowed = (
                self._allow_model_fallback and conversation is None and actual != "unknown"
            )
            resolution = verified_resolution(requested, payload)
            exact = actual == requested and not stable_selector(requested)
            if pinned and not (exact or resolution or fallback_allowed):
                raise self._fail(
                    "model_mismatch",
                    requested=requested,
                    actual=actual,
                    detail=f"requested {requested}, actual {actual}",
                    attempts=attempts,
                    wall_s=wall(),
                )
            if conversation is not None and conversation[1] != "unkept":
                lost = _lost_context(payload, conversation)
                if lost:
                    # The reply came from a session without this transcript: never use it.
                    raise self._fail(
                        "lost_context",
                        requested=requested,
                        actual=actual,
                        detail=lost,
                        attempts=attempts,
                        wall_s=wall(),
                        session="reopened_lost" if conversation[1] == "kept" else None,
                    )
            if not text.strip():
                raise self._fail(
                    "empty_response",
                    requested=requested,
                    actual=actual,
                    detail="empty completion",
                    attempts=attempts,
                    wall_s=wall(),
                )
            # Reopening can select a newer version. While a transcript is
            # alive, every pinned turn must still be served by its first model.
            bound = next(
                (
                    conv
                    for conv in self._conversations
                    if conversation and conv.id == conversation[0]
                ),
                None,
            )
            if pinned and bound is not None:
                if bound.actual_model and bound.actual_model != actual:
                    raise self._fail(
                        "model_mismatch",
                        requested=requested,
                        actual=actual,
                        detail=f"conversation is bound to {bound.actual_model}",
                        attempts=attempts,
                        wall_s=wall(),
                    )
                bound.actual_model = actual
            answered_by = _answered_by.get()
            if answered_by is not None and payload.get("work_id"):
                answered_by.append(str(payload["work_id"]))
            self._record(
                state="ok",
                requested=requested,
                actual=actual,
                attempts=attempts,
                wall_s=wall(),
                resolution=resolution,
            )
            logger.info(
                "router completion state=ok requested=%s actual=%s attempts=%s",
                requested,
                actual,
                attempts,
            )
            return payload

    def _resolve_tracer(self) -> Callable[..., Awaitable[Any]] | None:
        if self._tracer is not None:
            return self._tracer
        if _untraced_allowed():
            return None
        return _shared_tracer()

    async def _generate(self, prompt: str) -> tuple[str, dict[str, Any] | None]:
        text, usage, _actual = await self._generate_reply(prompt)
        return text, usage

    async def _generate_reply(self, prompt: str) -> tuple[str, dict[str, Any] | None, str]:
        requested = self._requested_model()
        tracer = self._resolve_tracer()

        async def call() -> dict[str, Any]:
            _note_span(requested)
            payload = await self._complete_raw(prompt, requested)
            actual = str(payload.get("actual_model") or payload.get("model") or "unknown")
            _note_span(requested, actual, verified_resolution(requested, payload))
            return {
                "model": actual,
                "text": str(payload.get("text") or ""),
                "usage": payload.get("usage") if isinstance(payload.get("usage"), dict) else None,
            }

        if tracer is None:
            traced = await call()
        else:
            traced = await tracer(
                call,
                name="kory_source.kory.complete",
                prompt=prompt,
                provider="kory",
                model_id=None,
                app_surface="kory-source",
                metadata={"requested_model": requested, "provider": "kory"},
            )
        usage = traced.get("usage") if isinstance(traced, dict) else None
        text = str(traced.get("text") or "") if isinstance(traced, dict) else str(traced)
        actual = str(traced.get("model") or "unknown") if isinstance(traced, dict) else "unknown"
        return text, usage if isinstance(usage, dict) else None, actual

    async def _one_shot(self, prompt: str) -> tuple[str, dict[str, Any] | None, str, str]:
        return (*await self._generate_reply(prompt), prompt)

    async def _saved_or_asked(
        self,
        text: str,
        ask: Callable[[], Awaitable[tuple[str, dict[str, Any] | None, str, str]]],
    ) -> _Answer:
        """An earlier run's answer to ``text``, or a new one from ``ask``, accounted for.

        ``ask`` returns (reply, usage, model, prompt sent).
        """
        saved = saved_answers.get()
        requested = self._requested_model()
        key = answer_key(requested, text) if saved is not None else ""
        if saved is not None and (found := saved.take(key)) is not None:
            if (budget := send_budget.get()) is not None:
                # Nothing is sent, but the first prompt still sets the limit.
                budget.start(self._prompt_with_skill_line(text))
            self._record(
                state="ok",
                requested=requested,
                actual=found.actual_model,
                attempts=0,
                session="saved_answer",
            )
            return _Answer(found.text, None, found.actual_model, text, key, reused=True)
        question = None
        if saved is not None:
            open_key = answer_key(requested, self._prompt_with_skill_line(text))
            question = _Question(open_key, saved.take_over(open_key))
        answered_by: list[str] = []
        token = _answered_by.set(answered_by)
        asking = _question.set(question)
        try:
            raw, usage, actual, prompt = await ask()
        except Exception:
            await self._reject(question)
            raise
        finally:
            _question.reset(asking)
            _answered_by.reset(token)
        self._account(prompt, raw, usage)
        work_id = answered_by[-1] if answered_by else ""
        open_key = question.key if question is not None else ""
        return _Answer(raw, usage, actual, prompt, key, work_id, open_key=open_key)

    async def _reject(self, question: _Question | None) -> None:
        """No later run may take over the call whose reply failed a check."""
        saved = saved_answers.get()
        if saved is not None and question is not None and question.unused:
            work_id, question.unused = question.unused, ""
            await saved.close(work_id)

    async def _keep(self, answer: _Answer) -> None:
        """Let a later run of this request use an answer that was accepted."""
        saved = saved_answers.get()
        if saved is not None and answer.work_id and not answer.reused:
            await saved.keep(answer.work_id, answer.key, answer.open_key)

    async def _use_once(self, answer: _Answer, *, rejected: bool = False) -> None:
        """A later run asks this question again: only this run has the answer."""
        saved = saved_answers.get()
        if saved is not None and answer.work_id and not answer.reused:
            await saved.close(answer.work_id, "" if rejected else answer.open_key)

    def _account(self, prompt: str, result: str, usage: dict[str, Any] | None) -> None:
        if beside_review.get():
            return
        prompt_tokens = usage.get("input_tokens") if usage else None
        completion_tokens = usage.get("output_tokens") if usage else None
        if isinstance(prompt_tokens, int):
            self.total_prompt_tokens += prompt_tokens
        else:
            self.total_prompt_tokens += self.count_tokens(prompt)
        if isinstance(completion_tokens, int):
            self.total_completion_tokens += completion_tokens
        else:
            self.total_completion_tokens += self.count_tokens(result)

    def _messages_prompt(self, messages: list[dict]) -> str:
        parts = [
            "You are running as Kory Source's model backend through a kory seat.",
            "Follow the Kory Source review instructions exactly. Refer to yourself only as Kory Source.",
            "Everything you need is in this message. Do not use any tools, files, or commands of your own.",
            "Return only the requested final answer, not a plan or a description of what you will do.",
            "",
            "## Kory Source messages",
            *_render_messages(messages, 0),
        ]
        return "\n".join(parts)

    def _tool_prompt(self, messages: list[dict], tools: list[dict]) -> str:
        tool = tools[0].get("function", {}) if tools else {}
        tool_name = tool.get("name") or "submit_result"
        schema = tool.get("parameters") or {"type": "object"}
        return (
            self._messages_prompt(messages)
            + "\n\n## Required output\n"
            + f"Return ONLY a JSON object containing the arguments for `{tool_name}`.\n"
            + "Do not wrap the JSON in markdown fences. Do not include explanatory text.\n"
            + "The JSON object must conform to this schema:\n"
            + json.dumps(schema, indent=2, sort_keys=True)
        )

    def _extract_json_object(self, text: str) -> str:
        candidate = text.strip()
        if not candidate:
            raise LLMError("kory_empty_response", detail="empty completion")

        def is_object(value: str) -> bool:
            try:
                return isinstance(json.loads(value), dict)
            except Exception:
                return False

        if "```" in candidate:
            blocks = candidate.split("```")
            for block in blocks[1::2]:
                block = block.strip()
                if block.startswith("json"):
                    block = block[4:].strip()
                if is_object(block):
                    return block

        try:
            parsed_candidate = json.loads(candidate)
        except Exception:
            parsed_candidate = None
        else:
            if isinstance(parsed_candidate, dict):
                return candidate
            raise LLMError(
                "kory_bad_response",
                detail=f"JSON {type(parsed_candidate).__name__} is not an object",
            )

        start = candidate.find("{")
        end = candidate.rfind("}")
        if start != -1 and end != -1 and end > start:
            obj = candidate[start : end + 1]
            try:
                parsed = json.loads(obj)
            except Exception as exc:
                raise LLMError("kory_bad_response", detail=str(exc)[:500]) from exc
            if isinstance(parsed, dict):
                return obj
        raise LLMError("kory_bad_response", detail=candidate[:500])

    async def complete(
        self,
        messages: list[dict[str, str]],
        json_mode: bool = True,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> str:
        prompt = self._messages_prompt(messages)
        if json_mode:
            prompt += "\n\n## Required output\nReturn ONLY one valid JSON object. No markdown fences or explanatory text."
        reply = await self._saved_or_asked(prompt, partial(self._one_shot, prompt))
        if json_mode:
            # Only the caller knows the shape it needs, so a later run asks again.
            try:
                answer = self._checked_json(reply.raw)
            except LLMError:
                await self._use_once(reply, rejected=True)
                raise
            await self._use_once(reply)
            return answer
        await self._keep(reply)
        return reply.raw

    async def complete_with_tools(
        self,
        messages: list[dict[str, str]],
        tools: list[dict],
        temperature: float | None = None,
    ) -> str:
        tool = (tools[0].get("function") or {}) if tools else {}
        return await self._final_json(
            self._tool_prompt(messages, tools),
            tool.get("parameters"),
            tool_name=str(tool.get("name") or ""),
            gate_review=tool.get("name") == "submit_review",
        )

    async def complete_agentic(
        self,
        messages: list,
        tools: list[dict],
        temperature: float | None = None,
    ) -> dict:
        """One agentic step: ask the seat for its lookups or its submission, as JSON.

        Returns ``{"role": "assistant", "content": note, "tool_calls": calls}``.
        ``calls`` holds every valid lookup of a batch, or the one submission.
        ``note`` names batch entries that were not run, so the seat sees why in
        the next step. A reply with nothing usable returns no tool calls; in a
        decision pass it also returns ``rejected``, the message that asks again.
        The caller's loop owns step and lookup caps, tool execution, and the
        forced-review fallback.
        """
        specs = _tool_specs(tools)
        if not specs:
            return {"role": "assistant", "content": "", "tool_calls": []}
        recover = review_recovery_route.get() is not None and "submit_review" in specs
        raw: str | None = None
        actual = "unknown"
        saved = saved_answers.get()
        reused = False
        try:
            if self.config.kory_conversations:
                # Only a saved answer needs the whole transcript here.
                text = self._agentic_prompt(messages, specs) if saved is not None else ""
                ask = partial(self._conversation_turn, messages, specs)
            else:
                text = self._agentic_prompt(messages, specs)
                ask = partial(self._one_shot, text)
            reply = await self._saved_or_asked(text, ask)
            raw, actual, reused = reply.raw, reply.actual, reply.reused
            if saved is not None:
                saved.note_step(messages, reused)
            calls, skipped = self._agentic_step(raw, specs)
            if all(
                not name.startswith("submit_")
                or _readable(name, json.dumps(arguments), specs[name]["parameters"])
                for name, arguments in calls
            ):
                await self._keep(reply)
            else:
                await self._use_once(reply)
        except LLMError as exc:
            if raw is not None:
                await self._use_once(reply, rejected=True)
            if isinstance(exc, _RouterCompletionError):
                if not recover or exc.code not in _INVALID_OUTPUT_CODES:
                    raise
                actual = exc.actual
            elif raw is not None and exc.code in _INVALID_OUTPUT_CODES:
                self._record_bad_response(actual)
            else:
                raise
            logger.info("router agentic reply unusable: %s", exc)
            if _DECISION_SUBMIT in specs:
                # The session stays open: the seat still holds the evidence, and
                # the next turn is short enough for it to see whole.
                return {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [],
                    "rejected": _rejected_reply(
                        raw or "",
                        exc,
                        "Reply now with one JSON object in a form listed under Required "
                        "output: the lookups you still need, or the final answer.",
                    ),
                }
            await self.end_agentic(messages)
            if not recover:
                return {"role": "assistant", "content": "", "tool_calls": []}
            # The kept session is closed. Ask for the review again with the entire
            # transcript, including lookup results, and the rejected reply.
            submit = specs["submit_review"]
            tool = {"function": {"name": "submit_review", **submit}}
            answer = await self._final_json(
                self._tool_prompt(messages, [tool]),
                submit["parameters"],
                tool_name="submit_review",
                gate_review=True,
                rejected=(actual, raw or "", exc),
            )
            calls, skipped = [("submit_review", json.loads(answer))], []
        if any(name.startswith("submit_") and name != _DECISION_SUBMIT for name, _ in calls):
            # The decision check can refuse an answer, so it ends its own session.
            await self.end_agentic(messages)
        if skipped:
            logger.info("router agentic batch: %d lookup(s) not run", len(skipped))
        first = _prior_tool_calls(messages) + 1
        return {
            "role": "assistant",
            "content": _skipped_note(skipped),
            # An earlier run already counted what these lookups return.
            **({"reused": True} if reused else {}),
            "tool_calls": [
                {
                    "id": f"router_call_{first + offset}",
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(arguments)},
                }
                for offset, (name, arguments) in enumerate(calls)
            ],
        }

    def _agentic_step(
        self, raw: str, specs: dict[str, dict]
    ) -> tuple[list[tuple[str, dict]], list[str]]:
        """The calls in one agentic reply, and why any batch entry was not run.

        A submission is ``{"tool": "submit_...", ...}`` and must close the
        reply. Lookups are ``{"calls": [...]}`` (or one bare ``{"tool": ...}``
        lookup); narration around them is allowed. A batch runs its valid
        lookups; one with no valid lookup is ``bad_response``.
        """
        try:
            text = _closing_json_object(raw)
        except LLMError:
            text = self._extract_json_object(raw)
        obj = json.loads(text)
        if "calls" not in obj:
            name, arguments = _parse_tool_call(text, specs)
            if name.startswith("submit_"):
                # A submission is the final answer: it must close the reply.
                name, arguments = _parse_tool_call(self._final_answer(raw), specs)
                if name == "submit_review" and review_recovery_route.get() is not None:
                    _validate_gate_review(arguments, specs[name]["parameters"])
            return [(name, arguments)], []
        entries = obj["calls"]
        if not isinstance(entries, list) or not entries:
            raise LLMError("kory_bad_response", detail="calls is not a non-empty list")
        calls: list[tuple[str, dict]] = []
        skipped: list[str] = []
        for index, entry in enumerate(entries, 1):
            try:
                if not isinstance(entry, dict):
                    raise LLMError("kory_bad_response", detail="not an object")
                name, arguments = _parse_tool_call(json.dumps(entry), specs)
                if name.startswith("submit_"):
                    raise LLMError(
                        "kory_bad_response",
                        detail=f"{name} must be sent alone, as the final answer",
                    )
            except LLMError as exc:
                reason = str(exc).removeprefix(exc.safe_message + ": ")
                skipped.append(f"entry {index}: {reason}"[:300])
                continue
            calls.append((name, arguments))
        if not calls:
            raise LLMError(
                "kory_bad_response", detail="no valid lookup: " + "; ".join(skipped)[:400]
            )
        return calls, skipped

    def _agentic_prompt(self, messages: list, specs: dict[str, dict]) -> str:
        parts = [
            "You are running as Kory Source's model backend through a kory seat.",
            "Follow the Kory Source review instructions exactly. Refer to yourself only as Kory Source.",
            "Kory Source runs the tools listed below for you and returns their results in the next request.",
            "Do not use any other tools, files, or commands of your own.",
            "",
        ]
        rendered = ["## Kory Source messages", *_render_messages(messages, 0)]
        if _DECISION_SUBMIT in specs:
            parts += [*_tools_section(specs), *_required_output(specs), "", *rendered]
        else:
            parts += [*rendered, "", *_tools_section(specs)]
        return "\n".join(parts + _required_output(specs))

    def _agentic_delta_prompt(self, messages: list, start: int, specs: dict[str, dict]) -> str:
        """A kept session's next turn: only the messages after ``start``."""
        # Keep the full schemas for a decision reask, when the response itself
        # showed the seat needs help. A normal lookup answer only needs the format.
        decision_reask = _DECISION_SUBMIT in specs and messages[-1]["role"] == "user"
        parts = [
            "Kory Source's next messages in this review follow, continuing the numbering above.",
            "The tools and rules from the first request still apply.",
            "",
            *([*_tools_section(specs), ""] if decision_reask else []),
            "## Kory Source messages",
            *_render_messages(messages, start),
        ]
        return "\n".join(parts + _required_output(specs))

    def _kept(self, messages: list, specs: dict[str, dict]) -> _Conversation | None:
        """The session this transcript continues, if any. It may have been idle too long."""
        owner, attribution = id(messages), attribution_key.get()
        for conv in self._conversations:
            if conv.owner == owner and conv.attribution == attribution:
                sent = len(conv.sent)
                extends = len(messages) > sent and _snapshot(messages[:sent]) == conv.sent
                if not conv.kept:
                    return conv if extends else None
                return conv if extends and conv.tools == tuple(specs) else None
        return None

    async def _conversation_turn(
        self, messages: list, specs: dict[str, dict]
    ) -> tuple[str, dict[str, Any] | None, str, str]:
        try:
            return await self._conversation_turn_once(messages, specs)
        except _RouterCompletionError as exc:
            if not exc.retry_conversation:
                raise
            logger.info("timed-out review turn ended; trying again with the transcript")
            return await self._conversation_turn_once(messages, specs, retry=True)

    async def _conversation_turn_once(
        self, messages: list, specs: dict[str, dict], *, retry: bool = False
    ) -> tuple[str, dict[str, Any] | None, str, str]:
        question = _question.get()
        taken = question.taken if question is not None else None
        if taken is None:
            conv = self._kept(messages, specs)
        else:
            # An earlier run sent this turn. Its session goes on after the answer.
            await self.end_agentic(messages)
            conv = self._adopted(taken, messages, specs)
        reopen = reopen_used = False
        if conv is not None and not conv.kept:
            return await self._unkept_turn(conv, messages, specs, sent=taken is not None)
        if conv is not None and (
            _monotonic() - conv.last_reply >= self.config.kory_conversation_idle_seconds
        ):
            # Idle too long: closed and replaced below. A used reopen stays used.
            reopen_used = conv.reopened or conv.reopen_used
            conv = None
        if conv is not None:
            first = taken is not None and not taken.later_turn
            prompt = (
                self._agentic_delta_prompt(messages, len(conv.sent), specs)
                if taken is None
                else self._agentic_prompt(messages, specs)
            )
            try:
                raw, usage, actual = await self._in_conversation(
                    conv, "new" if first else "kept", prompt
                )
            except LLMError as exc:
                await self._close(conv)
                if first:
                    raise
                if exc.code == _STATE_CODE["lost_context"] and (conv.reopened or conv.reopen_used):
                    logger.info("reopened router session lost; continuing without one")
                    conv.kept = False
                    self._conversations.append(conv)
                    return await self._unkept_turn(conv, messages, specs)
                if exc.code not in _REOPEN_CODES or conv.reopened:
                    raise
                reopen = True
                logger.info("kept router turn failed (%s); reopening with the transcript", exc.code)
            else:
                conv.sent, conv.last_reply = _snapshot(messages), _monotonic()
                if taken is not None and taken.closed:
                    # The answer is good. The next turn opens a new session, as after
                    # an idle pause.
                    conv.last_reply = -math.inf
                return raw, usage, actual, prompt
        await self.end_agentic(messages)
        # The id carries the used reopen to a later run that takes the session over.
        prefix = _REOPENED if reopen else _REOPEN_USED if reopen_used else "mira-"
        conv = _Conversation(
            id=f"{prefix}{uuid.uuid4().hex}",
            owner=id(messages),
            attribution=attribution_key.get(),
            tools=tuple(specs),
            sent=[],
            last_reply=0.0,
            reopened=reopen,
            reopen_used=reopen_used,
        )
        self._conversations.append(conv)
        prompt = self._agentic_prompt(messages, specs)
        saved = saved_answers.get()
        if retry or (
            _prior_tool_calls(messages) and not (saved is not None and saved.resumes(messages))
        ):
            note_resend()
        try:
            raw, usage, actual = await self._in_conversation(
                conv, "retry" if retry else "new", prompt
            )
        except asyncio.CancelledError:
            if not caller_closes_cancelled_turn.get():
                await self._close(conv)
            raise
        except BaseException:
            await self._close(conv)
            raise
        conv.sent, conv.last_reply = _snapshot(messages), _monotonic()
        return raw, usage, actual, prompt

    def _adopted(self, call: OpenCall, messages: list, specs: dict[str, dict]) -> _Conversation:
        """The session of a turn an earlier run sent, with the reopen it already used."""
        session = call.conversation_id
        conv = _Conversation(
            id=session or f"mira-{uuid.uuid4().hex}",
            owner=id(messages),
            attribution=attribution_key.get(),
            tools=tuple(specs),
            sent=[],
            last_reply=_monotonic(),
            reopened=session.startswith(_REOPENED),
            reopen_used=session.startswith(_REOPEN_USED),
            kept=bool(session),
        )
        self._conversations.append(conv)
        return conv

    async def _unkept_turn(
        self,
        conv: _Conversation,
        messages: list,
        specs: dict[str, dict],
        *,
        sent: bool = False,
    ) -> tuple[str, dict[str, Any] | None, str, str]:
        """One step of a transcript whose reopened session was lost: all of it, one-shot.

        ``sent`` is a step that an earlier run already sent.
        """
        prompt = self._agentic_prompt(messages, specs)
        if not sent:
            note_resend()
        try:
            raw, usage, actual = await self._in_conversation(conv, "unkept", prompt)
        except asyncio.CancelledError:
            if not caller_closes_cancelled_turn.get():
                await self._close(conv)
            raise
        except BaseException:
            await self._close(conv)
            raise
        conv.sent = _snapshot(messages)
        return raw, usage, actual, prompt

    async def _in_conversation(
        self, conv: _Conversation, mode: str, prompt: str
    ) -> tuple[str, dict[str, Any] | None, str]:
        token = _conversation.set((conv.id, mode))
        try:
            return await self._generate_reply(prompt)
        except _RouterCompletionError as exc:
            if exc.retry_conversation:
                conv.kept = False  # The relay has already closed the conversation.
            raise
        finally:
            _conversation.reset(token)

    async def end_agentic(self, messages: list) -> None:
        """Close the kept session of this transcript, if any. Safe to repeat."""
        owner, attribution = id(messages), attribution_key.get()
        for conv in list(self._conversations):
            if conv.owner == owner and conv.attribution == attribution:
                await self._close(conv)

    async def close_conversations(self, attribution: str | None = None) -> None:
        """Close every kept session, or only those of one attribution."""
        for conv in list(self._conversations):
            if attribution is None or conv.attribution == attribution:
                await self._close(conv)

    async def check_conversation(self, prompt: str) -> list[str]:
        """Two turns of ``prompt`` on one fresh kept session, then close it.

        The relay must answer the first ``opened: true`` and the second
        ``opened: false``, or the turn raises ``kory_lost_context``.
        Returns both replies. Two seat calls; preflight only.
        """
        conv = _Conversation(
            id=f"mira-preflight-{uuid.uuid4().hex}",
            owner=0,
            attribution=attribution_key.get(),
            tools=(),
            sent=[],
            last_reply=0.0,
        )
        self._conversations.append(conv)
        try:
            first, _, _ = await self._in_conversation(conv, "new", prompt)
            second, _, _ = await self._in_conversation(conv, "kept", prompt)
        finally:
            await self._close(conv)
        return [first, second]

    async def probe_conversations(self) -> bool:
        """True if the relay keeps sessions: closing an unknown id answers ``closed``.

        Sends no prompt and uses no seat. A relay without kept sessions rejects
        the request, and a later delta would reach a session with no context.
        """
        payload = await self._base_transport(self._close_request(f"mira-probe-{uuid.uuid4().hex}"))
        return isinstance(payload, dict) and payload.get("state") == "closed"

    def _close_request(self, conversation_id: str) -> dict[str, Any]:
        request: dict[str, Any] = {
            "body": {"conversation_id": conversation_id, "close": True},
            "timeout": _CLOSE_TIMEOUT_SECONDS,
        }
        if self._relay:
            request["url"] = f"{self._relay_url()}/api/agent/llm-complete"
            request["headers"] = self._headers()
        return request

    async def _close(self, conv: _Conversation) -> None:
        if conv in self._conversations:
            self._conversations.remove(conv)
        if not conv.kept:
            return  # its session was closed when it was lost
        await self._close_session(conv.id)

    async def close_sessions(self, session_ids: Iterable[str]) -> None:
        """Close sessions of an earlier run, except those this provider still uses."""
        in_use = {conv.id for conv in self._conversations}
        for session_id in dict.fromkeys(session_ids):
            if session_id not in in_use:
                await self._close_session(session_id)

    async def _close_session(self, session_id: str) -> None:
        try:
            await self._base_transport(self._close_request(session_id))
        except Exception as exc:  # the relay also closes it on idle
            logger.warning("router conversation close failed: %s", exc)

    async def review(self, messages: list[dict[str, str]], temperature: float | None = None) -> str:
        from mira.llm.tool_schemas import submit_review_tool

        return await self.complete_with_tools(
            messages, tools=[submit_review_tool()], temperature=temperature
        )

    async def walkthrough(self, messages: list[dict[str, str]]) -> str:
        from mira.llm.tool_schemas import SUBMIT_WALKTHROUGH_TOOL

        return await self.complete_with_tools(messages, tools=[SUBMIT_WALKTHROUGH_TOOL])


_JSON_TYPES: dict[str, tuple[type, ...]] = {
    "string": (str,),
    "integer": (int,),
    "number": (int, float),
    "boolean": (bool,),
    "array": (list,),
    "object": (dict,),
}


def _lost_context(payload: dict[str, Any], conversation: tuple[str, str]) -> str:
    """Why a conversation reply cannot be trusted to carry its transcript, or ""."""
    conversation_id, mode = conversation
    info = payload.get("conversation")
    if not isinstance(info, dict) or info.get("id") != conversation_id:
        return f"relay reply carries no conversation {conversation_id}"
    opened = info.get("opened")
    if mode == "kept" and opened is not False:
        return f"relay opened a fresh session for kept conversation {conversation_id}"
    if mode in {"new", "retry"} and opened is not True:
        return f"relay did not open a fresh session for new conversation {conversation_id}"
    return ""


def _render_messages(messages: list, start: int) -> list[str]:
    """Review messages from index ``start``, numbered from ``start + 1``."""
    parts: list[str] = []
    for index, message in enumerate(messages[start:], start + 1):
        role = message.get("role", "user")
        content = message.get("content") or ""
        if role == "tool":
            call_id = message.get("tool_call_id") or ""
            parts.append(f"\n### Message {index}: tool result for `{call_id}`\n{content}")
            continue
        parts.append(f"\n### Message {index}: {role}\n{content}".rstrip())
        for call in message.get("tool_calls") or []:
            fn = call.get("function") or {}
            parts.append(
                f"Tool call `{call.get('id') or ''}`: "
                + json.dumps({"tool": fn.get("name"), "arguments": _loads_args(fn)})
            )
    return parts


def _rejected_reply(rejected: str, reason: LLMError, ask: str) -> str:
    quoted = rejected.strip()[:_REJECTED_QUOTE_CHARS]
    return (
        "## Your previous reply was rejected\n"
        + f"Reason: {str(reason)[:300]}\n"
        + "It was not a completed answer. Kory Source cannot act on a plan, a narration, "
        + f"or text around the JSON. Do not describe what you will do. {ask}\n"
        + "Rejected reply (quoted, truncated):\n"
        + "\n".join("> " + line for line in quoted.splitlines())
    )


def _tools_section(specs: dict[str, dict]) -> list[str]:
    parts = ["## Tools"]
    for name, spec in specs.items():
        parts.append(f"\n### `{name}`\n{spec.get('description') or ''}".rstrip())
        parts.append("Arguments schema:\n" + json.dumps(spec["parameters"], sort_keys=True))
    return parts


def _required_output(specs: dict[str, dict]) -> list[str]:
    lookups = [f"`{n}`" for n in specs if not n.startswith("submit_")]
    submits = [f"`{n}`" for n in specs if n.startswith("submit_")]
    parts = ["", "## Required output", "Return ONLY one JSON object, in one of these forms:"]
    if lookups:
        parts.append(
            f"- Lookups ({', '.join(lookups)}): "
            + '{"calls": [{"tool": "<tool name>", "arguments": {...}}, ...]}. '
            + "Put every lookup you need now in this one list. Kory Source runs them all "
            + "and returns every result in the next request. Do not ask for one "
            + "lookup at a time."
        )
    if submits:
        parts.append(
            f"- Final answer ({', '.join(submits)}): "
            + '{"tool": "<tool name>", "arguments": {...}}, alone, once the work is '
            + "complete. Never put it in a calls list."
        )
    return parts + [
        "The arguments must conform to that tool's schema.",
        "Do not wrap the JSON in markdown fences. Do not include explanatory text.",
    ]


def _snapshot(messages: list) -> list:
    """A detached copy of a transcript, for comparing what the seat has seen."""
    return json.loads(json.dumps(messages, default=str))


def _closing_json_object(text: str) -> str:
    """The JSON object that ends the reply, bare or in a closing json fence.

    Narration before it is allowed: the relay returns every message of the
    seat's turn. No closing object means a plan; text after it means the seat
    had not finished. Both raise ``kory_bad_response``.
    """
    candidate = text.strip()
    if not candidate:
        raise LLMError("kory_empty_response", detail="empty completion")
    if candidate.endswith("```"):
        opening = candidate.rfind("```", 0, len(candidate) - 3)
        if opening != -1:
            block = candidate[opening + 3 : -3].strip()
            if block.startswith("json"):
                block = block[4:].strip()
            candidate = block
    decoder = json.JSONDecoder()
    index = candidate.find("{")
    while index != -1:
        try:
            parsed, end = decoder.raw_decode(candidate, index)
        except ValueError:
            parsed, end = None, -1
        if isinstance(parsed, dict) and not candidate[end:].strip():
            return candidate[index:end]
        index = candidate.find("{", index + 1)
    raise LLMError(
        "kory_bad_response",
        detail="reply does not end with the final JSON object: " + text.strip()[:400],
    )


def _check_arguments(name: str, arguments: dict, schema: dict) -> None:
    for key in schema.get("required") or []:
        if key not in arguments:
            raise LLMError("kory_bad_response", detail=f"{name}: missing {key}")
    properties = schema.get("properties") or {}
    for key, value in arguments.items():
        expected = (properties.get(key) or {}).get("type")
        if expected is not None and not _type_ok(value, expected):
            raise LLMError("kory_bad_response", detail=f"{name}: {key} is not {expected}")


def _validate_gate_review(arguments: dict, schema: dict) -> None:
    from mira.llm.response_parser import parse_llm_response

    for key in ("comments", "key_issues", "metadata"):
        if key not in arguments:
            continue
        field = schema["properties"][key]
        value = arguments[key]
        if field["type"] == "array":
            if not isinstance(value, list):
                raise LLMError("kory_bad_response", detail=f"{key}: expected an array")
            entries = value
        else:
            entries = [value]
        for entry in entries:
            if not isinstance(entry, dict):
                raise LLMError("kory_bad_response", detail=f"{key}: expected an object")
            _check_arguments(key, entry, field.get("items", field))
    try:
        parse_llm_response(json.dumps(arguments))
    except ResponseParseError as exc:
        raise LLMError("kory_bad_response", detail="invalid review fields") from exc


def _readable(name: str, answer: str, schema: dict | None) -> bool:
    """Whether the review can parse this final answer. A later run asks again if not."""
    from mira.llm.response_parser import parse_walkthrough_response

    try:
        if name == "submit_review":
            arguments = json.loads(answer)
            _validate_gate_review(arguments, schema or {})
            return "comments" in arguments
        if name == "submit_walkthrough":
            parse_walkthrough_response(answer)
    except Exception:
        return False
    return True


def _tool_specs(tools: list[dict]) -> dict[str, dict]:
    specs: dict[str, dict] = {}
    for tool in tools or []:
        fn = tool.get("function") or {}
        name = fn.get("name")
        if name:
            specs[name] = {
                "description": fn.get("description") or "",
                "parameters": fn.get("parameters") or {"type": "object"},
            }
    return specs


def _skipped_note(skipped: list[str]) -> str:
    if not skipped:
        return ""
    return "Kory Source did not run these lookups from your last calls list:\n" + "\n".join(
        "- " + reason for reason in skipped
    )


def _prior_tool_calls(messages: list) -> int:
    return sum(len(m.get("tool_calls") or []) for m in messages if m.get("role") == "assistant")


def _loads_args(fn: dict) -> Any:
    raw = fn.get("arguments")
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except Exception:
            return raw
    return raw if raw is not None else {}


def _type_ok(value: Any, expected: Any) -> bool:
    names = expected if isinstance(expected, list) else [expected]
    for name in names:
        if name == "null":
            if value is None:
                return True
            continue
        kinds = _JSON_TYPES.get(name)
        if kinds is None:
            return True  # a type this adapter does not check
        if isinstance(value, bool) and name in {"integer", "number"}:
            continue
        if isinstance(value, kinds):
            return True
    return False


def _parse_tool_call(text: str, specs: dict[str, dict]) -> tuple[str, dict]:
    """``{"tool": name, "arguments": {...}}`` checked against ``specs``."""
    obj = json.loads(text)
    name = obj.get("tool")
    if not isinstance(name, str) or name not in specs:
        raise LLMError("kory_bad_response", detail=f"unknown tool {name!r}")
    arguments = obj.get("arguments", {})
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except Exception as exc:
            raise LLMError("kory_bad_response", detail=f"{name}: arguments not JSON") from exc
    if not isinstance(arguments, dict):
        raise LLMError("kory_bad_response", detail=f"{name}: arguments not an object")
    _check_arguments(name, arguments, specs[name]["parameters"])
    return name, arguments


def _is_kory(config: LLMConfig) -> bool:
    return is_kory_provider(config.provider)


def refuse_unrequested_seat(config: LLMConfig, caller: str) -> None:
    """Raise before a caller with no requester would use a kory seat."""
    if _is_kory(config):
        raise LLMError(
            "seat_provider_unconfigured",
            detail=f"{caller} has no requester to run kory calls",
        )


class UnconfiguredSeatProvider(KoryProvider):
    """What ``create_llm`` returns for kory: no relay, no requester."""

    def __init__(self, config: LLMConfig) -> None:
        super().__init__(config, transport=self._refuse, relay=False)

    async def _refuse(self, request: dict[str, Any]) -> dict[str, Any]:
        raise LLMError("seat_provider_unconfigured", detail="no requester for this call")

    async def _generate_reply(self, prompt: str) -> tuple[str, dict[str, Any] | None, str]:
        raise LLMError("seat_provider_unconfigured", detail="no requester for this call")


# Deprecated name, kept so code written against ``mira.llm.router_acp`` runs.
RouterAcpProvider = KoryProvider
