"""CLI tests for `pod queue enqueue-generate`."""

from __future__ import annotations

from typer.testing import CliRunner

from cli import queue as cli_queue
from pod.queue.enqueue import EnqueueStats

runner = CliRunner()


def _stats() -> EnqueueStats:
    return EnqueueStats(candidates=2, enqueued=2, skipped_duplicate=0, skipped_already_done=0)


def test_enqueue_generate_no_args_calls_with_none(monkeypatch) -> None:
    calls: list[str | None] = []

    def fake(model: str | None = None) -> EnqueueStats:
        calls.append(model)
        return _stats()

    monkeypatch.setattr(cli_queue, "enqueue_generate", fake)
    result = runner.invoke(cli_queue.app, ["enqueue-generate"])
    assert result.exit_code == 0, result.output
    assert calls == [None]
    assert "enqueued=2" in result.output


def test_enqueue_generate_with_valid_model(monkeypatch) -> None:
    calls: list[str | None] = []

    def fake(model: str | None = None) -> EnqueueStats:
        calls.append(model)
        return _stats()

    monkeypatch.setattr(cli_queue, "enqueue_generate", fake)
    result = runner.invoke(cli_queue.app, ["enqueue-generate", "--model", "nano_banana"])
    assert result.exit_code == 0, result.output
    assert calls == ["nano_banana"]


def test_enqueue_generate_with_invalid_model_fails() -> None:
    result = runner.invoke(cli_queue.app, ["enqueue-generate", "--model", "bogus"])
    assert result.exit_code != 0
    assert "bogus" in result.output or "bogus" in (result.stderr or "")
