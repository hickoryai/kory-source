"""What Kory Source installs in a repository, and whether it is intact.

``files.json`` names every shared file. ``copy`` paths belong to Kory Source
whole. ``merge`` paths belong to the repository, and Kory Source owns only its
own hook entries or its marked section in them. An installed repository also has
``installed.json``, which the installer writes: the hash of everything it put
there. The Kory Source repository holds the originals and has no such file.

The installer and the hooks share this module. It needs only Python 3.9, so it
runs on a stock macOS ``python3``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path

HOOK_DIR = ".agents/hooks/kory-source"
OWNED_DIRS = (HOOK_DIR, ".agents/plugins/kory-source")
LIST = HOOK_DIR + "/files.json"
LOCK = HOOK_DIR + "/installed.json"
INSTALLER = "scripts/install_shared_tooling.py"
# Every hook entry Kory Source owns runs this file, in every client's format.
HOOK_MARK = "hooks/kory-source/hook.py"
HOOK_NAME = "kory-source"
BEGIN = "<!-- kory-source:begin -->"
END = "<!-- kory-source:end -->"
# The MCP server entry. The name is the one the kory router's agent network looks for.
SERVER = "kory"
MCP_FILE = ".mcp.json"
TOML_BEGIN = "# kory-source:begin"
TOML_END = "# kory-source:end"
KINDS = ("hooks", "named-hooks", "section", "mcp-json", "mcp-toml")


class StateError(ValueError):
    """A shared file or settings file that cannot be read safely."""


def _unique(pairs: list) -> dict:
    found = dict(pairs)
    if len(found) != len(pairs):
        raise StateError("the same key appears twice")
    return found


def load_json(text: str) -> dict:
    try:
        value = json.loads(text, object_pairs_hook=_unique)
    except StateError:
        raise
    except ValueError as exc:
        raise StateError(f"it is not valid JSON ({exc})") from exc
    if not isinstance(value, dict):
        raise StateError("it does not hold a JSON object")
    return value


def shared_files(root: Path) -> tuple[list[str], dict[str, str]]:
    """The ``copy`` paths and the ``merge`` paths with their kinds."""
    data = load_json((root / LIST).read_text(encoding="utf-8"))
    copy, merge = data.get("copy"), data.get("merge")
    if not isinstance(copy, list) or not isinstance(merge, dict):
        raise StateError(f"{LIST} needs a `copy` list and a `merge` object")
    for path in [*copy, *merge]:
        parts = path.split("/") if isinstance(path, str) else [""]
        if any(part in ("", ".", "..") for part in parts) or parts[0] == ".git":
            raise StateError(f"{LIST} names an unsafe path: {path!r}")
    for path, kind in merge.items():
        if kind not in KINDS:
            raise StateError(f"{LIST} gives {path} an unknown kind: {kind!r}")
    return copy, merge


def is_source(root: Path) -> bool:
    """Whether ``root`` is the Kory Source repository, which holds the originals."""
    return (root / INSTALLER).is_file() and not (root / LOCK).exists()


def is_installed(root: Path) -> bool:
    return (root / LIST).is_file() or (root / LOCK).is_file()


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def file_digest(path: Path) -> str | None:
    """The hash of a file or of a link's target, or None when it is missing."""
    try:
        if path.is_symlink():
            return digest(b"link:" + os.readlink(path).encode())
        return digest(path.read_bytes())
    except OSError:
        return None


def is_ours(handler: object) -> bool:
    return isinstance(handler, dict) and HOOK_MARK in str(handler.get("command", ""))


def section_span(text: str, kind: str = "section") -> tuple[int, int] | None:
    """Where the marked section starts and ends, or None when there is none."""
    begin, end = (TOML_BEGIN, TOML_END) if kind == "mcp-toml" else (BEGIN, END)
    begins = [m.start() for m in re.finditer(re.escape(begin), text)]
    ends = [m.end() for m in re.finditer(re.escape(end), text)]
    if not begins and not ends:
        return None
    if len(begins) != 1 or len(ends) != 1 or begins[0] > ends[0]:
        raise StateError(f"it needs exactly one {begin} line followed by one {end} line")
    return begins[0], ends[0]


_TOML_KEY = re.compile(r"""\s*(?:"((?:[^"\\]|\\.)*)"|'([^']*)'|([\w-]+))\s*(\.?)""")
_TOML_ESCAPE = re.compile(r"\\(?:u([0-9A-Fa-f]{4})|U([0-9A-Fa-f]{8})|(.))")


def _toml_keys(text: str) -> tuple[list[str], str]:
    """The dotted key at the start of ``text``, with its escapes read, and what follows it."""

    def plain(found: re.Match) -> str:
        code = found.group(1) or found.group(2)
        return chr(int(code, 16)) if code else found.group(3)

    keys: list[str] = []
    while found := _TOML_KEY.match(text):
        quoted, literal, bare, dot = found.groups()
        keys.append(
            _TOML_ESCAPE.sub(plain, quoted) if quoted is not None else literal or bare or ""
        )
        text = text[found.end() :]
        if not dot:
            break
    return keys, text


def _toml_servers(text: str) -> tuple[set[str], set[str], bool]:
    """The names and addresses of a TOML file's MCP servers, and whether they are in an inline
    table, which nothing can be added to. Python 3.9 has no TOML parser.
    """
    names, addresses, inline = set(), set(), False
    table: list[str] = []
    for line in map(str.strip, text.splitlines()):
        keys, rest = _toml_keys(line.lstrip("["))
        value = ""
        if line.startswith("[") and rest.startswith("]"):
            path = table = keys
        elif keys and rest.startswith("="):
            path, value = table + keys, rest[1:]
            if path == ["mcp_servers"]:
                inline = True
                names |= set(re.findall(r"""([\w-]+)["']?\s*=\s*\{""", value))
                addresses |= set(re.findall(r"""\burl\s*=\s*["'](.*?)["']""", value))
        else:
            continue
        if path[:1] == ["mcp_servers"] and len(path) > 1:
            names.add(path[1])
            if path[2:] == ["url"] and (found := re.match(r"""\s*(["'])(.*?)\1""", value)):
                addresses.add(found.group(2))
    return names, addresses, inline


def _json_servers(text: str) -> dict:
    servers = load_json(text).get("mcpServers", {})
    if not isinstance(servers, dict):
        raise StateError("its `mcpServers` value is not an object")
    return servers


def has_server(kind: str, text: str, address: str | None) -> bool:
    """Whether a file has a server of our name, or any server at ``address``."""
    inline = False
    if kind == "mcp-toml":
        names, addresses, inline = _toml_servers(text)
    else:
        names = _json_servers(text)
        urls = [str(s.get("url", "")) for s in names.values() if isinstance(s, dict)]
        # `${VARIABLE:-address}` is at that address unless a person sets the variable.
        addresses = {re.sub(r"\$\{\w+:-([^}]*)\}", r"\1", url) for url in urls}
    found = SERVER in names or (address is not None and address in addresses)
    if inline and not found:
        raise StateError("it has an inline `mcp_servers` table, which cannot be extended")
    return found


def owned(kind: str, text: str) -> object:
    """The Kory Source part of a merged file, or None when it has none."""
    if kind in ("section", "mcp-toml"):
        span = section_span(text, kind)
        if span and kind == "mcp-toml":
            names, _, inline = _toml_servers(text[: span[0]] + text[span[1] :])
            if inline or SERVER in names:
                raise StateError(f"it defines the `{SERVER}` server twice")
        return text[span[0] : span[1]].replace("\r\n", "\n") if span else None
    if kind == "mcp-json":
        return _json_servers(text).get(SERVER)
    data = load_json(text)
    if kind == "named-hooks":
        return data.get(HOOK_NAME)
    hooks = data.get("hooks", {})
    if not isinstance(hooks, dict):
        raise StateError("its `hooks` value is not an object")
    found: dict = {}
    for event, groups in hooks.items():
        if not isinstance(groups, list):
            raise StateError(f"its `hooks.{event}` value is not a list")
        for group in groups:
            handlers = group.get("hooks") if isinstance(group, dict) else None
            ours = [h for h in handlers if is_ours(h)] if isinstance(handlers, list) else []
            if ours:
                found.setdefault(event, []).append({**group, "hooks": ours})
    return found or None


def owned_digest(value: object) -> str:
    return digest(json.dumps(value, sort_keys=True).encode())


def lock_record(root: Path) -> dict:
    """What the installer recorded here. An unreadable or missing record counts as none."""
    try:
        lock = load_json((root / LOCK).read_text(encoding="utf-8"))
        return lock | {"files": dict(lock["files"]), "entries": dict(lock["entries"])}
    except (OSError, KeyError, TypeError, ValueError):
        return {"files": {}, "entries": {}}


def no_connection(root: Path, client: str) -> str | None:
    """Why ``client`` gets no MCP server here, or None when it does.

    ``problems`` reports an entry that the installer wrote and that is now missing or changed.
    """
    if client == "agy":
        return None  # Its file is copied whole.
    path = ".codex/config.toml" if client == "codex" else MCP_FILE
    lock = lock_record(root)
    if path in lock["entries"]:
        return None
    try:
        text = (root / path).read_text(encoding="utf-8")
        if has_server(shared_files(root)[1][path], text, lock.get("mcp_url")):
            return None
    except (OSError, KeyError, ValueError):
        pass
    return f"{path} has no Kory Source connection entry."


def problems(root: Path) -> list[str]:
    """Shared files that are missing, or differ from what the installer last wrote."""
    if is_source(root) or not is_installed(root):
        return []
    try:
        lock = load_json((root / LOCK).read_text(encoding="utf-8"))
        files, entries = dict(lock["files"]), dict(lock["entries"])
    except FileNotFoundError:
        return [f"{LOCK} is missing"]
    except (OSError, KeyError, TypeError, ValueError):
        return [f"{LOCK} cannot be read"]
    found = []
    for path, expected in sorted(files.items()):
        actual = file_digest(root / path)
        if actual is None:
            found.append(f"{path} is missing")
        elif actual != expected:
            found.append(f"{path} is not the installed version")
    for path, (kind, expected) in sorted(entries.items()):
        try:
            value = owned(kind, (root / path).read_text(encoding="utf-8"))
        except FileNotFoundError:
            value = None
        except (OSError, ValueError):
            found.append(f"{path} cannot be read")
            continue
        if value is None:
            found.append(f"{path} has no Kory Source entries")
        elif owned_digest(value) != expected:
            found.append(f"the Kory Source entries in {path} are not the installed version")
    return found
