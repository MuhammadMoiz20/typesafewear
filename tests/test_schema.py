"""Smoke test: schema can be created and a row round-trips for every table."""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session
from uuid_extensions import uuid7

from pod.db.engine import make_engine
from pod.db.models import (
    Base,
    Design,
    Embedding,
    Job,
    Prompt,
    ScrapedProduct,
    Theme,
    ThemeAssignment,
    WorkerHeartbeat,
)


@pytest.fixture()
def session(tmp_path):  # type: ignore[no-untyped-def]
    db_path = tmp_path / "test.db"
    eng = make_engine(f"sqlite:///{db_path}")
    Base.metadata.create_all(eng)
    with Session(eng) as s:
        yield s


def test_round_trip_all_tables(session: Session) -> None:
    now = datetime.now(timezone.utc)
    product = ScrapedProduct(
        id=str(uuid7()),
        platform="amazon",
        platform_product_id="B000TEST",
        title="Test tee",
        image_path="scraped/amazon/test.jpg",
        image_hash="abc123",
        raw_json=json.dumps({"x": 1}),
        scraped_at=now,
    )
    theme = Theme(id=str(uuid7()), cluster_label=0, name="t", created_at=now)
    session.add_all([product, theme])
    session.flush()

    session.add_all(
        [
            Embedding(product_id=product.id, vector=b"\x00\x00", model="ViT-B-32", computed_at=now),
            ThemeAssignment(product_id=product.id, theme_id=theme.id, is_representative=True),
        ]
    )
    prompt = Prompt(
        id=str(uuid7()),
        source_product_id=product.id,
        theme_id=theme.id,
        variation="proven_performer",
        prompt_text="...",
        gem_account="gemini_1",
        created_at=now,
    )
    session.add(prompt)
    session.flush()
    session.add(
        Design(
            id=str(uuid7()),
            prompt_id=prompt.id,
            model="nano_banana",
            account="gemini_1",
            created_at=now,
        )
    )
    session.add(
        Job(
            id=str(uuid7()),
            job_type="embed",
            payload_json="{}",
            idempotency_key=f"embed:{product.id}",
            created_at=now,
        )
    )
    session.add(WorkerHeartbeat(worker_id="gemini_1", last_seen=now, status="idle"))
    session.commit()

    assert session.scalar(select(ScrapedProduct).where(ScrapedProduct.id == product.id))
    assert session.scalar(select(Job).where(Job.idempotency_key == f"embed:{product.id}"))
    assert session.scalar(select(WorkerHeartbeat).where(WorkerHeartbeat.worker_id == "gemini_1"))


def test_idempotency_key_unique(session: Session) -> None:
    now = datetime.now(timezone.utc)
    session.add(
        Job(
            id=str(uuid7()),
            job_type="embed",
            payload_json="{}",
            idempotency_key="dup",
            created_at=now,
        )
    )
    session.commit()
    session.add(
        Job(
            id=str(uuid7()),
            job_type="embed",
            payload_json="{}",
            idempotency_key="dup",
            created_at=now,
        )
    )
    with pytest.raises(Exception):
        session.commit()
