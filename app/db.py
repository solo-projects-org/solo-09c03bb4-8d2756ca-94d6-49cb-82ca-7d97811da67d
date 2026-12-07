"""SQLite 连接、建表与事务管理。

设计要点
--------
* WAL 模式 + ``busy_timeout``：写入不阻塞读取，换表期间仍可照常收记录和查询。
* 外键约束开启，保证剪辑行引用的版头存在。
* 所有业务写操作走 ``db_tx`` 单一事务，保证「整份换表」原子提交：
  要么新表整体可见，要么失败回滚沿用旧表，查询永远只看到一个已提交状态。
"""
from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

DB_PATH = os.environ.get("VIEW_DB_PATH", "/data/viewing.db")
DB_URL = os.environ.get("VIEW_DB_URL", f"sqlite:///{DB_PATH}")

from .models import Base  # noqa: E402


def _make_engine() -> Engine:
    engine = create_engine(
        DB_URL,
        connect_args={"timeout": 30, "check_same_thread": False},
        pool_pre_ping=True,
    )

    @event.listens_for(engine, "connect")
    def _sqlite_pragmas(dbapi_conn, _record):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA foreign_keys=ON")
        cur.execute("PRAGMA busy_timeout=30000")
        cur.execute("PRAGMA synchronous=NORMAL")
        cur.close()

    return engine


engine = _make_engine()
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def init_db() -> None:
    parent = os.path.dirname(DB_PATH)
    if parent:
        os.makedirs(parent, exist_ok=True)
    Base.metadata.create_all(engine)


def get_session() -> Iterator[Session]:
    """FastAPI 依赖：每请求一个 Session。"""
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


@contextmanager
def db_tx(session: Session) -> Iterator[Session]:
    """显式事务边界。异常自动回滚，正常退出统一提交。"""
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
