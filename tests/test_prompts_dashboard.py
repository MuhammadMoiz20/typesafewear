"""`/prompts` route tests with isolated DB + seeded theme/source/prompts."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy.orm import Session, sessionmaker
from uuid_extensions import uuid7

from pod.db.engine import make_engine
from pod.db.models import (
    Base,
    Prompt,
    ScrapedProduct,
    Theme,
    ThemeAssignment,
)

VARIATIONS = ["proven_performer", "style_shift", "mood_pivot", "cross_niche"]


def _make_prompts(theme_id: str, source_id: str, account: str = "gemini_1") -> list[Prompt]:
    now = datetime.now(timezone.utc)
    return [
        Prompt(
            id=str(uuid7()),
            source_product_id=source_id,
            theme_id=theme_id,
            variation=v,
            prompt_text=f"prompt body for {v} from {source_id[:6]}",
            gem_account=account,
            status="pending_review",
            created_at=now,
        )
        for v in VARIATIONS
    ]


@pytest.fixture()
def client(tmp_path, monkeypatch) -> Iterator[TestClient]:  # type: ignore[no-untyped-def]
    data_dir = tmp_path / "data"
    (data_dir / "images" / "scraped" / "etsy").mkdir(parents=True)
    (data_dir / "images" / "thumbnails").mkdir(parents=True)

    from pod import config as config_mod
    from pod.db import engine as engine_mod

    monkeypatch.setattr(config_mod.settings, "data_dir", data_dir)
    monkeypatch.setattr(config_mod.settings, "db_path", data_dir / "p.db")

    eng = make_engine(f"sqlite:///{data_dir}/p.db")
    Base.metadata.create_all(eng)
    SessionLocal = sessionmaker(eng, expire_on_commit=False, future=True)
    monkeypatch.setattr(engine_mod, "engine", eng)
    monkeypatch.setattr(engine_mod, "SessionLocal", SessionLocal)

    @contextmanager
    def scope() -> Iterator[Session]:
        s = SessionLocal()
        try:
            yield s
            s.commit()
        except Exception:
            s.rollback()
            raise
        finally:
            s.close()

    monkeypatch.setattr(engine_mod, "session_scope", scope)
    from pod.dashboard.routes import clusters as clusters_routes
    from pod.dashboard.routes import prompts as prompts_routes
    monkeypatch.setattr(clusters_routes, "session_scope", scope)
    monkeypatch.setattr(prompts_routes, "session_scope", scope)

    # Seed: 1 reviewed theme, 3 source products, 4 prompts per source (12 total).
    now = datetime.now(timezone.utc)
    theme_id = str(uuid7())
    with scope() as s:
        s.add(
            Theme(
                id=theme_id, cluster_label=0, name="dev-tee",
                description="developer humor", bucket="graphics_plus_text",
                reviewed=True, created_at=now,
            )
        )
        for i in range(3):
            pid = str(uuid7())
            rel = f"images/scraped/etsy/s{i}.jpg"
            Image.new("RGB", (32, 32), (50 + i * 60, 100, 200)).save(data_dir / rel)
            s.add(
                ScrapedProduct(
                    id=pid, platform="etsy", platform_product_id=f"S{i}",
                    title=f"source-{i}", image_path=rel, image_hash=f"h{i}",
                    scraped_at=now,
                )
            )
            s.add(ThemeAssignment(product_id=pid, theme_id=theme_id, is_representative=True))
            for p in _make_prompts(theme_id, pid):
                s.add(p)

    from pod.dashboard.app import create_app

    yield TestClient(create_app())


def test_index_shows_theme_with_zero_approved(client: TestClient) -> None:
    r = client.get("/prompts")
    assert r.status_code == 200
    assert "dev-tee" in r.text
    assert "12 total" in r.text
    assert "0 approved" in r.text
    assert "target 10 per theme" in r.text


def test_detail_shows_groups_and_prompts(client: TestClient) -> None:
    r = client.get("/prompts")
    import re
    theme_id = re.search(r'href="/prompts/([0-9a-f-]+)"', r.text).group(1)  # type: ignore[union-attr]

    r2 = client.get(f"/prompts/{theme_id}")
    assert r2.status_code == 200
    # 3 source groups
    assert r2.text.count("Approve all") == 3
    # 12 prompt cards
    assert r2.text.count('id="prompt-') == 12
    # All four variations present
    for v in VARIATIONS:
        assert v.replace("_", " ") in r2.text


def test_approve_reject_pending_lifecycle(client: TestClient) -> None:
    r = client.get("/prompts")
    import re
    theme_id = re.search(r'href="/prompts/([0-9a-f-]+)"', r.text).group(1)  # type: ignore[union-attr]
    r2 = client.get(f"/prompts/{theme_id}")
    pid = re.search(r'id="prompt-([0-9a-f-]+)"', r2.text).group(1)  # type: ignore[union-attr]

    r_a = client.post(f"/prompts/{pid}/approve")
    assert r_a.status_code == 200
    assert ">approved<" in r_a.text

    r_r = client.post(f"/prompts/{pid}/reject")
    assert ">rejected<" in r_r.text

    r_p = client.post(f"/prompts/{pid}/pending")
    assert ">approved<" not in r_p.text
    assert ">rejected<" not in r_p.text


def test_edit_updates_text(client: TestClient) -> None:
    r = client.get("/prompts")
    import re
    theme_id = re.search(r'href="/prompts/([0-9a-f-]+)"', r.text).group(1)  # type: ignore[union-attr]
    r2 = client.get(f"/prompts/{theme_id}")
    pid = re.search(r'id="prompt-([0-9a-f-]+)"', r2.text).group(1)  # type: ignore[union-attr]

    r_e = client.post(
        f"/prompts/{pid}/edit",
        data={"prompt_text": "EDITED prompt body with #FF0000 hex"},
    )
    assert r_e.status_code == 200
    assert "EDITED prompt body" in r_e.text

    r_bad = client.post(f"/prompts/{pid}/edit", data={"prompt_text": "   "})
    assert r_bad.status_code == 400


def test_approve_all_in_source(client: TestClient) -> None:
    r = client.get("/prompts")
    import re
    theme_id = re.search(r'href="/prompts/([0-9a-f-]+)"', r.text).group(1)  # type: ignore[union-attr]
    r2 = client.get(f"/prompts/{theme_id}")
    # Grab the first approve-all source URL
    source_match = re.search(
        rf"/prompts/theme/{theme_id}/source/([0-9a-f-]+)/approve-all", r2.text
    )
    assert source_match
    source_id = source_match.group(1)

    # Reject one prompt from that source first; bulk approve must skip it.
    reject_pid = (
        re.search(r'id="prompt-([0-9a-f-]+)"', r2.text).group(1)  # type: ignore[union-attr]
    )
    client.post(f"/prompts/{reject_pid}/reject")

    r_bulk = client.post(
        f"/prompts/theme/{theme_id}/source/{source_id}/approve-all",
        follow_redirects=True,
    )
    assert r_bulk.status_code == 200
    # After bulk: 3 of 4 in that source should be approved (1 stayed rejected),
    # so theme-level approved = 3.
    assert "3 approved" in r_bulk.text
    assert "1 rejected" in r_bulk.text


def test_regen_source_drops_four_prompts(client: TestClient) -> None:
    r = client.get("/prompts")
    import re
    theme_id = re.search(r'href="/prompts/([0-9a-f-]+)"', r.text).group(1)  # type: ignore[union-attr]
    r2 = client.get(f"/prompts/{theme_id}")
    pid = re.search(r'id="prompt-([0-9a-f-]+)"', r2.text).group(1)  # type: ignore[union-attr]

    r_re = client.post(f"/prompts/{pid}/regen-source", follow_redirects=True)
    assert r_re.status_code == 200
    # 12 → 8 prompts after one source's 4 are dropped
    assert r_re.text.count('id="prompt-') == 8
