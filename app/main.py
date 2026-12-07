"""观看覆盖 API。

端点
----
GET  /health                       健康检查
PUT  /cut-tables                   整份登记/替换某版号的剪辑表（原子提交）
GET  /cut-tables/{version_id}      查看某版号当前已提交的剪辑表
POST /viewings                     接收一条连续观看记录，返回按当前表归位的原片段
GET  /coverage                     按原片+时段查询独立观众覆盖，相邻同值秒合成区间

每次查询只在一个已提交的数据库快照上完成；换表中途的未提交数据对外不可见。
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Annotated

from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException, Query, status
from sqlalchemy.orm import Session

from . import services
from .db import db_read, db_tx, get_session, init_db
from .models import ViewingRaw
from .schemas import (
    CoverageOut,
    CutTableIn,
    CutTableOut,
    Message,
    ViewingAck,
    ViewingIn,
)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="观看覆盖 API",
    version="1.0.0",
    description="长短两版剪辑 → 原片观看覆盖统计（FastAPI + SQLite）",
    lifespan=lifespan,
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.put(
    "/cut-tables",
    response_model=CutTableOut,
    responses={400: {"model": Message}},
    status_code=status.HTTP_200_OK,
)
def put_cut_table(payload: CutTableIn, session: Session = Depends(get_session)) -> CutTableOut:
    """整份登记/替换剪辑表。

    校验失败或任何数据库错误都会回滚，旧表继续有效（失败沿用原表）。
    响应在写事务内构造，保证返回的修订号与剪辑段来自同一个已提交版本。
    """
    try:
        with db_tx(session):
            table = services.replace_cut_table(
                session, payload.version_id, payload.segments, _now_iso()
            )
            # flush 后行已在当前事务内可见；显式加载段，避免提交后另开事务惰性读
            table.segments  # noqa: B018  触发同事务内加载
            result = CutTableOut(
                version_id=table.version_id,
                table_revision=table.table_revision,
                created_at=table.created_at,
                segments=[
                    {
                        "edit_start": s.edit_start,
                        "edit_end": s.edit_end,
                        "source_no": s.source_no,
                        "source_start": s.source_start,
                    }
                    for s in table.segments
                ],
            )
        return result
    except services.CutValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get(
    "/cut-tables/{version_id}",
    response_model=CutTableOut,
    responses={404: {"model": Message}},
)
def get_cut_table(version_id: str, session: Session = Depends(get_session)) -> CutTableOut:
    # 整次读取包在单个快照事务内：修订号与剪辑段必然来自同一份已提交表
    with db_read(session):
        table = services.get_cut_table(session, version_id)
        if table is None:
            raise HTTPException(status_code=404, detail=f"版号 {version_id} 没有已提交的剪辑表")
        return CutTableOut(
            version_id=table.version_id,
            table_revision=table.table_revision,
            created_at=table.created_at,
            segments=[
                {
                    "edit_start": s.edit_start,
                    "edit_end": s.edit_end,
                    "source_no": s.source_no,
                    "source_start": s.source_start,
                }
                for s in table.segments
            ],
        )


@app.post("/viewings", response_model=ViewingAck, status_code=status.HTTP_201_CREATED)
def post_viewing(payload: ViewingIn, session: Session = Depends(get_session)) -> ViewingAck:
    """接收一条观看上报。

    原始记录始终落库（换表期间也照常接收）；归位结果按当前已提交剪辑表即时计算，
    若该版号尚无剪辑表则 mapped 为空，记录仍保留，待换表后自动按新表计数。
    """
    if payload.watch_end <= payload.watch_start:
        raise HTTPException(status_code=400, detail="要求 watch_end > watch_start")

    with db_tx(session):
        record = ViewingRaw(
            viewer_id=payload.viewer_id,
            version_id=payload.version_id,
            watch_start=payload.watch_start,
            watch_end=payload.watch_end,
            created_at=_now_iso(),
        )
        session.add(record)
        session.flush()
        record_id = record.id

    # 提交后另开一个只读快照事务计算归位，保证返回结果与其他查询看到的是
    # 同一个已提交状态；写事务已结束，不会把连接以旧快照留在连接池里
    with db_read(session):
        table = services.get_cut_table(session, payload.version_id)
        mapped = (
            services.map_to_sources(table.segments, payload.watch_start, payload.watch_end)
            if table is not None
            else []
        )
    return ViewingAck(
        id=record_id,
        viewer_id=payload.viewer_id,
        version_id=payload.version_id,
        watch_start=payload.watch_start,
        watch_end=payload.watch_end,
        mapped=mapped,
    )


@app.get(
    "/coverage",
    response_model=CoverageOut,
    responses={400: {"model": Message}},
)
def get_coverage(
    source_no: Annotated[str, Query(min_length=1, description="原片号")],
    start: Annotated[int, Query(ge=0, description="时段起点秒（含）")],
    end: Annotated[int, Query(ge=1, description="时段终点秒（不含）")],
    session: Session = Depends(get_session),
) -> CoverageOut:
    if end <= start:
        raise HTTPException(status_code=400, detail="要求 end > start")
    # 整次覆盖统计在单个快照事务内完成：剪辑表与观看记录来自同一已提交状态，
    # 长查询期间其他连接上的上报/换表照常提交，但不会影响本次结果
    with db_read(session):
        intervals = services.coverage_intervals(session, source_no, start, end)
    return CoverageOut(
        source_no=source_no, query_start=start, query_end=end, intervals=intervals
    )
