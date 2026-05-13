"""SQLAlchemy 2.0 models for the pipeline DB.

Chose sync SQLAlchemy: SQLite at this volume doesn't benefit from async,
and Alembic + sync sessions are simpler to debug. Workers spawn as separate
processes so we don't need async concurrency in the data layer.
"""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import (
    BLOB,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class ScrapedProduct(Base):
    __tablename__ = "scraped_products"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    platform: Mapped[str] = mapped_column(String, nullable=False)
    platform_product_id: Mapped[str] = mapped_column(String, nullable=False)
    title: Mapped[str | None] = mapped_column(Text)
    price_cents: Mapped[int | None] = mapped_column(Integer)
    rating: Mapped[float | None] = mapped_column(Float)
    review_count: Mapped[int | None] = mapped_column(Integer)
    url: Mapped[str | None] = mapped_column(Text)
    image_path: Mapped[str] = mapped_column(Text, nullable=False)
    image_hash: Mapped[str] = mapped_column(String, nullable=False)
    raw_json: Mapped[str | None] = mapped_column(Text)
    scraped_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)

    embedding: Mapped["Embedding | None"] = relationship(back_populates="product", uselist=False)
    theme_assignments: Mapped[list["ThemeAssignment"]] = relationship(back_populates="product")

    __table_args__ = (
        UniqueConstraint("platform", "platform_product_id", name="uq_scraped_platform_pid"),
        Index("idx_scraped_hash", "image_hash"),
    )


class Embedding(Base):
    __tablename__ = "embeddings"

    product_id: Mapped[str] = mapped_column(
        String, ForeignKey("scraped_products.id"), primary_key=True
    )
    vector: Mapped[bytes] = mapped_column(BLOB, nullable=False)
    model: Mapped[str] = mapped_column(String, nullable=False)
    computed_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)

    product: Mapped[ScrapedProduct] = relationship(back_populates="embedding")


class Theme(Base):
    __tablename__ = "themes"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    cluster_label: Mapped[int] = mapped_column(Integer, nullable=False)
    name: Mapped[str | None] = mapped_column(Text)
    description: Mapped[str | None] = mapped_column(Text)
    bucket: Mapped[str | None] = mapped_column(String)  # 'graphics_plus_text' | 'text_only'
    reviewed: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)

    assignments: Mapped[list["ThemeAssignment"]] = relationship(back_populates="theme")
    prompts: Mapped[list["Prompt"]] = relationship(back_populates="theme")


class ThemeAssignment(Base):
    __tablename__ = "theme_assignments"

    product_id: Mapped[str] = mapped_column(
        String, ForeignKey("scraped_products.id"), primary_key=True
    )
    theme_id: Mapped[str] = mapped_column(String, ForeignKey("themes.id"), primary_key=True)
    is_representative: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    product: Mapped[ScrapedProduct] = relationship(back_populates="theme_assignments")
    theme: Mapped[Theme] = relationship(back_populates="assignments")


class Prompt(Base):
    __tablename__ = "prompts"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    source_product_id: Mapped[str | None] = mapped_column(
        String, ForeignKey("scraped_products.id")
    )
    theme_id: Mapped[str | None] = mapped_column(String, ForeignKey("themes.id"))
    variation: Mapped[str] = mapped_column(String, nullable=False)
    prompt_text: Mapped[str] = mapped_column(Text, nullable=False)
    gem_account: Mapped[str] = mapped_column(String, nullable=False)
    gem_session_id: Mapped[str | None] = mapped_column(String)
    status: Mapped[str] = mapped_column(String, nullable=False, default="pending_review")
    operator_notes: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime)

    theme: Mapped[Theme | None] = relationship(back_populates="prompts")
    designs: Mapped[list["Design"]] = relationship(back_populates="prompt")

    __table_args__ = (Index("idx_prompts_status", "status"),)


class Design(Base):
    __tablename__ = "designs"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    prompt_id: Mapped[str] = mapped_column(String, ForeignKey("prompts.id"), nullable=False)
    model: Mapped[str] = mapped_column(String, nullable=False)
    account: Mapped[str] = mapped_column(String, nullable=False)
    image_path: Mapped[str | None] = mapped_column(Text)
    image_hash: Mapped[str | None] = mapped_column(String)
    quality_score: Mapped[float | None] = mapped_column(Float)
    quality_notes: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String, nullable=False, default="pending_review")
    drive_file_id: Mapped[str | None] = mapped_column(String)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime)

    prompt: Mapped[Prompt] = relationship(back_populates="designs")

    __table_args__ = (
        Index("idx_designs_status", "status"),
        Index("idx_designs_prompt", "prompt_id"),
    )


class Job(Base):
    __tablename__ = "jobs"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    job_type: Mapped[str] = mapped_column(String, nullable=False)
    payload_json: Mapped[str] = mapped_column(Text, nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String, nullable=False, unique=True)
    status: Mapped[str] = mapped_column(String, nullable=False, default="pending")
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    max_attempts: Mapped[int] = mapped_column(Integer, default=3, nullable=False)
    assigned_account: Mapped[str | None] = mapped_column(String)
    last_error: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[datetime | None] = mapped_column(DateTime)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)

    __table_args__ = (
        Index("idx_jobs_status_type", "status", "job_type"),
        Index("idx_jobs_account", "assigned_account"),
    )


class WorkerHeartbeat(Base):
    __tablename__ = "worker_heartbeats"

    worker_id: Mapped[str] = mapped_column(String, primary_key=True)
    last_seen: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    current_job_id: Mapped[str | None] = mapped_column(String)
    status: Mapped[str] = mapped_column(String, nullable=False)
    metadata_json: Mapped[str | None] = mapped_column(Text)
