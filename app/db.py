"""SQLite 连接、建表与事务管理。

设计要点
--------
* WAL 模式 + ``busy_timeout``：读取不阻塞写入，长查询进行中上报与换表仍可提交。
* 外键约束开启，保证剪辑行引用的版头存在。
* 写事务统一 ``BEGIN IMMEDIATE``：并发换表/上报在同一把写锁上排队，
  后到者拿到锁后读到的必然是最新已提交状态，修订号按提交顺序严格 +1，
  不会出现两个成功提交拿到同一修订号，也不会出现锁升级直接失败。
* 读事务统一 ``BEGIN``（DEFERRED 快照读）并在结束时立刻提交：
  连接归还连接池时不携带旧读事务/旧快照，避免池内连接复用造成的
  「版头是旧修订号、剪辑行是新段」之类跨快照撕裂读。
* 所有业务写操作走 ``db_tx`` 单一事务，保证「整份换表」原子提交：
  要么新表整体可见，要么失败回滚沿用旧表，查询永远只看到一个已提交状态。

同步端点运行在线程池中，每个请求一个线程、一个 Session，事务模式通过
线程局部变量传递给引擎的 ``begin`` 事件；事件触发时首条语句尚未执行，
因此能可靠决定本次事务发 ``BEGIN`` 还是 ``BEGIN IMMEDIATE``。
"""
from __future__ import annotations

import os
import threading
from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

DB_PATH = os.environ.get("VIEW_DB_PATH", "/data/viewing.db")
DB_URL = os.environ.get("VIEW_DB_URL", f"sqlite:///{DB_PATH}")

# 线程局部：本线程下一个事务的开启方式。
#   "deferred"  -> BEGIN（读事务，首个语句时才取快照）
#   "immediate" -> BEGIN IMMEDIATE（写事务，开启即拿写锁）
_tx_mode = threading.local()


def _current_tx_mode() -> str:
    return getattr(_tx_mode, "mode", "deferred")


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

    @event.listens_for(engine, "begin")
    def _choose_begin_style(dbapi_conn):
        # SQLAlchemy 默认对 pysqlite 发普通 BEGIN；这里按线程局部标记改写。
        # 未显式标记的事务按 DEFERRED 处理（只读语义，首个语句才取快照）。
        if _current_tx_mode() == "immediate":
            dbapi_conn.exec_driver_sql("BEGIN IMMEDIATE")
        else:
            dbapi_conn.exec_driver_sql("BEGIN")

    return engine


engine = _make_engine()
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def init_db() -> None:
    parent = os.path.dirname(DB_PATH)
    if parent:
        os.makedirs(parent, exist_ok=True)
    from .models import Base  # 本地导入，避免建引擎阶段的循环依赖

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
    """写事务边界：``BEGIN IMMEDIATE`` 开启，异常回滚，正常退出统一提交。

    所有写者在同一把 SQLite 写锁上串行化：后到者在 ``busy_timeout`` 内等待，
    拿到锁后看到的是最新已提交状态，因此修订号不会重复、提交顺序即升号顺序。
    标记在进入上下文时（首条语句之前）写入线程局部变量。
    """
    if session.in_transaction():
        # 编程错误：写事务必须从干净的 Session 开始，模式要在 autobegin 前确定
        raise RuntimeError("写事务开启前 Session 已存在活动事务")
    _tx_mode.mode = "immediate"
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        _tx_mode.mode = "deferred"


@contextmanager
def db_read(session: Session) -> Iterator[Session]:
    """读事务边界：单个 DEFERRED 快照事务包住整次查询。

    * 事务内所有 SELECT 共用同一个已提交快照，杜绝跨语句/跨快照撕裂；
    * 退出时立即提交，连接归还连接池时不残留旧读事务与旧快照。
    """
    if session.in_transaction():
        raise RuntimeError("读事务开启前 Session 已存在活动事务")
    _tx_mode.mode = "deferred"
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        _tx_mode.mode = "deferred"
