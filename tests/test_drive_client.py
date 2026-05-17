"""Unit tests for DriveClient. Fully mocks googleapiclient so no real calls."""

from __future__ import annotations

import sys
import types
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from pod.drive.client import DriveClient


class FakeRequest:
    def __init__(self, result: dict[str, Any]) -> None:
        self._result = result

    def execute(self) -> dict[str, Any]:
        return self._result


class FakeFiles:
    def __init__(self) -> None:
        self.created: list[dict[str, Any]] = []
        self.updated: list[dict[str, Any]] = []
        # (parent_id, name, is_folder) -> file_id
        self.existing: dict[tuple[str, str, bool], str] = {}
        self._counter = 0
        self.list_calls: int = 0
        self.create_calls: int = 0
        self.update_calls: int = 0

    def _next_id(self) -> str:
        self._counter += 1
        return f"id-{self._counter}"

    def list(self, *, q: str, fields: str, pageSize: int) -> FakeRequest:
        self.list_calls += 1
        # Parse parent_id and name out of the Drive query.
        # Query shape: "'<parent>' in parents and name='<name>' and trashed=false[ and mimeType=...]"
        parent_id = q.split("'", 2)[1]
        name_segment = q.split("name='", 1)[1]
        name = name_segment.split("'", 1)[0].replace("\\'", "'")
        is_folder = "mimeType=" in q
        match: str | None = None
        for (p, n, f), fid in self.existing.items():
            if p == parent_id and n == name and f == is_folder:
                match = fid
                break
        if match is None:
            return FakeRequest({"files": []})
        return FakeRequest({"files": [{"id": match, "name": name}]})

    def create(
        self, *, body: dict[str, Any], media_body: Any = None, fields: str = ""
    ) -> FakeRequest:
        self.create_calls += 1
        fid = self._next_id()
        is_folder = body.get("mimeType") == "application/vnd.google-apps.folder"
        parent = body["parents"][0]
        name = body["name"]
        self.existing[(parent, name, is_folder)] = fid
        self.created.append(
            {
                "id": fid,
                "name": name,
                "parent": parent,
                "is_folder": is_folder,
                "media": media_body,
            }
        )
        return FakeRequest({"id": fid})

    def update(self, *, fileId: str, media_body: Any) -> FakeRequest:
        self.update_calls += 1
        self.updated.append({"id": fileId, "media": media_body})
        return FakeRequest({"id": fileId})


class FakeService:
    def __init__(self, files: FakeFiles) -> None:
        self._files = files

    def files(self) -> FakeFiles:
        return self._files


@pytest.fixture
def fake_files() -> FakeFiles:
    return FakeFiles()


@pytest.fixture
def patched_client(fake_files: FakeFiles) -> Any:
    """DriveClient with _get_service stubbed to a FakeService."""
    client = DriveClient(
        credentials_path=Path("/nonexistent.json"), parent_folder_id="ROOT"
    )

    def _get_service_stub() -> FakeService:
        return FakeService(fake_files)

    client._get_service = _get_service_stub  # type: ignore[method-assign]
    return client


def test_constructor_does_not_build_service() -> None:
    # If the constructor called googleapiclient, importing/instantiating with a
    # bogus creds path would explode. It must not.
    client = DriveClient(
        credentials_path=Path("/does/not/exist.json"), parent_folder_id="ROOT"
    )
    assert client._service is None


def test_ensure_folder_creates_full_chain(
    patched_client: DriveClient, fake_files: FakeFiles
) -> None:
    leaf = patched_client.ensure_folder("a/b/c")
    assert leaf == "id-3"
    assert fake_files.create_calls == 3
    parents_in_order = [c["parent"] for c in fake_files.created]
    assert parents_in_order == ["ROOT", "id-1", "id-2"]
    assert all(c["is_folder"] for c in fake_files.created)


def test_ensure_folder_is_idempotent_via_cache(
    patched_client: DriveClient, fake_files: FakeFiles
) -> None:
    first = patched_client.ensure_folder("a/b/c")
    list_after_first = fake_files.list_calls
    second = patched_client.ensure_folder("a/b/c")
    assert first == second
    assert fake_files.create_calls == 3  # no new creates
    assert fake_files.list_calls == list_after_first  # cache prevented re-listing


def test_ensure_folder_reuses_existing(
    patched_client: DriveClient, fake_files: FakeFiles
) -> None:
    fake_files.existing[("ROOT", "a", True)] = "pre-a"
    leaf = patched_client.ensure_folder("a/b/c")
    assert fake_files.create_calls == 2
    # b created under existing 'a', c created under newly created 'b'
    parents = [c["parent"] for c in fake_files.created]
    assert parents == ["pre-a", fake_files.created[0]["id"]]
    assert leaf == fake_files.created[-1]["id"]


def test_upload_creates_new_file(
    patched_client: DriveClient, fake_files: FakeFiles, tmp_path: Path
) -> None:
    local = tmp_path / "x.png"
    local.write_bytes(b"fake-png")
    with patch("googleapiclient.http.MediaFileUpload", lambda *a, **kw: ("media", a, kw)):
        fid = patched_client.upload(local, parent_folder_id="P", name="x.png")
    assert fake_files.create_calls == 1
    assert fake_files.update_calls == 0
    assert fid == fake_files.created[0]["id"]


def test_upload_replaces_existing_file(
    patched_client: DriveClient, fake_files: FakeFiles, tmp_path: Path
) -> None:
    fake_files.existing[("P", "x.png", False)] = "old-id"
    local = tmp_path / "x.png"
    local.write_bytes(b"fake-png")
    with patch("googleapiclient.http.MediaFileUpload", lambda *a, **kw: ("media", a, kw)):
        fid = patched_client.upload(local, parent_folder_id="P", name="x.png")
    assert fake_files.update_calls == 1
    assert fake_files.create_calls == 0
    assert fid == "old-id"


def test_ensure_folder_requires_parent_configured() -> None:
    client = DriveClient(credentials_path=Path("/nope.json"), parent_folder_id=None)
    with pytest.raises(RuntimeError):
        client.ensure_folder("a/b")


def test_get_service_lazily_builds(monkeypatch: pytest.MonkeyPatch) -> None:
    # Inject fake google modules so _get_service can import them without the
    # real packages being installed in the test env.
    fake_sa = types.ModuleType("google.oauth2.service_account")
    build_calls: list[dict[str, Any]] = []

    class _Creds:
        @staticmethod
        def from_service_account_file(path: str, scopes: list[str]) -> str:
            return f"creds:{path}:{','.join(scopes)}"

    fake_sa.Credentials = _Creds  # type: ignore[attr-defined]
    fake_oauth2 = types.ModuleType("google.oauth2")
    fake_oauth2.service_account = fake_sa  # type: ignore[attr-defined]
    fake_google = types.ModuleType("google")
    fake_google.oauth2 = fake_oauth2  # type: ignore[attr-defined]

    fake_disc = types.ModuleType("googleapiclient.discovery")

    def _build(name: str, version: str, credentials: str, cache_discovery: bool) -> str:
        build_calls.append(
            {
                "name": name,
                "version": version,
                "creds": credentials,
                "cache": cache_discovery,
            }
        )
        return f"svc:{name}:{version}"

    fake_disc.build = _build  # type: ignore[attr-defined]
    fake_gac = types.ModuleType("googleapiclient")
    fake_gac.discovery = fake_disc  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "google", fake_google)
    monkeypatch.setitem(sys.modules, "google.oauth2", fake_oauth2)
    monkeypatch.setitem(sys.modules, "google.oauth2.service_account", fake_sa)
    monkeypatch.setitem(sys.modules, "googleapiclient", fake_gac)
    monkeypatch.setitem(sys.modules, "googleapiclient.discovery", fake_disc)

    client = DriveClient(credentials_path=Path("/c.json"), parent_folder_id="ROOT")
    svc1 = client._get_service()
    svc2 = client._get_service()
    assert svc1 == "svc:drive:v3"
    assert svc1 is svc2  # cached
    assert len(build_calls) == 1
