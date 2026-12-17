"""Find and scope a repository's rules at one commit. Pure: no I/O.

Rule files
    Every ``AGENTS.md`` in the tree is a rule file. Its rules apply to files in
    its folder and below; the root file applies to the whole repository. A
    file gets the root rules plus the rules of every folder above it, never a
    sibling folder's. A symlinked rule file is not read and is reported.

    A ``CLAUDE.md`` is read only for its ``@path`` import lines (the shim most
    repositories use is ``@AGENTS.md``). An imported file is a rule source with
    the importing folder's scope. Other ``CLAUDE.md`` text is not a rule source.

Links inside a rule file
    Markdown links (inline and reference-style), backticked ``.md`` paths that
    exist in the tree, and ``@path`` lines are classified deterministically:

    - ``scope`` – the target is another ``AGENTS.md`` or ``CLAUDE.md``. It is
      not imported; that file applies in its own folder.
    - ``external`` – a URL. Never read.
    - ``instruction`` – the sentence holding the link tells the reader to use
      it: it starts with Read, Follow, Obey, Apply, Check or Consult; that verb
      comes right before the link; or it says "full rule(s)", "full
      contract(s)", "rule(s) in", "rules are/live in", "is the rule",
      "required reading", or "must read/follow". The target (or only the named
      section, from ``#anchor`` or a following ``§ "Heading"``) is read with
      the linking file's scope.
    - ``illustrative`` – anything else, such as "See [the runbook](...)" or
      "e.g.". Listed, not read. A rule stated next to such a link is already in
      the rule file.

Caps, each reported as a gap with what it left unread
    - Depth 1: links inside a linked document are not followed. Runbooks link
      across most of a docs tree, so following them would read far more than
      the rule file asked for.
    - ``REFERENCE_CHAR_CAP`` characters per linked document or section.
    - ``RULE_FILE_CHAR_CAP`` characters per rule file.
    - ``MAX_REFERENCED_DOCUMENTS`` distinct linked documents per commit.
"""

from __future__ import annotations

import hashlib
import posixpath
import re
import unicodedata
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, dataclass, field, replace
from typing import Any

AGENTS_FILE = "AGENTS.md"
CLAUDE_FILE = "CLAUDE.md"
RULE_FILE_NAMES = frozenset({AGENTS_FILE, CLAUDE_FILE})
MARKDOWN_SUFFIXES = (".md", ".mdx", ".markdown")
SYMLINK_MODE = "120000"

REFERENCE_CHAR_CAP = 6_000
RULE_FILE_CHAR_CAP = 200_000
MAX_REFERENCED_DOCUMENTS = 300
TITLE_CHARS = 90

# Gap reasons. Every one names what was left unread.
GAP_SYMLINK = "symlink"
GAP_MISSING = "missing"
GAP_OUTSIDE = "outside_repository"
GAP_SECTION = "section_not_found"
GAP_TRUNCATED = "truncated"
GAP_DEPTH = "depth_cap"
GAP_READ_CAP = "read_cap"
GAP_UNREADABLE = "unreadable"
GAP_NOT_MARKDOWN = "not_markdown"
GAP_BUDGET = "budget"

GAP_TEXT = {
    GAP_SYMLINK: "is a symlink, so it was not read",
    GAP_MISSING: "is not a file in the repository at this revision",
    GAP_OUTSIDE: "points outside the repository",
    GAP_SECTION: "names a section that the document does not have",
    GAP_TRUNCATED: "was cut at the size cap",
    GAP_DEPTH: "is linked from a linked document; links are followed one level only",
    GAP_READ_CAP: "was past the cap on linked documents per revision",
    GAP_UNREADABLE: "could not be read",
    GAP_NOT_MARKDOWN: "is not a Markdown document, so it was not read",
    GAP_BUDGET: "did not fit in the review's rule budget",
}


@dataclass(frozen=True)
class TreeEntry:
    sha: str
    mode: str = "100644"


@dataclass(frozen=True)
class Source:
    """One text that holds rules: a rule file, an import, or a linked section."""

    path: str
    kind: str  # "agents" | "import" | "reference"
    scopes: tuple[str, ...]
    text: str
    line: int = 1
    section: str = ""
    via: tuple[str, ...] = ()  # "AGENTS.md:12" for each link that pulled it in

    @property
    def key(self) -> str:
        return f"{self.path}#{self.section}" if self.section else self.path


@dataclass(frozen=True)
class Rule:
    id: str
    path: str
    line: int
    section: str
    title: str
    text: str
    scopes: tuple[str, ...]
    kind: str
    via: tuple[str, ...] = ()


@dataclass(frozen=True)
class Link:
    path: str
    line: int
    target: str
    kind: str  # "instruction" | "illustrative" | "scope" | "external" | "import"
    resolved: str = ""
    section: str = ""


@dataclass(frozen=True)
class Gap:
    path: str
    line: int
    target: str
    reason: str
    scopes: tuple[str, ...] = ("",)
    detail: str = ""

    def describe(self, code: Callable[[str], str] | None = None) -> str:
        """One line of plain text. ``code`` formats a repository path (default: backticks)."""
        fmt = code or (lambda value: f"`{value}`")
        where = f"{self.path}:{self.line}" if self.line else self.path
        if self.target == self.path:
            subject = fmt(where)
        elif self.target.startswith(f"{self.path}#"):
            subject = fmt(self.target) + (f" (line {self.line})" if self.line else "")
        else:
            # The default keeps the origin plain; a custom formatter quotes it too.
            origin = fmt(where) if code else where
            subject = f"{fmt(self.target)} (from {origin})"
        text = f"{subject} {GAP_TEXT.get(self.reason, self.reason)}"
        return f"{text}: {self.detail}" if self.detail else text


@dataclass
class RuleSet:
    revision: str
    sources: list[Source] = field(default_factory=list)
    rules: list[Rule] = field(default_factory=list)
    links: list[Link] = field(default_factory=list)
    gaps: list[Gap] = field(default_factory=list)

    def to_json(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> RuleSet:
        def tup(d: dict, *names: str) -> dict:
            return {k: (tuple(v) if k in names else v) for k, v in d.items()}

        return cls(
            revision=str(data.get("revision") or ""),
            sources=[Source(**tup(s, "scopes", "via")) for s in data.get("sources", [])],
            rules=[Rule(**tup(r, "scopes", "via")) for r in data.get("rules", [])],
            links=[Link(**x) for x in data.get("links", [])],
            gaps=[Gap(**tup(g, "scopes")) for g in data.get("gaps", [])],
        )


# ── paths and scope ─────────────────────────────────────────────────────


def scope_of(path: str) -> str:
    """The folder a rule file governs; ``""`` is the whole repository."""
    folder = posixpath.dirname(path)
    return "" if folder in ("", ".") else folder


def ancestors(path: str) -> list[str]:
    """Every scope that covers ``path``, root first."""
    parts = path.split("/")[:-1]
    return [""] + ["/".join(parts[: i + 1]) for i in range(len(parts))]


def covers(scopes: Iterable[str], path: str) -> bool:
    chain = set(ancestors(path))
    return any(s in chain for s in scopes)


def scope_label(scope: str) -> str:
    return "the whole repository" if not scope else f"files under `{scope}/`"


def _normalize_target(base_dir: str, target: str) -> str | None:
    """A repository path for ``target`` from ``base_dir``, or None if it escapes."""
    if target.startswith("/"):
        joined = target.lstrip("/")
    else:
        joined = posixpath.join(base_dir, target) if base_dir else target
    norm = posixpath.normpath(joined)
    if norm in (".", "") or norm == ".." or norm.startswith("../") or norm.startswith("/"):
        return None
    return norm


def _resolve(tree: Mapping[str, TreeEntry], base_dir: str, target: str) -> tuple[str | None, bool]:
    """(path, inside_repo). Relative to the file first, then the repository root."""
    first = _normalize_target(base_dir, target)
    if first is None:
        root = _normalize_target("", target)
        if root is None:
            return None, False
        return root, True
    if first in tree:
        return first, True
    if not target.startswith("/") and base_dir:
        root = _normalize_target("", target)
        if root is not None and root in tree:
            return root, True
    return first, True


# ── markdown ────────────────────────────────────────────────────────────

_FENCE = re.compile(r"^\s{0,3}(`{3,}|~{3,})")
_HEADING = re.compile(r"^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$")
_BULLET = re.compile(r"^(\s*)(?:[-*+]|\d{1,3}[.)])\s+(.*\S)\s*$")
_INLINE_LINK = re.compile(
    r"\[((?:[^\[\]]|\[[^\]]*\])*)\]\(\s*<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\s*\)"
)
_REF_LINK = re.compile(r"\[((?:[^\[\]]|\[[^\]]*\])+)\]\[([^\]]*)\]")
_REF_DEF = re.compile(r"^\s{0,3}\[([^\]]+)\]:\s*<?(\S+?)>?(?:\s+.*)?$")
_TICK_PATH = re.compile(r"`([^`\s]+?\.(?:md|mdx|markdown))(#[^`\s]*)?`")
_IMPORT = re.compile(r"^\s*@(\S+)\s*$")
_SCHEME = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")
_SECTION_SIGN = re.compile(r"^\s*§\s*(?:\"([^\"]+)\"|“([^”]+)”|(\d+(?:\.\d+)*)\b|([^.;,()\n]+))")
_SECTION_NUMBER = re.compile(r"^\d+(?:\.\d+)*$")

_VERBS = r"read|follow|obey|apply|check|consult"
# An imperative clause: the verb opens the sentence (after any list marker or
# emphasis) or follows a comma or colon ("Before editing, read ...").
_CLAUSE_VERB = re.compile(
    rf"(?:^(?:[-*+]\s+|\d{{1,3}}[.)]\s+)?|[,:]\s+)[*_]*\s*(?:{_VERBS})\b", re.I
)
_VERB_BEFORE = re.compile(rf"\b(?:{_VERBS})\s+(?:the\s+|our\s+|its\s+|this\s+|that\s+)?$", re.I)
_PHRASE = re.compile(
    r"\bfull\s+(?:rules?|contracts?)\b"
    r"|\brules?\s+(?:are\s+|live\s+|lives\s+|is\s+)?in\b"
    r"|\b(?:is|are)\s+the\s+rules?\b"
    r"|\brequired\s+reading\b"
    r"|\bmust\s+(?:read|follow)\b",
    re.I,
)
_SENTENCE_END = re.compile(r"(?<=[.!?;])\s+")


def _lines_outside_fences(text: str) -> list[tuple[int, str, bool]]:
    """(line_number, line, in_fence) for each line."""
    out: list[tuple[int, str, bool]] = []
    fence: str | None = None
    for number, line in enumerate(text.splitlines(), start=1):
        m = _FENCE.match(line)
        if m:
            mark = m.group(1)
            if fence is None:
                fence = mark[0] * 3
                out.append((number, line, True))
                continue
            if mark.startswith(fence):
                fence = None
                out.append((number, line, True))
                continue
        out.append((number, line, fence is not None))
    return out


def slug(heading: str) -> str:
    """GitHub's heading anchor: lowercase, punctuation dropped, spaces to hyphens."""
    text = _plain(heading).lower()
    text = re.sub(r"[^\w\- ]", "", text, flags=re.UNICODE)
    return text.replace(" ", "-")


def _plain(text: str) -> str:
    text = _INLINE_LINK.sub(lambda m: m.group(1), text)
    text = _REF_LINK.sub(lambda m: m.group(1), text)
    text = re.sub(r"[`*_]", "", text)
    return re.sub(r"\s+", " ", text).strip()


def plain_title(text: str) -> str:
    """A short plain title: the first sentence of the rule, without markup."""
    body = _plain(re.sub(r"^\s*(?:[-*+]|\d{1,3}[.)])\s+", "", text))
    first = re.split(r"(?<=[.!?])\s", body, maxsplit=1)[0].strip()
    if len(first) <= TITLE_CHARS:
        return first.rstrip(".") or body[:TITLE_CHARS]
    cut = first[:TITLE_CHARS].rsplit(" ", 1)[0]
    return f"{cut}…"


def section_text(text: str, heading: str, *, by_slug: bool) -> tuple[str, int] | None:
    """The named section (heading through the next heading of its level or higher)."""
    lines = text.splitlines()
    want = slug(heading) if by_slug else heading.strip().casefold()
    numbered = not by_slug and bool(_SECTION_NUMBER.match(heading.strip()))
    number_re = re.compile(rf"^{re.escape(heading.strip())}\.?(?:\s|$)")
    start = level = None
    taken: set[str] = set()  # GitHub's anchors so far: a taken one gets -1, -2, ...
    for number, line, in_fence in _lines_outside_fences(text):
        if in_fence:
            continue
        m = _HEADING.match(line)
        if not m:
            continue
        depth = len(m.group(1))
        base = anchor = slug(m.group(2))
        suffix = 0
        while anchor in taken:
            suffix += 1
            anchor = f"{base}-{suffix}"
        taken.add(anchor)
        if start is None:
            title = m.group(2)
            if numbered:
                hit = bool(number_re.match(_plain(title)))
            elif by_slug:
                hit = anchor == want
            else:
                hit = _plain(title).casefold() == want or slug(title) == slug(heading)
            if hit:
                start, level = number, depth
        elif depth <= (level or 0):
            return "\n".join(lines[start - 1 : number - 1]).rstrip(), start
    if start is None:
        return None
    return "\n".join(lines[start - 1 :]).rstrip(), start


def parse_rules(source: Source) -> list[Rule]:
    """Bullets and paragraphs outside fenced code, each with its nearest heading."""
    rules: list[Rule] = []
    section = source.section
    unit: list[str] = []
    unit_line = 0
    offset = source.line - 1

    def flush() -> None:
        nonlocal unit
        text = "\n".join(unit).strip()
        unit = []
        if not _plain(text):
            return
        digest = hashlib.sha256(
            f"{source.path}\0{section}\0{_normalize(text)}".encode()
        ).hexdigest()[:16]
        rules.append(
            Rule(
                id=digest,
                path=source.path,
                line=unit_line + offset,
                section=section,
                title=plain_title(text),
                text=text,
                scopes=source.scopes,
                kind=source.kind,
                via=source.via,
            )
        )

    for number, line, in_fence in _lines_outside_fences(source.text):
        if in_fence:
            if unit:
                unit.append(line)
            continue
        heading = _HEADING.match(line)
        if heading:
            flush()
            section = _plain(heading.group(2))
            continue
        if not line.strip() or _REF_DEF.match(line):
            flush()
            continue
        if _BULLET.match(line):
            flush()
            unit_line = number
            unit.append(line)
            continue
        if not unit:
            unit_line = number
        unit.append(line)
    flush()
    return rules


# ── links ───────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class _RawLink:
    line: int
    column: int
    end: int
    target: str
    line_text: str
    is_tick: bool = False
    is_import: bool = False


def _raw_links(text: str) -> list[_RawLink]:
    defs: dict[str, str] = {}
    rows = _lines_outside_fences(text)
    for _n, line, in_fence in rows:
        if not in_fence:
            m = _REF_DEF.match(line)
            if m:
                defs[m.group(1).strip().casefold()] = m.group(2)
    found: list[_RawLink] = []
    for number, line, in_fence in rows:
        if in_fence or _REF_DEF.match(line):
            continue
        imp = _IMPORT.match(line)
        if imp:
            found.append(_RawLink(number, 0, len(line), imp.group(1), line, is_import=True))
            continue
        spans: list[tuple[int, int]] = []
        for m in _INLINE_LINK.finditer(line):
            spans.append((m.start(), m.end()))
            found.append(_RawLink(number, m.start(), m.end(), m.group(2), line))
        for m in _REF_LINK.finditer(line):
            if any(a <= m.start() < b for a, b in spans):
                continue
            key = (m.group(2) or m.group(1)).strip().casefold()
            if key in defs:
                spans.append((m.start(), m.end()))
                found.append(_RawLink(number, m.start(), m.end(), defs[key], line))
        for m in _TICK_PATH.finditer(line):
            if any(a <= m.start() < b for a, b in spans):
                continue
            found.append(
                _RawLink(
                    number, m.start(), m.end(), m.group(1) + (m.group(2) or ""), line, is_tick=True
                )
            )
    found.sort(key=lambda r: (r.line, r.column))
    return found


def _sentence(line: str, start: int, end: int) -> tuple[str, str]:
    """(sentence holding the link, text of that sentence before the link)."""
    bounds = [0] + [m.end() for m in _SENTENCE_END.finditer(line) if m.end() <= start]
    begin = bounds[-1]
    after = _SENTENCE_END.search(line, end)
    stop = after.start() if after else len(line)
    return line[begin:stop], line[begin:start]


def classify_instruction(line: str, start: int, end: int) -> bool:
    sentence, before = _sentence(line, start, end)
    if _CLAUSE_VERB.search(before.lstrip()):
        return True
    if _VERB_BEFORE.search(before):
        return True
    return bool(_PHRASE.search(sentence))


def _section_after(line: str, end: int) -> str:
    m = _SECTION_SIGN.match(line[end:])
    if not m:
        return ""
    return (m.group(1) or m.group(2) or m.group(3) or m.group(4) or "").strip()


# ── building ────────────────────────────────────────────────────────────


def rule_files(tree: Mapping[str, TreeEntry]) -> tuple[list[str], list[str], list[Gap]]:
    """(AGENTS.md paths, CLAUDE.md paths, symlink gaps), each sorted."""
    agents: list[str] = []
    claude: list[str] = []
    gaps: list[Gap] = []
    for path in sorted(tree):
        name = posixpath.basename(path)
        if name not in RULE_FILE_NAMES:
            continue
        if tree[path].mode == SYMLINK_MODE:
            gaps.append(Gap(path, 0, path, GAP_SYMLINK, (scope_of(path),)))
            continue
        (agents if name == AGENTS_FILE else claude).append(path)
    return agents, claude, gaps


@dataclass(frozen=True)
class _Ref:
    path: str
    section: str
    by_slug: bool
    scope: str
    via: str
    kind: str  # "import" | "reference"


def _links_of(
    path: str, text: str, tree: Mapping[str, TreeEntry], *, imports_only: bool
) -> tuple[list[Link], list[_Ref], list[Gap]]:
    """Classify one rule file's links. Returns listed links, reads to do, and gaps."""
    base = scope_of(path)
    scope = base
    links: list[Link] = []
    refs: list[_Ref] = []
    gaps: list[Gap] = []
    seen: set[tuple[int, str, str]] = set()
    for raw in _raw_links(text):
        if imports_only and not raw.is_import:
            continue
        target = raw.target
        if raw.is_import and target.startswith("~"):
            gaps.append(Gap(path, raw.line, target, GAP_OUTSIDE, (scope,)))
            continue
        if _SCHEME.match(target):
            if not raw.is_import:
                links.append(Link(path, raw.line, target, "external"))
            continue
        target_path, _, anchor = target.partition("#")
        if not target_path:
            continue  # a link to a heading in the same file
        resolved, inside = _resolve(tree, base, target_path)
        if raw.is_tick and (resolved is None or resolved not in tree):
            continue  # a backticked name that is not a file here is just code
        section = anchor
        by_slug = bool(anchor)
        if not section:
            section = _section_after(raw.line_text, raw.end)
            by_slug = False
        name = posixpath.basename(resolved or target_path)
        if raw.is_import:
            kind = "import"
        elif name in RULE_FILE_NAMES:
            links.append(Link(path, raw.line, target, "scope", resolved or "", section))
            continue
        else:
            instr = classify_instruction(raw.line_text, raw.column, raw.end)
            kind = "instruction" if instr else "illustrative"
        if kind == "illustrative":
            links.append(Link(path, raw.line, target, kind, resolved or "", section))
            continue
        # A followed file and section once per line; a second anchor into the same
        # file is its own read, and an illustrative mention never hides a later
        # instruction to the same target.
        key = (raw.line, resolved or target_path, section)
        if key in seen:
            continue
        seen.add(key)
        links.append(Link(path, raw.line, target, kind, resolved or "", section))
        if not inside or resolved is None:
            gaps.append(Gap(path, raw.line, target, GAP_OUTSIDE, (scope,)))
            continue
        if resolved not in tree:
            gaps.append(Gap(path, raw.line, target, GAP_MISSING, (scope,)))
            continue
        if tree[resolved].mode == SYMLINK_MODE:
            gaps.append(Gap(path, raw.line, target, GAP_SYMLINK, (scope,)))
            continue
        if not resolved.lower().endswith(MARKDOWN_SUFFIXES):
            gaps.append(Gap(path, raw.line, target, GAP_NOT_MARKDOWN, (scope,)))
            continue
        refs.append(
            _Ref(
                resolved,
                section,
                by_slug,
                scope,
                f"{path}:{raw.line}",
                "import" if raw.is_import else "reference",
            )
        )
    return links, refs, gaps


def _collect(
    tree: Mapping[str, TreeEntry], texts: Mapping[str, str]
) -> tuple[list[str], list[_Ref], list[Link], list[Gap]]:
    agents, claude, gaps = rule_files(tree)
    links: list[Link] = []
    refs: list[_Ref] = []
    for path in agents + claude:
        text = texts.get(path)
        if text is None:
            continue
        found_links, found_refs, found_gaps = _links_of(
            path, text, tree, imports_only=path in claude
        )
        links.extend(found_links)
        refs.extend(found_refs)
        gaps.extend(found_gaps)
    return agents + claude, refs, links, gaps


def documents_to_read(tree: Mapping[str, TreeEntry], texts: Mapping[str, str]) -> list[str]:
    """Linked documents the build needs, given the rule files' text. Capped, sorted."""
    files, refs, _links, _gaps = _collect(tree, texts)
    wanted = sorted({r.path for r in refs} - set(files))
    return wanted[:MAX_REFERENCED_DOCUMENTS]


def build(revision: str, tree: Mapping[str, TreeEntry], texts: Mapping[str, str]) -> RuleSet:
    """The rule set at ``revision``. ``texts`` holds every rule file and linked document."""
    files, refs, links, gaps = _collect(tree, texts)
    agents, claude, _ = rule_files(tree)
    sources: list[Source] = []
    for path in agents:
        text = texts.get(path)
        if text is None:
            gaps.append(Gap(path, 0, path, GAP_UNREADABLE, (scope_of(path),)))
            continue
        if len(text) > RULE_FILE_CHAR_CAP:
            gaps.append(
                Gap(
                    path,
                    0,
                    path,
                    GAP_TRUNCATED,
                    (scope_of(path),),
                    f"{len(text) - RULE_FILE_CHAR_CAP} characters after the first "
                    f"{RULE_FILE_CHAR_CAP} not read",
                )
            )
            text = text[:RULE_FILE_CHAR_CAP]
        sources.append(Source(path, "agents", (scope_of(path),), text))

    readable = set(sorted({r.path for r in refs} - set(files))[:MAX_REFERENCED_DOCUMENTS])
    merged: dict[tuple[str, str], dict[str, Any]] = {}
    for ref in refs:
        own_shim = ref.kind == "import" and not ref.section and ref.path in agents
        target_scope = scope_of(ref.path)
        if own_shim and (
            target_scope in ("", ref.scope) or ref.scope.startswith(f"{target_scope}/")
        ):
            continue  # a CLAUDE.md importing an AGENTS.md that already applies to its folder
        if ref.path not in readable and ref.path not in files:
            gaps.append(
                Gap(
                    ref.via.rsplit(":", 1)[0],
                    int(ref.via.rsplit(":", 1)[1]),
                    ref.path,
                    GAP_READ_CAP,
                    (ref.scope,),
                )
            )
            continue
        text = texts.get(ref.path)
        via_path, via_line = ref.via.rsplit(":", 1)
        if text is None:
            gaps.append(Gap(via_path, int(via_line), ref.path, GAP_UNREADABLE, (ref.scope,)))
            continue
        line = 1
        if ref.section:
            found = section_text(text, ref.section, by_slug=ref.by_slug)
            if found is None:
                gaps.append(
                    Gap(
                        via_path,
                        int(via_line),
                        f"{ref.path}#{ref.section}",
                        GAP_SECTION,
                        (ref.scope,),
                    )
                )
                continue
            text, line = found
        key = (ref.path, ref.section if ref.section else "")
        entry = merged.setdefault(
            key,
            {"text": text, "line": line, "scopes": set(), "via": set(), "kind": ref.kind},
        )
        entry["scopes"].add(ref.scope)
        entry["via"].add(ref.via)
        if ref.kind == "reference":
            entry["kind"] = "reference"

    for (path, section), entry in sorted(merged.items()):
        text = entry["text"]
        scopes = tuple(sorted(entry["scopes"], key=lambda s: (s.count("/") + bool(s), s)))
        if len(text) > REFERENCE_CHAR_CAP:
            gaps.append(
                Gap(
                    path,
                    entry["line"],
                    f"{path}#{section}" if section else path,
                    GAP_TRUNCATED,
                    scopes,
                    f"{len(text) - REFERENCE_CHAR_CAP} characters after the first "
                    f"{REFERENCE_CHAR_CAP} not read",
                )
            )
            text = text[:REFERENCE_CHAR_CAP]
        source = Source(
            path,
            entry["kind"],
            scopes,
            text,
            line=entry["line"],
            section=section,
            via=tuple(sorted(entry["via"])),
        )
        sources.append(source)
        # Depth cap: what this linked document tells readers to follow is listed, not read.
        doc_links, doc_refs, doc_gaps = _links_of(path, text, tree, imports_only=False)
        offset = entry["line"] - 1
        # Its instruction links that cannot be read (missing, outside, ...) are gaps too.
        gaps.extend(replace(g, line=g.line + offset, scopes=scopes) for g in doc_gaps)
        for ref in doc_refs:
            gaps.append(
                Gap(
                    path,
                    int(ref.via.rsplit(":", 1)[1]) + offset,
                    f"{ref.path}#{ref.section}" if ref.section else ref.path,
                    GAP_DEPTH,
                    scopes,
                )
            )
        del doc_links

    sources.sort(key=_source_order)
    rules = [rule for source in sources for rule in parse_rules(source)]
    gaps = sorted(set(gaps), key=lambda g: (g.path, g.line, g.target, g.reason))
    links = sorted(set(links), key=lambda x: (x.path, x.line, x.target))
    return RuleSet(revision=revision, sources=sources, rules=rules, links=links, gaps=gaps)


def _depth(scope: str) -> int:
    return 0 if not scope else scope.count("/") + 1


_KIND_ORDER = {"agents": 0, "import": 1, "reference": 2}


def is_rule_file(source: Source) -> bool:
    """Rule files and their imports, as opposed to documents they link to."""
    return source.kind != "reference"


def _source_order(source: Source) -> tuple:
    # Rule files before linked documents, then broadest scope first. Each class
    # has its own budget, so whole-repository sources always lead their class.
    return (
        0 if is_rule_file(source) else 1,
        min(_depth(s) for s in source.scopes),
        _KIND_ORDER.get(source.kind, 3),
        source.path,
        source.line,
        source.section,
    )


# ── applying rules to a change ──────────────────────────────────────────


def applicable(ruleset: RuleSet, paths: Iterable[str]) -> list[tuple[Source, list[str]]]:
    """Each source that covers at least one path, with the paths it covers."""
    wanted = sorted(set(paths))
    out: list[tuple[Source, list[str]]] = []
    for source in ruleset.sources:
        hits = [p for p in wanted if covers(source.scopes, p)]
        if hits:
            out.append((source, hits))
    return out


def gaps_for(ruleset: RuleSet, paths: Iterable[str]) -> list[Gap]:
    wanted = list(paths)
    return [g for g in ruleset.gaps if any(covers(g.scopes, p) for p in wanted)]


def _applies_to(source: Source) -> str:
    labels = [scope_label(s) for s in source.scopes]
    return labels[0] if len(labels) == 1 else ", ".join(labels[:-1]) + " and " + labels[-1]


def source_heading(source: Source) -> str:
    if source.kind == "agents":
        return f"`{source.path}` (applies to {_applies_to(source)})"
    name = f"`{source.path}`" + (f" § {source.section}" if source.section else "")
    first = source.via[0] if source.via else ""
    pulled = f", required by `{first}`" if first else ""
    return f"{name} (applies to {_applies_to(source)}{pulled})"


def _fit(items: list[tuple[Source, str]], budget: int) -> list[tuple[Source, str, int]]:
    """(source, shown text, characters not shown) in order, within ``budget``.

    A source that does not fit is cut, or left out (empty text) when under 500
    characters remain. Later, smaller sources may still fit.
    """
    out: list[tuple[Source, str, int]] = []
    left = max(0, budget)
    for source, body in items:
        if len(body) <= left:
            out.append((source, body, 0))
            left -= len(body)
        elif left >= 500:
            out.append((source, body[:left], len(body) - left))
            left = 0
        else:
            out.append((source, "", len(body)))
    return out


def _body(source: Source, hits: list[str]) -> str:
    if "" in source.scopes:
        return source.text.strip()
    files = ", ".join(f"`{p}`" for p in hits)
    return f"{source.text.strip()}\n\nChanged files it covers: {files}"


@dataclass(frozen=True)
class Budget:
    """Characters of rule text per review chunk: rule files, then linked documents."""

    rule_files: int = 96_000
    linked_documents: int = 24_000

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Budget:
        """``MIRA_REPOSITORY_RULE_CHARS`` and ``MIRA_REPOSITORY_RULE_LINK_CHARS`` override."""
        import os

        env = os.environ if env is None else env
        default = cls()

        def read(name: str, fallback: int) -> int:
            try:
                return max(0, int(env.get(name, "") or fallback))
            except ValueError:
                return fallback

        return cls(
            rule_files=read("MIRA_REPOSITORY_RULE_CHARS", default.rule_files),
            linked_documents=read("MIRA_REPOSITORY_RULE_LINK_CHARS", default.linked_documents),
        )


def _fit_classes(items: list[tuple[Source, str]], budget: Budget) -> list[tuple[Source, str, int]]:
    files = [(s, b) for s, b in items if is_rule_file(s)]
    docs = [(s, b) for s, b in items if not is_rule_file(s)]
    return _fit(files, budget.rule_files) + _fit(docs, budget.linked_documents)


def prompt_blocks(
    ruleset: RuleSet, paths: Iterable[str], budget: Budget
) -> tuple[list[dict[str, str]], list[Gap]]:
    """Custom-rule blocks for one chunk, broadest scope first, within ``budget``.

    Anything cut or left out is reported as a ``budget`` gap.
    """
    blocks: list[dict[str, str]] = []
    gaps: list[Gap] = []
    items = [(source, _body(source, hits)) for source, hits in applicable(ruleset, paths)]
    for source, shown, missing in _fit_classes(items, budget):
        title = f"Repository rules from {source_heading(source)}"
        if shown:
            content = shown if not missing else shown + "\n…(cut at the review's rule budget)"
            blocks.append({"title": title, "content": content})
        if missing:
            detail = f"{missing} characters not shown" if shown else "not shown"
            gaps.append(
                Gap(source.path, source.line, source.key, GAP_BUDGET, source.scopes, detail)
            )
    return blocks, gaps


def root_visible_text(ruleset: RuleSet, budget: Budget) -> list[Source]:
    """Whole-repository sources as every review shows them within ``budget``.

    Whole-repository sources lead each budget class in every chunk, so this is
    exactly what any review shows of them, whichever files change.
    """
    items = [(s, s.text.strip()) for s in ruleset.sources if "" in s.scopes]
    return [
        Source(s.path, s.kind, s.scopes, shown, s.line, s.section, s.via)
        for s, shown, _missing in _fit_classes(items, budget)
        if shown
    ]


# ── equivalence text ────────────────────────────────────────────────────


def _normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text)
    text = _INLINE_LINK.sub(lambda m: m.group(1), text)
    text = re.sub(r"^\s*(?:[-*+>]|\d{1,3}[.)]|#{1,6})\s+", "", text, flags=re.M)
    text = re.sub(r"[`*_]", "", text)
    text = re.sub(r"\s+", " ", text)
    return text.casefold().strip()


def normalize(text: str) -> str:
    """Text compared for equivalence: markup, list markers, case and spacing removed."""
    return _normalize(text)


def sentences(text: str) -> list[str]:
    norm = _normalize(text)
    parts = [p.strip(" .!?;") for p in re.split(r"(?<=[.!?;])\s+", norm)]
    return [p for p in parts if p]
