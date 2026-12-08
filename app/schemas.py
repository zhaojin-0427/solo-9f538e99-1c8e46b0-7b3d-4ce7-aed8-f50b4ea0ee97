"""请求与响应模型（字段描述会显示在 /docs，便于现场演示）。"""

from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field


# ---------------- 请求 ----------------


class SessionCreate(BaseModel):
    title: str = Field(..., description="听证会场次名称", examples=["社区听证会-2026-12-07"])
    names: list[str] = Field(
        ...,
        min_length=1,
        description="会前给定的姓名表：出现这些全名时逐字遮盖",
        examples=[["张伟", "李娜", "王建国"]],
    )


class TurnCreate(BaseModel):
    speaker: Optional[str] = Field(
        None, description="发言人备注（可不填；姓名遮盖以姓名表为准，不依赖此字段）"
    )


class EntryCreate(BaseModel):
    text: str = Field(
        ..., min_length=1, description="速记员录入的一条字幕原稿", examples=["张伟说，大家好"]
    )
    hold: bool = Field(
        False,
        description="True=先只入库不发布；False（默认）=录入后立即把能判定的字发出去",
    )


class EntryEdit(BaseModel):
    text: str = Field(
        ..., min_length=1, description="候播稿新文本", examples=["张伟说，各位居民好"]
    )
    hold: bool = Field(
        False, description="True=改完先不发布；False（默认）=改完后立即补发能判定的字"
    )


# ---------------- 叫号 ----------------

Stance = Literal["赞成", "反对"]


class QueueRegister(BaseModel):
    resident: str = Field(
        ..., min_length=1,
        description="居民称呼（主持人唱号、速记员备注用）", examples=["居民甲"],
    )
    stance: Stance = Field(..., description="立场：赞成 或 反对")


class CallRequest(BaseModel):
    recall: bool = Field(
        False,
        description="已有预叫未确认时：True=作废原预叫、按当前队列重新叫号；"
                    "False（默认）=报错提示",
    )


class ConfirmRequest(BaseModel):
    honor_stale: bool = Field(
        False,
        description="预叫后优先人选已变化时：True=仍兑现原叫号；"
                    "False（默认）=报错提示主持人重叫",
    )


# ---------------- 响应 ----------------


class NameOut(BaseModel):
    name: str


class SessionOut(BaseModel):
    id: int
    title: str
    names: list[str]
    created_at: str


class TurnOut(BaseModel):
    id: int
    turn_no: int
    speaker: Optional[str]
    status: Literal["open", "closed"]


class EntryOut(BaseModel):
    id: int
    turn_id: int
    entry_no: int
    text: str
    state: Literal["draft", "partial", "released", "final"] = Field(
        description="draft=全在候播区；partial=已有部分发布；released=整条已发布；final=所在轮已结束"
    )
    updated_at: str


class ChunkOut(BaseModel):
    seq: int
    turn_id: int
    text: str
    final: bool
    created_at: str


class PublishedSummary(BaseModel):
    released_text: str = Field(description="本轮到目前为止已发布文字的拼接（供核对）")
    covered_pos: int = Field(description="已覆盖到整轮原稿拼接文本的位置")
    pending_text: str = Field(description="尚在候播、未发布的原稿文字")
    new_chunks: list[ChunkOut] = Field(default_factory=list)


class EntryResult(BaseModel):
    entry: EntryOut
    turn: TurnOut
    published: PublishedSummary


class EditResult(BaseModel):
    accepted: bool
    reason: Optional[str]
    original_text: str = Field(description="退回时保留的原稿；接受时为改前文字")
    entry: Optional[EntryOut]
    turn: Optional[TurnOut]
    published: Optional[PublishedSummary]
    audit_id: int


class TurnEndResult(BaseModel):
    turn: TurnOut
    published: PublishedSummary


class SessionState(BaseModel):
    session: SessionOut
    open_turn: Optional[TurnOut]
    last_seq: int


# ---------------- 叫号 ----------------


class TicketOut(BaseModel):
    ticket_no: int = Field(description="候场号（场内从 1 递增，即报名先后）")
    resident: str
    stance: Stance
    status: Literal["waiting", "called", "served"] = Field(
        description="waiting=候场中；called=已预叫待确认；served=已凭号开轮（出队）"
    )
    created_at: str
    called_at: Optional[str]
    turn_id: Optional[int] = Field(description="served 后凭该号开出的字幕轮 id")


class QueueState(BaseModel):
    waiting: list[TicketOut] = Field(description="候场中的号（按报名先后）")
    called: Optional[TicketOut] = Field(description="当前已预叫、待确认的号")
    last_served_stance: Optional[Stance] = Field(
        description="上次凭号开轮的一方（轮换依据；从未凭号开轮则为空）"
    )
    next_candidate: Optional[TicketOut] = Field(
        description="按轮换规则当前应叫的号（含已预叫者）"
    )


class CallResult(BaseModel):
    ticket: TicketOut = Field(description="本次预叫的号")
    recalled_ticket_no: Optional[int] = Field(
        description="因 recall=true 被作废、重回候场的原预叫号"
    )


class ConfirmResult(BaseModel):
    turn: TurnOut = Field(description="为该号开出的字幕轮")
    ticket: TicketOut
    reused: bool = Field(
        description="True=该号此前已成功开轮，本次只回原轮号（幂等，收轮/重启后亦同）"
    )
