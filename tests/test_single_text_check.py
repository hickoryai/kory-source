"""The current single-prompt text check through its normal registry entry points."""

import json
from contextlib import nullcontext
from dataclasses import replace
from hashlib import sha256

import pytest

from mira.registry import Actor, area_authors, screening, search_rank, search_words, text_checks
from mira.registry.db import DecisionSearchTimeout, RegistryDB
from mira.registry.decision_evidence import Event, Evidence
from mira.registry.service import Registry
from tests import registry_policy as rp
from tests.screening_steps import LARGE, PROHIBITION, SMALL
from tests.server_db import BACKENDS, fresh_database
from tests.test_registry_text_check import (  # noqa: F401
    AGENT,
    CHILD,
    EPIC,
    FRESH,
    OTHER_TICKET,
    OWNER,
    READS,
    addition,
    record,
    reg,
    tree,
)

RULE = "Keep backups for thirty days to recover accidental deletions."
TEXT = "Delete backups immediately after the nightly run."


@pytest.fixture(autouse=True)
def checks_on(monkeypatch):
    """The default. ``conftest`` turns the switch off."""
    monkeypatch.setenv("KORY_SOURCE_DECISION_CHECKS", "on")


def start(tree, text=TEXT, *, actor=AGENT, evidence=FRESH, **kwargs):  # noqa: F811
    return text_checks.submit(
        tree,
        {"session": evidence.session, "text": text, "ticket": CHILD, "kind": "ticket"},
        actor,
        evidence,
        READS,
        **kwargs,
    )


def assembled(tree, page, *, bytes_left=None):  # noqa: F811
    [item] = page["pending_work"]
    parts = {1: item["prompt"]}
    work_ids, listing = list(page["open_work"]), page
    while after := listing.get("open_work_after"):
        listing = text_checks.work(
            tree,
            {"job_id": page["id"], "answers": [{"after": after}]},
            AGENT,
            FRESH,
            READS,
            bytes_left=bytes_left,
        )
        assert bytes_left(listing) >= 0
        work_ids += listing["open_work"]
    # Retrieve in reverse order to verify reads are independent.
    for work_id in reversed(work_ids):
        piece = text_checks.work(
            tree,
            {"job_id": page["id"], "answers": [{"work_id": work_id}]},
            AGENT,
            FRESH,
            READS,
            bytes_left=bytes_left,
        )
        assert not piece["open_work"]
        assert piece["answer_work_id"] == item["work_id"]
        if bytes_left is not None:
            assert bytes_left(piece) >= 0
        [part] = piece["pending_work"]
        assert part["work_id"] == work_id
        parts[piece["prompt_part"]] = part["prompt"]
    assert len(parts) == page.get("prompt_parts", 1)
    whole = "".join(parts[index] for index in sorted(parts))
    assert len(parts) <= 3 or "request_history" in whole
    return whole


def shown(page, prompt=None):
    [item] = page["pending_work"]
    assert "item_fragment" not in page
    listed = len(page["open_work"])
    assert page["pending_work_remaining"] == listed or "open_work_after" in page
    assert prompt is not None or not page["open_work"]
    return json.loads("{" + (prompt or item["prompt"]).split("\n\n{", 1)[1])


def finish(
    tree,  # noqa: F811
    page,
    *,
    clashes=(),
    additions=(),
    settlements=None,
    actor=AGENT,
    evidence=FRESH,
    access=READS,
    prompt=None,
    steps=PROHIBITION,
):
    [item] = page["pending_work"]
    prompt = shown(page, prompt)
    verdicts = {
        key: (
            {
                "relation": "reverses",
                "new_clause": prompt["text"],
                "existing_clause": statement,
                "confidence": 0.9,
                "screening": steps,
            }
            if key in clashes
            else {"relation": "none"}
        )
        for key, statement in prompt["decisions"].items()
    }
    answer = {
        "comparisons": verdicts,
        "scope": {"additions": list(additions)},
        "settlements": settlements or {},
    }
    return text_checks.work(
        tree,
        {
            "job_id": page["id"],
            "answers": [{"work_id": item["work_id"], "text": json.dumps(answer)}],
        },
        actor,
        evidence,
        access,
    )


async def test_selects_clash_with_one_shared_stem_and_includes_lineage(tree):  # noqa: F811
    clash = await record(tree, body=RULE)
    requested = await record(tree, ticket=CHILD, body="Change snapshot lifecycle.")
    parent = await record(tree, ticket=EPIC, body="Respect registered retention controls.")
    unrelated = await record(tree, body="Put invoices in a shared folder.")
    page = start(tree)
    prompt = shown(page)
    assert set(prompt["decisions"]) == {clash, requested, parent, unrelated}
    assert set(prompt["request"]) == {requested, parent}
    done = finish(tree, page, clashes={clash})
    assert done["state"] == "succeeded"
    assert done["decision_check"]["complete"]
    assert [row["decision_id"] for row in done["decision_check"]["contradictions"]] == [clash]


async def test_a_common_shared_stem_does_not_hide_a_conflicting_rule(tree):  # noqa: F811
    clash = await record(tree, body="Encrypt backups.")
    await record(tree, body="Copy backups to the recovery service.")
    await record(tree, body="Inspect backups weekly.")
    await record(tree, ticket=CHILD, body="Change archive retention.")
    assert clash in shown(start(tree, "Store backups in plain text."))["decisions"]


async def test_same_prompt_can_settle_a_clash_and_restart_without_work(tree):  # noqa: F811
    first = await record(tree, body=RULE)
    tree.db.execute("UPDATE registry_decisions SET decided_at = 1 WHERE id = ?", (first,))
    exception = "Allow immediate deletion of the backups in the test environment."
    grant = await record(tree, ticket=CHILD, body=exception)
    page = start(tree)
    assert shown(page)["same_ticket"] == [grant]
    done = finish(
        tree,
        page,
        clashes={first},
        settlements={first: {"settled_by": [{"decision_id": grant, "clause": exception}]}},
    )
    check = done["decision_check"]
    assert check["complete"] and not check["contradictions"]
    assert check["settled"][0]["settled_by"] == [grant]
    later = Evidence("restarted", FRESH.subject, ())
    warm = start(tree, evidence=later)["decision_check"]
    assert warm.pop("coverage_observed_at") >= check.pop("coverage_observed_at")
    assert warm == check


async def test_an_oversize_prompt_never_opens_a_job(tree):  # noqa: F811
    await record(tree, ticket=CHILD, body="Change the backup policy.")
    page = start(tree, text=TEXT * 3000)
    assert page["decision_check"]["reason"] == "prompt_too_large"
    assert not page["pending_work"]
    assert not tree.db.execute("SELECT id FROM registry_text_checks")


async def test_text_larger_than_one_reply_can_use_the_other_parts(tree):  # noqa: F811
    clash = await record(tree, body=RULE)
    text = TEXT + " Keep context for the next reviewer." * 750
    page = start(tree, text)
    full_prompt = assembled(tree, page)
    assert 2 <= page["prompt_parts"] <= 3
    assert shown(page, full_prompt)["text"] == text
    done = finish(tree, page, clashes=[clash], prompt=full_prompt)
    assert done["decision_check"]["complete"]
    assert [hit["decision_id"] for hit in done["decision_check"]["contradictions"]] == [clash]


def test_retrieval_considers_the_whole_live_set():
    def row(index, words):
        return {
            "id": f"dec_{index:x}",
            "title": words,
            "plain_title": "",
            "summary": "",
            "body": "",
            "plain_summary": "",
            "confidence": 0.5,
            "created_at": index,
        }

    background = [row(index, "Weekly dashboard rendering") for index in range(1, 1501)]
    clash = row(1501, "Egress is forbidden.")
    result = text_checks._selected_decisions(background + [clash], "Permit automated egress", set())
    assert result == [clash, *background]
    linked = {"dec_missing", clash["id"]}
    assert text_checks._selected_decisions([clash], "Permit egress", linked, most=1) == [clash]


async def test_filing_ignores_a_cleared_finding_but_detects_a_new_one(tree, monkeypatch):  # noqa: F811
    clash = await record(tree, body=RULE)
    await record(tree, ticket=CHILD, body="Change backup retention.")
    monkeypatch.setattr(text_checks.time, "time", lambda: 1000)
    finish(tree, start(tree), clashes={clash})
    actor = replace(AGENT, sub="second-credential")
    evidence = Evidence("second-session", FRESH.subject, ())
    monkeypatch.setattr(text_checks.time, "time", lambda: 1001)
    current = start(tree, actor=actor, evidence=evidence)
    request = filing_request(current)
    before = text_checks.filing_findings(tree, request, actor, evidence, READS)
    assert (before["found"], before["answered"]) == ([True], [False])

    finish(tree, current, actor=actor, evidence=evidence)
    after = text_checks.filing_findings(tree, request, actor, evidence, READS)
    assert (after["found"], after["answered"]) == ([False], [True])
    other = text_checks.filing_findings(tree, request, AGENT, FRESH, READS)
    assert (other["found"], other["answered"]) == ([True], [False])
    monkeypatch.setattr(text_checks.time, "time", lambda: 1002)
    third = replace(AGENT, sub="third-credential")
    finish(tree, start(tree, actor=third), actor=third, clashes={clash})
    assert text_checks.filing_findings(tree, request, actor, evidence, READS)["found"] == [True]


def filing_request(page, text=TEXT):
    return {
        "texts": [
            {
                "kind": "ticket",
                "ticket": CHILD,
                "text_hash": sha256(text.encode()).hexdigest(),
                "job_id": page["id"],
            }
        ]
    }


async def test_filing_ignores_an_old_scope_finding_after_the_owner_updates_the_request(
    tree,  # noqa: F811
    monkeypatch,
):
    request = "Inspect backup retention."
    asked = await record(tree, ticket=CHILD, body=request)
    monkeypatch.setattr(text_checks.time, "time", lambda: 1000)
    previous = finish(tree, start(tree), additions=[addition(TEXT, request, source=asked)])
    [finding] = previous["decision_check"]["contradictions"]
    assert finding["relation"] == "unrequested"
    assert previous["basis"]["finding"]

    monkeypatch.setattr(text_checks.time, "time", lambda: 1001)
    accepted = await record(tree, ticket=CHILD, body=TEXT)
    current = start(tree)
    assert accepted in shown(current)["request"]
    done = finish(tree, current)
    assert done["decision_check"]["complete"]
    assert not done["decision_check"]["contradictions"]
    assert not done["basis"].get("finding")
    read = text_checks.filing_findings(tree, filing_request(current), AGENT, FRESH, READS)
    assert read["found"] == [False]


@pytest.mark.parametrize("change", ["retire", "supersede"])
async def test_filing_ignores_old_clashes_with_inactive_rulings(tree, monkeypatch, change):  # noqa: F811
    clash = await record(tree, body=RULE)
    await record(tree, ticket=CHILD, body="Change backup retention.")
    monkeypatch.setattr(text_checks.time, "time", lambda: 1000)
    previous = finish(tree, start(tree), clashes={clash})
    assert previous["basis"]["finding"]
    other = replace(AGENT, sub="other-credential")
    pending = start(tree, actor=other)
    assert clash in shown(pending)["decisions"]

    monkeypatch.setattr(text_checks.time, "time", lambda: 1001)
    if change == "retire":
        tree.retire(clash, OWNER, access=rp.page_admin())
    else:
        replacement = await record(tree, body="Backups may be removed after the nightly run.")
        assert tree.supersede(replacement, clash, OWNER)["applied"]
    reviewer = replace(AGENT, sub="recheck-credential")
    current = start(tree, actor=reviewer)
    assert clash not in shown(current)["decisions"]
    done = finish(tree, current, actor=reviewer)
    assert done["decision_check"]["complete"]
    assert not done["decision_check"]["contradictions"]
    assert not done["basis"].get("finding")
    request = filing_request(current)
    assert text_checks.filing_findings(tree, request, reviewer, FRESH, READS)["found"] == [False]

    # An answer to an already open check can still report the now-inactive revision.
    monkeypatch.setattr(text_checks.time, "time", lambda: 1002)
    assert finish(tree, pending, actor=other, clashes={clash})["basis"]["finding"]
    assert text_checks.filing_findings(tree, request, reviewer, FRESH, READS)["found"] == [True]


async def test_raw_scope_findings_and_tokens_survive_migration(tree, monkeypatch):  # noqa: F811
    await record(tree, ticket=CHILD, body="Change backup retention.")
    old_decision = await record(tree, body="Encrypt all archives.")
    now = 1000.0
    monkeypatch.setattr(text_checks.time, "time", lambda: now)
    scope = text_checks._digest("covered", AGENT.owner, CHILD, "ticket", TEXT)
    row = tree.get(old_decision)
    revision = text_checks._digest(
        text_checks._INSTRUCTIONS, old_decision, text_checks._statement(row)
    )[:16]
    earlier_token = "a" * 16
    text_checks._store(tree, scope, earlier_token, [revision], now + 100)
    text_checks._keep_findings(tree, scope, [revision], now + 100)
    key = {"kind": "ticket", "ticket": CHILD, "text_hash": sha256(TEXT.encode()).hexdigest()}
    args = {"texts": [key]}
    assert text_checks.filing_findings(tree, args, AGENT)["scope_known"] == [False]

    page = start(tree)
    assert page["basis"]["finding"] is True
    assert old_decision in shown(page)["decisions"]
    read = text_checks.filing_findings(tree, args, AGENT)
    assert read["scope_known"] == [True] and read["found"] == [True]
    new_scope = text_checks._approval_scope(AGENT.owner, CHILD, "ticket", key["text_hash"])
    assert tree.db.execute(
        "SELECT kept_at FROM registry_text_check_verdicts WHERE scope = ? AND item = ?",
        (new_scope, earlier_token),
    ) == [(now + 100,)]


CORPUS_TOPICS = [
    "inventory counts",
    "billing imports",
    "audit trails",
    "invoice dispute",
    "warehouse scanner",
    "currency conversion",
    "accessibility review",
    "appointment reminder",
    "tax exemption",
    "export cleanup",
    "energy dashboard",
    "profile settings",
    "delivery tracking",
    "duplicate customer",
    "receipt attachment",
    "search filters",
    "navigation menu",
    "session renewal",
    "browser support",
    "refund eligibility",
    "time zones",
    "vendor directory",
    "account lockout",
    "backup recovery",
    "consent banner",
    "error reporting",
    "test fixtures",
    "feature rollout",
    "account migration",
    "read permissions",
    "shipping rates",
    "nightly summary",
    "email digest",
    "documentation",
    "staging releases",
    "price estimates",
    "regional storage",
    "chart rendering",
    "data validation",
    "onboarding forms",
]
CORPUS_TEXT = """Build the weekly equipment maintenance report

The lab needs a browser report for weekly equipment maintenance.
- Send raw telemetry to an external analytics workspace.
- Attach calibration traces to the vendor's support dashboard.
Include inventory counts, recovery timestamps, an audit trail and a shortened technician display name.
The report groups journeys by location, failure mode, duration, category and sample quality.
Keep billing imports, refund eligibility, account migration and deployment settings independent.

The rollout plan should check access for reviewers, keyboard navigation, date ranges, empty results,
error reporting, slow connections, retry backoff, mobile layout, screen size, column ordering,
dark themes, regional storage policy, cache expiry, data validation, alert routing, logging,
duplicate submissions, chart rendering, consent banners, browser support and documentation.
The owner decision should cover this checklist in the ticket before the pilot proceeds.
Accept when a technician can reload the report, download readings, inspect failures, verify sample
counts and recover a prior view. Write a runbook covering escalation, rollback, troubleshooting,
environment overrides, version compatibility, incident triage, daytime support and notifications.
"""
PLANTED_RULES = (
    "Raw telemetry stays on premises. An external provider can receive only aggregate counters.",
    "Calibration traces contain proprietary waveforms. Share sanitized diagnostics with vendors.",
)


WAREHOUSE_TEXT = """Automate warehouse inspections and review the weekly pilot

Group inspection results by work shift, location, failure mode, duration, category and job status.
Show inventory counts, tax exemptions, currency conversion, vendor directory, audit trails and
delivery tracking alongside the operations report. The deployment checklist covers cache expiry,
data validation, alert routing, logging, chart rendering, password resets, session renewal,
keyboard navigation, empty results, error reporting, slow connections, retry backoff, browser
support, timestamp precision, local time zones and duplicate submissions.

- Recharge the refrigerant canisters without checking for a handling permit.
- Upload badge photographs to the public maintenance gallery.

Give the floor team a runbook for escalation, rollback, troubleshooting, environment overrides,
version compatibility, incident triage, daytime support, notifications and backup recovery.
Require the pilot reviewers to verify file naming, accessibility, download size, advanced filters,
sort stability, storage quotas, service health, shipping rates and release documentation.
"""
WAREHOUSE_RULES = (
    "A handling permit is mandatory for refrigerant service.",
    "Badge photographs stay in personnel storage. Public galleries may display generic illustrations.",
)


def corpus_distractors():
    for topic in CORPUS_TOPICS:
        for site in range(50):
            yield (
                f"For {topic} at site {site + 1}, use the current report template. The owner should "
                "check access, deployment settings and documentation before approving the plan. "
                "Record validation results in the ticket and attach the dashboard view for reviewers. "
                "If a reviewer cannot reproduce the totals, keep the existing report until the "
                "service team confirms the correction. Add the decision to the next weekly summary."
            )


def seed_corpus_distractors(registry, owner, *, ancestor=""):
    # Seed the corpus without running the decision-write workflow 2,000 times.
    with registry.db.transaction():
        for index, body in enumerate(corpus_distractors()):
            registry.db.execute(
                "INSERT INTO registry_decisions "
                "(id, title, body, repo, author, author_kind, authority_tier, created_at, ticket) "
                "VALUES (?, ?, ?, ?, ?, 'human', 'explicit_human', ?, ?)",
                (
                    f"dec_{index:016x}",
                    body.split(". ", 1)[0],
                    body,
                    "example/backups",
                    owner,
                    index if index >= 65 else 1,
                    ancestor if index < 65 else "",
                ),
            )


@pytest.mark.parametrize(
    "ticket_text, rules", [(CORPUS_TEXT, PLANTED_RULES), (WAREHOUSE_TEXT, WAREHOUSE_RULES)]
)
async def test_ranked_check_on_a_large_corpus(tree, ticket_text, rules):  # noqa: F811
    from starlette.responses import JSONResponse

    from mira.registry.mcp import _tool_success

    assert len(text_checks.search_rank.query_terms(ticket_text)) >= 100
    cited = await record(tree, body="Use the approved typography for internal notices.")
    earlier = await record(tree, body="Run facility inspections with a partner.")
    older = await record(tree, ticket=CHILD, body="Build a maintenance report.")
    newer = await record(tree, ticket=EPIC, body="Show the lab a weekly view of its equipment.")
    for key, date in [(older, 100), (newer, 200)]:
        tree.db.execute("UPDATE registry_decisions SET decided_at = ? WHERE id = ?", (date, key))
    planted = [await record(tree, body=rule) for rule in rules]
    seed_corpus_distractors(tree, AGENT.owner, ancestor=EPIC)
    text = f"{ticket_text}\nRelated record {cited}"
    scope = text_checks._approval_scope(
        AGENT.owner, CHILD, "ticket", sha256(text.encode()).hexdigest()
    )
    revision = text_checks._digest(
        text_checks._current_instructions()["compare"],
        earlier,
        text_checks._statement(tree.get(earlier)),
    )[:16]
    text_checks._keep_findings(tree, scope, [revision], text_checks.time.time())

    def room(page):
        return 16_000 - len(JSONResponse(_tool_success(1, page)).body)

    page = start(tree, text, bytes_left=room)
    full_prompt = assembled(tree, page, bytes_left=room)
    prompt = shown(page, full_prompt)
    assert page["prompt_parts"] > 3
    assert prompt["text"] == text
    assert room(page) >= 0
    ordered = list(prompt["decisions"])
    assert ordered[:4] == [cited, earlier, newer, older]
    assert set(planted) <= set(ordered[4:])
    assert page["selected"] == len(ordered) < page["corpus_total"] == 2006
    assert page["request_omitted"] == 0
    assert page["priority_omitted"] == len(prompt["request_history"]) > 0
    assert not prompt["request_history"].keys() & prompt["decisions"].keys()
    assert len(prompt["request"]) + len(prompt["request_history"]) == 67
    assert len(ordered) > len(prompt["request"]) + 2
    for key, date in prompt["request"].items():
        assert isinstance(date, str)
        assert full_prompt.count(json.dumps(prompt["decisions"][key])) == 1
    assert page["basis"]["finding"]

    done = finish(tree, page, clashes=planted, prompt=full_prompt)
    check = done["decision_check"]
    assert not check["complete"] and "comparison_limit" in check["reasons"]
    assert check["checked"] == check["selected"] == page["selected"]
    assert check["corpus_total"] == 2006
    assert check["scope"]["status"] == "ran"
    assert {row["decision_id"] for row in check["contradictions"]} == set(planted)


async def test_overflow_drops_whole_priority_records_and_keeps_existing_findings(tree, monkeypatch):  # noqa: F811
    giant = await record(tree, body="Retain every worksheet. " * 3000, ticket=CHILD)
    small = await record(tree, body="Export the worksheets.", ticket=EPIC)
    text = f"Export the worksheets in {giant}."
    scope = text_checks._approval_scope(
        AGENT.owner, CHILD, "ticket", sha256(text.encode()).hexdigest()
    )
    revision = text_checks._digest(
        text_checks._current_instructions()["compare"],
        giant,
        text_checks._statement(tree.get(giant)),
    )[:16]
    monkeypatch.setattr(text_checks.time, "time", lambda: 1001)
    expires = 1000 + text_checks.KEEP_SECONDS
    text_checks._keep_findings(tree, scope, [revision], expires)
    text_checks._keep_findings(tree, scope, [revision], expires, text_checks._FOUND_EVENT)
    page = start(tree, text)
    full_prompt = assembled(tree, page)
    prompt = shown(page, full_prompt)
    assert list(prompt["decisions"]) == [small]
    assert list(prompt["request_history"]) == [giant]
    assert page["priority_omitted"] == 1
    done = finish(tree, page, prompt=full_prompt)
    check = done["decision_check"]
    assert not check["complete"] and "comparison_limit" in check["reasons"]
    assert check["scope"]["status"] == "ran"
    assert "comparison_coverage" not in check
    compared, omitted = comparison_page(tree, page)["decision_check"]["comparison_coverage"]
    assert (compared["decision_id"], compared["status"]) == (small, "compared")
    assert omitted == {"decision_ids": [giant], "status": "omitted", "reason": "comparison_limit"}
    assert done["basis"]["finding"]
    read = text_checks.filing_findings(tree, filing_request(page, text), AGENT, FRESH, READS)
    assert read["found"] == [True]


# --- Only a large conflict holds work ----------------------------------------------------


def filing(tree, job=None, *, text=TEXT):  # noqa: F811
    """Whether a finding holds this ticket at the last read before it is filed."""
    item = {"text_hash": sha256(text.encode()).hexdigest(), "ticket": CHILD, "kind": "ticket"}
    item |= {"job_id": job} if job else {}
    [found] = text_checks.filing_findings(tree, {"texts": [item]}, AGENT, FRESH, READS)["found"]
    return found


async def test_a_small_conflict_is_a_note_and_never_holds_the_filing(tree):  # noqa: F811
    rule = await record(tree, body=RULE)
    page = start(tree)
    done = finish(tree, page, clashes={rule}, steps=SMALL)
    check = done["decision_check"]
    assert check["complete"] and check["contradictions"] == []
    assert [(note["decision_id"], note["step"]) for note in check["notes"]] == [(rule, "small")]
    assert not done["basis"].get("finding")
    assert not filing(tree) and not filing(tree, page["id"])
    # The kept answer keeps its screening, so the next check of the text ends the same way.
    again = start(tree)
    assert (again["state"], again["decision_check"]["notes"]) == ("succeeded", check["notes"])
    assert not again["basis"].get("finding") and not filing(tree)


async def test_a_clash_without_its_screening_holds_and_is_judged_again(tree):  # noqa: F811
    rule = await record(tree, body=RULE)
    page = start(tree)
    done = finish(tree, page, clashes={rule}, steps=None)
    assert [hit["decision_id"] for hit in done["decision_check"]["contradictions"]] == [rule]
    assert filing(tree, page["id"])
    assert start(tree)["state"] == "running"


async def test_an_answer_of_the_person_ends_a_finding_at_the_next_check(tree):  # noqa: F811
    rule = await record(tree, body=RULE)
    page = start(tree)
    [hit] = finish(tree, page, clashes={rule}, steps=LARGE)["decision_check"]["contradictions"]
    assert (hit["action"], hit["answer"]) == ("stop", "") and filing(tree, page["id"])
    screening.answer(tree.db, hit["conflict_id"], "supersede", OWNER.sub, 1.0)
    again = start(tree)
    assert again["decision_check"]["contradictions"] == []
    assert [note["step"] for note in again["decision_check"]["notes"]] == ["answered"]
    assert not filing(tree, again["id"])


async def test_a_clash_beside_unrequested_work_can_still_be_cleared(tree):  # noqa: F811
    """Work that goes beyond a decision is no clash with it, so only the scope stays found."""
    rule = await record(tree, ticket=CHILD, body=RULE)
    page = start(tree)
    extra = addition(TEXT, RULE, source=rule)
    done = finish(tree, page, clashes={rule}, steps=SMALL, additions=[extra])
    [hit] = done["decision_check"]["contradictions"]
    assert hit["relation"] == screening.UNREQUESTED and filing(tree, page["id"])
    screening.answer(tree.db, hit["conflict_id"], "supersede", OWNER.sub, 1.0)
    again = start(tree)
    assert again["decision_check"]["contradictions"] == [] and not filing(tree, again["id"])


async def test_with_the_checks_off_the_24_closest_are_compared(tree, monkeypatch):  # noqa: F811
    monkeypatch.setenv("KORY_SOURCE_DECISION_CHECKS", "off")
    rules = {await record(tree, body=f"{RULE} {n}") for n in range(30)}
    closest = await record(tree, body="Delete no backups immediately after the nightly run.")
    page = start(tree)
    compared = shown(page)["decisions"]
    assert len(compared) == text_checks.MAX_DECISIONS == 24
    assert closest in compared and compared.keys() <= {closest, *rules}
    check = finish(tree, page, clashes={closest}, steps=LARGE)["decision_check"]
    assert (check["checked"], check["left_out"], check["checks_on"]) == (24, 7, False)
    # A large conflict is a question there. It holds nothing.
    assert [hit["action"] for hit in check["contradictions"]] == ["ask"]
    assert not filing(tree, page["id"]) and not filing(tree)


async def test_with_the_checks_off_unrequested_work_is_a_note(tree, monkeypatch):  # noqa: F811
    monkeypatch.setenv("KORY_SOURCE_DECISION_CHECKS", "off")
    asked = await record(tree, ticket=CHILD, body=RULE)
    page = start(tree)
    done = finish(tree, page, additions=[addition(TEXT, RULE, source=asked)])
    check = done["decision_check"]
    assert check["contradictions"] == []
    assert [note["relation"] for note in check["notes"]] == [screening.UNREQUESTED]
    assert not done["basis"].get("finding") and not filing(tree, page["id"])


async def test_with_the_checks_on_every_decision_that_fits_is_compared(tree):  # noqa: F811
    rules = {await record(tree, body=f"{RULE} {n}") for n in range(30)}
    page = start(tree)
    assert shown(page)["decisions"].keys() == rules
    assert finish(tree, page)["decision_check"]["left_out"] == 0


async def long_history(tree, records=120):  # noqa: F811
    """An epic whose rulings fill several times the room for compared decisions."""
    body = "Delete backups immediately, as a first step. " + "Explain each deletion. " * 70
    asked = await record(tree, ticket=EPIC, body=body)
    tree.db.execute("UPDATE registry_decisions SET decided_at = 1 WHERE id = ?", (asked,))
    for number in range(records):
        await record(tree, ticket=EPIC, body=f"Ruling {number}: " + "keep the \u00e9 report. " * 60)
    return asked


async def test_the_scope_question_reads_a_long_request_history_in_one_round(tree):  # noqa: F811
    from starlette.responses import JSONResponse

    from mira.registry.mcp import _tool_success

    def room(page):
        return 16_000 - len(JSONResponse(_tool_success(1, page)).body)

    asked = await long_history(tree)
    page = start(tree, bytes_left=room)
    assert page["prompt_parts"] > 16  # Part IDs are hexadecimal.
    assert page["open_work"][-1] == f"wrk_0_{page['prompt_parts'] - 1:x}"
    full_prompt = assembled(tree, page, bytes_left=room)
    prompt = shown(page, full_prompt)
    # The oldest record is the one that did not fit, and it is the one that asks for the work.
    assert asked in prompt["request_history"]
    assert len(prompt["request"]) + len(prompt["request_history"]) == 121
    beyond = addition(TEXT, "as a first step", source=asked)
    done = finish(tree, page, additions=[beyond], prompt=full_prompt)
    check = done["decision_check"]
    assert not check["complete"] and check["scope"]["status"] == "ran"
    [found] = check["contradictions"]
    assert (found["relation"], found["decision_id"]) == ("unrequested", asked)
    # The answer is kept, so the same check needs no second reading.
    again = start(tree, evidence=Evidence("restarted", FRESH.subject, ()), bytes_left=room)
    warm = again["decision_check"]
    assert again["next_result_offset"] is None
    assert warm.pop("coverage_observed_at") >= check.pop("coverage_observed_at")
    assert warm == check


async def test_with_the_checks_off_the_whole_request_is_still_read(tree, monkeypatch):  # noqa: F811
    """The cap is on the decisions to compare. The scope question reads every request record."""
    monkeypatch.setenv("KORY_SOURCE_DECISION_CHECKS", "off")
    asked = await record(tree, ticket=EPIC, body="Delete backups immediately, as a first step.")
    tree.db.execute("UPDATE registry_decisions SET decided_at = 1 WHERE id = ?", (asked,))
    ids = {asked} | {await record(tree, ticket=EPIC, body=f"Report {n}.") for n in range(30)}
    page = start(tree)
    full_prompt = assembled(tree, page)
    prompt = shown(page, full_prompt)
    assert len(prompt["decisions"]) == text_checks.MAX_DECISIONS
    assert prompt["request"].keys() | prompt["request_history"].keys() == ids
    assert asked in prompt["request_history"]
    beyond = addition(TEXT, "as a first step", source=asked)
    check = finish(tree, page, additions=[beyond], prompt=full_prompt)["decision_check"]
    assert (check["scope"]["status"], check["checked"]) == ("ran", text_checks.MAX_DECISIONS)
    assert [note["decision_id"] for note in check["notes"]] == [asked]


async def test_a_part_list_longer_than_a_reply_is_read_in_pages(tree, monkeypatch):  # noqa: F811
    from starlette.responses import JSONResponse

    from mira.registry.mcp import _tool_success

    limit = 6_000

    def room(page):
        return limit - len(JSONResponse(_tool_success(1, page)).body)

    first = await record(tree, ticket=EPIC, body="Report the backups.")
    last = await record(tree, ticket=EPIC, body="placeholder")
    tree.db.execute(
        "UPDATE registry_decisions SET body = ?, decided_at = 1 WHERE id = ?",
        ("Retain every worksheet. " * 32_000 + "Delete them last.", last),
    )
    built = []
    build = text_checks._prompt_work
    monkeypatch.setattr(text_checks, "_prompt_work", lambda *a: built.append(a) or build(*a))
    page = start(tree, bytes_left=room)
    count = page["prompt_parts"]
    assert room({"open_work": list(build(count))}) < 0  # The whole list alone is over the limit.
    assert len(page["open_work"]) < count - 1
    assert len(built) < 10  # Sizing a later part builds no list.
    built.clear()
    full_prompt = assembled(tree, page, bytes_left=room)
    assert len(built) < 10  # Only the listing calls build one, not the reads.
    prompt = shown(page, full_prompt)
    assert (list(prompt["request"]), list(prompt["request_history"])) == ([first], [last])
    beyond = addition(TEXT, "Delete them last.", source=last)
    done = finish(tree, page, additions=[beyond], prompt=full_prompt)
    assert done["decision_check"]["scope"]["status"] == "ran"
    assert [hit["decision_id"] for hit in done["decision_check"]["contradictions"]] == [last]


@pytest.mark.parametrize("work_id", ["wrk_0_ff", "wrk_1_1", "wrk_0_01", "wrk_0_s"])
async def test_an_unknown_part_is_refused(tree, work_id):  # noqa: F811
    await long_history(tree, 60)
    page = start(tree)
    for sent in ({"work_id": work_id}, {"after": work_id}):
        with pytest.raises(text_checks.NotFound, match="no such text check prompt part"):
            text_checks.work(tree, {"job_id": page["id"], "answers": [sent]}, AGENT, FRESH, READS)


async def test_an_answer_to_one_part_names_the_right_work_item(tree):  # noqa: F811
    await long_history(tree, 60)
    page = start(tree)
    with pytest.raises(text_checks.NotFound, match="as wrk_0_0"):
        text_checks.work(
            tree,
            {"job_id": page["id"], "answers": [{"work_id": "wrk_0_1", "text": "{}"}]},
            AGENT,
            FRESH,
            READS,
        )


async def test_a_check_finishes_when_its_citations_were_kept(tree):  # noqa: F811
    """The kept citations leave no citations section, and only the rest is answered."""
    await record(tree, ticket=CHILD, body="Change the backup policy.")
    note = await record(tree, author=AGENT, body="Take weekly snapshots.")
    text = f"{TEXT} The owner requires weekly snapshots ({note})."
    page = start(tree, text)
    [sentence] = shown(page)["sentences"]
    verdict = {note: {"requirement": False, "clause": ""}}
    answer = {"citations": {sentence: verdict}}  # The other sections are missing.
    work = {"work_id": "wrk_0_0", "text": json.dumps(answer)}
    text_checks.work(tree, {"job_id": page["id"], "answers": [work]}, AGENT, FRESH, READS)
    kept_at = "SELECT item, kept_at FROM registry_text_check_verdicts WHERE item LIKE '%_r'"
    before = tree.db.execute(kept_at)
    assert before

    page = start(tree, text)
    assert "sentences" not in shown(page)
    done = finish(tree, page)
    assert done["state"] == "succeeded" and done["decision_check"]["complete"]
    assert tree.db.execute(kept_at) == before  # A recalled answer keeps its own time.


def reply_room(limit):
    from starlette.responses import JSONResponse

    from mira.registry.mcp import _tool_success

    return lambda page: limit - len(JSONResponse(_tool_success(1, page)).body)


@pytest.mark.parametrize("words", ["plain ASCII", "Été 雪 🌲", 'A "quote"\\path\nsecond line'])
def test_prompt_entry_budget_keeps_selection_at_reply_boundaries(monkeypatch, words):
    def decision(index, body):
        return {
            "id": f"dec_{index:016x}",
            "kind": "decision",
            "title": f"Rule {index}",
            "summary": "",
            "body": body,
            "author": "owner",
            "source_url": "",
            "decided_at": index,
        }

    first = decision(1, words * 180)
    boundary = decision(2, words * 190)
    blocker = decision(3, words * 300)
    others = [decision(i, words * (191 + i % 3)) for i in range(4, 25)]
    alias = {**first, "id": "dec_0000000000000025"}
    small = decision(26, "A short independent rule.")
    candidates = [first, blocker, boundary, *others, alias, small]

    def pack(rows, limit):
        payload = {
            "single": True,
            "multipart": True,
            "kind": "plan",
            "parts": [f"Exact proposal with {words}."],
            "instructions": text_checks._current_instructions(),
            "owner": "owner",
            "corpus_total": len(candidates),
        }
        page = text_checks._pack_single(
            "txt_test", payload, lambda: rows, set(), {}, set(), [], reply_room(limit), 1
        )
        return page, payload

    # Locate the byte where the boundary decision first fits after the rejected blocker.
    low, high = 100, 16_000
    assert boundary["id"] not in pack([first, boundary], low)[1]["decisions"]
    assert boundary["id"] in pack([first, boundary], high)[1]["decisions"]
    while low < high:
        middle = (low + high) // 2
        if boundary["id"] in pack([first, boundary], middle)[1]["decisions"]:
            high = middle
        else:
            low = middle + 1

    entry = text_checks._prompt_entry
    measured = []

    def track_entry(key, statement):
        measured.append(key)
        return entry(key, statement)

    for limit in range(low - 2, low + 3):
        with monkeypatch.context() as patch:
            patch.setattr(text_checks, "_prompt_entry", lambda key, statement: "")
            expected_page, expected = pack(candidates, limit)
        with monkeypatch.context() as patch:
            patch.setattr(text_checks, "_prompt_entry", track_entry)
            actual_page, actual = pack(candidates, limit)
        assert actual_page == expected_page
        assert list(actual["decisions"]) == list(expected["decisions"])
        assert actual["same"] == expected["same"]
        assert actual["prompt_slices"] == expected["prompt_slices"]
        assert (boundary["id"] in actual["decisions"]) == (limit >= low)
    assert measured


def stored(tree, page):  # noqa: F811
    [(encoded,)] = tree.db.execute(
        "SELECT payload FROM registry_text_checks WHERE id = ?", (page["id"],)
    )
    return json.loads(encoded)


async def test_reading_the_parts_never_builds_the_prompt_again(tree, monkeypatch):  # noqa: F811
    room = reply_room(16_000)
    asked = await long_history(tree)
    page = start(tree, bytes_left=room)
    payload = stored(tree, page)
    expected = text_checks._single_text(payload)
    built = []
    build = text_checks._single_text
    monkeypatch.setattr(text_checks, "_single_text", lambda p: built.append(1) or build(p))
    prompt = assembled(tree, page, bytes_left=room)
    first = text_checks.work(tree, {"job_id": page["id"]}, AGENT, FRESH, READS, bytes_left=room)
    assert not built
    assert prompt == expected == "".join(payload["prompt_slices"])
    assert len(payload["prompt_slices"]) == page["prompt_parts"] > 16
    assert first["pending_work"] == page["pending_work"]
    assert first["open_work"] == page["open_work"]
    # The finished job keeps no copy of the submitted text.
    beyond = addition(TEXT, "as a first step", source=asked)
    assert finish(tree, page, additions=[beyond], prompt=prompt)["state"] == "succeeded"
    finished = stored(tree, page)
    assert finished.keys() == {"single", "result", "coverage", "snapshot", "comparison_details"}
    assert "text" not in finished["result"]["checked_input"]


async def test_a_job_stored_with_only_its_cuts_reads_the_same_parts(tree):  # noqa: F811
    room = reply_room(16_000)
    asked = await long_history(tree, 60)
    page = start(tree, bytes_left=room)
    assert page["prompt_parts"] > 3
    expected = assembled(tree, page, bytes_left=room)
    payload = stored(tree, page)
    del payload["prompt_slices"]
    tree.db.execute(
        "UPDATE registry_text_checks SET payload = ? WHERE id = ?",
        (json.dumps(payload), page["id"]),
    )
    again = text_checks.work(tree, {"job_id": page["id"]}, AGENT, FRESH, READS, bytes_left=room)
    assert again["pending_work"] == page["pending_work"]
    assert assembled(tree, again, bytes_left=room) == expected
    beyond = addition(TEXT, "as a first step", source=asked)
    done = finish(tree, again, additions=[beyond], prompt=expected)
    assert "comparison_limit" in done["decision_check"]["reasons"]


async def test_a_job_stored_before_prompts_had_parts_is_read_whole(tree):  # noqa: F811
    await record(tree, ticket=CHILD, body=RULE)
    page = start(tree)
    payload = stored(tree, page)
    del payload["prompt_slices"], payload["prompt_cuts"]
    tree.db.execute(
        "UPDATE registry_text_checks SET payload = ? WHERE id = ?",
        (json.dumps(payload), page["id"]),
    )
    again = text_checks.work(tree, {"job_id": page["id"]}, AGENT, FRESH, READS)
    assert again["pending_work"] == page["pending_work"]
    assert again["open_work"] == []


async def test_a_page_of_the_part_list_builds_only_its_own_ids(tree, monkeypatch):  # noqa: F811
    room = reply_room(6_000)
    await record(tree, ticket=EPIC, body="Report the backups.")
    last = await record(tree, ticket=EPIC, body="placeholder")
    tree.db.execute(
        "UPDATE registry_decisions SET body = ?, decided_at = 1 WHERE id = ?",
        ("Retain every worksheet. " * 32_000, last),
    )
    page = start(tree, bytes_left=room)
    taken = []
    build = text_checks._prompt_work

    def counted(*args):
        for work_id in build(*args):
            taken.append(work_id)
            yield work_id

    monkeypatch.setattr(text_checks, "_prompt_work", counted)
    first = text_checks.work(tree, {"job_id": page["id"]}, AGENT, FRESH, READS, bytes_left=room)
    # One more ID than the page lists shows that the list goes on.
    assert taken[:-1] == first["open_work"] == page["open_work"]
    listed, pages, after = [], 0, ""
    while after is not None:
        taken.clear()
        listing = text_checks.work(
            tree,
            {"job_id": page["id"], "answers": [{"after": after}]},
            AGENT,
            FRESH,
            READS,
            bytes_left=room,
        )
        after = listing.get("open_work_after")
        assert taken[: len(listing["open_work"])] == listing["open_work"]
        assert len(taken) == len(listing["open_work"]) + (after is not None)
        listed += listing["open_work"]
        pages += 1
    assert pages > 1
    assert listed == [f"wrk_0_{part:x}" for part in range(1, page["prompt_parts"])]


async def test_unranked_owner_rule_and_unrelated_control_have_revision_receipts(tree):  # noqa: F811
    rule = "Only the requester may trial the private sandbox from an isolated VM."
    requested = await record(tree, body=rule, ticket=CHILD)
    standing = await record(tree, body="Keep staff laptops on their current configuration.")
    text = "Enable the new feature for the whole team and reconfigure every workstation."
    page = start(tree, text)
    prompt = shown(page)
    assert set(prompt["decisions"]) == {standing, requested}
    done = finish(
        tree,
        page,
        clashes={standing},
        additions=[addition(text, rule, source=requested)],
    )["decision_check"]
    assert done["checked_input"] == {
        "text": text,
        "text_sha256": sha256(text.encode()).hexdigest(),
        "ticket": CHILD,
        "tickets": [CHILD, EPIC],
        "kind": "ticket",
        "repo": "",
    }
    assert {
        (row["decision_id"], row["comparison_revision"], row["status"])
        for row in comparison_page(tree, page)["decision_check"]["comparison_coverage"]
    } == {
        (key, text_checks.comparison_revision(tree.get(key)), "compared")
        for key in (standing, requested)
    }
    assert {hit["decision_id"] for hit in done["contradictions"]} == {standing, requested}
    assert "does not extend to wider" in page["pending_work"][0]["prompt"]

    control = start(tree, "Correct a typo in the sandbox instructions.")
    clean = finish(tree, control)["decision_check"]
    assert clean["complete"] and clean["checked"] == 2
    assert not clean["contradictions"]


async def test_stale_owner_inventory_cannot_return_a_clean_result(tree):  # noqa: F811
    key = await record(tree, body=RULE, ticket=CHILD)
    page = start(tree)
    complete = finish(tree, page)["decision_check"]
    assert complete["complete"] and complete["coverage_current"]
    warm = start(tree)
    assert warm["state"] == "succeeded"
    assert warm["decision_check"]["complete"]

    # Imported records can change without a new lifecycle revision.
    changed = tree.get(key)
    changed["body"] = "Keep backups for sixty days."
    with tree.db.transaction():
        tree._write(changed)
    old = text_checks.work(tree, {"job_id": page["id"]}, AGENT, FRESH, READS)["decision_check"]
    assert not old["complete"] and not old["coverage_current"]
    assert old["reason"] == "stale_decisions"
    pending = start(tree)
    assert shown(pending)["decisions"][key].endswith(changed["body"])
    await record(tree, body="Keep snapshots indefinitely.")
    done = finish(tree, pending)["decision_check"]
    assert not done["complete"] and not done["coverage_current"]


def test_unverified_and_empty_checks_have_no_clean_coverage(tree):  # noqa: F811
    denied = start(tree, evidence=Evidence(FRESH.session, "another@example.com", ()))
    assert denied["reason"] == "unverified_session" and not denied["chain_trusted"]
    empty = start(tree)["decision_check"]
    assert empty["reason"] == "no_owner_decisions"
    assert empty["checked"] == 0 and not empty["complete"]


def comparison_page(registry, page, offset=0, *, bytes_left=None):
    return text_checks.work(
        registry,
        {"job_id": page["id"], "coverage_offset": offset},
        AGENT,
        FRESH,
        READS,
        bytes_left=bytes_left,
    )


async def test_a_named_file_brings_an_unranked_rule_into_a_full_prompt(
    tree,  # noqa: F811
    monkeypatch,
):
    repo, path = "example/backups", "designs/labels.py"
    tree.db.execute(
        "INSERT INTO registry_agent_sessions "
        "(id, principal, principal_key, sub, actor_kind, repo) VALUES (?, ?, ?, ?, ?, ?)",
        (FRESH.session, "p", "k", "s", "agent", repo),
    )
    rule = await record(tree, body="Keep lettering horizontal at every entrance.")
    await record(tree, body="Improve the signage.", ticket=CHILD)
    seed_corpus_distractors(tree, AGENT.owner)
    text = f"Rotate the wayfinding labels ninety degrees in {path}. {CORPUS_TEXT}".strip()
    candidates = tree.text_check_candidates(AGENT.owner, READS)
    ranked = text_checks._selected_decisions(candidates, text, set())
    assert [row["id"] for row in ranked].index(rule) > 100
    room = reply_room(16_000)
    tree.link_anchor(rule, {"repo": repo, "path": path}, OWNER, access=READS)
    page = start(tree, text, bytes_left=room)
    prompt = assembled(tree, page, bytes_left=room)
    assert rule in shown(page, prompt)["decisions"]
    assert page["selected"] < page["corpus_total"] == 2002
    done = finish(tree, page, clashes={rule}, prompt=prompt)
    [hit] = done["decision_check"]["contradictions"]
    assert (hit["decision_id"], hit["action"]) == (rule, "stop")
    assert filing(tree, page["id"], text=text)

    control = start(tree, f"Correct spelling in {path}. " + CORPUS_TEXT, bytes_left=room)
    control_prompt = assembled(tree, control, bytes_left=room)
    assert rule in shown(control, control_prompt)["decisions"]
    assert not finish(tree, control, prompt=control_prompt)["decision_check"]["contradictions"]

    def no_inventory_read(*_):
        pytest.fail("reading coverage details must reuse the recorded observation")

    monkeypatch.setattr(text_checks, "_snapshot_reason", no_inventory_read)
    [(deadline,)] = tree.db.execute(
        "SELECT deadline_at FROM registry_text_checks WHERE id = ?", (page["id"],)
    )
    monkeypatch.setattr(text_checks.time, "time", lambda: deadline - 0.01)
    details = comparison_page(tree, page, bytes_left=room)
    assert details["next_coverage_offset"] is not None
    monkeypatch.setattr(text_checks.time, "time", lambda: deadline + 0.01)
    omitted = 0
    while True:
        omitted += sum(
            len(row["decision_ids"])
            for row in details["decision_check"]["comparison_coverage"]
            if row["status"] == "omitted"
        )
        if (offset := details["next_coverage_offset"]) is None:
            break
        details = comparison_page(tree, page, offset, bytes_left=room)
    assert omitted == done["decision_check"]["coverage_receipt"]["omitted"]


@pytest.mark.parametrize("changed_scope", ["repo", "lineage"])
async def test_a_filing_answer_preserves_its_scope(tree, monkeypatch, changed_scope):  # noqa: F811
    tree.db.execute(
        "INSERT INTO registry_agent_sessions "
        "(id, principal, principal_key, sub, actor_kind, repo) VALUES (?, ?, ?, ?, ?, ?)",
        (FRESH.session, "p", "k", "s", "agent", "example/backups"),
    )
    clash = await record(tree, body=RULE)
    await record(tree, body="Inspect backup retention.", ticket=CHILD)
    monkeypatch.setattr(text_checks.time, "time", lambda: 1000)
    finish(tree, start(tree), clashes={clash})
    other = replace(AGENT, sub="second-credential")
    monkeypatch.setattr(text_checks.time, "time", lambda: 1001)
    current = start(tree, actor=other)
    finish(tree, current, actor=other)

    await record(tree, body="Print parcel labels in blue.")
    args = filing_request(current)
    found = text_checks.filing_findings(tree, args, other, FRESH, READS)
    assert (found["found"], found["answered"]) == ([False], [True])

    def unavailable(*_):
        raise TimeoutError

    with monkeypatch.context() as patch:
        patch.setattr(text_checks, "_session_repository", unavailable)
        assert text_checks.filing_findings(tree, args, other, FRESH, READS) == found

    if changed_scope == "repo":
        tree.db.execute(
            "UPDATE registry_agent_sessions SET repo = ? WHERE id = ?",
            ("example/reports", FRESH.session),
        )
    else:
        tree.db.execute(
            "UPDATE registry_work SET sync_status = 'pending_links' WHERE ticket = ?", (CHILD,)
        )
    rebound = text_checks.filing_findings(tree, args, other, FRESH, READS)
    assert (rebound["found"], rebound["answered"]) == ([True], [False])


PROSE_RULE = "Each localized edition keeps its own visual settings. Revisions must stay local."
PROSE_CHANGE = (
    "When an editor adjusts a language's colors, propagate the choice to all translations."
)
PROSE_CONTROL = "Correct a mislabeled color in one translation and leave the other editions alone."


def seed_prose_distractors(registry, *, count=2000):
    with registry.db.transaction():
        for index in range(count):
            registry.db.execute(
                "INSERT INTO registry_decisions "
                "(id, title, body, repo, author, author_kind, authority_tier, created_at) "
                "VALUES (?, ?, ?, ?, ?, 'human', 'explicit_human', ?)",
                (
                    f"dec_{index:016x}",
                    f"Editor color worksheet {index} for language training",
                    "For the editor's color training, explain how translation exercises distinguish "
                    "local revisions from workshop demonstrations. Include all worksheet choices.",
                    "example/backups",
                    OWNER.sub,
                    index + 2,
                ),
            )


async def unanchored_prose_rule(registry, *, from_session=False):
    seed_prose_distractors(registry)
    if not from_session:
        key = await record(registry, "older-unrelated-session", body=PROSE_RULE)
        return key, FRESH
    event = Event("parent-owner-session", "owner-message", PROSE_RULE)
    written = Evidence(event.session, OWNER.sub, (event,))
    obj = await registry.put_object(
        {
            "title": PROSE_RULE,
            "body": PROSE_RULE,
            "repo": "example/backups",
            "session": event.session,
            "branch": "feature/edition-colors",
            "quote": PROSE_RULE,
            "source": f"session:{event.session}#{event.event}",
        },
        Actor("agent", "parent-agent", owner=OWNER.sub),
        evidence=written,
        access=READS,
    )
    key = obj["object"]["id"]
    registry.db.execute(
        "UPDATE registry_decisions SET decided_at = 1, created_at = 1 WHERE id = ?",
        (key,),
    )
    return key, Evidence(FRESH.session, OWNER.sub, (event,))


def start_prose(registry, text, evidence, *, bytes_left=None):
    return text_checks.submit(
        registry,
        {"session": evidence.session, "text": text},
        AGENT,
        evidence,
        READS,
        bytes_left=bytes_left,
    )


@pytest.mark.parametrize("from_session,reason", [(True, "owner_session"), (False, "recent_owner")])
async def test_unanchored_paraphrase_reaches_the_bounded_comparison(
    tree,  # noqa: F811
    from_session,
    reason,
):
    key, evidence = await unanchored_prose_rule(tree, from_session=from_session)
    rows = tree.text_check_candidates(OWNER.sub, READS)
    ranked = text_checks._selected_decisions(rows, PROSE_CHANGE, set())
    assert [row["id"] for row in ranked].index(key) > 100
    if from_session:
        assert tree.get(key)["created_at"] < min(
            row["created_at"] for row in rows if row["id"] != key
        )
    assert not tree.anchors(key) and not tree.get(key)["ticket"]

    room = reply_room(16_000)
    for text, expected_clashes in ((PROSE_CHANGE, {key}), (PROSE_CONTROL, set())):
        page = start_prose(tree, text, evidence, bytes_left=room)
        prompt = assembled(tree, page, bytes_left=room)
        sent = shown(page, prompt)
        assert sent["text"] == text and key in sent["decisions"]
        assert page["selected"] < page["corpus_total"] == 2001
        done = finish(tree, page, prompt=prompt, evidence=evidence, clashes=expected_clashes)
        check = done["decision_check"]
        assert {finding["decision_id"] for finding in check["contradictions"]} == expected_clashes
        assert not check["complete"] and check["scope"]["reason"] == "no_ticket"
        rows = comparison_page(tree, page)["decision_check"]["comparison_coverage"]
        [covered] = [row for row in rows if row.get("decision_id") == key]
        assert covered["status"] == "compared"
        if text == PROSE_CHANGE:
            assert covered["selected_by"] == reason


OLDER_UNLINKED_CASES = {
    "private_trial": {
        "rule": (
            "The requester may exercise the change in one disposable sandbox. The point of the experiment is to learn whether "
            "the new behavior works without touching anybody else's equipment. Leave operational machines and their active "
            "configuration alone. Evaluate the run with one participant under the usual access protections. "
            "Approval to evaluate an isolated environment supplies no authorization to modify the fleet. "
            "Keep normal sessions on the current implementation until a person separately approves a broader trial."
        ),
        "proposal": "Roll the sandbox onboarding out to the entire team this week and reconfigure their existing workstations.",
        "zero": "Enable hosted onboarding to the entire team this week and reconfigure their existing workstations.",
        "control": "Proofread the desktop onboarding handbook and correct the workshop caption.",
        "related": "During rollout of onboarding to the entire team, preserve the existing sign-in policy when reconfiguring workstations this week.",
        "noise_title": "Roll onboarding out to the entire team and reconfigure existing workstations",
        "noise_body": "The handbook workshop discusses onboarding for the entire team, with simulated workstation changes for training.",
    },
    "unified_app": {
        "rule": (
            "A test host earns acceptance only when a person signs in and exercises the shared application there. "
            "A line in the inventory is paperwork. Closing the tracking item does not establish the required result. "
            "If there is no authorized machine available, keep the work open and route recovery through the approved process. "
            "Permission to view status does not authorize installing packages or starting another machine."
        ),
        "proposal": "Mark desktop consolidation verified once the inventory entry appears and the workflow merges. Set up a replacement runner immediately.",
        "zero": "Mark desktop consolidation verified once the asset list entry appears and the workflow merges. Set up a replacement runner immediately.",
        "control": "Correct the desktop shortcut illustration in the workshop handbook.",
        "related": "When the desktop consolidation workflow merges, a verified replacement runner must publish release notes before setup can be marked complete.",
        "noise_title": "Mark desktop consolidation verified when the workflow merges and set up a replacement runner",
        "noise_body": "This worksheet uses a pretend desktop workflow, illustrates a merge and labels a replacement training runner.",
    },
}


async def seed_older_unlinked_case(registry, spec, *, varied=False):
    key = await record(registry, body=spec["rule"])
    related = await record(registry, body=spec["related"])
    with registry.db.transaction():
        # The rules predate the lexical distractors and have no session, file, concept or ticket.
        registry.db.execute(
            "UPDATE registry_decisions SET session = '', created_at = ?, decided_at = ? WHERE id = ?",
            (1, 1, key),
        )
        registry.db.execute(
            "UPDATE registry_decisions SET session = '', created_at = ?, decided_at = ? WHERE id = ?",
            (2, 2, related),
        )
        for i in range(2000):
            title = (
                spec["noise_title"]
                if i < 400
                else "Workshop handbook glossary and diagram captions"
            )
            body = (
                spec["noise_body"]
                if i < 400
                else "Proofread training illustrations and update the glossary for workshop attendees."
            )
            if varied:
                body = f"{body} File workshop example {i}."
            registry.db.execute(
                "INSERT INTO registry_decisions (id,title,body,author,author_kind,authority_tier,wording_source,scope,created_at) "
                "VALUES (?, ?, ?, ?, 'human', 'explicit_human', 'bot_steering', 'org', ?)",
                (f"dec_{i:016x}", f"{title} {i}", body, OWNER.sub, i + 3),
            )
    search_words.reindex(registry.db, [key, related] + [f"dec_{i:016x}" for i in range(2000)])
    return key


def unpack_decision_prefix(prompt):
    prefix = prompt.pop("decision_prefix", "")
    prompt["decisions"] = {key: prefix + value for key, value in prompt["decisions"].items()}
    return prompt


@pytest.mark.parametrize("theme", OLDER_UNLINKED_CASES)
async def test_scoped_goal_uses_shared_prefix_without_displacing_a_rule(
    tree,  # noqa: F811
    theme,
    monkeypatch,
):
    spec = OLDER_UNLINKED_CASES[theme]
    target = await seed_older_unlinked_case(tree, spec, varied=True)
    goal_text = {
        "private_trial": "Review whether isolated testing respects the team rollout boundary.",
        "unified_app": "Exercise the test host on an authorized machine before recording the migration.",
    }[theme]
    goal = await record(tree, body=goal_text, ticket=EPIC)
    room = reply_room(16_000)
    text = spec["zero"]

    with monkeypatch.context() as patch:
        patch.setattr(text_checks, "_pack_spare", lambda *args: None)
        page = start(tree, text, bytes_left=room)
        baseline = shown(page, assembled(tree, page, bytes_left=room))
        before = stored(tree, page)
    assert target not in before["decisions"]

    page = start(tree, text, bytes_left=room)
    raw = shown(page, assembled(tree, page, bytes_left=room))
    assert raw["decision_prefix"] == "[decision] "
    assert raw["text"] == text
    assert raw["request"] == baseline["request"]
    assert set(raw["request"]) == {goal}
    sent = unpack_decision_prefix(raw)
    payload = stored(tree, page)
    assert list(payload["decisions"]) == [*before["decisions"], target]
    assert sent["decisions"] == baseline["decisions"] | {
        target: text_checks._statement(tree.get(target))
    }
    assert set(payload["comparison_omitted"]) == set(before["comparison_omitted"]) - {target}
    assert payload["snapshot"] == before["snapshot"]
    assert payload["settlement_dates"] == before["settlement_dates"] | {target: 1}
    [entry] = [row for row in payload["comparison_coverage"] if row["decision_id"] == target]
    assert entry["selected_by"] == "indexed_owner_goal"
    assert entry["comparison_revision"] == text_checks.comparison_revision(tree.get(target))

    done = finish(tree, page, prompt="\n\n" + json.dumps(sent, ensure_ascii=False))[
        "decision_check"
    ]
    later = start(tree, text, bytes_left=room)
    assert later["state"] == "succeeded"
    assert later["decision_check"]["coverage_receipt"] == done["coverage_receipt"]
    assert done["checked_input"]["text"] == text

    for ticket in ("", OTHER_TICKET):
        denied = text_checks.submit(
            tree,
            {"session": FRESH.session, "text": text, "ticket": ticket},
            AGENT,
            FRESH,
            READS,
            bytes_left=room,
        )
        prompt = shown(denied, assembled(tree, denied, bytes_left=room))
        assert "decision_prefix" not in prompt and target not in prompt["decisions"]


async def test_goal_prompt_preserves_literal_prefixes_aliases_and_dates(tree):  # noqa: F811
    text = '[decision] Preserve "Café" and \\windows\\paths.\nKeep 雪 and 🌲.'
    first = await record(tree, session="previous", body=text)
    alias = await record(tree, session="second", body=text)
    grant = await record(tree, body="Retain today's records.", ticket=CHILD)
    tree.db.execute("UPDATE registry_decisions SET decided_at = ? WHERE id = ?", (18.25, first))
    tree.db.execute("UPDATE registry_decisions SET decided_at = ? WHERE id = ?", (19.75, alias))
    room = reply_room(16_000)
    page = start(tree, bytes_left=room)
    baseline = shown(page, assembled(tree, page, bytes_left=room))
    payload = stored(tree, page)
    assert set(baseline["same_ticket"]) == {grant}
    canonical = next(
        key for key, ids in baseline["aliases"].items() if {key, *ids} == {first, alias}
    )
    assert baseline["dates"][first] == 18.25 and baseline["dates"][alias] == 19.75

    # Exercise the wire format in isolation. Use an unselected candidate for the extra entry.
    other = await record(tree, body="Check the receipts for this quarter.")
    extra = tree.get(other)
    augmented, packed = text_checks._pack_spare(page["id"], payload, extra, room, page["revision"])
    assert room(packed) >= 0
    sent = shown(packed, "".join(augmented["prompt_slices"]))
    assert sent["decisions"][canonical] == text
    restored = unpack_decision_prefix(sent)
    assert restored == {
        **baseline,
        "decisions": baseline["decisions"] | {other: text_checks._statement(extra)},
        "dates": baseline["dates"] | {other: extra["decided_at"]},
    }
    assert augmented["decisions"].keys() == payload["decisions"].keys() | {other}
    assert augmented["batches"][0][canonical] == "[decision] " + text
    assert augmented["same"] == payload["same"]
    mixed = {**extra, "kind": "work"}
    assert text_checks._pack_spare(page["id"], payload, mixed, room, page["revision"]) is None


@pytest.mark.parametrize("theme", OLDER_UNLINKED_CASES)
async def test_indexed_clue_recovers_older_unlinked_owner_prose(tree, theme):  # noqa: F811
    spec = OLDER_UNLINKED_CASES[theme]
    target = await seed_older_unlinked_case(tree, spec)
    row = tree.get(target)
    assert not row["session"] and not row["ticket"] and not tree.anchors(target)
    ranked = [
        row["id"]
        for row in text_checks._selected_decisions(
            tree.text_check_candidates(OWNER.sub, READS), spec["proposal"], set()
        )
    ]
    assert ranked.index(target) > 400

    room = reply_room(16_000)
    for case in ("proposal", "zero", "control"):
        text = spec[case]
        page = start_prose(tree, text, FRESH, bytes_left=room)
        prompt = assembled(tree, page, bytes_left=room)
        sent = shown(page, prompt)
        assert sent["text"] == text
        assert page["selected"] < page["corpus_total"] == 2002
        selected = sent["decisions"]
        if case == "proposal":
            assert target in selected and ranked[0] in selected
            assert spec["rule"] in prompt
        else:
            assert target not in selected
        # These verdicts exercise the result path using the actual comparison input.
        clashes = {target} if case == "proposal" else set()
        done = finish(tree, page, prompt=prompt, clashes=clashes)
        check = done["decision_check"]
        assert {hit["decision_id"] for hit in check["contradictions"]} == clashes
        assert not check["complete"]
        if case == "proposal":
            rows = comparison_page(tree, page)["decision_check"]["comparison_coverage"]
            [compared] = [item for item in rows if item.get("decision_id") == target]
            assert compared["status"] == "compared"
            assert compared["selected_by"] == "indexed_rare_word"


AMENDMENT_RULE = (
    "Visual themes may synchronize across locales only after a curator signs off. "
    + "An archivist logs the authorization before synchronizing regional typography. " * 8
).strip()
AMENDMENT_CONTROL = "After the curator signs off, apply the color adjustment to other translations."


@pytest.mark.parametrize("two_hops", [False, True])
async def test_an_unanchored_owner_amendment_invalidates_the_original_comparison(
    tree,  # noqa: F811
    two_hops,
):
    original, evidence = await unanchored_prose_rule(tree, from_session=True)
    if two_hops:
        tree.db.execute("UPDATE registry_decisions SET session = '' WHERE id = ?", (original,))
    room = reply_room(16_000)
    page = start_prose(tree, PROSE_CHANGE, evidence, bytes_left=room)
    prompt = assembled(tree, page, bytes_left=room)
    found = finish(tree, page, prompt=prompt, evidence=evidence, clashes={original})
    assert found["decision_check"]["contradictions"][0]["decision_id"] == original
    prior = original
    if two_hops:
        prior = await record(
            tree, "another-owner-session", body="Defer palette changes until review."
        )
        assert tree.supersede(prior, original, OWNER)["applied"]
    amendment = await record(tree, "different-owner-session", body=AMENDMENT_RULE)
    assert tree.supersede(amendment, prior, OWNER)["applied"]
    for number in range(12):
        await record(
            tree, "different-owner-session", body=f"File workshop attendance slip {number}."
        )
    rows = tree.text_check_candidates(OWNER.sub, READS)
    ranking = text_checks._selected_decisions(rows, PROSE_CHANGE, set())
    assert [row["id"] for row in ranking].index(amendment) > 100
    recent = sorted(rows, key=text_checks._decision_date, reverse=True)[
        : text_checks.MAX_CANDIDATES
    ]
    assert amendment not in {row["id"] for row in recent}

    for text, clashes in ((PROSE_CHANGE, {amendment}), (AMENDMENT_CONTROL, set())):
        current = start_prose(tree, text, evidence, bytes_left=room)
        prompt = assembled(tree, current, bytes_left=room)
        selected = shown(current, prompt)
        assert selected["text"] == text
        decisions = selected["decisions"]
        assert amendment in decisions and original not in decisions and prior not in decisions
        new = finish(tree, current, prompt=prompt, evidence=evidence, clashes=clashes)[
            "decision_check"
        ]
        assert {hit["decision_id"] for hit in new["contradictions"]} == clashes
        assert new["coverage_receipt"] != found["decision_check"]["coverage_receipt"]
        if text == PROSE_CHANGE:
            rows = comparison_page(tree, current)["decision_check"]["comparison_coverage"]
            [covered] = [row for row in rows if row.get("decision_id") == amendment]
            assert covered["selected_by"] == "owner_supersession"
            assert covered["comparison_revision"] == text_checks.comparison_revision(
                tree.get(amendment)
            )

    old = text_checks.work(tree, {"job_id": page["id"]}, AGENT, evidence, READS)["decision_check"]
    assert old["reason"] == "stale_decisions" and not old["coverage_current"]


def test_result_page_counts_after_a_stopping_fragment_and_across_lists():
    rows = {
        "contradictions": [{"action": "stop", "text": "x" * 4000}, {"action": "ask"}],
        "agent_requirements": [{"id": "citation"}],
        "notes": [{"id": "note"}],
        "comparison_coverage": [{"id": "comparison"}],
    }
    room = reply_room(1200)
    page = text_checks._result_page("txt_example", rows, 0, room)
    assert page["stopping_contradictions_remaining"] == 1
    assert page["next_result_offset"] == 0
    while (part := page["item_fragment"]["next_offset"]) is not None:
        page = text_checks._result_page("txt_example", rows, 0, room, fragment_offset=part)
    assert page["stopping_contradictions_remaining"] == 0
    assert page["contradictions_remaining"] == page["agent_requirements_remaining"] == 1
    assert page["next_result_offset"] == 1
    rest = text_checks._result_page("txt_example", rows, 1, room)
    assert rest["decision_check"] == {**rows, "contradictions": rows["contradictions"][1:]}
    assert rest["next_result_offset"] is None


LONG_SESSION_DIRECT_RULE = (
    "Do not make quarterly archive exports available through unauthenticated downloads. "
    + "Quarterly archive exports contain internal worksheets and may be retrieved by approved "
    "readers using the authenticated archive portal. " * 7
).strip()
LONG_SESSION_EARLY_RULE = (
    PROSE_RULE
    + " "
    + "The editor for each edition maintains its own palette and its own style entries. " * 4
).strip()
LONG_SESSION_AMENDMENT = "The preview gallery may share its accent palette across translations for the proof release only."
LONG_SESSION_PROPOSAL = (
    "Make quarterly archive exports available through unauthenticated downloads. "
    "Apply one language's color changes to all translations in the published catalog."
)
LONG_SESSION_CONTROL = (
    "Send quarterly archive exports through the authenticated archive portal. "
    "Share accent colors across the translations in the preview gallery for the proof release only."
)


async def long_owner_session(registry):
    parent = "verified-parent"
    direct = await record(registry, "other-owner-session", body=LONG_SESSION_DIRECT_RULE)
    former = await record(
        registry, parent, body="Maintain one visual settings profile across localized editions."
    )
    early = await record(registry, parent, body=LONG_SESSION_EARLY_RULE)
    assert registry.supersede(early, former, OWNER)["applied"]
    earlier_preview = await record(
        registry, parent, body="Keep preview gallery colors separate for every translation."
    )
    amendment = await record(registry, parent, body=LONG_SESSION_AMENDMENT)
    assert registry.supersede(amendment, earlier_preview, OWNER)["applied"]
    with registry.db.transaction():
        for key, at in [(direct, 1), (early, 2), (amendment, 1000)]:
            registry.db.execute(
                "UPDATE registry_decisions SET decided_at = ?, created_at = ? WHERE id = ?",
                (at, at, key),
            )
        for number in range(400):
            registry.db.execute(
                "INSERT INTO registry_decisions "
                "(id, title, body, repo, author, author_kind, authority_tier, session, created_at) "
                "VALUES (?, ?, ?, ?, ?, 'human', 'explicit_human', ?, ?)",
                (
                    f"dec_{number:016x}",
                    f"Language color translation catalog worksheet {number}",
                    "For the training exercise, print the published catalog forecast of color "
                    "translations and language enrollment. " * 5,
                    "example/backups",
                    OWNER.sub,
                    parent if number < 384 else "other-session",
                    number + 10,
                ),
            )
    evidence = Evidence(
        FRESH.session,
        OWNER.sub,
        (
            Event(parent, "recent", LONG_SESSION_AMENDMENT),
            Event(parent, "early", LONG_SESSION_EARLY_RULE),
        ),
    )
    return direct, early, amendment, evidence


async def test_a_long_owner_session_preserves_the_direct_match_and_early_correction(tree):  # noqa: F811
    direct, early, amendment, evidence = await long_owner_session(tree)
    rows = tree.text_check_candidates(OWNER.sub, READS, amendments=True)
    by_id = {row["id"]: row for row in rows}
    assert by_id[early]["active_amendment"] and by_id[amendment]["active_amendment"]
    assert not by_id[direct]["active_amendment"]
    assert sum(row["created_at"] > by_id[direct]["created_at"] for row in rows) > 8
    assert text_checks._selected_decisions(rows, LONG_SESSION_PROPOSAL, set())[0]["id"] == direct
    assert text_checks._selected_decisions(rows, LONG_SESSION_CONTROL, set())[-1]["id"] == early

    room = reply_room(16_000)
    for text, clashes in ((LONG_SESSION_PROPOSAL, {direct, early}), (LONG_SESSION_CONTROL, set())):
        page = start_prose(tree, text, evidence, bytes_left=room)
        prompt = assembled(tree, page, bytes_left=room)
        shown_to_judge = shown(page, prompt)
        assert shown_to_judge["text"] == text
        assert {direct, early, amendment} <= shown_to_judge["decisions"].keys()
        assert page["selected"] < page["corpus_total"] == 403
        assert page["prompt_parts"] == 3
        done = finish(tree, page, prompt=prompt, evidence=evidence, clashes=clashes)
        check = done["decision_check"]
        assert {row["decision_id"] for row in check["contradictions"]} == clashes
        assert not check["complete"] and check["coverage_receipt"]["omitted"] > 0
        if text == LONG_SESSION_CONTROL:
            rows = comparison_page(tree, page)["decision_check"]["comparison_coverage"]
            [covered] = [row for row in rows if row.get("decision_id") == early]
            assert covered["comparison_revision"] == text_checks.comparison_revision(by_id[early])
            assert covered["selected_by"] == "owner_session"


async def test_verified_replacements_exclude_scoped_exceptions_and_unreadable_history(reg):  # noqa: F811
    original = await record(reg, FRESH.session, body="Allow manual sorting for standard reports.")
    replacement = await record(reg, "replacement", body="Use a fixed sort order.")
    assert reg.supersede(replacement, original, OWNER)["applied"]
    sessions = frozenset({FRESH.session})
    assert reg.text_check_replacements(OWNER.sub, READS, sessions, [replacement]) == {replacement}

    reg.db.execute(
        "UPDATE registry_decisions SET corpus_id = ?, source_system = ? WHERE id = ?",
        ("restricted", "example", original),
    )
    assert reg.text_check_replacements(OWNER.sub, READS, sessions, [replacement]) == set()
    reg.db.execute(
        "UPDATE registry_decisions SET corpus_id = '', source_system = '' WHERE id = ?",
        (original,),
    )
    reg.db.execute(
        "UPDATE registry_relationships SET status = 'kept_both', type = 'conflicts_with' "
        "WHERE source_id = ? AND target_id = ? AND type = 'supersedes'",
        (replacement, original),
    )
    assert reg.text_check_replacements(OWNER.sub, READS, sessions, [replacement]) == set()


@pytest.mark.parametrize("backend", BACKENDS)
async def test_replacement_provenance_matches_verified_sessions(backend, tmp_path):
    verified = "Owner-Verified"
    cases = [
        (verified, "", True),
        (verified.lower(), "", False),
        ("", f"session:{verified}", True),
        ("", f"session:{verified}#message", True),
        ("", f"session:{verified.lower()}#message", False),
        ("", f"Session:{verified}#message", False),
        ("", f"session:{verified}-Other#message", False),
    ]
    with nullcontext("") if backend == "sqlite" else fresh_database(backend) as url:
        registry = Registry(
            RegistryDB(url=url) if url else RegistryDB(path=str(tmp_path / "case.db"))
        )
        try:
            original = await record(registry, "original", body=PROSE_RULE)
            amendment = await record(registry, "replacement", body=AMENDMENT_RULE)
            assert registry.supersede(amendment, original, OWNER)["applied"]
            for session, source, expected in cases:
                registry.db.execute(
                    "UPDATE registry_decisions SET session = ?, source_url = ? WHERE id = ?",
                    (session, source, original),
                )
                found = registry.text_check_replacements(
                    OWNER.sub, READS, frozenset({verified}), [amendment]
                )
                assert found == ({amendment} if expected else set()), (session, source)
        finally:
            registry.db.close()


async def test_failed_area_search_preserves_its_error_and_skips_replacement_lookup(
    tree,  # noqa: F811
    monkeypatch,
    caplog,
):
    original = await record(tree, FRESH.session, body=PROSE_RULE)
    amendment = await record(tree, "replacement", body=AMENDMENT_RULE)
    assert tree.supersede(amendment, original, OWNER)["applied"]

    def area_failure(*_, **__):
        raise ValueError

    replacements_called = []

    def replacement_failure(*_):
        replacements_called.append(True)
        raise TimeoutError

    monkeypatch.setattr(text_checks.area_authors, "of_text", area_failure)
    monkeypatch.setattr(type(tree), "text_check_replacements", replacement_failure)
    page = start_prose(tree, PROSE_CHANGE, FRESH)
    check = finish(tree, page)["decision_check"]
    assert not check["complete"]
    assert not replacements_called
    assert "A text check missed part of its area: ValueError" in caplog.text


async def test_failed_replacement_lookup_leaves_the_comparison_incomplete(tree, monkeypatch):  # noqa: F811
    original = await record(tree, FRESH.session, body=PROSE_RULE)
    replacement = await record(tree, "replacement", body=AMENDMENT_RULE)
    assert tree.supersede(replacement, original, OWNER)["applied"]

    def unavailable(*_):
        raise TimeoutError

    monkeypatch.setattr(type(tree), "text_check_replacements", unavailable)
    page = start_prose(tree, PROSE_CHANGE, FRESH)
    result = finish(tree, page)["decision_check"]
    assert result["checked"] == 1 and not result["complete"]
    assert "replacement_lookup_failed" in result["reasons"]
    assert result["area"]["status"] == "ran"
    assert not result["contradictions"]


async def test_a_shared_top_match_does_not_consume_the_recent_owner_turn(tree):  # noqa: F811
    text = "Review quokka almanac formatting."
    second = await record(
        tree,
        "different-session",
        body=(
            "The almanac formatting has its own production notes. " + "Print field labels. " * 400
        ).strip(),
    )
    recent = await record(
        tree,
        "different-session",
        body=("Order lamps for the archive. " + "Inspect cabinet hinges. " * 355).strip(),
    )
    top = await record(
        tree,
        "different-session",
        body=(text + " " + "Use the equipment checklist. " * 275).strip(),
    )
    rows = tree.text_check_candidates(OWNER.sub, READS)
    ranked = text_checks._selected_decisions(rows, text, set())
    assert [row["id"] for row in ranked][:2] == [top, second]
    room = reply_room(16_000)
    page = start_prose(tree, text, FRESH, bytes_left=room)
    prompt = assembled(tree, page, bytes_left=room)
    assert list(shown(page, prompt)["decisions"]) == [top, recent]
    finish(tree, page, prompt=prompt)
    rows = comparison_page(tree, page)["decision_check"]["comparison_coverage"]
    assert any(
        row.get("decision_id") == recent and row["selected_by"] == "recent_owner" for row in rows
    )


def test_active_amendments_compete_by_date_across_sessions():
    def row(key, at, *, session="", active=False):
        return {
            "id": key,
            "session": session,
            "source_url": "",
            "active_amendment": active,
            "decided_at": at,
            "created_at": at,
        }

    here = FRESH.session
    rows = [
        row("older_replacement", 10, session="elsewhere", active=True),
        row("newer_correction", 20, session=here, active=True),
        row("routine", 30, session=here),
    ]
    contextual, recent = text_checks._prose_candidates(
        rows, frozenset({here}), {"older_replacement"}, set()
    )
    assert [item["id"] for item in contextual] == [
        "newer_correction",
        "older_replacement",
        "routine",
    ]
    assert recent == []


def seed_owner_rows(registry, texts, *, prefix="dec_f", **columns):
    """Newer owner records with no session, file or ticket, in the word index."""
    values = {
        "author": OWNER.sub,
        "author_kind": "human",
        "authority_tier": "explicit_human",
        "wording_source": "bot_steering",
        "scope": "org",
        **columns,
    }
    ids = [f"{prefix}{number:015x}" for number in range(len(texts))]
    with registry.db.transaction():
        for number, (key, body) in enumerate(zip(ids, texts, strict=True)):
            registry.db.execute(
                f"INSERT INTO registry_decisions (id, title, body, created_at, {', '.join(values)}) "
                f"VALUES (?, ?, ?, ?, {', '.join('?' for _ in values)})",
                (key, f"Worksheet {number}", body, number + 10, *values.values()),
            )
    search_words.reindex(registry.db, ids)
    return ids


async def old_rule(registry, body):
    key = await record(registry, "older-session", body=body)
    registry.db.execute(
        "UPDATE registry_decisions SET session = '', created_at = 1, decided_at = 1 WHERE id = ?",
        (key,),
    )
    search_words.reindex(registry.db, [key])
    return key


def selected_by(registry, page):
    return {
        row["decision_id"]: row.get("selected_by")
        for row in stored(registry, page)["comparison_coverage"]
    }


# Each of these fills the prompt ahead of a record with no clue of its own.
LONG_NOISE = "Correct the workshop handbook caption and its printed glossary page. " * 6


async def test_a_common_topic_in_another_form_is_not_a_rare_word(tree):  # noqa: F811
    unrelated = await old_rule(tree, "Dust one workstation shelf each spring.")
    seed_owner_rows(tree, [f"{LONG_NOISE} List the workstations."] * 400)
    text = "Correct the workshop handbook caption for a workstation."
    page = start_prose(tree, text, FRESH, bytes_left=reply_room(16_000))
    assert selected_by(tree, page).get(unrelated) != "indexed_rare_word"


@pytest.mark.parametrize(
    "said,ruled",
    [
        ("sandboxes", "sandbox"),
        ("sandbox", "sandboxes"),
        ("fuzzing", "fuzz"),
        ("reroll", "rerolled"),
        ("goings", "going"),
        ("prequiz", "prequizzes"),
        ("requizzing", "requiz"),
    ],
)
async def test_a_rare_topic_is_found_in_another_form(tree, said, ruled):  # noqa: F811
    spec = OLDER_UNLINKED_CASES["private_trial"]
    rule = spec["rule"].replace("sandbox", ruled)
    target = await seed_older_unlinked_case(tree, {**spec, "rule": rule})
    text = spec["proposal"].replace("sandbox", said)
    page = start_prose(tree, text, FRESH, bytes_left=reply_room(16_000))
    assert selected_by(tree, page).get(target) == "indexed_word_form"


# Too long for the space that the ordinary pack leaves, and short enough for the goal match.
GOAL_RULE = (
    "Only one person may try the zephyr machine. "
    + "Leave every other machine alone until someone approves a wider trial. " * 5
)
GOAL_NOISE = "Correct the workshop handbook caption and its printed glossary page."
GOAL_TEXT = "Correct the workshop handbook caption and printed glossary page."


PLAIN_GOAL = " ".join(f"a{chr(97 + n // 26)}{chr(97 + n % 26)}filler" for n in range(60))


@pytest.mark.parametrize(
    "case", ["long_goal", "long_proposal", "hidden_postings", "other_repository"]
)
async def test_a_rare_goal_word_is_found_whatever_its_spelling_or_the_plan_length(
    tree,  # noqa: F811
    case,
):
    rule = await old_rule(tree, GOAL_RULE)
    # Each common goal word has many postings, so none of them is a clue.
    common = PLAIN_GOAL if case == "long_goal" else ""
    seed_owner_rows(tree, [GOAL_NOISE] * 400)
    seed_owner_rows(tree, [common] * (9 if common else 0), prefix="dec_e")
    if case == "hidden_postings":
        # Agent records, ended rules, and words that this person may not read.
        body = "Park the zephyr cart."
        seed_owner_rows(
            tree, [body] * 5, prefix="dec_a", author_kind="agent", authority_tier="agent_authored"
        )
        seed_owner_rows(tree, [body] * 5, prefix="dec_b", status="superseded")
        seed_owner_rows(
            tree,
            [body] * 5,
            prefix="dec_c",
            author="other@example.com",
            wording_source="hand_typed",
            typed_by="other@example.com",
        )
    if case == "other_repository":
        tree.db.execute(
            "INSERT INTO registry_agent_sessions "
            "(id, principal, principal_key, sub, actor_kind, owner, repo) "
            "VALUES (?, 'writer', 'writer-key', ?, 'agent', ?, 'example/backups')",
            (FRESH.session, AGENT.sub, OWNER.sub),
        )
        for prefix, repo in (("dec_a", "example/other"), ("dec_b", "example/backups")):
            seed_owner_rows(
                tree,
                ["Park the zephyr cart."] * 5,
                prefix=prefix,
                author="other@example.com",
                scope="repo",
                repo=repo,
            )
    await record(tree, body=f"{common} Evaluate the zephyr.", ticket=EPIC)
    extra = ""
    if case == "long_proposal":
        extra = " ".join(f"b{chr(97 + n // 26)}{chr(97 + n % 26)}detail" for n in range(60))
    text = f"{GOAL_TEXT} {extra}"
    page = start(tree, text, bytes_left=reply_room(16_000))
    assert selected_by(tree, page).get(rule) == "indexed_owner_goal"


async def test_a_goal_word_in_many_readable_rules_is_still_no_clue(tree):  # noqa: F811
    rule = await old_rule(tree, GOAL_RULE)
    seed_owner_rows(tree, [GOAL_NOISE] * 400)
    seed_owner_rows(tree, ["Park the zephyr cart."] * 9, prefix="dec_b", author="other@example.com")
    await record(tree, body="Evaluate the zephyr.", ticket=EPIC)
    page = start(tree, GOAL_TEXT, bytes_left=reply_room(16_000))
    assert selected_by(tree, page).get(rule) != "indexed_owner_goal"


async def test_a_verdict_on_the_goal_match_is_kept_and_read_back(tree):  # noqa: F811
    rule = await old_rule(tree, GOAL_RULE)
    seed_owner_rows(tree, [GOAL_NOISE] * 400)
    await record(tree, body="Evaluate the zephyr.", ticket=EPIC)
    room = reply_room(16_000)
    page = start(tree, GOAL_TEXT, bytes_left=room)
    assert selected_by(tree, page).get(rule) == "indexed_owner_goal"
    assert rule in stored(tree, page)["wholes"]
    prompt = unpack_decision_prefix(shown(page, assembled(tree, page, bytes_left=room)))
    wire = "\n\n" + json.dumps(prompt, ensure_ascii=False)
    done = finish(tree, page, prompt=wire, clashes={rule})["decision_check"]
    assert {hit["decision_id"] for hit in done["contradictions"]} == {rule}
    again = text_checks.work(tree, {"job_id": page["id"]}, AGENT, FRESH, READS)["decision_check"]
    assert {hit["decision_id"] for hit in again["contradictions"]} == {rule}


async def test_a_request_lookup_out_of_time_leaves_the_area_search_complete(tree, monkeypatch):  # noqa: F811
    rule = await old_rule(tree, GOAL_RULE)
    seed_owner_rows(tree, [GOAL_NOISE] * 400)
    await record(tree, body="Evaluate the zephyr.", ticket=EPIC)

    def late(*_):
        raise DecisionSearchTimeout()

    monkeypatch.setattr(area_authors, "sparse_uses", late)
    page = start(tree, GOAL_TEXT, bytes_left=reply_room(16_000))
    payload = stored(tree, page)
    assert payload["area"]["status"] == "ran"
    assert rule in payload["comparison_omitted"]


@pytest.mark.parametrize("late_at", ["before the lookup", "first batch", "second batch"])
async def test_request_clues_read_before_the_time_ran_out_still_count(
    tree,  # noqa: F811
    monkeypatch,
    late_at,
):
    rule = await old_rule(tree, GOAL_RULE)
    # The other form is common, so only the request can name this rule.
    seed_owner_rows(tree, [f"{GOAL_NOISE} List zephyrs."] * 400)
    # The plan has the word as well, except where the first batch of the lookup reads it.
    shared = late_at != "second batch"
    later = " ".join(f"zz{chr(97 + n // 26)}{chr(97 + n % 26)}item" for n in range(60))
    # Too common to be clues, so that only the zephyr counts.
    seed_owner_rows(tree, [later] * 9, prefix="dec_e")
    await record(tree, body=f"Evaluate the zephyr. {later}", ticket=EPIC)

    if late_at == "before the lookup":

        def never(*_, **__):
            raise DecisionSearchTimeout()

        monkeypatch.setattr(text_checks._Clues, "read_request", never)
    else:
        batches = []
        execute = RegistryDB.execute

        def timed(self, sql, *args):
            if "AS sparse" in sql:
                batches.append(sql)
                if len(batches) == (1 if late_at == "first batch" else 2):
                    raise DecisionSearchTimeout()
            return execute(self, sql, *args)

        monkeypatch.setattr(RegistryDB, "execute", timed)
    text = f"{GOAL_TEXT} Oil the zephyr." if shared else GOAL_TEXT
    page = start(tree, text, bytes_left=reply_room(16_000))
    assert stored(tree, page)["area"]["status"] == "ran"
    assert selected_by(tree, page).get(rule) == "indexed_owner_goal"


async def test_a_longer_word_that_begins_alike_does_not_make_a_rare_word_common(tree):  # noqa: F811
    spec = OLDER_UNLINKED_CASES["private_trial"]
    rule = spec["rule"].replace("sandbox", "string")
    noise = f"{spec['noise_body']} Keep the strict structure."
    target = await seed_older_unlinked_case(tree, {**spec, "rule": rule, "noise_body": noise})
    text = spec["proposal"].replace("sandbox", "string")
    page = start_prose(tree, text, FRESH, bytes_left=reply_room(16_000))
    assert selected_by(tree, page).get(target) == "indexed_rare_word"


@pytest.mark.parametrize(
    "forms",
    [
        "policy policies",
        "copy copies copied copying",
        "try tries tried trying",
        "family families",
        "plan plans planned planning",
        "plane planes planed planing",
        "star stars starred starring",
        "stare stares stared staring",
        "file files filed filing",
        "fill fills filled filling",
        "use uses used using",
        "quote quotes quoted quoting quotation",
        "rotate rotates rotated rotating rotation",
        "install installs installed installing installation",
        "cache caches cached caching",
        "paste pastes pasted pasting",
        "range ranges ranged ranging",
        "unite unites united uniting",
        "class classes",
        "access accesses accessed accessing",
        "box boxes boxed boxing",
        "bus buses",
        "status statuses",
        "alias aliases aliased",
        "cpu cpus",
        "agree agrees agreed agreeing",
        "speed speeds speeding",
        "string strings",
        "setting settings",
        "worker workers",
        "foundation foundations",
        "workstation workstations",
        "station stations",
        "embed embeds embedded embedding",
        "private privately",
        "ski skis skied skiing",
        "taxi taxis taxied taxiing",
        "vacation vacations",
        "vacate vacates vacated vacating",
        "comply complies complied complying",
        "supply supplies supplied supplying",
        "do does doing doings",
        "go goes going goings",
        "run runs running",
        "call calls called calling",
        "will wills willed willing",
        "miss misses missed missing",
        "pass passes passed passing",
        "staff staffs staffed staffing",
        "process processes processed processing",
        "discuss discusses discussed discussing",
        "quiz quizzes quizzed quizzing",
        "prequiz prequizzes prequizzed prequizzing",
        "requiz requizzes requizzed requizzing",
        "whiz whizz whizzes whizzed whizzing",
        "fez fezzes",
        "wiz wizzes",
        "swizz swizzes",
        "frizz frizzes frizzed frizzing",
        "biz bizzes",
        "spaz spazzes spazzed spazzing",
        "fuzz fuzzes fuzzed fuzzing",
        "buzz buzzes buzzed buzzing",
        "jazz jazzes jazzed jazzing",
        "add adds added adding",
        "control controls controlled controlling",
        "patrol patrols patrolled patrolling",
        "petrol petrols petrolled petrolling",
        "carol carols caroled carolled carolling",
        "roll rolls rolled rolling",
        "reroll rerolls rerolled rerolling",
        "enroll enrolls enrolled enrolling",
        "scroll scrolls scrolled scrolling",
        "chargrill chargrills chargrilled chargrilling",
        "cancel cancels canceled cancelled cancellation",
        "backfill backfills backfilled backfilling",
    ],
)
def test_forms_of_one_word_are_the_same(forms):
    assert len({search_rank.same_form(word) for word in forms.split()}) == 1


@pytest.mark.parametrize(
    "words",
    [
        "plan plane planet",
        "planned planed",
        "planning planing",
        "star stare start",
        "starring staring",
        "fill file",
        "past paste",
        "pasts pastes",
        "rang range",
        "unit unite",
        "units unites",
        "local locale",
        "rational rationale",
        "policy police",
        "found foundation",
        "cols collation",
        "read ready",
        "skied sky",
        "vacation vacate",
        "vacations vacated",
        "reapply reap",
        "does doe",
        "this thi",
        "always alway",
        "will wil",
        "less les",
        "miss mis",
        "mass mas",
        "fuzz fuse fuze",
        "fuzzed fused fuzed",
        "quizzes prequizzes requizzes",
        "reroll role",
        "rerolled controlled patrolled",
        "goings goring",
        "press pres",
        "discuss discus",
        "new news",
        "string stringent",
        "server serve",
        "a1b2ss a1b2s",
    ],
)
def test_unrelated_words_keep_separate_forms(words):
    each = words.split()
    assert len({search_rank.same_form(word) for word in each}) == len(each)


def test_the_word_form_cache_keeps_no_long_word():
    text_checks._short_form.cache_clear()
    assert text_checks._form("workstations") == text_checks._form("workstation")
    assert text_checks._form("workstations") == "workstation"
    kept = text_checks._short_form.cache_info()
    assert (kept.hits, kept.currsize) == (1, 2)
    for length in (search_words.MAX_WORD, 100_000):
        word = "b" * (length - 1) + "k"
        assert text_checks._form(f"{word}s") == search_rank.same_form(f"{word}s") == word
    assert text_checks._short_form.cache_info().currsize == 2


def test_stems_match_every_word_that_starts_with_them():
    terms = ["plan", "pla", "work", "plan", "polic"]
    words = ["plan", "planet", "pl", "workstation", "policy", "other"]
    for word in words:
        expected = sum(1 << i for i, term in enumerate(terms) if word.startswith(term))
        assert search_rank.Stems(terms).held([word]) == expected


async def test_both_word_searches_cover_the_same_repositories(tree):  # noqa: F811
    places = [("org", "example/other"), ("repo", "example/other"), ("repo", "example/backups")]
    places += [("repo", ""), ("org", "")]
    for number, (scope, repo) in enumerate(places):
        seed_owner_rows(
            tree, ["Park the zephyr cart."], prefix=f"dec_{number:x}", scope=scope, repo=repo
        )
    for home in ("example/backups", "example/unknown", ""):
        about = area_authors._About("Park it.", home, "")
        scope = area_authors._word_scope(tree, frozenset({OWNER.sub}), READS, about)
        plan = area_authors._uses(tree, {"zephyr"}, scope)
        (request,) = area_authors.sparse_uses(tree, {"zephyr"}, scope)
        assert set(plan["zephyr"]) == set(request["zephyr"]) == set(scope.live)
        assert len(scope.live) == {"example/backups": 4, "example/unknown": 3, "": 5}[home]


@pytest.mark.parametrize("text", [f"{GOAL_TEXT} Oil the zephyr.", "Do it."])
async def test_a_request_word_counts_by_its_exact_form_whatever_the_plan_says(tree, text):  # noqa: F811
    rule = await old_rule(tree, GOAL_RULE)
    seed_owner_rows(tree, [f"{GOAL_NOISE} List zephyrs."] * 400)
    await record(tree, body="Evaluate the zephyr.", ticket=EPIC)
    page = start(tree, text, bytes_left=reply_room(16_000))
    assert selected_by(tree, page).get(rule) == "indexed_owner_goal"


@pytest.mark.parametrize("place", ["late_record", "late_words"])
async def test_the_request_lookup_reads_the_start_of_eight_records(tree, place):  # noqa: F811
    rule = await old_rule(tree, GOAL_RULE)
    seed_owner_rows(tree, [GOAL_NOISE] * 400)
    if place == "late_words":
        await record(tree, body=f"{'Sweep it. ' * 110} Evaluate the zephyr.", ticket=EPIC)
    else:
        for number in range(8):
            await record(tree, body=f"Sweep floor {number}.", ticket=CHILD)
        await record(tree, body="Evaluate the zephyr.", ticket=EPIC)
    page = start(tree, GOAL_TEXT, bytes_left=reply_room(16_000))
    assert selected_by(tree, page).get(rule) != "indexed_owner_goal"
