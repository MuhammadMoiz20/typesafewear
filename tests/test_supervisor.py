"""Supervisor: budget tracking + heuristic fallback when SDK unavailable."""

from __future__ import annotations

from pod.browser import supervisor


def test_budget_caps_invocations_within_window() -> None:
    b = supervisor._Budget(limit=3, window_seconds=60)
    assert b.try_consume()
    assert b.try_consume()
    assert b.try_consume()
    assert not b.try_consume()
    assert not b.try_consume()


def test_budget_exhausted_returns_skip(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    # Drain the global budget.
    supervisor._budget = supervisor._Budget(supervisor.BUDGET_PER_HOUR, 3600)
    for _ in range(supervisor.BUDGET_PER_HOUR):
        assert supervisor._budget.try_consume()

    # Force SDK path so we'd otherwise call out — but budget should short-circuit.
    def _should_not_be_called(*_a, **_kw):  # type: ignore[no-untyped-def]
        raise AssertionError("supervisor consulted SDK despite exhausted budget")

    monkeypatch.setattr(supervisor, "_query_sdk", _should_not_be_called)
    res = supervisor.consult(
        worker_id="w1", job_type="gem_extract", attempts=3,
        last_error="boom", screenshot_path=None, html_excerpt="",
    )
    assert res.decision == "skip"
    assert "budget" in res.reason.lower()
    assert res.used_sdk is False


def test_sdk_unavailable_falls_back_heuristically(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    supervisor._budget = supervisor._Budget(supervisor.BUDGET_PER_HOUR, 3600)

    async def _none(**_kw):  # type: ignore[no-untyped-def]
        return None

    monkeypatch.setattr(supervisor, "_query_sdk", _none)

    # Auth-signal → needs_human
    res_auth = supervisor.consult(
        worker_id="w1", job_type="gem_extract", attempts=2,
        last_error="redirected to accounts.google.com",
        screenshot_path=None, html_excerpt="",
    )
    assert res_auth.decision == "needs_human"
    assert res_auth.used_sdk is False

    # Many attempts, no auth signal → skip
    res_skip = supervisor.consult(
        worker_id="w1", job_type="gem_extract", attempts=4,
        last_error="some random parse error",
        screenshot_path=None, html_excerpt="",
    )
    assert res_skip.decision == "skip"

    # Few attempts, no auth signal → retry
    res_retry = supervisor.consult(
        worker_id="w1", job_type="gem_extract", attempts=1,
        last_error="some random parse error",
        screenshot_path=None, html_excerpt="",
    )
    assert res_retry.decision == "retry"


def test_sdk_returns_valid_json(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    supervisor._budget = supervisor._Budget(supervisor.BUDGET_PER_HOUR, 3600)

    async def _ok(**_kw):  # type: ignore[no-untyped-def]
        return '{"decision": "skip", "reason": "page permanently broken"}'

    monkeypatch.setattr(supervisor, "_query_sdk", _ok)
    res = supervisor.consult(
        worker_id="w1", job_type="gem_extract", attempts=3,
        last_error="parse fail", screenshot_path=None, html_excerpt="",
    )
    assert res.decision == "skip"
    assert "permanently" in res.reason
    assert res.used_sdk is True


def test_sdk_returns_bad_json_falls_back_to_skip(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    supervisor._budget = supervisor._Budget(supervisor.BUDGET_PER_HOUR, 3600)

    async def _bad(**_kw):  # type: ignore[no-untyped-def]
        return "I think you should retry but I'm not sure"

    monkeypatch.setattr(supervisor, "_query_sdk", _bad)
    res = supervisor.consult(
        worker_id="w1", job_type="gem_extract", attempts=3,
        last_error="parse fail", screenshot_path=None, html_excerpt="",
    )
    assert res.decision == "skip"
    assert "unparseable" in res.reason.lower()
