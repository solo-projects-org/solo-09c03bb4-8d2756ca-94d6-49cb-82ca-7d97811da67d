"""端到端业务测试：映射、跨版去重、空档处理、整份换表、失败沿用旧表。"""
from __future__ import annotations

# 示例剪辑表（与 README/API 示例一致）
# 长版 long：成片 [0,120)->原片A[0,120)，空档，成片[120,180)->原片B[200,260)
LONG_TABLE = {
    "version_id": "long",
    "segments": [
        {"edit_start": 0, "edit_end": 120, "source_no": "A", "source_start": 0},
        {"edit_start": 120, "edit_end": 180, "source_no": "B", "source_start": 200},
    ],
}
# 短版 short：成片 [0,60)->原片A[30,90)，成片[60,90)->原片B[210,240)
SHORT_TABLE = {
    "version_id": "short",
    "segments": [
        {"edit_start": 0, "edit_end": 60, "source_no": "A", "source_start": 30},
        {"edit_start": 60, "edit_end": 90, "source_no": "B", "source_start": 210},
    ],
}


def _put_table(client, table):
    r = client.put("/cut-tables", json=table)
    assert r.status_code == 200, r.text
    return r.json()


def _coverage(client, source, start, end):
    r = client.get("/coverage", params={"source_no": source, "start": start, "end": end})
    assert r.status_code == 200, r.text
    return r.json()["intervals"]


def test_health(client):
    assert client.get("/health").json() == {"status": "ok"}


def test_cut_table_register_and_get(client):
    out = _put_table(client, LONG_TABLE)
    assert out["version_id"] == "long"
    assert out["table_revision"] == 1
    assert len(out["segments"]) == 2

    got = client.get("/cut-tables/long").json()
    assert got["segments"] == LONG_TABLE["segments"]

    assert client.get("/cut-tables/missing").status_code == 404


def test_overlapping_edit_ranges_rejected(client):
    bad = {
        "version_id": "bad",
        "segments": [
            {"edit_start": 0, "edit_end": 100, "source_no": "A", "source_start": 0},
            {"edit_start": 90, "edit_end": 120, "source_no": "A", "source_start": 200},
        ],
    }
    r = client.put("/cut-tables", json=bad)
    assert r.status_code == 400
    assert "重叠" in r.json()["detail"]
    # 失败后版号不应存在
    assert client.get("/cut-tables/bad").status_code == 404


def test_adjacent_ranges_allowed(client):
    adjacent = {
        "version_id": "adj",
        "segments": [
            {"edit_start": 0, "edit_end": 10, "source_no": "A", "source_start": 0},
            {"edit_start": 10, "edit_end": 20, "source_no": "A", "source_start": 10},
        ],
    }
    assert _put_table(client, adjacent)["table_revision"] == 1


def test_integer_seconds_enforced(client):
    # 浮点秒（即使是整数值 60.0）必须被拒绝
    r = client.post(
        "/viewings",
        json={"viewer_id": "v1", "version_id": "long", "watch_start": 0, "watch_end": 60.0},
    )
    assert r.status_code == 422
    r2 = client.put(
        "/cut-tables",
        json={
            "version_id": "x",
            "segments": [
                {"edit_start": 0.5, "edit_end": 10, "source_no": "A", "source_start": 0}
            ],
        },
    )
    assert r2.status_code == 422


def test_viewing_mapping_across_cut_and_gap_ignored(client):
    _put_table(client, LONG_TABLE)
    # 观看长版成片 [100, 140)：
    #   [100,120) -> 原片A[100,120)
    #   120 是剪接点；[120,140) -> 原片B[200,220)
    r = client.post(
        "/viewings",
        json={"viewer_id": "v1", "version_id": "long", "watch_start": 100, "watch_end": 140},
    )
    assert r.status_code == 201, r.text
    assert r.json()["mapped"] == [
        {"source_no": "A", "source_start": 100, "source_end": 120},
        {"source_no": "B", "source_start": 200, "source_end": 220},
    ]

    # 完全落在空档/界外的观看不计，但记录仍接收
    r2 = client.post(
        "/viewings",
        json={"viewer_id": "v9", "version_id": "long", "watch_start": 500, "watch_end": 560},
    )
    assert r2.status_code == 201
    assert r2.json()["mapped"] == []


def test_coverage_merge_equal_adjacent_seconds_and_zero_marks(client):
    _put_table(client, LONG_TABLE)
    # v1 看 long [0,30)  -> A[0,30)
    client.post(
        "/viewings",
        json={"viewer_id": "v1", "version_id": "long", "watch_start": 0, "watch_end": 30},
    )
    # v2 看 long [20,60) -> A[20,60)
    client.post(
        "/viewings",
        json={"viewer_id": "v2", "version_id": "long", "watch_start": 20, "watch_end": 60},
    )
    intervals = _coverage(client, "A", 0, 80)
    # 每秒独立观众数：
    #   [0,20):1  [20,30):2  [30,60):1  [60,80):0（没人看）
    assert intervals == [
        {"source_no": "A", "start": 0, "end": 20, "viewers": 1},
        {"source_no": "A", "start": 20, "end": 30, "viewers": 2},
        {"source_no": "A", "start": 30, "end": 60, "viewers": 1},
        {"source_no": "A", "start": 60, "end": 80, "viewers": 0},
    ]


def test_cross_version_rewatch_counts_once(client):
    _put_table(client, LONG_TABLE)
    _put_table(client, SHORT_TABLE)
    # 同一观众 v1：
    #   长版 [0,40)  -> A[0,40)
    client.post(
        "/viewings",
        json={"viewer_id": "v1", "version_id": "long", "watch_start": 0, "watch_end": 40},
    )
    #   短版 [0,40)  -> A[30,70)，与上一段在 A[30,40) 重叠
    client.post(
        "/viewings",
        json={"viewer_id": "v1", "version_id": "short", "watch_start": 0, "watch_end": 40},
    )
    #   再重看一次长版同区间
    client.post(
        "/viewings",
        json={"viewer_id": "v1", "version_id": "long", "watch_start": 0, "watch_end": 40},
    )
    intervals = _coverage(client, "A", 0, 80)
    # 全程只有 v1 一个独立观众；没人看的尾部标 0
    assert intervals == [
        {"source_no": "A", "start": 0, "end": 70, "viewers": 1},
        {"source_no": "A", "start": 70, "end": 80, "viewers": 0},
    ]


def test_two_viewers_distinct_count(client):
    _put_table(client, SHORT_TABLE)
    client.post(
        "/viewings",
        json={"viewer_id": "alice", "version_id": "short", "watch_start": 0, "watch_end": 30},
    )
    client.post(
        "/viewings",
        json={"viewer_id": "bob", "version_id": "short", "watch_start": 10, "watch_end": 60},
    )
    intervals = _coverage(client, "A", 30, 90)  # short[0,60)->A[30,90)
    # alice [0,30)->A[30,60)，bob [10,60)->A[40,90)
    # A[30,40): alice=1；A[40,60): alice+bob=2；A[60,90): bob=1
    assert intervals == [
        {"source_no": "A", "start": 30, "end": 40, "viewers": 1},
        {"source_no": "A", "start": 40, "end": 60, "viewers": 2},
        {"source_no": "A", "start": 60, "end": 90, "viewers": 1},
    ]


def test_successful_swap_revises_old_records(client):
    _put_table(client, LONG_TABLE)
    # 旧表下：long [0,20) -> A[0,20)
    client.post(
        "/viewings",
        json={"viewer_id": "v1", "version_id": "long", "watch_start": 0, "watch_end": 20},
    )
    assert _coverage(client, "A", 0, 20) == [
        {"source_no": "A", "start": 0, "end": 20, "viewers": 1}
    ]

    # 整份换表：同版号 long 改映射到 A[1000,1120)，旧记录无需改写即按新表计数
    new_table = {
        "version_id": "long",
        "segments": [
            {"edit_start": 0, "edit_end": 120, "source_no": "A", "source_start": 1000},
            {"edit_start": 120, "edit_end": 180, "source_no": "B", "source_start": 200},
        ],
    }
    out = _put_table(client, new_table)
    assert out["table_revision"] == 2

    # 旧位置不再计数
    assert _coverage(client, "A", 0, 20) == [
        {"source_no": "A", "start": 0, "end": 20, "viewers": 0}
    ]
    # 旧记录按新表落在 A[1000,1020)
    assert _coverage(client, "A", 1000, 1030) == [
        {"source_no": "A", "start": 1000, "end": 1020, "viewers": 1},
        {"source_no": "A", "start": 1020, "end": 1030, "viewers": 0},
    ]


def test_failed_swap_keeps_old_table(client):
    _put_table(client, LONG_TABLE)
    client.post(
        "/viewings",
        json={"viewer_id": "v1", "version_id": "long", "watch_start": 0, "watch_end": 10},
    )
    bad = {
        "version_id": "long",
        "segments": [
            {"edit_start": 0, "edit_end": 10, "source_no": "A", "source_start": 0},
            {"edit_start": 5, "edit_end": 20, "source_no": "A", "source_start": 90},
        ],
    }
    r = client.put("/cut-tables", json=bad)
    assert r.status_code == 400

    # 旧表仍是 revision 1、仍是两段
    got = client.get("/cut-tables/long").json()
    assert got["table_revision"] == 1
    assert len(got["segments"]) == 2
    # 旧映射继续生效
    assert _coverage(client, "A", 0, 10) == [
        {"source_no": "A", "start": 0, "end": 10, "viewers": 1}
    ]


def test_records_accepted_before_table_exists_then_counted_after_swap(client):
    # 换表/建表前先收记录：版号 unknown 暂无剪辑表
    r = client.post(
        "/viewings",
        json={"viewer_id": "v1", "version_id": "future", "watch_start": 0, "watch_end": 15},
    )
    assert r.status_code == 201
    assert r.json()["mapped"] == []

    table = {
        "version_id": "future",
        "segments": [
            {"edit_start": 0, "edit_end": 100, "source_no": "C", "source_start": 500}
        ],
    }
    _put_table(client, table)
    # 表提交后，早先的记录自动按该表归位计数
    assert _coverage(client, "C", 500, 520) == [
        {"source_no": "C", "start": 500, "end": 515, "viewers": 1},
        {"source_no": "C", "start": 515, "end": 520, "viewers": 0},
    ]


def test_invalid_time_ranges(client):
    assert client.get("/coverage", params={"source_no": "A", "start": 10, "end": 10}).status_code == 400
    assert client.get("/coverage", params={"source_no": "A", "start": 20, "end": 10}).status_code == 400
    r = client.post(
        "/viewings",
        json={"viewer_id": "v", "version_id": "long", "watch_start": 30, "watch_end": 10},
    )
    # 非负约束通过模型层；end <= start 由端点业务校验返回 400
    assert r.status_code == 400
    r2 = client.post(
        "/viewings",
        json={"viewer_id": "v", "version_id": "long", "watch_start": -1, "watch_end": 10},
    )
    assert r2.status_code == 422
