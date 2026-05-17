"""Tests for enqueue_generate: emits generate_* jobs for approved Prompts
that don't already have a Design row for the given model."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

import pytest
from sqlalchemy.orm import Session, sessionmaker
from uuid_extensions import uuid7

from pod.db.engine import make_engine
from pod.db.models import Base, Design, Job, Prompt, Theme
from pod.queue import enqueue as enqueue_mod
from pod.queue import orchestrator as orch
from pod.queue.enqueue import GENERATION_MODELS, enqueue_generate


@pytest.fixture()
def session_factory(tmp_path, monkeypatch):  # type: ignore[no-untyped-def]
    db = tmp_path / "q.db"
    eng = make_engine(f"sqlite:///{db}")
    Base.metadata.create_all(eng)
    SessionLocal = sessionmaker(eng, expire_on_commit=False, future=True)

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

    from pod.db import engine as engine_mod
    monkeypatch.setattr(engine_mod, "engine", eng)
    monkeypatch.setattr(engine_mod, "SessionLocal", SessionLocal)
    monkeypatch.setattr(engine_mod, "session_scope", scope)
    monkeypatch.setattr(orch, "session_scope", scope)
    monkeypatch.setattr(enqueue_mod, "session_scope", scope)

    yield SessionLocal


def _mk_theme(SessionLocal) -> str:  # type: ignore[no-untyped-def]
    tid = str(uuid7())
    with SessionLocal() as s:
        s.add(Theme(id=tid, cluster_label="c1"))
        s.commit()
    return tid


def _mk_prompt(SessionLocal, theme_id: str, status: str = "approved") -> str:  # type: ignore[no-untyped-def]
    pid = str(uuid7())
    with SessionLocal() as s:
        s.add(
            Prompt(
                id=pid,
                theme_id=theme_id,
                variation="v1",
                prompt_text="text",
                gem_account="acct",
                status=status,
            )
        )
        s.commit()
    return pid


def _mk_design(SessionLocal, prompt_id: str, model: str) -> None:  # type: ignore[no-untyped-def]
    with SessionLocal() as s:
        s.add(
            Design(
                id=str(uuid7()),
                prompt_id=prompt_id,
                model=model,
                account="acct",
            )
        )
        s.commit()


def test_approved_prompt_with_no_design_enqueues_both(session_factory) -> None:  # type: ignore[no-untyped-def]
    tid = _mk_theme(session_factory)
    _mk_prompt(session_factory, tid)

    stats = enqueue_generate()
    assert stats.enqueued == 2
    assert stats.skipped_already_done == 0
    assert stats.skipped_duplicate == 0
    with session_factory() as s:
        jobs = s.query(Job).all()
        assert {j.job_type for j in jobs} == {"generate_nano_banana", "generate_chatgpt"}


def test_existing_design_skips_that_model(session_factory) -> None:  # type: ignore[no-untyped-def]
    tid = _mk_theme(session_factory)
    pid = _mk_prompt(session_factory, tid)
    _mk_design(session_factory, pid, "nano_banana")

    stats = enqueue_generate()
    assert stats.enqueued == 1
    assert stats.skipped_already_done == 1
    with session_factory() as s:
        jobs = s.query(Job).all()
        assert len(jobs) == 1
        assert jobs[0].job_type == "generate_chatgpt"


def test_non_approved_prompt_yields_no_jobs(session_factory) -> None:  # type: ignore[no-untyped-def]
    tid = _mk_theme(session_factory)
    _mk_prompt(session_factory, tid, status="pending_review")
    _mk_prompt(session_factory, tid, status="rejected")

    stats = enqueue_generate()
    assert stats.enqueued == 0
    assert stats.candidates == 0
    with session_factory() as s:
        assert s.query(Job).count() == 0


def test_model_filter_only_enqueues_that_model(session_factory) -> None:  # type: ignore[no-untyped-def]
    tid = _mk_theme(session_factory)
    _mk_prompt(session_factory, tid)

    stats = enqueue_generate(model="nano_banana")
    assert stats.enqueued == 1
    with session_factory() as s:
        jobs = s.query(Job).all()
        assert len(jobs) == 1
        assert jobs[0].job_type == "generate_nano_banana"


def test_second_call_is_idempotent(session_factory) -> None:  # type: ignore[no-untyped-def]
    tid = _mk_theme(session_factory)
    _mk_prompt(session_factory, tid)

    first = enqueue_generate()
    assert first.enqueued == 2
    second = enqueue_generate()
    assert second.enqueued == 0
    assert second.skipped_duplicate == 2


def test_unknown_model_raises(session_factory) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(ValueError):
        enqueue_generate(model="dalle")


def test_generation_models_constant() -> None:
    assert GENERATION_MODELS == ("nano_banana", "chatgpt_image_2")
