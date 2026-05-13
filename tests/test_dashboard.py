"""Dashboard route tests with an isolated DB + in-memory data."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy.orm import Session, sessionmaker
from uuid_extensions import uuid7

from pod.db.engine import make_engine
from pod.db.models import Base, ScrapedProduct, Theme, ThemeAssignment


@pytest.fixture()
def client(tmp_path, monkeypatch) -> Iterator[TestClient]:  # type: ignore[no-untyped-def]
    data_dir = tmp_path / "data"
    (data_dir / "images" / "scraped" / "amazon").mkdir(parents=True)
    (data_dir / "images" / "thumbnails").mkdir(parents=True)

    from pod import config as config_mod
    from pod.db import engine as engine_mod

    monkeypatch.setattr(config_mod.settings, "data_dir", data_dir)
    monkeypatch.setattr(config_mod.settings, "db_path", data_dir / "p.db")

    eng = make_engine(f"sqlite:///{data_dir}/p.db")
    Base.metadata.create_all(eng)
    SessionLocal = sessionmaker(eng, expire_on_commit=False, future=True)
    monkeypatch.setattr(engine_mod, "engine", eng)
    monkeypatch.setattr(engine_mod, "SessionLocal", SessionLocal)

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

    monkeypatch.setattr(engine_mod, "session_scope", scope)
    # Routes import session_scope from engine module at module load time —
    # also patch the route module's local reference.
    from pod.dashboard.routes import clusters as clusters_routes
    monkeypatch.setattr(clusters_routes, "session_scope", scope)

    # Seed: 1 theme, 3 products, 0 reps.
    now = datetime.now(timezone.utc)
    theme_id = str(uuid7())
    with scope() as s:
        s.add(
            Theme(
                id=theme_id, cluster_label=0, name="initial",
                description="d", bucket="graphics_plus_text", created_at=now,
            )
        )
        for i in range(3):
            pid = str(uuid7())
            img_rel = f"images/scraped/amazon/x{i}.jpg"
            Image.new("RGB", (32, 32), (i * 50, 100, 200)).save(data_dir / img_rel)
            s.add(
                ScrapedProduct(
                    id=pid, platform="amazon", platform_product_id=f"X{i}",
                    title=f"t{i}", image_path=img_rel, image_hash=f"h{i}",
                    scraped_at=now,
                )
            )
            s.add(ThemeAssignment(product_id=pid, theme_id=theme_id))

    from pod.dashboard.app import create_app

    yield TestClient(create_app())


def test_index_lists_theme(client: TestClient) -> None:
    r = client.get("/clusters")
    assert r.status_code == 200
    assert "initial" in r.text
    assert "1 of" not in r.text  # not yet reviewed
    assert "needs review" in r.text


def test_rename(client: TestClient) -> None:
    r = client.get("/clusters")
    # Pull the theme id out of the rendered HTML
    import re

    m = re.search(r'id="theme-([0-9a-f-]+)"', r.text)
    assert m
    theme_id = m.group(1)

    r2 = client.post(
        f"/clusters/{theme_id}/rename",
        data={"name": "renamed-theme", "description": "new desc"},
    )
    assert r2.status_code == 200
    assert "renamed-theme" in r2.text


def test_toggle_rep_and_approve(client: TestClient) -> None:
    r = client.get("/clusters")
    import re

    theme_id = re.search(r'id="theme-([0-9a-f-]+)"', r.text).group(1)  # type: ignore[union-attr]
    # Pull a product id from the toggle-rep buttons
    pid = re.search(rf'/clusters/{theme_id}/toggle-rep/([a-f0-9-]+)"', r.text).group(1)  # type: ignore[union-attr]

    # Approve without reps fails
    r_bad = client.post(f"/clusters/{theme_id}/approve")
    assert r_bad.status_code == 400

    # Toggle a rep on
    r_t = client.post(f"/clusters/{theme_id}/toggle-rep/{pid}")
    assert r_t.status_code == 200
    assert "1/3 representatives" in r_t.text

    # Now approve succeeds
    r_a = client.post(f"/clusters/{theme_id}/approve")
    assert r_a.status_code == 200
    assert "reviewed" in r_a.text.lower()


def test_rep_cap_at_three(client: TestClient) -> None:
    r = client.get("/clusters")
    import re

    theme_id = re.search(r'id="theme-([0-9a-f-]+)"', r.text).group(1)  # type: ignore[union-attr]
    pids = re.findall(rf'/clusters/{theme_id}/toggle-rep/([a-f0-9-]+)"', r.text)
    assert len(pids) == 3

    for pid in pids:
        assert client.post(f"/clusters/{theme_id}/toggle-rep/{pid}").status_code == 200

    # 4th would-be rep: there are only 3 products. Add a fourth and try.
    from pod.db.engine import session_scope as ss
    from pod.db.models import ScrapedProduct, ThemeAssignment

    extra_pid = str(uuid7())
    img = (
        client.app.state if False else None  # noqa: F841 — placeholder for clarity
    )
    from pod.config import settings as live_settings
    img_rel = "images/scraped/amazon/extra.jpg"
    Image.new("RGB", (32, 32), (10, 10, 10)).save(live_settings.data_dir / img_rel)
    with ss() as s:
        s.add(
            ScrapedProduct(
                id=extra_pid, platform="amazon", platform_product_id="EX",
                title="e", image_path=img_rel, image_hash="ehash",
                scraped_at=datetime.now(timezone.utc),
            )
        )
        s.add(ThemeAssignment(product_id=extra_pid, theme_id=theme_id))

    r4 = client.post(f"/clusters/{theme_id}/toggle-rep/{extra_pid}")
    assert r4.status_code == 400


def test_thumb_serving(client: TestClient) -> None:
    r = client.get("/clusters")
    import re

    m = re.search(r'src="/thumb/([^"]+)"', r.text)
    assert m
    rel = m.group(1)
    r2 = client.get(f"/thumb/{rel}")
    assert r2.status_code == 200
    assert r2.headers["content-type"].startswith("image/")

    # Path traversal blocked
    r3 = client.get("/thumb/../../etc/passwd")
    # `..` is normalised by httpx, so target an obviously bad path instead.
    r3 = client.get("/thumb/outside")
    assert r3.status_code == 400


def test_merge_themes(client: TestClient) -> None:
    # Seed a second theme
    from datetime import datetime, timezone

    from pod.db.engine import session_scope as ss
    from pod.db.models import ScrapedProduct, Theme, ThemeAssignment
    from pod.config import settings as live_settings

    other_id = str(uuid7())
    now = datetime.now(timezone.utc)
    with ss() as s:
        s.add(Theme(id=other_id, cluster_label=1, name="other", created_at=now))
        extra_pid = str(uuid7())
        rel = "images/scraped/amazon/y.jpg"
        Image.new("RGB", (32, 32), (200, 50, 50)).save(live_settings.data_dir / rel)
        s.add(
            ScrapedProduct(
                id=extra_pid, platform="amazon", platform_product_id="Y",
                image_path=rel, image_hash="yhash", scraped_at=now,
            )
        )
        s.add(ThemeAssignment(product_id=extra_pid, theme_id=other_id))

    r = client.get("/clusters")
    import re

    ids = re.findall(r'id="theme-([0-9a-f-]+)"', r.text)
    assert len(ids) == 2
    target, source = ids[0], ids[1]
    r_merge = client.post(
        "/clusters/merge",
        data={"source_id": source, "target_id": target},
    )
    assert r_merge.status_code == 200

    r_after = client.get("/clusters")
    assert len(re.findall(r'id="theme-([0-9a-f-]+)"', r_after.text)) == 1
