"""Pure-Python tests for the Nano Banana session helpers.

The live browser flow can only be verified by the operator on first run. These
tests cover the parts that don't need Playwright: tmp-path construction, the
screenshot-on-failure contract, and the submit_prompt error path with a fake
page that raises on `wait_for_*`.
"""

from __future__ import annotations

import re
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from pod.browser import nano_banana
from pod.browser.nano_banana import (
    NanoBananaSession,
    _screenshot,
    _tmp_image_path,
)


def test_tmp_image_path_lives_under_data_designs_tmp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(nano_banana.settings, "data_dir", tmp_path)
    p = _tmp_image_path()
    assert p.parent == tmp_path / "designs" / "tmp"
    assert p.suffix == ".png"
    # Parent dir is created so the caller can write immediately.
    assert p.parent.is_dir()


def test_tmp_image_path_is_unique() -> None:
    a = _tmp_image_path()
    b = _tmp_image_path()
    assert a != b


def test_screenshot_writes_to_debug_screenshots_with_expected_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(nano_banana.settings, "data_dir", tmp_path)
    page = MagicMock()
    out = _screenshot(page, "nano_banana_1", "boom")
    assert out.parent == tmp_path / "debug" / "screenshots"
    assert out.suffix == ".png"
    assert "nano_banana_1" in out.name
    assert "boom" in out.name
    page.screenshot.assert_called_once()
    kwargs = page.screenshot.call_args.kwargs
    assert kwargs["path"] == str(out)


def test_screenshot_swallows_screenshot_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A failing screenshot must not mask the original exception."""
    monkeypatch.setattr(nano_banana.settings, "data_dir", tmp_path)
    page = MagicMock()
    page.screenshot.side_effect = RuntimeError("display gone")
    # Should not raise.
    out = _screenshot(page, "w1", "label")
    assert out.suffix == ".png"


def test_submit_prompt_reraises_and_screenshots_on_page_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If the page errors during submit_prompt, we screenshot then re-raise."""
    monkeypatch.setattr(nano_banana.settings, "data_dir", tmp_path)
    monkeypatch.setattr(nano_banana.settings, "gemini_gem_url", "https://gemini.google.com/app")

    page = MagicMock()
    # First locator/wait_for call raises — simulate the textbox never appearing.
    page.url = "https://gemini.google.com/app"
    page.get_by_role.side_effect = RuntimeError("textbox not found")

    session = NanoBananaSession.__new__(NanoBananaSession)
    session.account = "nano_banana_1"
    session._page = page  # type: ignore[attr-defined]
    session._ctx = MagicMock()  # type: ignore[attr-defined]

    with pytest.raises(RuntimeError, match="textbox not found"):
        session.submit_prompt("a developer t-shirt design")

    # Screenshot was taken with a debug/screenshots path.
    page.screenshot.assert_called_once()
    screenshot_path = page.screenshot.call_args.kwargs["path"]
    assert re.search(r"debug[/\\]screenshots[/\\].*\.png$", screenshot_path)


def test_submit_prompt_screenshots_even_when_login_redirect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(nano_banana.settings, "data_dir", tmp_path)
    monkeypatch.setattr(nano_banana.settings, "gemini_gem_url", "https://gemini.google.com/app")

    page = MagicMock()
    page.url = "https://accounts.google.com/ServiceLogin"

    session = NanoBananaSession.__new__(NanoBananaSession)
    session.account = "nano_banana_1"
    session._page = page  # type: ignore[attr-defined]
    session._ctx = MagicMock()  # type: ignore[attr-defined]

    with pytest.raises(nano_banana.NanoBananaAuthRequired):
        session.submit_prompt("anything")

    page.screenshot.assert_called_once()
