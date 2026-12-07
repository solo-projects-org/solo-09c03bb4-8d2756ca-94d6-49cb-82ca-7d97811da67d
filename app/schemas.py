"""请求/响应模式。所有秒数字段使用 StrictInt，拒绝 3.0 之类的浮点输入。"""
from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr


class CutSegmentIn(BaseModel):
    edit_start: StrictInt = Field(ge=0, description="成片起点秒（含）")
    edit_end: StrictInt = Field(ge=1, description="成片终点秒（不含）")
    source_no: StrictStr = Field(min_length=1, description="原片号")
    source_start: StrictInt = Field(ge=0, description="原片起点秒（含）")


class CutTableIn(BaseModel):
    version_id: StrictStr = Field(min_length=1, description="版号")
    segments: list[CutSegmentIn] = Field(min_length=1, description="整份剪辑表（全量替换）")


class MappedSegment(BaseModel):
    source_no: str
    source_start: int
    source_end: int


class CutTableOut(BaseModel):
    version_id: str
    table_revision: int
    created_at: str
    segments: list[CutSegmentIn]


class ViewingIn(BaseModel):
    viewer_id: StrictStr = Field(min_length=1, description="观众号")
    version_id: StrictStr = Field(min_length=1, description="版号")
    watch_start: StrictInt = Field(ge=0, description="观看区间起点秒（含）")
    watch_end: StrictInt = Field(ge=1, description="观看区间终点秒（不含）")


class ViewingAck(BaseModel):
    id: int
    viewer_id: str
    version_id: str
    watch_start: int
    watch_end: int
    # 按当前已提交剪辑表归回原片的结果；落在空档的部分不计，可能为空
    mapped: list[MappedSegment]


class CoverageInterval(BaseModel):
    source_no: str
    start: int
    end: int
    viewers: int = Field(description="该区间每秒的独立观众数；0 表示没人看")


class CoverageOut(BaseModel):
    model_config = ConfigDict(extra="ignore")
    source_no: str
    query_start: int
    query_end: int
    intervals: list[CoverageInterval]


class Message(BaseModel):
    detail: str
