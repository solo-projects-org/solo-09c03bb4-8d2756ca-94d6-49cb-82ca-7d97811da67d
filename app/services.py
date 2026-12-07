"""核心业务逻辑：剪辑表校验、成片→原片映射、覆盖度统计。

约定
----
* 所有区间均为整数秒、含起点不含终点：[start, end)。
* 剪辑表内成片区间互不重叠（可相邻，如 [0,10) 与 [10,20)）。
* 映射按原速进行，秒与秒一一对应，不做任何缩放。
"""
from __future__ import annotations

from collections import defaultdict

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from .models import CutSegment, CutTable, ViewingRaw
from .schemas import CutSegmentIn, MappedSegment


class CutValidationError(ValueError):
    """剪辑表业务校验失败（区间非法或重叠等）。"""


def validate_segments(segments: list[CutSegmentIn]) -> None:
    """校验整份剪辑表：单行合法性 + 成片区间互不重叠。"""
    for idx, seg in enumerate(segments):
        if seg.edit_end <= seg.edit_start:
            raise CutValidationError(
                f"segments[{idx}] 要求 edit_end > edit_start："
                f"{seg.edit_start} -> {seg.edit_end}"
            )

    ordered = sorted(segments, key=lambda s: (s.edit_start, s.edit_end))
    for prev, cur in zip(ordered, ordered[1:]):
        # 相邻（prev.edit_end == cur.edit_start）允许；严格大于才是重叠
        if cur.edit_start < prev.edit_end:
            raise CutValidationError(
                "成片区间重叠："
                f"[{prev.edit_start},{prev.edit_end}) 与 "
                f"[{cur.edit_start},{cur.edit_end})"
            )


def map_to_sources(
    segments: list[CutSegment], watch_start: int, watch_end: int
) -> list[MappedSegment]:
    """把成片上的连续观看区间 [watch_start, watch_end) 按各剪辑段归回原片。

    与每个剪辑段求交集；交集内的秒按原速平移到原片坐标。
    不落在任何剪辑段内的秒（空档 / 超出成片范围）直接丢弃、不计入。
    返回结果按 (原片号, 原片起点) 排序，相邻且同原片的段合并。
    """
    mapped: list[MappedSegment] = []
    for seg in segments:
        overlap_start = max(watch_start, seg.edit_start)
        overlap_end = min(watch_end, seg.edit_end)
        if overlap_end <= overlap_start:
            continue
        offset = seg.source_start - seg.edit_start
        mapped.append(
            MappedSegment(
                source_no=seg.source_no,
                source_start=overlap_start + offset,
                source_end=overlap_end + offset,
            )
        )

    mapped.sort(key=lambda m: (m.source_no, m.source_start))

    # 同一原片上相邻的归位段合并（不同剪辑段可能映射到相邻原片位置）
    merged: list[MappedSegment] = []
    for item in mapped:
        if merged and merged[-1].source_no == item.source_no and merged[-1].source_end == item.source_start:
            merged[-1] = MappedSegment(
                source_no=item.source_no,
                source_start=merged[-1].source_start,
                source_end=item.source_end,
            )
        else:
            merged.append(item)
    return merged


def get_cut_table(session: Session, version_id: str) -> CutTable | None:
    """读取某版号当前已提交的剪辑表。

    版头与剪辑行用 ``selectinload`` 在**同一个读事务快照**内一次取齐，
    避免分两条 SELECT 惰性加载时，恰好夹在换表提交两侧而拼出
    「旧修订号 + 新剪辑段」的撕裂状态。
    """
    stmt = (
        select(CutTable)
        .where(CutTable.version_id == version_id)
        .options(selectinload(CutTable.segments))
    )
    return session.execute(stmt).scalars().first()


def replace_cut_table(
    session: Session, version_id: str, segments_in: list[CutSegmentIn], now_iso: str
) -> CutTable:
    """整份替换某版号的剪辑表，必须在调用方的事务内执行。

    先做全部业务校验再动数据；任何异常都由外层 ``db_tx`` 回滚，旧表保持不变。
    """
    validate_segments(segments_in)

    existing = session.get(CutTable, version_id)
    next_revision = 1 if existing is None else existing.table_revision + 1

    if existing is not None:
        # ORM 级联删除旧剪辑行；与下方插入同事务原子提交
        session.delete(existing)
        session.flush()

    table = CutTable(
        version_id=version_id,
        table_revision=next_revision,
        created_at=now_iso,
    )
    table.segments = [
        CutSegment(
            edit_start=s.edit_start,
            edit_end=s.edit_end,
            source_no=s.source_no,
            source_start=s.source_start,
        )
        for s in segments_in
    ]
    session.add(table)
    session.flush()
    return table


def coverage_intervals(
    session: Session, source_no: str, query_start: int, query_end: int
) -> list[dict]:
    """统计原片 source_no 在 [query_start, query_end) 内每秒的独立观众数，

    再把独立观众数相同的相邻秒合成区间；没人看的秒标 0。

    同一观众跨版或重看只计一次：以 viewer_id 去重，
    观众在某一秒无论通过哪个版、看了几次，都只向该秒的集合加入一次。

    一致性：全部剪辑表（含剪辑行）与全部观看记录在**同一个读事务快照**内
    一次取齐后才在内存归位，绝不与换表/上报交叉读，因此不会出现
    「补报前的观看记录套补报后的剪辑表」这类从未成立过的组合。
    """
    if query_end <= query_start:
        raise ValueError("要求 query_end > query_start")

    # 1) 同一快照取齐所有版头及其剪辑行（selectinload 只发两条固定 SELECT，
    #    均在当前事务内，共享同一快照）
    tables = (
        session.execute(
            select(CutTable).options(selectinload(CutTable.segments))
        )
        .scalars()
        .all()
    )
    segments_by_version: dict[str, list[CutSegment]] = {
        table.version_id: list(table.segments) for table in tables
    }

    # 2) 同一快照取齐全部原始观看记录
    rows = session.execute(select(ViewingRaw)).scalars().all()

    # 3) 秒 -> 该秒看过的独立观众集合（纯内存计算，不再访问数据库）
    viewers_by_second: dict[int, set[str]] = defaultdict(set)
    for row in rows:
        segments = segments_by_version.get(row.version_id)
        if not segments:
            # 该版号从未登记剪辑表：上报照常保留，但无法归位，不计入覆盖
            continue
        for piece in map_to_sources(segments, row.watch_start, row.watch_end):
            if piece.source_no != source_no:
                continue
            lo = max(piece.source_start, query_start)
            hi = min(piece.source_end, query_end)
            for second in range(lo, hi):
                viewers_by_second[second].add(row.viewer_id)

    intervals: list[dict] = []
    for second in range(query_start, query_end):
        count = len(viewers_by_second.get(second, ()))
        if intervals and intervals[-1]["viewers"] == count:
            intervals[-1]["end"] = second + 1
        else:
            intervals.append(
                {"source_no": source_no, "start": second, "end": second + 1, "viewers": count}
            )
    return intervals
