"""并发测试：整份换表进行中查询不中断、只读到已提交状态；写入排队不丢失。

SQLite 的语义（已用 WAL + busy_timeout=30s 调优）：
* 读不阻塞：换表事务打开期间，覆盖查询立刻返回，且只能看到已提交的旧表；
* 单写锁：换表事务持有写锁时，并发观看写入在 busy_timeout 内等待，
  换表一提交即按顺序落库，不报错、不丢记录；
* 绝不会读到「删了一半/插了一半」的未提交剪辑表。
"""
from __future__ import annotations

import threading

from sqlalchemy import select

from app.db import SessionLocal, db_tx
from app.models import CutTable, ViewingRaw
from app.schemas import CutSegmentIn

TABLE_V2 = [
    CutSegmentIn(edit_start=0, edit_end=100, source_no="A", source_start=500),
]


def test_concurrent_ingest_query_during_swap(client):
    client.put(
        "/cut-tables",
        json={
            "version_id": "v",
            "segments": [
                {"edit_start": 0, "edit_end": 100, "source_no": "A", "source_start": 0}
            ],
        },
    )
    # 先放一条旧表下的记录
    client.post(
        "/viewings",
        json={"viewer_id": "seed", "version_id": "v", "watch_start": 0, "watch_end": 10},
    )

    barrier = threading.Event()
    swap_error: list[Exception] = []
    ingest_error: list[Exception] = []

    def slow_swap():
        session = SessionLocal()
        try:
            with db_tx(session):
                from app.services import replace_cut_table

                replace_cut_table(session, "v", TABLE_V2, "2026-01-01T00:00:00+00:00")
                barrier.wait(timeout=10)  # 事务保持打开
                session.flush()
        except Exception as exc:  # pragma: no cover
            swap_error.append(exc)
        finally:
            session.close()

    def ingest(i):
        try:
            r = client.post(
                "/viewings",
                json={
                    "viewer_id": f"u{i}",
                    "version_id": "v",
                    "watch_start": 0,
                    "watch_end": 10,
                },
            )
            assert r.status_code == 201, r.text
        except Exception as exc:  # pragma: no cover
            ingest_error.append(exc)

    t = threading.Thread(target=slow_swap)
    t.start()

    # 换表事务打开期间：查询始终即时返回旧表的已提交状态（seed 1 人，新写入尚未落库）
    observed_counts: set[int] = set()
    workers = [threading.Thread(target=ingest, args=(i,)) for i in range(10)]
    for w in workers:
        w.start()
    for _ in range(20):
        body = client.get(
            "/coverage", params={"source_no": "A", "start": 0, "end": 10}
        ).json()
        # 只可能看到旧表下的已提交计数 1；新表位置 A[500,510) 此刻绝不可见
        observed_counts.add(body["intervals"][0]["viewers"])
        assert body["intervals"] == [
            {"source_no": "A", "start": 0, "end": 10, "viewers": 1}
        ]
        invisible = client.get(
            "/coverage", params={"source_no": "A", "start": 500, "end": 510}
        ).json()
        assert invisible["intervals"][0]["viewers"] == 0

    barrier.set()
    t.join(timeout=15)
    for w in workers:
        w.join(timeout=15)
    assert not swap_error and not ingest_error
    assert observed_counts == {1}

    # 换表提交后：排队的 10 条写入全部落库，连同 seed 共 11 条，按新表在 A[500,510) 计数
    session = SessionLocal()
    try:
        assert len(session.execute(select(ViewingRaw)).scalars().all()) == 11
        assert session.get(CutTable, "v").table_revision == 2
    finally:
        session.close()

    cov = client.get(
        "/coverage", params={"source_no": "A", "start": 500, "end": 510}
    ).json()
    assert cov["intervals"] == [
        {"source_no": "A", "start": 500, "end": 510, "viewers": 11}
    ]
    old_pos = client.get(
        "/coverage", params={"source_no": "A", "start": 0, "end": 10}
    ).json()
    assert old_pos["intervals"][0]["viewers"] == 0
