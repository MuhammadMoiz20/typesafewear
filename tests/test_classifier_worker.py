"""Tests for the quality classifier worker `_process_job`.

The classifier loop's lifecycle (heartbeat, signals, mark_dead) mirrors
gem/generation workers and is covered by their tests + test_queue.py.
We focus on the per-job logic: row lookup, file check, classify(), update.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from PIL import Image
from sqlalchemy.orm import Session, sessionmaker
from uuid_extensions import uuid7

from pod.db.engine import make_engine
from pod.db.models import Base, Design, Prompt, Theme
from pod.quality.classifier import QualityVerdict
from pod.queue import orchestrator as orch
from pod.workers import classifier_worker as cw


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
    monkeypatch.setattr(cw, "session_scope", scope)

    from pod.config import settings as _settings
    monkeypatch.setattr(_settings, "data_dir", tmp_path)

    yield SessionLocal


def _seed_design(SessionLocal, tmp_path: Path, *,  # type: ignore[no-untyped-def]
                 with_image: bool = True,
                 prompt_text: str = "a wizard cat") -> str:
    tid = str(uuid7())
    pid = str(uuid7())
    did = str(uuid7())
    rel = f"designs/{did}.png"
    if with_image:
        (tmp_path / "designs").mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (8, 8), (10, 20, 30)).save(tmp_path / rel, "PNG")
    with SessionLocal() as s:
        s.add(Theme(id=tid, cluster_label=1))
        s.add(Prompt(id=pid, theme_id=tid, variation="v1",
                     prompt_text=prompt_text, gem_account="acct",
                     status="approved"))
        s.add(Design(id=did, prompt_id=pid, model="nano_banana",
                     account="acct", image_path=rel, status="pending_review"))
        s.commit()
    return did


def test_process_job_happy_path(session_factory, tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    did = _seed_design(session_factory, tmp_path)
    monkeypatch.setattr(
        cw, "classify", lambda _path, _text: QualityVerdict(0.7, "good"),
    )

    cw._process_job({"design_id": did}, worker_id="classifier-1")

    with session_factory() as s:
        d = s.get(Design, did)
        assert d is not None
        assert d.quality_score == 0.7
        assert d.quality_notes == "good"


def test_process_job_missing_design_terminal(session_factory) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(cw._TerminalJobError):
        cw._process_job({"design_id": "does-not-exist"}, worker_id="classifier-1")


def test_process_job_missing_image_terminal(session_factory, tmp_path) -> None:  # type: ignore[no-untyped-def]
    did = _seed_design(session_factory, tmp_path, with_image=False)
    with pytest.raises(cw._TerminalJobError):
        cw._process_job({"design_id": did}, worker_id="classifier-1")


def test_process_job_sdk_unavailable_still_writes(  # type: ignore[no-untyped-def]
    session_factory, tmp_path, monkeypatch
) -> None:
    """When the SDK is missing the classifier returns (0.0, '<sdk_unavailable>').
    We want that surfaced on the Design row, not silently dropped — operators
    can then filter for it."""
    did = _seed_design(session_factory, tmp_path)
    monkeypatch.setattr(
        cw, "classify", lambda _p, _t: QualityVerdict(0.0, "<sdk_unavailable>"),
    )

    cw._process_job({"design_id": did}, worker_id="classifier-1")

    with session_factory() as s:
        d = s.get(Design, did)
        assert d is not None
        assert d.quality_score == 0.0
        assert d.quality_notes == "<sdk_unavailable>"
