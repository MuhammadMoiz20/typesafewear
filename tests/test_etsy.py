"""Unit tests for the Etsy scraper helpers. Live scraping is opt-in."""

from __future__ import annotations

from pathlib import Path

from pod.scraping.etsy import _build_url, _is_blocked, _parse_float, _parse_int, load_queries


def test_load_queries_strips_comments_and_blanks(tmp_path: Path) -> None:
    p = tmp_path / "q.txt"
    p.write_text(
        "# header comment\n"
        "developer t shirt\n"
        "\n"
        "  vim shirt  \n"
        "# inline comment line\n"
        "git shirt\n"
    )
    assert load_queries(p) == ["developer t shirt", "vim shirt", "git shirt"]


def test_build_url_escapes_query() -> None:
    url = _build_url("vim & emacs shirt", "highest_reviews", 2)
    assert "q=vim+%26+emacs+shirt" in url
    assert "order=highest_reviews" in url
    assert "page=2" in url


def test_parse_numbers() -> None:
    assert _parse_int("1,234 reviews") == 1234
    assert _parse_int("no digits here") is None
    assert _parse_float("4.8 out of 5") == 4.8
    assert _parse_float("$19.95") == 19.95


def test_is_blocked_detection() -> None:
    assert _is_blocked("<html>Please complete the CAPTCHA</html>")
    assert _is_blocked("we detected unusual traffic from your network")
    assert not _is_blocked("<html><body>Vim t-shirts</body></html>")
