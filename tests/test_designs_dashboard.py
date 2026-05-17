"""`/designs` route tests with seeded prompts + designs + jobs verification."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker
from uuid_extensions import uuid7

from pod.db.engine import make_engine
from pod.db.models import (
    Base,
    Design,
    Job,
    Prompt,
    Theme,
)


@pytest.fixture()
def client(tmp_path, monkeypatch) -> Iterator[TestClient]:  # type: ignore[no-untyped-def]
    data_dir = tmp_path / "data"
    (data_dir / "images" / "thumbnails").mkdir(parents=True)
    (data_dir / "designs" / "nano_banana").mkdir(parents=True)
    (data_dir / "designs" / "chatgpt_image_2").mkdir(parents=True)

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
    # All consumers reach session_scope via their own import — patch each one.
    from pod.dashboard.routes import designs as designs_routes
    from pod.queue import enqueue as enqueue_mod
    from pod.queue import orchestrator as orch_mod

    monkeypatch.setattr(designs_routes, "session_scope", scope)
    monkeypatch.setattr(enqueue_mod, "session_scope", scope)
    monkeypatch.setattr(orch_mod, "session_scope", scope)

    # Seed: 1 theme, 1 prompt, 2 designs (different models, different scores).
    now = datetime.now(timezone.utc)
    theme_id = str(uuid7())
    prompt_id = str(uuid7())
    design_a_id = str(uuid7())
    design_b_id = str(uuid7())

    rel_a = "designs/nano_banana/a.png"
    rel_b = "designs/chatgpt_image_2/b.png"
    Image.new("RGB", (32, 32), (200, 100, 50)).save(data_dir / rel_a)
    Image.new("RGB", (32, 32), (50, 100, 200)).save(data_dir / rel_b)

    with scope() as s:
        s.add(
            Theme(
                id=theme_id, cluster_label=0, name="dev-tee",
                description="dev humor", bucket="graphics_plus_text",
                reviewed=True, created_at=now,
            )
        )
        s.add(
            Prompt(
                id=prompt_id, source_product_id=None, theme_id=theme_id,
                variation="proven_performer", prompt_text="a developer t-shirt",
                gem_account="gemini_1", status="approved", created_at=now,
            )
        )
        s.add(
            Design(
                id=design_a_id, prompt_id=prompt_id, model="nano_banana",
                account="nb_1", image_path=rel_a, quality_score=0.85,
                quality_notes="crisp lines", status="pending_review",
                created_at=now,
            )
        )
        s.add(
            Design(
                id=design_b_id, prompt_id=prompt_id, model="chatgpt_image_2",
                account="cgpt_1", image_path=rel_b, quality_score=0.30,
                quality_notes="muddy", status="pending_review", created_at=now,
            )
        )

    from pod.dashboard.app import create_app

    tc = TestClient(create_app())
    tc.theme_id = theme_id  # type: ignore[attr-defined]
    tc.prompt_id = prompt_id  # type: ignore[attr-defined]
    tc.design_a_id = design_a_id  # type: ignore[attr-defined]
    tc.design_b_id = design_b_id  # type: ignore[attr-defined]
    tc.SessionLocal = SessionLocal  # type: ignore[attr-defined]
    yield tc


def test_index_shows_theme_row(client: TestClient) -> None:
    r = client.get("/designs")
    assert r.status_code == 200
    assert "dev-tee" in r.text
    assert "2 total" in r.text


def test_theme_detail_shows_cards(client: TestClient) -> None:
    theme_id = client.theme_id  # type: ignore[attr-defined]
    r = client.get(f"/designs/{theme_id}")
    assert r.status_code == 200
    assert r.text.count('id="design-') == 2
    assert "nano_banana" in r.text
    assert "chatgpt_image_2" in r.text


def test_approve_sets_status_and_enqueues_drive_upload(client: TestClient) -> None:
    design_a_id = client.design_a_id  # type: ignore[attr-defined]
    r = client.post(f"/designs/{design_a_id}/approve")
    assert r.status_code == 200
    assert ">approved<" in r.text

    SessionLocal = client.SessionLocal  # type: ignore[attr-defined]
    with SessionLocal() as s:
        d = s.get(Design, design_a_id)
        assert d.status == "approved"
        job = s.execute(
            select(Job).where(Job.idempotency_key == f"drive_upload:{design_a_id}")
        ).scalar_one_or_none()
        assert job is not None
        assert job.job_type == "drive_upload"


def test_reject_sets_status(client: TestClient) -> None:
    design_b_id = client.design_b_id  # type: ignore[attr-defined]
    r = client.post(f"/designs/{design_b_id}/reject")
    assert r.status_code == 200
    assert ">rejected<" in r.text


def test_regenerate_enqueues_new_generate_job(client: TestClient) -> None:
    design_a_id = client.design_a_id  # type: ignore[attr-defined]
    prompt_id = client.prompt_id  # type: ignore[attr-defined]
    r = client.post(f"/designs/{design_a_id}/regenerate", follow_redirects=False)
    assert r.status_code == 303

    SessionLocal = client.SessionLocal  # type: ignore[attr-defined]
    # n_existing was 1 (one nano_banana design) → suffix r1.
    expected_key = f"generate:{prompt_id}:nano_banana:r1"
    with SessionLocal() as s:
        job = s.execute(
            select(Job).where(Job.idempotency_key == expected_key)
        ).scalar_one_or_none()
        assert job is not None
        assert job.job_type == "generate_nano_banana"


def test_thumb_serves_designs_path(client: TestClient) -> None:
    r = client.get("/thumb/designs/nano_banana/a.png")
    assert r.status_code == 200
    # Should serve image bytes (jpeg thumbnail or original png).
    assert r.headers["content-type"].startswith("image/")
