"""Tests for pod.quality.classifier — monkeypatches _query_sdk to avoid real SDK."""

from __future__ import annotations

from pathlib import Path

import pytest
from PIL import Image

from pod.quality import classifier


@pytest.fixture
def png(tmp_path: Path) -> Path:
    p = tmp_path / "img.png"
    Image.new("RGB", (16, 16), (200, 100, 50)).save(p)
    return p


def _patch_sdk(monkeypatch: pytest.MonkeyPatch, response: str | None) -> None:
    async def _fake(_prompt: str, _image: tuple[str, str]) -> str | None:
        return response

    monkeypatch.setattr(classifier, "_query_sdk", _fake)


def test_classify_happy_path(monkeypatch: pytest.MonkeyPatch, png: Path) -> None:
    _patch_sdk(monkeypatch, '{"score": 0.82, "notes": "clean composition"}')
    v = classifier.classify(png, "retro terminal")
    assert v.score == pytest.approx(0.82)
    assert v.notes == "clean composition"


def test_classify_code_fenced(monkeypatch: pytest.MonkeyPatch, png: Path) -> None:
    _patch_sdk(monkeypatch, '```json\n{"score":0.5,"notes":"x"}\n```')
    v = classifier.classify(png, "x")
    assert v.score == 0.5
    assert v.notes == "x"


def test_classify_malformed(monkeypatch: pytest.MonkeyPatch, png: Path) -> None:
    _patch_sdk(monkeypatch, "not json at all")
    v = classifier.classify(png, "x")
    assert v.score == 0.0
    assert v.notes == "<parse_error>"


def test_classify_sdk_unavailable(monkeypatch: pytest.MonkeyPatch, png: Path) -> None:
    _patch_sdk(monkeypatch, None)
    v = classifier.classify(png, "x")
    assert v.score == 0.0
    assert v.notes == "<sdk_unavailable>"


def test_classify_clamps_high(monkeypatch: pytest.MonkeyPatch, png: Path) -> None:
    _patch_sdk(monkeypatch, '{"score": 1.5, "notes": "great"}')
    v = classifier.classify(png, "x")
    assert v.score == 1.0


def test_classify_clamps_low(monkeypatch: pytest.MonkeyPatch, png: Path) -> None:
    _patch_sdk(monkeypatch, '{"score": -0.2, "notes": "bad"}')
    v = classifier.classify(png, "x")
    assert v.score == 0.0
    assert v.notes == "bad"


def test_classify_missing_image(tmp_path: Path) -> None:
    missing = tmp_path / "nope.png"
    v = classifier.classify(missing, "x")
    assert v.score == 0.0
    assert v.notes == "<parse_error>"
