"""The ``retire_decision`` MCP tool: a person retires their own decision by agent (HAI-16811).

Every person, session, and source here is synthetic.
"""

from __future__ import annotations

import json
import sys

import pytest

from mira.registry import Actor, set_registry
from mira.registry.access import context_for_actor
from mira.registry.db import RegistryDB
from mira.registry.decision_evidence import canonical_sha256
from mira.registry.provenance import ProvenanceStore
from mira.registry.service import Registry
from mira.registry.wording import HIDDEN, hide_quoted, present, viewer_for_actor
from tests import registry_policy as rp
from tests.test_owner_words_approval import (
    OWNER,
    OWNER_ACTOR,
    QUOTE,
    WORDS,
    assert_owner_words,
    assert_signed_quote,
    call,
    chain,
    current_version,
    decision,
    owner_call,
    owner_messages,
    signed_quote,
)
from tests.test_registry_retire_own import client

OWNERS_AGENT = Actor("agent", "agent-session-1", "model-x", owner=OWNER)
OTHER = Actor("human", "user-0002", owner="other@example.test")
OTHERS_AGENT = Actor("agent", "agent-session-2", "model-x", owner="other@example.test")


@pytest.fixture
def reg(tmp_path):
    registry = Registry(RegistryDB(path=str(tmp_path / "r.db")), judge=None, clock=lambda: 1e9)
    set_registry(registry)
    with rp.policy():
        yield registry
    set_registry(None)


def text(result: dict) -> str:
    assert result["isError"] is True, result
    return result["content"][0]["text"]


@pytest.mark.parametrize("writer", [OWNER_ACTOR, OWNERS_AGENT], ids=["owner", "owners agent"])
async def test_the_owner_retires_their_decision_and_their_words_are_stored(reg, writer):
    oid = await decision(reg, "Retry three times", "b1", writer)
    out = await owner_call("retire_decision", {"id": oid, "reason": "no longer needed"})
    assert (out["id"], out["status"], out["status_reason"]) == (oid, "retired", "no longer needed")
    status, evidence = current_version(reg, oid)
    assert status == "retired" and len(evidence) == 2
    assert_owner_words(reg, evidence[0], oid)


async def test_a_signed_in_agents_quote_is_marked_and_read_only_by_the_person(reg):
    oid = await decision(reg, "Retry three times", "b1", OWNERS_AGENT)
    out = await owner_call("retire_decision", {"id": oid}, signed_quote())
    assert (out["status"], out["status_reason"]) == ("retired", "retired")
    status, evidence = current_version(reg, oid)
    assert status == "retired"
    assert_signed_quote(reg, evidence[0])
    rev = ProvenanceStore(reg).revision(evidence[0])
    shown = {
        who.sub: json.dumps(present(reg.db, dict(rev), viewer_for_actor(who)))
        for who in (OWNER_ACTOR, OTHER, OWNERS_AGENT)
    }
    assert QUOTE.strip() in shown[OWNER_ACTOR.sub]
    assert QUOTE.strip() not in shown[OTHER.sub] + shown[OWNERS_AGENT.sub]


async def test_a_retired_replacement_restores_the_earlier_decision_without_the_words(reg):
    old = await decision(reg, "Retry three times", "b1", OWNER_ACTOR)
    new = await decision(reg, "Retry five times", "b2", OWNER_ACTOR)
    await owner_call("supersede_decision", {"new_id": new, "old_id": old})
    await owner_call("retire_decision", {"id": new})
    status, evidence = current_version(reg, old)
    assert (status, evidence) == ("recorded", [])


@pytest.mark.parametrize("writer", [OTHER, OTHERS_AGENT], ids=["person", "their agent"])
@pytest.mark.parametrize("words", [True, False])
async def test_another_persons_decision_is_refused(reg, writer, words):
    oid = await decision(reg, "Retry three times", "b1", writer)
    value = chain() if words else None
    result = await call("retire_decision", {"id": oid}, **bound(value))
    assert "only the person who made this decision, or an admin on the Decisions page" in text(
        result
    )
    assert reg.get(oid)["status"] == "recorded"
    assert owner_messages(reg) == 0


def bound(value: dict | None) -> dict:
    return {} if value is None else {"value": value, "claim": canonical_sha256(value)}


async def test_an_admins_token_retires_only_their_own(reg):
    """Admin rights come from a page sign-in; a token for the same person has none."""
    assert context_for_actor(OWNER_ACTOR).all_personal is False
    theirs = await decision(reg, "Retry three times", "b1", OTHER)
    own = await decision(reg, "Cache the list", "b2", OWNER_ACTOR)
    refused = await call("retire_decision", {"id": theirs}, **bound(chain()))
    assert "only the person who made this decision, or an admin on the Decisions page" in text(
        refused
    )
    assert reg.get(theirs)["status"] == "recorded"
    assert (await owner_call("retire_decision", {"id": own}))["status"] == "retired"


async def test_without_the_owners_words(reg):
    """An agent is refused. So is a token that promises words and sends none.

    A person's token that promises none (a chat confirmation) passes, as for
    ``supersede_decision``, and no words are stored.
    """
    oid = await decision(reg, "Retry three times", "b1", OWNERS_AGENT)
    agent = await call("retire_decision", {"id": oid}, actor=OWNERS_AGENT)
    assert "only a person" in text(agent)
    missing = await call("retire_decision", {"id": oid}, claim=bound(chain())["claim"])
    assert text(missing) == ("retire_decision refused: the owner's quoted message did not verify")
    assert reg.get(oid)["status"] == "recorded"
    clicked = await call("retire_decision", {"id": oid})
    assert clicked["isError"] is False
    assert clicked["structuredContent"]["status"] == "retired"
    assert owner_messages(reg) == 0


async def test_a_missing_or_already_retired_decision_is_refused(reg):
    assert text(await call("retire_decision", {})) == "invalid or missing argument 'id'"
    missing = await call("retire_decision", {"id": "dec_absent"})
    assert text(missing) == "no registry object dec_absent"
    oid = await decision(reg, "Retry three times", "b1", OWNER_ACTOR)
    await owner_call("retire_decision", {"id": oid})
    again = await call("retire_decision", {"id": oid}, **bound(chain()))
    assert text(again) == "this decision is already retired"


@pytest.mark.parametrize(
    ("value", "words"),
    [(signed_quote(), QUOTE.strip()), (chain(), WORDS)],
    ids=["signed-in quote", "owner message"],
)
async def test_a_reason_never_shows_the_persons_words(reg, value, words):
    oid = await decision(reg, "Retry three times", "b1", OWNER_ACTOR)
    await owner_call("retire_decision", {"id": oid, "reason": f"Asked: {words}"}, value)
    stored = reg.get(oid)["status_reason"]
    assert stored.startswith("Asked: ") and HIDDEN in stored
    labels = reg.db.execute(
        "SELECT source_labels FROM registry_source_revisions "
        "WHERE source_type = 'registry_lifecycle_event'"
    )
    assert words not in json.dumps([str(row[0]) for row in labels])


@pytest.mark.parametrize(
    ("reason", "stored"),
    [
        ("The team doesn't retry any more", "The team doesn't retry any more"),
        (f'They said "{WORDS}" today', f"They said {HIDDEN} today"),
        ("They said \u201cstop\u201d today", f"They said {HIDDEN} today"),
        ("They said 'drop it' today", f"They said {HIDDEN} today"),
        ("They said 'don't retry' today", f"They said {HIDDEN} today"),
        ("They said \u2018don\u2019t retry\u2019 today", f"They said {HIDDEN} today"),
        ("They said 'the jobs' limit is low' today", f"They said {HIDDEN} today"),
        ("Not 'retries' but 'delays' now", f"Not {HIDDEN} but {HIDDEN} now"),
        (r'They said "never \"retry\" it" today', f"They said {HIDDEN} today"),
        (r"They said \"stop\" today", f"They said {HIDDEN} today"),
        ("It's the jobs' own limit", "It's the jobs' own limit"),
        ("Asked:\n> stop\nretrying\n\nDone", f"Asked:\n{HIDDEN}\n\nDone"),
        ("", "retired"),
    ],
    ids=[
        "no quote",
        "long quote",
        "one word",
        "single marks",
        "apostrophe",
        "curly apostrophe",
        "plural",
        "two quotes",
        "escaped inside",
        "escaped marks",
        "apostrophes only",
        "block quote",
        "no reason",
    ],
)
async def test_a_reason_without_the_persons_words_hides_what_it_quotes(reg, reason, stored):
    """Everyone reads it, and there are no words of the person to check it against."""
    oid = await decision(reg, "Retry three times", "b1", OWNER_ACTOR)
    out = await call("retire_decision", {"id": oid, "reason": reason})
    assert out["isError"] is False
    assert reg.get(oid)["status_reason"] == stored


ONE = f"They said {HIDDEN} today"


@pytest.mark.parametrize(
    ("reason", "stored"),
    [
        # A possessive, or a space before the closing mark, does not end the passage.
        ("They said 'the JOBS' limit is low' today", ONE),
        ("They said \u2018the JOBS\u2019 limit is low\u2019 today", ONE),
        ("They said 'the jobs' limit is low ' today", ONE),
        ("They said \u2018the jobs\u2019 limit is low \u2019 today", ONE),
        ("They said 'the jobs' limit, not 'low', is it' today", ONE),
        ("They said ' stop ' today", ONE),
        # The opening mark of the next passage does not close this one.
        ("Not 'access' then ('#private') today", f"Not {HIDDEN} then ({HIDDEN}) today"),
        ("Not 'access' then '.env' today", f"Not {HIDDEN} then {HIDDEN} today"),
        ("Not 'retries', \"the jobs' limit\" now", f"Not {HIDDEN} now"),
        # Two backslashes are a written backslash. One backslash escapes the mark.
        (r'They said "C:\private\\" today', ONE),
        (r"They said 'C:\private\\' today", ONE),
        (r'Not "C:\a\\" but "stop" now', f"Not {HIDDEN} but {HIDDEN} now"),
        (r'They said \"never "retry" it\" today', ONE),
        (r"They said \'never 'retry' it\' today", ONE),
        (r"They said \"never \\\"retry\\\" it\" today", ONE),
        (r'They said \"stop" today', ONE),
        # A block quote may hold either end of a passage, or a mark of its own.
        ('They said "private first\n> private last"', f"They said {HIDDEN}"),
        ("They said 'private first\n> private last'", f"They said {HIDDEN}"),
        ('> first "private\n\nlast" today', f"{HIDDEN} today"),
        ('Asked:\n> a 6" pipe\n\nand "stop" today', f"Asked:\n{HIDDEN}\n\nand {HIDDEN} today"),
        ('They said "first\n> a 6" pipe\n\nmiddle\n> last"', f"They said {HIDDEN}"),
        # A passage inside another one of the same marks is part of it.
        ('They said "read "sample" aloud" today', ONE),
        ('They said "use ("private") today" today', ONE),
        ("They said \u2018outer (\u2018 inner \u2019) tail\u2019 today", ONE),
        ("They said \u2018it says \u2018the dogs\u2019 bowl\u2019 is gone\u2019 today", ONE),
        ("They said 'the jobs' limit 'retries' is low' today", ONE),
        ('Not "stop" and "go" now', f"Not {HIDDEN} and {HIDDEN} now"),
        # A decade's apostrophe opens nothing. A quoted number does.
        ("They said 'the jobs' limit in '90s is low' today", ONE),
        ("They said 'read '42' aloud' today", ONE),
        # Some scripts put no space around a passage.
        ("\u5979\u8bf4\u2018\u79c1\u4e8b\u2019\u4ee5\u540e", f"\u5979\u8bf4{HIDDEN}\u4ee5\u540e"),
        ("\u5979\u8bf4'\u79c1\u4e8b'\u4ee5\u540e", f"\u5979\u8bf4{HIDDEN}\u4ee5\u540e"),
        ("\U00020bb7'\u79c1\u4e8b'\U00020bb7", f"\U00020bb7{HIDDEN}\U00020bb7"),
        ("\u4eba\u3005'\u79d8\u5bc6'\u3092", f"\u4eba\u3005{HIDDEN}\u3092"),
        ("abc'\u79c1\u4e8b'abc", f"abc{HIDDEN}abc"),
        # An inner passage may start with a space, or follow a colon.
        ('They said "outer (" inner ") tail" today', ONE),
        ("They said 'outer (' inner ') tail' today", ONE),
        ('They said "outer " inner " tail" today', ONE),
        ('They said "use:"private" today" today', ONE),
        ('Not "stop":"go" now', f"Not {HIDDEN}:{HIDDEN} now"),
        # An inch or feet mark closes nothing when a mark is left over.
        ('They said "a 6" pipe" today', ONE),
        ('Not "retry 3" but "retry 5" now', f"Not {HIDDEN} but {HIDDEN} now"),
        ('They said "a 6" by 8" pipe" today', ONE),
        ("They said 'a 6' by 8' pipe' today", ONE),
        ("They said 'a 6' pipes' today", ONE),
        ('They said "a 6" by "my" pipe" today', ONE),
        ('They said "first\n> own"\n\nmiddle and "x" tail" today', ONE),
        # One mark with a space on both sides may open an inner passage.
        ('They said "outer " inner" tail" today', ONE),
        ("They said 'outer ' inner' tail' today", ONE),
        ('Not "stop " now', f"Not {HIDDEN} now"),
        ('Not "stop " and "go " now', f"Not {HIDDEN} and {HIDDEN} now"),
        ('They said "" inner " tail" today', ONE),
        ('Set to "" and "go" now', f"Set to {HIDDEN} and {HIDDEN} now"),
        ("They said '\"stop\" is it' today", ONE),
        # When the marks can be paired in more than one way, all they could quote goes.
        ('They said "outer *"inner"* and "x" tail" today', ONE),
        ('They said "outer,"inner" and "x" tail" today', ONE),
        ("They said 'outer *'inner'* and 'x' tail' today", ONE),
        ('They said" stop " and "go" today', f"They said{HIDDEN} today"),
        ('Not "x" but said" private " today', f"Not {HIDDEN} today"),
        ("They said,'private text' today", f"They said,{HIDDEN} today"),
        ("They said:' private value' today", f"They said:{HIDDEN} today"),
        (r'They said \"a 6\" pipe" today', ONE),
        (r'They said \"a 6" pipe" today', ONE),
        ("They said 'the jobs' limit is low '. Done", f"They said {HIDDEN}. Done"),
        (
            'They said "first\n> own"\n\nprivate middle\n> "last"\n\ntoday',
            f"They said {HIDDEN}\n\ntoday",
        ),
        ('Use "metric" with a 6" pipe', f'Use {HIDDEN} with a 6" pipe'),
        ('They said "use:"\u79c1"" today', ONE),
        ("They said ''\u79c1'' today", ONE),
        # A wide space is a space.
        ('They said "outer\u3000"inner" tail" today', ONE),
        (
            '\u5979\u8bf4 "\u5916\u3000"\u5185" \u5c3e" \u4eca\u5929',
            f"\u5979\u8bf4 {HIDDEN} \u4eca\u5929",
        ),
        # Marks that pair in one way keep every word between them.
        ('Not "a" and "b", or "c".', f"Not {HIDDEN} and {HIDDEN}, or {HIDDEN}."),
        ("The users' choice of 'x' and 'y'", f"The users' choice of {HIDDEN} and {HIDDEN}"),
        ("Not 'new rule' as the jobs' limit is", f"Not {HIDDEN} as the jobs' limit is"),
        ('Use a 6" pipe, not "this" one', f'Use a 6" pipe, not {HIDDEN} one'),
        (r"{\"a\": \"b\", \"c\": 1}", f"{{{HIDDEN}: {HIDDEN}, {HIDDEN}: 1}}"),
        (
            "They said 'first\n> a 6' pipe\n\nmiddle 8' pipe\n> last'\n\ntoday",
            f"They said {HIDDEN}\n\ntoday",
        ),
        (
            'They said \\"first\n> a 6\\" pipe\n\nmiddle\n> last\\\\\\"\n\ntoday',
            f"They said {HIDDEN}\n\ntoday",
        ),
        # Between words with no space, a straight mark may open or close.
        ('\u4ed6\u8bf4"\u597d"\u548c"\u574f"', f"\u4ed6\u8bf4{HIDDEN}"),
        (
            '\u4ed6\u8bf4"\u8fd9\u662f"\u79c1\u5bc6"\u5185\u5bb9"\u7136\u540e',
            f"\u4ed6\u8bf4{HIDDEN}\u7136\u540e",
        ),
        ("\u4ed6\u8bf4'\u5916'\u5185'\u5c3e'\u7136\u540e", f"\u4ed6\u8bf4{HIDDEN}\u7136\u540e"),
        ('\u4ed6\u8bf4 "\u597d" \u548c "\u574f"', f"\u4ed6\u8bf4 {HIDDEN} \u548c {HIDDEN}"),
        # A curly mark after punctuation closes, whatever follows. So does one before a
        # script that has no apostrophes.
        (
            "\u5979\u8bf4\u2018\u522b\u8bf4\u3002\u2019\u7136\u540e",
            f"\u5979\u8bf4{HIDDEN}\u7136\u540e",
        ),
        ("\u5979\u8bf4\u2018\u522b\u8bf4 \u2019\u7136\u540e", f"\u5979\u8bf4{HIDDEN}\u7136\u540e"),
        ("They said \u2018stop.\u2019then left", f"They said {HIDDEN}then left"),
        ("They said \u2018stop \u2019then left", f"They said {HIDDEN}then left"),
        ("They said 'stop 'then left", f"They said {HIDDEN}then left"),
        ("They said \u2018loud\u2014\u2019tis low\u2019 today", ONE),
        ("They said \u2018get \u2019em now\u2019 today", ONE),
        (
            "Not \u2018the jobs\u2019 limit\u2019 in the \u201990s",
            f"Not {HIDDEN} in the \u201990s",
        ),
        (
            "Not \u2018x\u2019, it\u2019s \u2019bout time",
            f"Not {HIDDEN}, it\u2019s \u2019bout time",
        ),
        ("They said \u2018stop.\u2019bout the jobs\u2019 today", ONE),
        ("Not \u2018x\u2019 (\u2019tis so)", f"Not {HIDDEN} (\u2019tis so)"),
        # An escaped mark left open at the end does not undo the passages before it.
        (
            r'Use \"a\" and "b" then \"c',
            f"Use {HIDDEN} and {HIDDEN}" + r" then \"c",
        ),
        (r'Use \"a\" and "b" then \"c" now', f"Use {HIDDEN} and {HIDDEN} now"),
        (r'Use \"a\" and then \"c" now', f"Use {HIDDEN} and then {HIDDEN} now"),
        (r"They said \'a 6\' pipe' today", ONE),
        (r"They said\' stop ' today", f"They said{HIDDEN} today"),
        (r"They said\' stop 'then go' today", f"They said{HIDDEN} today"),
        (r"The jobs\' limit and 'x' today", rf"The jobs\' limit and {HIDDEN} today"),
        # A measure before the escaped passages closes none of them. One after may.
        (
            r'Use a 6" pipe, then \"size 6\" and \"width 8\" today',
            f'Use a 6" pipe, then {HIDDEN} and {HIDDEN} today',
        ),
        (r'Not \"a\" but \"size 6\" pipe" today', f"Not {HIDDEN} but {HIDDEN} today"),
        # A plain mark before a word may close an escaped passage too.
        (
            r'Not \"size 6\" pipe "diameter then "next today',
            f"Not {HIDDEN}next today",
        ),
        (r'Not \"size 6\" pipe "diameter today', f"Not {HIDDEN}diameter today"),
        (r"Not \'size 6\' pipe 'diameter then 'next today", f"Not {HIDDEN}next today"),
        (r"Not \'size 6\' in the '90s", f"Not {HIDDEN} in the '90s"),
        (r'Not \"size 6\" pipe "diameter" today', f"Not {HIDDEN} pipe {HIDDEN} today"),
        (r'Not \"size 6\" pipe " stop 2" now', f"Not {HIDDEN} now"),
        # After an apostrophe, the mark that seems to close may open a passage.
        (r"Use \'bout dawn\' secret ' today", f"Use {HIDDEN} today"),
        (r"Use \'bout dawn\' secret' today", f"Use {HIDDEN} today"),
        ("Use \\\u2018bout dawn\\\u2019 secret \u2019 today", f"Use {HIDDEN} today"),
        (r"Use \'bout dawn\' as the jobs' limit is", f"Use {HIDDEN} limit is"),
        (r"Use \'x\' and 'y' today", f"Use {HIDDEN} and {HIDDEN} today"),
        (r'Use \"about dawn\" then \"c" today', f"Use {HIDDEN} then {HIDDEN} today"),
        # That plain mark comes after the one that may open, and a later pair stays apart.
        (
            r"Use \'alpha ' beta' gamma\' and \'delta\' today",
            f"Use {HIDDEN} and {HIDDEN} today",
        ),
        (
            r"Use \'x\' by the jobs' and later 'y' today",
            f"Use {HIDDEN} and later {HIDDEN} today",
        ),
        (r"Use \'x \' by the job' and later 'y' today", f"Use {HIDDEN} today"),
        # A right curly mark before a word may open a passage.
        ("Use \\\u2019dawn\\\u2019 today", f"Use {HIDDEN} today"),
        ("Use \\\u2019about dawn\\\u2019 today", f"Use {HIDDEN} today"),
        ("Use \u2019dawn\u2019 today", f"Use {HIDDEN} today"),
        ("Use \u2019days\u2019 today", f"Use {HIDDEN} today"),
        ("Use (\u2019dawn\u2019) today", f"Use ({HIDDEN}) today"),
        ("Use \u2019about dawn\u2019 secret \u2019 today", f"Use {HIDDEN} today"),
        ("Use \u2019about \u2018x\u2019 dawn\u2019 today", f"Use {HIDDEN} today"),
        ("Use \u2019til dawn\u2019 today", f"Use {HIDDEN} today"),
        ("Use \\\u2019dawn\u2019 today", f"Use {HIDDEN} today"),
        ("Use \u201ddawn\u201d today", f"Use {HIDDEN} today"),
        ("Use \\\u201ddawn\\\u201d today", f"Use {HIDDEN} today"),
        (
            "\u4ed6\u8bf4 \u2019\u79c1\u4e8b\u2019 \u4eca\u5929",
            f"\u4ed6\u8bf4 {HIDDEN} \u4eca\u5929",
        ),
        # Also between words with no space, and up to a mark that seems to close another.
        ("\u4ed6\u8bf4\u201d\u79c1\u4e8b\u201d", f"\u4ed6\u8bf4{HIDDEN}"),
        ("\u4ed6\u8bf4\u2019\u79c1\u4e8b\u2019\u4eca", f"\u4ed6\u8bf4{HIDDEN}\u4eca"),
        ("They said\u201ddawn\u201d today", f"They said{HIDDEN} today"),
        ("Use \u201ddawn \u201cnow\u201d today", f"Use {HIDDEN} today"),
        ("Use \\\u201ddawn \\\u201cnow\\\u201d today", f"Use {HIDDEN} today"),
        ("Use \\\u201ddawn \u201cnow\u201d today", f"Use {HIDDEN} today"),
        ("\u4ed6\u8bf4 \u2019\u79c1 \u2018\u4e8b\u2019 \u4eca", f"\u4ed6\u8bf4 {HIDDEN} \u4eca"),
        # Also before punctuation, between spaces, or after a word with no space.
        ("Use \u201d(private words)\u201d today", f"Use {HIDDEN} today"),
        ("Use \\\u201d(private words)\\\u201d today", f"Use {HIDDEN} today"),
        ("Use \u2019(private words)\u2019 today", f"Use {HIDDEN} today"),
        ("Use \u2019.env\u2019 today", f"Use {HIDDEN} today"),
        ("Use \u201d dawn \u201d today", f"Use {HIDDEN} today"),
        ("Use \u2019 dawn \u2019 today", f"Use {HIDDEN} today"),
        ("They said\u201d dawn \u201d today", f"They said{HIDDEN} today"),
        ("They said\u201d dawn \u201cnow\u201d today", f"They said{HIDDEN} today"),
        ("They said\\\u201d dawn \\\u201cnow\\\u201d today", f"They said{HIDDEN} today"),
        (
            "Use \u201dthe clients\u2019 confidential plans \u201cplease\u201d today",
            f"Use {HIDDEN} today",
        ),
        (
            "Use \u2019 the clients\u2019 confidential plans \u2018please\u2019 today",
            f"Use {HIDDEN} today",
        ),
        ("A 6\u201d pipe and an 8\u201d pipe", "A 6\u201d pipe and an 8\u201d pipe"),
        # Its own closing mark keeps it apart from the next passage.
        ("Use \u201ddawn\u201d and \u201cnow\u201d today", f"Use {HIDDEN} and {HIDDEN} today"),
        ("Use \u201ddawn\u201d and said\u201d secret \u201cnow\u201d today", f"Use {HIDDEN} today"),
        (
            "Use \u201ddawn\u201d and said\u201d secret\u201d then \u201cnow\u201d today",
            f"Use {HIDDEN} then {HIDDEN} today",
        ),
        (
            "Use \\\u201ddawn\\\u201d and said\\\u201d secret \\\u201cnow\\\u201d today",
            f"Use {HIDDEN} today",
        ),
        (
            "Use \\\u201ddawn\u201d and said\\\u201d private \\\u201cnow\\\u201d today",
            f"Use {HIDDEN} today",
        ),
        (
            "Use \\\u201ddawn \u201cnow\u201d and said\\\u201d secret \\\u201clater\\\u201d today",
            f"Use {HIDDEN} today",
        ),
        (
            "Use \\\u201ddawn \u201dx\u201d y\\\u201d and private\\\u201d secret \\\u201cnow\\\u201d today",
            f"Use {HIDDEN} today",
        ),
        (
            "Use \u201dunfinished and \u201ddawn\u201d and said\u201d secret \u201cnow\u201d today",
            f"Use {HIDDEN} today",
        ),
        (
            "Use \\\u201ddawn\u201d and \\\u201cnow\\\u201d today",
            f"Use {HIDDEN} and {HIDDEN} today",
        ),
        (
            "Use \\\u201ddawn\\\u201d and \\\u201cnow\\\u201d today",
            f"Use {HIDDEN} and {HIDDEN} today",
        ),
        ("Use \u201ddawn\u201d and \u201dx \u201cnow\u201d today", f"Use {HIDDEN} today"),
        # A left curly mark after the passage closes it.
        ("Use \u201cdawn\u201c today", f"Use {HIDDEN} today"),
        ("Use \u2018dawn\u2018 today", f"Use {HIDDEN} today"),
        ("Use \\\u201cdawn\\\u201c today", f"Use {HIDDEN} today"),
        ("他说\u201c私事\u201c今天", f"他说{HIDDEN}今天"),
        ("他说\u201c私事。\u201c今天", f"他说{HIDDEN}今天"),
        ("သူက\u201cအကြောင်း။\u201cဒီနေ့", f"သူက{HIDDEN}ဒီနေ့"),
        ("သူက\u201cအကြောင်း\u201cဒီနေ့", f"သူက{HIDDEN}ဒီနေ့"),
        ("គាត់ថា\\\u201cរឿងសម្ងាត់។\\\u201cថ្ងៃនេះ", f"គាត់ថា{HIDDEN}ថ្ងៃនេះ"),
        ("他说\u201c（私事）\u201c今天", f"他说{HIDDEN}今天"),
        ("他说\u201c别告诉任何人——\u201c然后走了", f"他说{HIDDEN}然后走了"),
        ("他说\\\u201c私事！\\\u201c今天", f"他说{HIDDEN}今天"),
        ("他说\u2018私事？\u2018今天", f"他说{HIDDEN}今天"),
        ("他说\\\u201c私事\\\u201c今天", f"他说{HIDDEN}今天"),
        ("他说\u2018私事\u2018今天", f"他说{HIDDEN}今天"),
        ("他说\\\u201d私事\u201c今天\\\u201c就走\\\u201d了", f"他说{HIDDEN}了"),
        # A double mark after an s is not a possessive.
        ("Use \u201cunfinished \u201dzebra kiwis\u201d today", f"Use {HIDDEN} today"),
        ("Use \\\u201cunfinished \\\u201dzebra kiwis\\\u201d today", f"Use {HIDDEN} today"),
        # One that seems to close may open, if a plain mark closes it.
        ("Use \\\u201cunfinished \\\u201dzebra kiwi\u201d today", f"Use {HIDDEN} today"),
        ("Use \\\u201cunfinished \\\u201dzebra kiwis\u201d today", f"Use {HIDDEN} today"),
        (
            "Use \\\u201cx\\\u201dthen \u201cy\u201d today",
            f"Use {HIDDEN}then {HIDDEN} today",
        ),
        # One that no later mark can close is an apostrophe.
        ("It\u2019s \u2019bout time", "It\u2019s \u2019bout time"),
        ("The jobs\u2019 limit in the \u201990s", "The jobs\u2019 limit in the \u201990s"),
        (
            "It\u2019s \u2019bout time for \u2018x\u2019 now",
            f"It\u2019s \u2019bout time for {HIDDEN} now",
        ),
        (
            "In the \u201990s, \u2018x\u2019 and \u2018y\u2019",
            f"In the \u201990s, {HIDDEN} and {HIDDEN}",
        ),
        (
            "Use \u2018get \u2019em now\u2019 as the jobs\u2019 limit",
            f"Use {HIDDEN} as the jobs\u2019 limit",
        ),
        (
            "It\\\u2019s \\\u2019bout time for \u2018x\u2019",
            f"It\\\u2019s \\\u2019bout time for {HIDDEN}",
        ),
        # What looks like a possessive may open a passage that a plain mark closes.
        ("Use \\\u2019bout days\\\u2019 secret \u2019 today", f"Use {HIDDEN} today"),
        ("Use \\\u2019bout days\\\u2019 secrets\u2019 today", f"Use {HIDDEN} today"),
        ("Use \\\u2019til days\\\u2019 secret \u2019 today", f"Use {HIDDEN} today"),
        (r"The jobs\' secret ' today", f"The jobs{HIDDEN} today"),
        (
            r"The jobs\' secret ' today then \'unfinished",
            rf"The jobs{HIDDEN} today then \'unfinished",
        ),
        (r"The jobs\' limit is the dogs' own", r"The jobs\' limit is the dogs' own"),
        # An escaped mark does not close a plain one.
        (r'Said "unfinished and a \" mark', r'Said "unfinished and a \" mark'),
        (r'Said "unfinished, then \"stop\" now', f'Said "unfinished, then {HIDDEN} now'),
    ],
)
def test_no_part_of_a_quoted_passage_stays_readable(reason, stored):
    assert hide_quoted(reason) == stored


def lines_run(reason: str) -> int:
    """How many lines of Python ``hide_quoted`` runs. The same on every machine."""
    count = 0

    def trace(frame, event, arg):
        nonlocal count
        count += event == "line"
        return trace

    before = sys.gettrace()
    sys.settrace(trace)
    try:
        hide_quoted(reason)
    finally:
        sys.settrace(before)
    return count


@pytest.mark.parametrize(
    "part",
    [
        "'",
        '"',
        '".',
        "'as' ",
        "'a ",
        "a' ",
        "'a s' ",
        "\" ' ",
        "\\\u2019a\\\u2019 \u2019as\u2019 \u201990s ",
        "\\\u201ddawn\u201d and said\\\u201d private \\\u201cnow\\\u201d ",
        "> 'as' '90s 6\" \\\\\\\"b\\\" \n\n",
    ],
)
def test_the_work_grows_in_step_with_the_marks(part):
    """Twice the marks take twice the work, not four times."""
    assert lines_run(part * 400) < 2.5 * lines_run(part * 200)


async def test_a_reason_typed_on_the_page_keeps_its_quotes(reg):
    oid = await decision(reg, "Retry three times", "b1", OWNER_ACTOR)
    page = client(Actor("human", OWNER))
    sent = page.post(f"/api/registry/objects/{oid}/retire", json={"reason": 'Now "two" retries'})
    assert sent.status_code == 200, sent.text
    assert reg.get(oid)["status_reason"] == 'Now "two" retries'


@pytest.mark.parametrize("path", ["agent", "page"])
async def test_the_expiry_recovery_leaves_a_persons_retirement(reg, path):
    """The reason may be the word the former expiry used. It is stored as given."""
    oid = await decision(reg, "Retry three times", "b1", OWNER_ACTOR)
    if path == "agent":
        await owner_call("retire_decision", {"id": oid, "reason": "expired"})
    else:
        page = client(Actor("human", OWNER))
        sent = page.post(f"/api/registry/objects/{oid}/retire", json={"reason": "expired"})
        assert sent.status_code == 200, sent.text
    reg.recover_expired()
    stored = reg.get(oid)
    assert (stored["status"], stored["status_reason"]) == ("retired", "expired")
