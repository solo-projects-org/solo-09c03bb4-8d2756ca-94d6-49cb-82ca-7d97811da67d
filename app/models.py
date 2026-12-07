"""ORM 模型。

表结构
------
``cut_table``        每个版号一行，记录当前已提交剪辑表的版本号与提交时间；
                     整份换表 = 删旧版头/旧剪辑行 + 插新版头/新剪辑行，单事务完成。
``cut_segment``      剪辑表的一行：成片 [edit_start, edit_end) 按原速映射到
                     原片 source_no 的 [source_start, source_start + 时长)。
``viewing_raw``      原始观看上报（观众号、版号、成片上的连续观看区间）。
                     只存原始事实，剪辑表更正后无需改写，查询时按当前表重新归位。
"""
from __future__ import annotations

from sqlalchemy import (
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    String,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


class CutTable(Base):
    __tablename__ = "cut_table"

    version_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    table_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[str] = mapped_column(String(32), nullable=False)

    segments: Mapped[list["CutSegment"]] = relationship(
        back_populates="cut_table",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )


class CutSegment(Base):
    __tablename__ = "cut_segment"
    __table_args__ = (
        CheckConstraint("edit_start >= 0", name="ck_edit_start_nonneg"),
        CheckConstraint("edit_end > edit_start", name="ck_edit_range"),
        CheckConstraint("source_start >= 0", name="ck_source_start_nonneg"),
        Index("ix_cut_segment_version", "version_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    version_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("cut_table.version_id", ondelete="CASCADE"),
        nullable=False,
    )
    edit_start: Mapped[int] = mapped_column(Integer, nullable=False)
    edit_end: Mapped[int] = mapped_column(Integer, nullable=False)
    source_no: Mapped[str] = mapped_column(String(64), nullable=False)
    source_start: Mapped[int] = mapped_column(Integer, nullable=False)

    cut_table: Mapped[CutTable] = relationship(back_populates="segments")


class ViewingRaw(Base):
    __tablename__ = "viewing_raw"
    __table_args__ = (
        CheckConstraint("watch_end > watch_start", name="ck_watch_range"),
        CheckConstraint("watch_start >= 0", name="ck_watch_start_nonneg"),
        Index("ix_viewing_version_time", "version_id", "watch_start", "watch_end"),
        Index("ix_viewing_viewer", "viewer_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    viewer_id: Mapped[str] = mapped_column(String(64), nullable=False)
    version_id: Mapped[str] = mapped_column(String(64), nullable=False)
    watch_start: Mapped[int] = mapped_column(Integer, nullable=False)
    watch_end: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[str] = mapped_column(String(32), nullable=False)
