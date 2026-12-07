"""回归测试：换表修订号、快照一致性、并发提交。

覆盖本次修复的三类缺陷：
1. 同版两份有效换表并发提交，必须全部成功、修订号按提交顺序各升一号、无重复；
2. 查表读到的修订号与剪辑段必须来自同一份已提交表（不跨快照拼接）；
3. 覆盖查询用的剪辑表与观看记录必须来自同一已提交状态，且长查询期间
   上报/换表仍可提交，未提交的换表对查询不可见。
"""
from __future__ import annotations

import threading

from sqlalchemy import select

from app.db import SessionLocal, db_tx
from app.models import CutTable, ViewingRaw
from app.schemas import CutSegmentIn
from app.services import replace_cut_table


def _put(client, version, src_start, rev_expected=None):
    body = {
        "version_id": version,
        "segments": [
            {"edit_start": 0, "edit_end": 100, "source_no": "A", "source_start": src_start}
        ],
    }
    r = client.put("/cut-tables", json=body)
    assert r.status_code == 200, r.text
    out = r.json()
    if rev_expected is not None:
        assert out["table_revision"] == rev_expected
    return out


def test_concurrent_valid_swaps_get_district_sequential_revisions(client):
    """同版 N 份有效换表并发：全成功、修订号恰好 2..N+1、无重复。"""
    _put(client, "v", 0, rev_expected=1)
    n = 10
    results: list[tuple[int, int]] = []
    errors: list[Exception] = []

    def worker(i):
        try:
            out = _put(client, "v", 100 + i)
            results.append((i, out["table_revision"]))
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    assert len(results) == n
    revisions = sorted(rev for _, rev in results)
    # 按提交顺序各升一号：连续、唯一、覆盖 2..n+1
    assert revisions == list(range(2, n + 2))
    assert len(set(revisions)) == n

    got = client.get("/cut-tables/v").json()
    assert got["table_revision"] == n + 1


def test_get_table_never_mixes_revision_and_segments_across_snapshots(client):
    """换表高并发期间，每次 GET 的修订号与段内容必须自洽。

    全新版号从 rev=1/src=0 开始，第 k 次换表后恒满足 source_start == revision-1。
    """
    _put(client, "v", 0, rev_expected=1)
    rounds = 80
    stop = threading.Event()
    torn: list[tuple] = []
    http_errors: list = []

    def reader():
        while not stop.is_set():
            r = client.get("/cut-tables/v")
            if r.status_code != 200:
                http_errors.append(r.status_code)
                continue
            body = r.json()
            rev = body["table_revision"]
            srcs = sorted(s["source_start"] for s in body["segments"])
            if srcs != [rev - 1]:
                torn.append((rev, srcs))

    rt = threading.Thread(target=reader)
    rt.start()
    for k in range(1, rounds + 1):
        _put(client, "v", k)
    stop.set()
    rt.join()

    assert not http_errors
    assert not torn


def test_failed_swap_preserves_revision_and_table(client):
    """换表失败：原表与修订号照旧，不占用新修订号。"""
    _put(client, "v", 0, rev_expected=1)
    bad = {
        "version_id": "v",
        "segments": [
            {"edit_start": 0, "edit_end": 10, "source_no": "A", "source_start": 0},
            {"edit_start": 5, "edit_end": 20, "source_no": "A", "source_start": 9},
        ],
    }
    r = client.put("/cut-tables", json=bad)
    assert r.status_code == 400

    got = client.get("/cut-tables/v").json()
    assert got["table_revision"] == 1
    assert [s["source_start"] for s in got["segments"]] == [0]

    # 失败不占用修订号：下一次有效换表仍是 revision 2
    _put(client, "v", 7, rev_expected=2)


def test_uncommitted_swap_invisible_to_queries(client):
    """换表事务尚未提交时，查询仍按已提交数据完成。"""
    _put(client, "v", 0, rev_expected=1)
    for i in range(5):
        client.post(
            "/viewings",
            json={"viewer_id": f"u{i}", "version_id": "v", "watch_start": 0, "watch_end": 10},
        )

    barrier = threading.Event()
    swap_errors: list[Exception] = []

    def slow_swap():
        session = SessionLocal()
        try:
            with db_tx(session):
                replace_cut_table(
                    session,
                    "v",
                    [CutSegmentIn(edit_start=0, edit_end=100, source_no="A", source_start=9000)],
                    "2026-01-01T00:00:00+00:00",
                )
                barrier.wait(timeout=10)  # 事务保持打开、未提交
                session.flush()
        except Exception as exc:  # pragma: no cover
            swap_errors.append(exc)
        finally:
            session.close()

    t = threading.Thread(target=slow_swap)
    t.start()

    # 未提交期间：修订号仍是 1，覆盖仍在旧位置 A[0,10)，新位置 A[9000,9010) 为 0
    for _ in range(20):
        assert client.get("/cut-tables/v").json()["table_revision"] == 1
        old = client.get("/coverage", params={"source_no": "A", "start": 0, "end": 10}).json()
        assert old["intervals"] == [{"source_no": "A", "start": 0, "end": 10, "viewers": 5}]
        new = client.get("/coverage", params={"source_no": "A", "start": 9000, "end": 9010}).json()
        assert new["intervals"][0]["viewers"] == 0

    barrier.set()
    t.join(timeout=15)
    assert not swap_errors

    # 提交后：修订号变 2，旧记录整体按新表归位
    assert client.get("/cut-tables/v").json()["table_revision"] == 2
    moved = client.get("/coverage", params={"source_no": "A", "start": 9000, "end": 9010}).json()
    assert moved["intervals"] == [
        {"source_no": "A", "start": 9000, "end": 9010, "viewers": 5}
    ]


def test_coverage_uses_one_committed_state_during_swaps(client):
    """覆盖查询在换表并发下，单条响应内部始终对应同一个已提交状态。

    两版表把同一批记录映射到原片 A 上两个互斥落点；任一已提交快照下，
    覆盖整窗里每秒观众数只可能是 0 或总人数，且有人看的总秒数守恒。
    """
    table_x = {
        "version_id": "v",
        "segments": [
            {"edit_start": 0, "edit_end": 100, "source_no": "A", "source_start": 0}
        ],
    }
    table_y = {
        "version_id": "v",
        "segments": [
            {"edit_start": 0, "edit_end": 100, "source_no": "A", "source_start": 9000}
        ],
    }
    client.put("/cut-tables", json=table_x)
    n_viewers = 60
    for i in range(n_viewers):
        client.post(
            "/viewings",
            json={"viewer_id": f"u{i}", "version_id": "v", "watch_start": 0, "watch_end": 50},
        )

    stop = threading.Event()
    bad: list = []
    http_errors: list = []

    def long_query():
        while not stop.is_set():
            r = client.get("/coverage", params={"source_no": "A", "start": 0, "end": 9050})
            if r.status_code != 200:
                http_errors.append(r.status_code)
                continue
            body = r.json()
            counts = {iv["viewers"] for iv in body["intervals"]}
            covered = sum(iv["viewers"] * (iv["end"] - iv["start"]) for iv in body["intervals"])
            if counts - {0, n_viewers} or covered != 50 * n_viewers:
                bad.append((sorted(counts), covered))

    qt = threading.Thread(target=long_query)
    qt.start()
    for k in range(40):
        client.put("/cut-tables", json=table_y if k % 2 else table_x)
    stop.set()
    qt.join()

    assert not http_errors
    assert not bad


def test_writes_commit_during_long_read(client):
    """长覆盖查询读期间，上报与换表仍可提交（WAL 读写不互斥）。"""
    _put(client, "q", 0, rev_expected=1)
    for i in range(400):
        client.post(
            "/viewings",
            json={"viewer_id": f"v{i}", "version_id": "q", "watch_start": 0, "watch_end": 40},
        )

    query_done = threading.Event()
    query_errors: list = []

    def long_query():
        r = client.get("/coverage", params={"source_no": "A", "start": 0, "end": 200000})
        if r.status_code != 200:
            query_errors.append(r.status_code)
        query_done.set()

    t = threading.Thread(target=long_query)
    t.start()

    # 读进行中并发提交写入与换表，均应成功
    for i in range(15):
        r = client.post(
            "/viewings",
            json={"viewer_id": f"new{i}", "version_id": "q", "watch_start": 0, "watch_end": 10},
        )
        assert r.status_code == 201
    _put(client, "q", 5000, rev_expected=2)

    query_done.wait(timeout=30)
    t.join(timeout=30)
    assert not query_errors

    # 排队写入未丢失
    session = SessionLocal()
    try:
        assert len(session.execute(select(ViewingRaw)).scalars().all()) == 415
        assert session.get(CutTable, "q").table_revision == 2
    finally:
        session.close()
