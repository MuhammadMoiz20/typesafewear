"""End-to-end ingest test — serves images from a local HTTP server, no network."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from http.server import HTTPServer, SimpleHTTPRequestHandler
from pathlib import Path

import pytest
from PIL import Image
from sqlalchemy import select
from sqlalchemy.orm import Session

from pod.db.engine import make_engine
from pod.db.models import Base, ScrapedProduct
from pod.scraping.ingest import ingest_records
from pod.scraping.parsers import UnparseableRecord, parse_amazon, parse_etsy


@pytest.fixture()
def isolated_data(tmp_path, monkeypatch):  # type: ignore[no-untyped-def]
    """Point settings + engine at a tmp dir."""
    data_dir = tmp_path / "data"
    (data_dir / "images" / "scraped").mkdir(parents=True)
    db_path = data_dir / "pipeline.db"

    from pod import config as config_mod
    from pod.db import engine as engine_mod
    from pod.scraping import ingest as ingest_mod

    monkeypatch.setattr(config_mod.settings, "data_dir", data_dir)
    monkeypatch.setattr(config_mod.settings, "db_path", db_path)
    eng = make_engine(f"sqlite:///{db_path}")
    Base.metadata.create_all(eng)

    from sqlalchemy.orm import sessionmaker

    SessionLocal = sessionmaker(eng, expire_on_commit=False, future=True)
    monkeypatch.setattr(engine_mod, "engine", eng)
    monkeypatch.setattr(engine_mod, "SessionLocal", SessionLocal)
    monkeypatch.setattr(ingest_mod, "session_scope", _make_session_scope(SessionLocal))
    yield data_dir


def _make_session_scope(SessionLocal):  # type: ignore[no-untyped-def]
    from contextlib import contextmanager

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

    return scope


@pytest.fixture()
def image_server(tmp_path) -> Iterator[tuple[str, Path]]:  # type: ignore[no-untyped-def]
    """Serve a directory of synthetic PNGs over HTTP."""
    import random

    serve_dir = tmp_path / "served"
    serve_dir.mkdir()
    # pHash needs visual variation, not pure colors. Generate two distinct
    # noise images, then byte-copy the first for the dup case.
    def _noise(seed: int) -> Image.Image:
        rng = random.Random(seed)
        im = Image.new("RGB", (64, 64))
        im.putdata([(rng.randrange(256), rng.randrange(256), rng.randrange(256))
                    for _ in range(64 * 64)])
        return im

    _noise(1).save(serve_dir / "a.png")
    _noise(2).save(serve_dir / "b.png")
    # Byte-identical copy of a.png for the dup case.
    (serve_dir / "a_dup.png").write_bytes((serve_dir / "a.png").read_bytes())

    class Handler(SimpleHTTPRequestHandler):
        def __init__(self, *args, **kw):  # type: ignore[no-untyped-def]
            super().__init__(*args, directory=str(serve_dir), **kw)

        def log_message(self, *_a, **_kw):  # silence
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}", serve_dir
    finally:
        server.shutdown()


def test_parse_amazon_tolerant_fields() -> None:
    r = parse_amazon(
        {
            "asin": "B001",
            "title": "X",
            "price": {"value": 19.99},
            "stars": 4.5,
            "reviewsCount": "1,234",
            "thumbnailImage": "http://x/y.jpg",
            "url": "http://x",
        }
    )
    assert r.platform == "amazon"
    assert r.price_cents == 1999
    assert r.review_count == 1234

    # Falls back through images[]
    r2 = parse_amazon({"asin": "B002", "images": ["http://x/z.jpg"]})
    assert r2.image_url == "http://x/z.jpg"

    with pytest.raises(UnparseableRecord):
        parse_amazon({"title": "no id"})


def test_parse_etsy() -> None:
    r = parse_etsy({"listingId": "L1", "image": "http://x/y.png", "price": 12.5})
    assert r.platform == "etsy"
    assert r.price_cents == 1250


def test_ingest_end_to_end(isolated_data, image_server) -> None:  # type: ignore[no-untyped-def]
    base_url, _ = image_server
    records = [
        {"asin": "A1", "title": "Tee A", "thumbnailImage": f"{base_url}/a.png"},
        {"asin": "A2", "title": "Tee B", "thumbnailImage": f"{base_url}/b.png"},
        # Same product re-scraped (update path)
        {"asin": "A1", "title": "Tee A (renamed)", "thumbnailImage": f"{base_url}/a.png"},
        # Different product, byte-identical image → duplicate by pHash
        {"asin": "A3", "title": "Tee C", "thumbnailImage": f"{base_url}/a_dup.png"},
        # Unparseable
        {"title": "missing asin"},
    ]
    stats = ingest_records("amazon", records)
    assert stats.seen == 5
    assert stats.inserted == 3
    assert stats.updated == 1
    assert stats.skipped_unparseable == 1
    assert stats.image_duplicates == 1

    from pod.db.engine import SessionLocal

    with SessionLocal() as s:
        rows = s.scalars(select(ScrapedProduct)).all()
        assert len(rows) == 3
        a1 = next(r for r in rows if r.platform_product_id == "A1")
        assert a1.title == "Tee A (renamed)"
        assert a1.image_path.startswith("images/scraped/amazon/")
        # File exists on disk
        assert (isolated_data / a1.image_path).exists()


def test_fixture_loader(tmp_path) -> None:
    from pod.scraping.apify_client import load_fixture

    p = tmp_path / "f.json"
    p.write_text(json.dumps([{"asin": "X"}, {"asin": "Y"}]))
    items = list(load_fixture(p))
    assert len(items) == 2

    p2 = tmp_path / "f2.json"
    p2.write_text(json.dumps({"items": [{"asin": "Z"}]}))
    assert len(list(load_fixture(p2))) == 1
