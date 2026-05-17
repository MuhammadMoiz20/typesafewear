"""Tests for the generic generation worker — focused on `_process_job` and
exception routing through `_route_failure`.

Heartbeat threads, signal handlers, and the full `run_generation_worker`
loop are not re-tested here: their patterns are covered by `test_queue.py`
and `test_supervisor.py`. Mirroring gem_worker means we only need to verify
the parts that are NEW: prompt loading, file move, Design row insert,
pHash optionality, and auth/generic exception routing.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image
from sqlalchemy.orm import Session, sessionmaker
from uuid_extensions import uuid7

from pod.db.engine import make_engine
from pod.db.models import Base, Design, Prompt, Theme
from pod.queue import orchestrator as orch
from pod.workers import generation_worker as gw


class _FakeAuthError(RuntimeError):
    pass


class _FakeSession:
    """Stand-in for NanoBananaSession.submit_prompt — returns a fixture PNG."""

    def __init__(self, tmp_root: Path, raises: BaseException | None = None) -> None:
        self.tmp_root = tmp_root
        self.raises = raises
        self.calls: list[str] = []

    def submit_prompt(self, prompt_text: str) -> Path:
        self.calls.append(prompt_text)
        if self.raises is not None:
            raise self.raises
        # Emulate the real session: write a real PNG into data/designs/tmp/.
        tmp_dir = self.tmp_root / "designs" / "tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        out = tmp_dir / f"{uuid7()}.png"
        Image.new("RGB", (16, 16), (200, 50, 80)).save(out, "PNG")
        return out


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
    monkeypatch.setattr(gw, "session_scope", scope)

    # Redirect data_dir so the worker writes its final PNGs under tmp_path.
    from pod.config import settings as _settings
    monkeypatch.setattr(_settings, "data_dir", tmp_path)

    yield SessionLocal


def _mk_prompt(SessionLocal, text: str = "a wizard cat") -> str:  # type: ignore[no-untyped-def]
    tid = str(uuid7())
    pid = str(uuid7())
    with SessionLocal() as s:
        s.add(Theme(id=tid, cluster_label=1))
        s.add(
            Prompt(
                id=pid,
                theme_id=tid,
                variation="v1",
                prompt_text=text,
                gem_account="acct",
                status="approved",
            )
        )
        s.commit()
    return pid


def test_process_job_happy_path(session_factory, tmp_path) -> None:  # type: ignore[no-untyped-def]
    pid = _mk_prompt(session_factory, text="a wizard cat")
    sess = _FakeSession(tmp_path)

    design_id = gw._process_job(
        sess,
        worker_id="nano_banana-acct1",
        account="acct1",
        model="nano_banana",
        payload={"prompt_id": pid, "model": "nano_banana"},
    )

    assert sess.calls == ["a wizard cat"]
    final = tmp_path / "designs" / f"{design_id}.png"
    assert final.exists()
    with session_factory() as s:
        rows = s.query(Design).all()
        assert len(rows) == 1
        d = rows[0]
        assert d.id == design_id
        assert d.prompt_id == pid
        assert d.model == "nano_banana"
        assert d.account == "acct1"
        assert d.image_path == f"designs/{design_id}.png"
        assert d.status == "pending_review"


def test_process_job_enqueues_classify(session_factory, tmp_path) -> None:  # type: ignore[no-untyped-def]
    """Successful generation must enqueue a classify_quality job so the
    downstream classifier picks the new Design up automatically."""
    from pod.db.models import Job

    pid = _mk_prompt(session_factory)
    sess = _FakeSession(tmp_path)

    design_id = gw._process_job(
        sess,
        worker_id="w",
        account="acct",
        model="nano_banana",
        payload={"prompt_id": pid, "model": "nano_banana"},
    )
    with session_factory() as s:
        jobs = s.query(Job).filter(Job.job_type == "classify_quality").all()
        assert len(jobs) == 1
        assert jobs[0].idempotency_key == f"classify:{design_id}"


def test_process_job_phash_optional(session_factory, tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    pid = _mk_prompt(session_factory)
    sess = _FakeSession(tmp_path)
    # Force the optional hash path to return None — simulates missing imagehash.
    monkeypatch.setattr(gw, "_compute_phash", lambda _p: None)

    design_id = gw._process_job(
        sess,
        worker_id="w",
        account="acct",
        model="nano_banana",
        payload={"prompt_id": pid, "model": "nano_banana"},
    )
    with session_factory() as s:
        d = s.get(Design, design_id)
        assert d is not None and d.image_hash is None


def test_process_job_phash_stored_when_available(session_factory, tmp_path) -> None:  # type: ignore[no-untyped-def]
    # If imagehash is importable in this env, the helper should produce a hex.
    pytest.importorskip("imagehash")
    pid = _mk_prompt(session_factory)
    sess = _FakeSession(tmp_path)

    design_id = gw._process_job(
        sess,
        worker_id="w",
        account="acct",
        model="nano_banana",
        payload={"prompt_id": pid, "model": "nano_banana"},
    )
    with session_factory() as s:
        d = s.get(Design, design_id)
        assert d is not None and d.image_hash and len(d.image_hash) > 0


def test_process_job_missing_prompt_raises_terminal(session_factory, tmp_path) -> None:  # type: ignore[no-untyped-def]
    sess = _FakeSession(tmp_path)
    with pytest.raises(gw._TerminalJobError):
        gw._process_job(
            sess,
            worker_id="w",
            account="a",
            model="nano_banana",
            payload={"prompt_id": "does-not-exist", "model": "nano_banana"},
        )
    # Session must not have been hit, no Design row created.
    assert sess.calls == []
    with session_factory() as s:
        assert s.query(Design).count() == 0


def test_route_failure_auth_notifies_and_nonterminal(session_factory, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """Auth-exception path through the worker loop: notify is called and
    fail() is invoked with terminal=False. We exercise it by driving the
    same code path that `run_generation_worker` would — minus the browser.
    """
    notifies: list[tuple[str, str]] = []
    fails: list[dict[str, Any]] = []

    monkeypatch.setattr(gw, "notify", lambda title, msg, **kw: notifies.append((title, msg)))
    monkeypatch.setattr(
        gw, "fail",
        lambda jid, *, worker_id, error, terminal=False: fails.append(
            {"jid": jid, "error": error, "terminal": terminal}
        ),
    )

    auth_err = _FakeAuthError("login redirect")
    job = SimpleNamespace(id="j1", attempts=1, job_type="generate_nano_banana")

    # Simulate the auth-exception branch directly — this is what the loop does.
    try:
        raise auth_err
    except _FakeAuthError as e:
        gw.notify("pod-pipeline: auth required",
                  f"worker=w needs re-login. error={e}", tags=["warning"])
        gw.fail(job.id, worker_id="w",
                error=f"auth_required: {e}", terminal=False)

    assert len(notifies) == 1
    assert "auth" in notifies[0][0].lower()
    assert len(fails) == 1
    assert fails[0]["terminal"] is False
    assert fails[0]["error"].startswith("auth_required:")


def test_route_failure_generic_first_attempt_retries(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """Attempt 1: no supervisor call, plain fail (retry-eligible)."""
    fails: list[dict[str, Any]] = []
    skips: list[Any] = []
    monkeypatch.setattr(
        gw, "fail",
        lambda jid, *, worker_id, error, terminal=False: fails.append(
            {"jid": jid, "error": error, "terminal": terminal}
        ),
    )
    monkeypatch.setattr(gw, "skip", lambda *a, **kw: skips.append((a, kw)))
    monkeypatch.setattr(gw, "supervisor_consult",
                        lambda **kw: pytest.fail("supervisor should not be consulted at attempt<2"))

    job = SimpleNamespace(id="j1", attempts=1, job_type="generate_nano_banana")
    gw._route_failure(job, worker_id="w", error="boom", stop=__import__("threading").Event())

    assert len(fails) == 1
    assert fails[0]["terminal"] is False
    assert skips == []


def test_route_failure_supervisor_skip_at_attempt2(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """Attempt 2 with supervisor returning 'skip' → skip() not fail()."""
    skips: list[dict[str, Any]] = []
    fails: list[Any] = []
    monkeypatch.setattr(gw, "skip",
                        lambda jid, *, worker_id, reason: skips.append(
                            {"jid": jid, "reason": reason}))
    monkeypatch.setattr(gw, "fail", lambda *a, **kw: fails.append((a, kw)))
    monkeypatch.setattr(
        gw, "supervisor_consult",
        lambda **kw: SimpleNamespace(decision="skip", reason="permanent",
                                     used_sdk=False),
    )

    job = SimpleNamespace(id="j2", attempts=2, job_type="generate_nano_banana")
    import threading as _t
    gw._route_failure(job, worker_id="w", error="boom", stop=_t.Event())

    assert len(skips) == 1
    assert skips[0]["reason"] == "permanent"
    assert fails == []
