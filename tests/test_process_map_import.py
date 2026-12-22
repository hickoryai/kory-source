"""The map import command. The company, roles and tickets are made up."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from mira.registry import Actor, set_registry
from mira.registry import process_map_import as cmd
from mira.registry.db import RegistryDB
from mira.registry.service import Registry


def make_file(key: str = "acme") -> dict:
    return {
        "map": {"key": key, "name": "Acme", "kind": "business", "system": "AcmeOS"},
        "roles": [{"name": "Manager", "group": "Management", "people": 2}],
        "jobs": [
            {
                "id": "j1",
                "process": "Sales",
                "title": "Send the Quote",
                "raci": [{"role": "Manager", "letters": ["A", "R"]}],
            }
        ],
    }


@pytest.fixture
def reg(tmp_path):
    registry = Registry(RegistryDB(path=str(tmp_path / "r.db")), judge=None, clock=lambda: 1e9)
    set_registry(registry)
    yield registry
    set_registry(None)


def write(tmp_path, name: str, payload) -> str:
    path = tmp_path / name
    path.write_text(payload if isinstance(payload, str) else json.dumps(payload))
    return str(path)


def count(reg, table: str) -> int:
    return reg.db.execute(f"SELECT COUNT(*) FROM {table}")[0][0]


def test_a_dry_run_writes_nothing(reg, tmp_path):
    path = write(tmp_path, "a.json", make_file())
    (report,) = cmd.run([path], dry_run=True, db=reg.db, actor="operator:ops")
    assert report["mode"] == "dry run" and report["dry_run"] is True
    assert count(reg, "map_maps") == 0 and count(reg, "map_imports") == 0


def test_a_load_applies_and_a_second_load_updates_the_same_map(reg, tmp_path):
    path = write(tmp_path, "a.json", make_file())
    (first,) = cmd.run([path], dry_run=False, db=reg.db, actor="operator:ops")
    assert first["mode"] == "applied"
    (row,) = reg.db.execute("SELECT letter, letters FROM map_raci")
    assert row == ("A", "AR")
    cmd.run([path], dry_run=False, db=reg.db, actor="operator:ops")
    assert count(reg, "map_maps") == 1 and count(reg, "map_nodes")
    assert count(reg, "map_imports") == 2


@pytest.mark.parametrize("bad", ["{not json", json.dumps({"map": {"key": "Bad Key"}}), "[]"])
def test_a_bad_file_loads_nothing_from_any_file(reg, tmp_path, bad):
    good = write(tmp_path, "good.json", make_file())
    with pytest.raises(cmd.Refused):
        cmd.read_files([good, write(tmp_path, "bad.json", bad)])
    assert cmd.main([good, write(tmp_path, "bad.json", bad)]) == 1
    assert count(reg, "map_maps") == 0


def test_a_missing_file_is_refused_without_the_path_contents(tmp_path):
    with pytest.raises(cmd.Refused, match="cannot read"):
        cmd.read_files([str(tmp_path / "nope.json")])


def test_two_files_for_one_map_are_refused(tmp_path):
    a = write(tmp_path, "a.json", make_file())
    b = write(tmp_path, "b.json", make_file())
    with pytest.raises(cmd.Refused, match="more than one file"):
        cmd.read_files([a, b])


def test_main_without_an_approved_operator_refuses(reg, tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("REGISTRY_IMPORT_OPERATOR", raising=False)
    assert cmd.main([write(tmp_path, "a.json", make_file()), "--dry-run"]) == 1
    assert "refused" in json.loads(capsys.readouterr().out)
    assert count(reg, "map_maps") == 0


def test_a_non_utf8_file_is_unreadable_not_invalid_json(tmp_path):
    path = tmp_path / "a.json"
    path.write_bytes(b"\xff\xfe\x00bad")
    with pytest.raises(cmd.Refused, match="cannot read"):
        cmd.read_files([str(path)])


def test_a_refused_later_file_rolls_back_the_earlier_ones(reg, tmp_path, monkeypatch):
    from mira.registry import process_map
    from mira.registry.model import RegistryError

    real = process_map.import_map

    def flaky(db, payload, **kw):
        if payload["map"]["key"] == "beta":
            raise RegistryError("conflict")
        return real(db, payload, **kw)

    monkeypatch.setattr(process_map, "import_map", flaky)
    paths = [
        write(tmp_path, "a.json", make_file("acme")),
        write(tmp_path, "b.json", make_file("beta")),
    ]
    with pytest.raises(cmd.Refused, match="b.json: conflict"):
        cmd.run(paths, dry_run=False, db=reg.db, actor="operator:ops")
    assert count(reg, "map_maps") == 0 and count(reg, "map_imports") == 0


def test_two_good_files_both_persist(reg, tmp_path):
    paths = [
        write(tmp_path, "a.json", make_file("acme")),
        write(tmp_path, "b.json", make_file("beta")),
    ]
    cmd.run(paths, dry_run=False, db=reg.db, actor="operator:ops")
    assert count(reg, "map_maps") == 2


def make_large_file(key: str, job_ids: range) -> dict:
    """Jobs that each hold three tickets."""
    base = make_file(key)
    jobs = [
        {
            **base["jobs"][0],
            "id": f"j{i}",
            "title": f"Send Quote {i}",
            "work": [f"ACM-{i * 3 + n}" for n in (1, 2, 3)],
        }
        for i in job_ids
    ]
    return {**base, "jobs": jobs}


def test_a_large_report_stays_one_short_line(reg, tmp_path, capsys, monkeypatch):
    from mira.registry import access

    monkeypatch.setattr(access, "operator_context", lambda: SimpleNamespace(principal="op:ops"))
    keys = ("acme", "beta")
    paths = [write(tmp_path, f"{k}.json", make_large_file(k, range(1000))) for k in keys]

    async def add_tickets() -> None:
        for number in range(1, 3001):
            fields = {"ticket": f"ACM-{number}", "title": "Quote", "scope": "org"}
            await reg.put_work(fields, Actor("human", "pat@example.com"))

    asyncio.run(add_tickets())

    def printed() -> dict:
        assert cmd.main(paths) == 0
        (line,) = capsys.readouterr().out.splitlines()
        assert len(line.encode()) < 30_000
        return json.loads(line)

    first = printed()["maps"]
    assert [m["file"] for m in first] == ["acme.json", "beta.json"]
    for item in first:
        assert item["counts"]["work"] == {"placed": 3000, "skipped": 0, "unchanged": 0}
        assert item["counts"]["jobs"] == {"total": 1000, "kept": 0}
        assert item["kept_jobs"] == []
        assert item["kept_jobs_omitted"] == 0
        assert "work_placed" not in item and "work_skipped" not in item

    # A second file without those jobs keeps them all.
    paths = [write(tmp_path, f"{k}.json", make_large_file(k, range(1000, 1001))) for k in keys]
    second = printed()["maps"]
    for item in second:
        assert item["counts"]["jobs"] == {"total": 1001, "kept": 1000}
        assert len(item["kept_jobs"]) + item["kept_jobs_omitted"] == item["counts"]["jobs"]["kept"]
    assert any(item["kept_jobs_omitted"] > 0 for item in second)
    listed = [job for item in second for job in item["kept_jobs"]]
    assert 0 < len(listed) < 2000
    assert all(job.keys() == {"id", "tickets"} and job["tickets"] == 3 for job in listed)
