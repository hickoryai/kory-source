"""Rules reach a review even when one of their two stores fails."""

from types import SimpleNamespace

import pytest

from mira.config import MiraConfig
from mira.dashboard import api
from mira.index.store import IndexStore
from mira.registry.review_context import build_review_context


@pytest.mark.asyncio
async def test_global_rules_apply_when_the_repository_index_fails(monkeypatch, caplog):
    def broken(*args, **kwargs):
        raise RuntimeError("SUPERSECRET")

    monkeypatch.setattr(IndexStore, "open", broken)
    monkeypatch.setattr(
        api, "_app_db", SimpleNamespace(get_global_rules_text=lambda: ["No raw SQL: Use the ORM."])
    )
    engine = SimpleNamespace(
        config=MiraConfig(),
        provider=None,
        _pr_info=SimpleNamespace(owner="acme", repo="svc", platform="github"),
    )
    _, learned, custom = await build_review_context(engine, [])
    assert learned == []
    assert custom == [{"title": "No raw SQL", "content": "Use the ORM."}]
    assert "RuntimeError" in caplog.text and "SUPERSECRET" not in caplog.text
