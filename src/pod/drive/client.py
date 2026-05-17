"""Google Drive client wrapper.

Lazy-imports the google API libs so this module stays importable in slim
environments. Auth + service construction is deferred until the first call
that actually needs Drive — matches the apify_client lazy-import pattern.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast

from pod.logging import get_logger

_log = get_logger(__name__)

_FOLDER_MIME = "application/vnd.google-apps.folder"
_SCOPES = ["https://www.googleapis.com/auth/drive"]


class DriveClient:
    def __init__(self, credentials_path: Path, parent_folder_id: str | None) -> None:
        self._credentials_path = credentials_path
        self._parent_folder_id = parent_folder_id
        self._service: Any | None = None
        # Cache (parent_id, name) -> folder_id so repeated ensure_folder calls
        # for overlapping path prefixes don't re-query Drive.
        self._folder_cache: dict[tuple[str, str], str] = {}

    def _get_service(self) -> Any:
        if self._service is not None:
            return self._service
        from google.oauth2.service_account import Credentials  # local import
        from googleapiclient.discovery import build  # local import

        creds = cast(Any, Credentials).from_service_account_file(
            str(self._credentials_path), scopes=_SCOPES
        )
        self._service = build("drive", "v3", credentials=creds, cache_discovery=False)
        return self._service

    def _find_child(self, parent_id: str, name: str, *, folder: bool) -> str | None:
        service = cast(Any, self._get_service())
        # Escape single quotes in name per Drive query syntax.
        safe_name = name.replace("'", "\\'")
        mime_clause = f" and mimeType='{_FOLDER_MIME}'" if folder else ""
        q = f"'{parent_id}' in parents and name='{safe_name}' and trashed=false{mime_clause}"
        resp = service.files().list(q=q, fields="files(id, name)", pageSize=10).execute()
        files = resp.get("files", [])
        if not files:
            return None
        return cast(str, files[0]["id"])

    def ensure_folder(self, path: str) -> str:
        if self._parent_folder_id is None:
            raise RuntimeError("DriveClient.parent_folder_id is not configured")
        parts = [p for p in path.strip("/").split("/") if p]
        if not parts:
            return self._parent_folder_id

        service = cast(Any, self._get_service())
        current = self._parent_folder_id
        for part in parts:
            cache_key = (current, part)
            cached = self._folder_cache.get(cache_key)
            if cached is not None:
                current = cached
                continue
            existing = self._find_child(current, part, folder=True)
            if existing is not None:
                self._folder_cache[cache_key] = existing
                current = existing
                continue
            body = {"name": part, "mimeType": _FOLDER_MIME, "parents": [current]}
            created = service.files().create(body=body, fields="id").execute()
            new_id = cast(str, created["id"])
            self._folder_cache[cache_key] = new_id
            current = new_id
        return current

    def upload(self, local_path: Path, parent_folder_id: str, name: str) -> str:
        from googleapiclient.http import MediaFileUpload  # local import

        service = cast(Any, self._get_service())
        media = MediaFileUpload(str(local_path), resumable=False)
        existing = self._find_child(parent_folder_id, name, folder=False)
        if existing is not None:
            # Operator re-approved a regenerated design — replace in place
            # to keep folder layout stable.
            updated = service.files().update(fileId=existing, media_body=media).execute()
            return cast(str, updated["id"])
        body = {"name": name, "parents": [parent_folder_id]}
        created = service.files().create(body=body, media_body=media, fields="id").execute()
        return cast(str, created["id"])
