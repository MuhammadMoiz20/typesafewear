"""Tests for the worker pool spec builder.

We intentionally do NOT spawn real subprocesses here — that requires the
browser extra and is environment-sensitive. Spec building and target
resolution are the unit-testable parts; `run_pool` is exercised by the
demo checkpoint in Phase 8.7.
"""

from __future__ import annotations

import pytest

from pod.workers import runner


@pytest.fixture
def patched_accounts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runner.settings, "gemini_accounts", ["gemini_1", "gemini_2"])
    monkeypatch.setattr(runner.settings, "nano_banana_accounts", ["nano_banana_1"])
    monkeypatch.setattr(runner.settings, "chatgpt_accounts", ["chatgpt_1", "chatgpt_2"])


def test_build_specs_counts_and_kinds(patched_accounts: None) -> None:
    specs = runner.build_specs_from_settings()
    assert len(specs) == 7
    kinds = [s.kind for s in specs]
    assert kinds.count("gem") == 2
    assert kinds.count("nano_banana") == 1
    assert kinds.count("chatgpt_image_2") == 2
    assert kinds.count("classifier") == 1
    assert kinds.count("drive") == 1


def test_build_specs_targets_resolve(patched_accounts: None) -> None:
    specs = runner.build_specs_from_settings()
    by_kind = {s.kind: s.target for s in specs}
    assert by_kind["gem"] is runner._gem_entry
    assert by_kind["nano_banana"] is runner._nano_banana_entry
    assert by_kind["chatgpt_image_2"] is runner._chatgpt_entry
    assert by_kind["classifier"] is runner._classifier_entry
    assert by_kind["drive"] is runner._drive_entry


def test_build_specs_preserves_account_names(patched_accounts: None) -> None:
    specs = runner.build_specs_from_settings()
    nb = [s for s in specs if s.kind == "nano_banana"]
    assert [s.account for s in nb] == ["nano_banana_1"]
    chatgpt = [s for s in specs if s.kind == "chatgpt_image_2"]
    assert [s.account for s in chatgpt] == ["chatgpt_1", "chatgpt_2"]


def test_process_name_format(patched_accounts: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify the process name pattern: worker-{kind}-{account}.

    Stub mp.get_context so no real processes spawn. Capture the `name=` kwarg
    passed to Process.
    """
    spawned: list[dict[str, object]] = []

    class FakeProcess:
        def __init__(self, target: object, args: tuple[object, ...], name: str) -> None:
            self.target = target
            self.args = args
            self.name = name
            self.pid = 0
            self.exitcode = 0
            self._alive = False
            spawned.append({"target": target, "args": args, "name": name})

        def start(self) -> None:
            self._alive = False  # never actually alive — loop exits immediately

        def is_alive(self) -> bool:
            return self._alive

        def join(self, timeout: float | None = None) -> None:
            return None

        def kill(self) -> None:
            return None

    class FakeCtx:
        Process = FakeProcess

    monkeypatch.setattr(runner.mp, "get_context", lambda _name: FakeCtx())

    specs = runner.build_specs_from_settings()
    rc = runner.run_pool(specs)
    assert rc == 0

    names = {s["name"] for s in spawned}
    assert "worker-gem-gemini_1" in names
    assert "worker-nano_banana-nano_banana_1" in names
    assert "worker-chatgpt_image_2-chatgpt_1" in names


def test_run_pool_empty_specs_returns_zero() -> None:
    assert runner.run_pool([]) == 0
