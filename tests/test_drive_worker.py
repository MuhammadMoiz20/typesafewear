"""Tests for the drive-upload worker `_process_job` + batch-done notify.

Lifecycle (heartbeat / signals / mark_dead) mirrors classifier_worker and
is covered indirectly via test_queue / test_workers_runner. Here we focus
on per-job logic, error classification, and the theme-ready notification.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from PIL import Image
from sqlalchemy.orm import Session, sessionmaker
from uuid_extensions import uuid7

from pod.db.engine import make_engine
from pod.db.models import Base, Design, Job, Prompt, Theme
from pod.queue import orchestrator as orch
from pod.workers import drive_worker as dw


class FakeDriveClient:
    def __init__(self, *, folder_id: str = "fid",
                 file_id: str = "FILE_ID",
                 ensure_exc: BaseException | None = None,
                 upload_exc: BaseException | None = None) -> None:
        self.folder_id = folder_id
        self.file_id = file_id
        self.ensure_exc = ensure_exc
        self.upload_exc = upload_exc
        self.ensure_calls: list[str] = []
        self.upload_calls: list[tuple[Path, str, str]] = []

    def ensure_folder(self, path: str) -> str:
        self.ensure_calls.append(path)
        if self.ensure_exc is not None:
            raise self.ensure_exc
        return self.folder_id

    def upload(self, local_path: Path, parent_folder_id: str, name: str) -> str:
        self.upload_calls.append((local_path, parent_folder_id, name))
        if self.upload_exc is not None:
            raise self.upload_exc
        return self.file_id


class _FakeResp:
    def __init__(self, status: int) -> None:
        self.status = status
        self.reason = "fake"


def _make_http_error(status: int) -> BaseException:
    from googleapiclient.errors import HttpError  # local import — extra dep

    return HttpError(resp=_FakeResp(status), content=b"boom")  # type: ignore[arg-type]


@pytest.fixture()
def session_factory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    db = tmp_path / "d.db"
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
    monkeypatch.setattr(dw, "session_scope", scope)

    from pod.config import settings as _settings
    monkeypatch.setattr(_settings, "data_dir", tmp_path)

    yield SessionLocal


def _seed(SessionLocal: Any, tmp_path: Path, *,  # type: ignore[no-untyped-def]
          with_image: bool = True,
          theme_name: str | None = "Cool Wizards!") -> tuple[str, str]:
    """Returns (design_id, theme_id)."""
    tid = str(uuid7())
    pid = str(uuid7())
    did = str(uuid7())
    rel = f"designs/{did}.png"
    if with_image:
        (tmp_path / "designs").mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (8, 8), (10, 20, 30)).save(tmp_path / rel, "PNG")
    with SessionLocal() as s:
        s.add(Theme(id=tid, cluster_label=3, name=theme_name, reviewed=True))
        s.add(Prompt(id=pid, theme_id=tid, variation="v1",
                     prompt_text="hi", gem_account="acct",
                     status="approved"))
        s.add(Design(id=did, prompt_id=pid, model="nano_banana",
                     account="acct", image_path=rel, status="approved"))
        s.commit()
    return did, tid


# ---- _slugify --------------------------------------------------------------


def test_slugify_basics() -> None:
    assert dw._slugify("Cool Wizards!") == "cool-wizards"
    assert dw._slugify("---A   B---") == "a-b"
    assert dw._slugify("") == "untitled"
    assert dw._slugify("***") == "untitled"


# ---- _process_job ----------------------------------------------------------


def test_process_job_happy_path(session_factory: Any, tmp_path: Path,
                                 monkeypatch: pytest.MonkeyPatch) -> None:
    did, _tid = _seed(session_factory, tmp_path)
    client = FakeDriveClient(folder_id="fid", file_id="FILE_ID")
    notified: list[tuple[str, str]] = []
    monkeypatch.setattr(dw, "notify",
                        lambda t, m, **_kw: notified.append((t, m)) or True)

    dw._process_job({"design_id": did}, client, worker_id="drive-1")

    with session_factory() as s:
        d = s.get(Design, did)
        assert d is not None
        assert d.drive_file_id == "FILE_ID"
    assert client.ensure_calls == ["POD_Designs/cool-wizards/" + did]
    assert client.upload_calls[0][1] == "fid"
    assert client.upload_calls[0][2] == "nano_banana.png"
    # No other pending jobs → notify fired.
    assert notified and notified[0][0] == "pod-pipeline: theme ready"


def test_process_job_missing_design_terminal(session_factory: Any) -> None:
    client = FakeDriveClient()
    with pytest.raises(dw._TerminalJobError):
        dw._process_job({"design_id": "nope"}, client, worker_id="drive-1")


def test_process_job_missing_image_terminal(session_factory: Any,
                                             tmp_path: Path) -> None:
    did, _tid = _seed(session_factory, tmp_path, with_image=False)
    client = FakeDriveClient()
    with pytest.raises(dw._TerminalJobError):
        dw._process_job({"design_id": did}, client, worker_id="drive-1")


def test_unnamed_theme_uses_cluster_label(session_factory: Any, tmp_path: Path,
                                          monkeypatch: pytest.MonkeyPatch) -> None:
    did, _tid = _seed(session_factory, tmp_path, theme_name=None)
    client = FakeDriveClient()
    monkeypatch.setattr(dw, "notify", lambda *a, **k: True)
    dw._process_job({"design_id": did}, client, worker_id="drive-1")
    assert client.ensure_calls[0].startswith("POD_Designs/cluster-3/")


# ---- batch-completion notify ----------------------------------------------


def test_notify_skipped_when_other_jobs_pending(session_factory: Any,
                                                 tmp_path: Path,
                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    did, tid = _seed(session_factory, tmp_path)
    # Add a sibling pending classify job referencing another design in the
    # same theme — should suppress the notify.
    other_pid = str(uuid7())
    other_did = str(uuid7())
    with session_factory() as s:
        s.add(Prompt(id=other_pid, theme_id=tid, variation="v2",
                     prompt_text="x", gem_account="acct", status="approved"))
        s.add(Design(id=other_did, prompt_id=other_pid, model="nano_banana",
                     account="acct", image_path=f"designs/{other_did}.png",
                     status="approved"))
        s.add(Job(id=str(uuid7()), job_type="classify_quality",
                  payload_json="{}",
                  idempotency_key=f"classify:{other_did}",
                  status="pending"))
        s.commit()

    client = FakeDriveClient()
    notified: list[tuple[str, str]] = []
    monkeypatch.setattr(dw, "notify",
                        lambda t, m, **_kw: notified.append((t, m)) or True)

    dw._process_job({"design_id": did}, client, worker_id="drive-1")
    assert notified == []


# ---- HttpError classification ---------------------------------------------


def test_http_error_503_classified_retry(session_factory: Any) -> None:
    exc = _make_http_error(503)
    kind, status = dw._classify_http_error(exc)
    assert kind == "retry"
    assert status == 503


def test_http_error_403_classified_auth(session_factory: Any) -> None:
    exc = _make_http_error(403)
    kind, status = dw._classify_http_error(exc)
    assert kind == "auth"
    assert status == 403


def test_http_error_404_classified_terminal(session_factory: Any) -> None:
    exc = _make_http_error(404)
    kind, status = dw._classify_http_error(exc)
    assert kind == "terminal"
    assert status == 404


def test_process_job_raises_503_upward(session_factory: Any, tmp_path: Path,
                                        monkeypatch: pytest.MonkeyPatch) -> None:
    did, _tid = _seed(session_factory, tmp_path)
    client = FakeDriveClient(upload_exc=_make_http_error(503))
    monkeypatch.setattr(dw, "notify", lambda *a, **k: True)
    from googleapiclient.errors import HttpError
    with pytest.raises(HttpError):
        dw._process_job({"design_id": did}, client, worker_id="drive-1")
