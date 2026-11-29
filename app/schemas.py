"""请求 / 响应模型。"""

from __future__ import annotations

from typing import Annotated

from pydantic import BaseModel, Field, field_validator

from . import domain


def _required_text(value: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        raise ValueError("不能为空或只含空白字符")
    return cleaned


def _optional_text(value: str | None) -> str | None:
    """空串 / 纯空白视同没有口令。"""

    if value is None or not value.strip():
        return None
    return value.strip()


class LineIn(BaseModel):
    """剧本中的一行：角色名、原词，以及可选的音效口令。"""

    character: Annotated[str, Field(min_length=1, max_length=200)]
    text: Annotated[str, Field(min_length=1, max_length=2000)]
    cue: Annotated[str | None, Field(default=None, max_length=200)] = None

    _strip_character = field_validator("character")(_required_text)
    _strip_text = field_validator("text")(_required_text)
    _strip_cue = field_validator("cue")(_optional_text)

    model_config = {
        "json_schema_extra": {
            "examples": [{"character": "林", "text": "灯还没灭。", "cue": "雷声"}]
        }
    }


class SceneCreate(BaseModel):
    """录入一场联排剧本。

    口令按出现顺序自动编号（从 1 开始）。``max_skip`` 是允许漏听的
    最大句数，0 表示每一句都必须听到。
    """

    title: Annotated[str, Field(min_length=1, max_length=200)]
    max_skip: Annotated[int, Field(ge=0, le=1000)]
    lines: Annotated[list[LineIn], Field(min_length=1, max_length=5000)]

    _strip_title = field_validator("title")(_required_text)

    model_config = {
        "json_schema_extra": {
            "examples": [
                {
                    "title": "第三场 · 雨夜",
                    "max_skip": 1,
                    "lines": [
                        {"character": "林", "text": "灯还没灭。"},
                        {"character": "周", "text": "那就再等等。", "cue": "雨声渐强"},
                        {"character": "林", "text": "我听见脚步声了。"},
                        {"character": "周", "text": "别回头。", "cue": "雷声"},
                    ],
                }
            ]
        }
    }


class NoteIn(BaseModel):
    """场记听到的一句：角色名 + 原词。"""

    character: Annotated[str, Field(min_length=1, max_length=200)]
    text: Annotated[str, Field(min_length=1, max_length=2000)]

    _strip_character = field_validator("character")(_required_text)
    _strip_text = field_validator("text")(_required_text)

    model_config = {
        "json_schema_extra": {
            "examples": [{"character": "周", "text": "那就再等等。"}]
        }
    }


class ConfirmCueIn(BaseModel):
    """凭当前口令编号确认。"""

    cue_no: Annotated[int, Field(ge=1)]

    model_config = {"json_schema_extra": {"examples": [{"cue_no": 1}]}}


class LineOut(BaseModel):
    index: int = Field(description="行号，从 0 开始")
    character: str
    text: str
    cue: str | None


class CueOut(BaseModel):
    cue_no: int = Field(description="口令编号，从 1 开始，按剧本顺序")
    line_index: int = Field(description="口令挂在这一行之后")
    label: str


class NoteOut(BaseModel):
    seq: int = Field(description="第几笔听记，从 1 开始")
    character: str
    text: str
    matched_positions: list[int] = Field(
        description="这笔听记命中的全部可能行号（升序）"
    )
    recorded_at: str


class SceneSummary(BaseModel):
    id: str
    title: str
    max_skip: int
    created_at: str
    line_count: int
    cue_total: int
    confirmed_cue_count: int
    due_unconfirmed_count: int
    note_count: int
    pending_cue_no: int | None


class SceneDetail(BaseModel):
    id: str
    title: str
    max_skip: int
    created_at: str
    lines: list[LineOut]
    cues: list[CueOut]
    possible_positions: list[int] = Field(
        description="当前听记对应的所有可能行号；-1 表示还没听到任何一句"
    )
    notes: list[NoteOut]
    confirmed_cue_nos: list[int]
    pending_cue: CueOut | None = Field(
        description="当前唯一可交给音效师核对的口令；没有到点口令时为 null"
    )
    due_unconfirmed_count: int = Field(
        description="已到点但未确认的口令数（含当前这一条）"
    )
    cue_total: int
    note_count: int


class NoteRecorded(BaseModel):
    note: NoteOut
    scene: SceneDetail


class CueConfirmed(BaseModel):
    confirmed_cue: CueOut
    scene: SceneDetail


class PendingCueState(BaseModel):
    pending_cue: CueOut | None
    due_unconfirmed_count: int
    confirmed_cue_count: int
    cue_total: int


class ErrorDetail(BaseModel):
    error: str
    message: str
    possible_positions: list[int] | None = None
    expected_cue_no: int | None = None


class ErrorBody(BaseModel):
    detail: ErrorDetail


# -- 领域对象 -> 响应模型 -------------------------------------------------


def cue_out(cue: domain.Cue) -> CueOut:
    return CueOut(
        cue_no=cue.cue_no, line_index=cue.line_index, label=cue.label
    )


def cue_out_optional(cue: domain.Cue | None) -> CueOut | None:
    return cue_out(cue) if cue is not None else None


def note_out(note: domain.HeardNote) -> NoteOut:
    return NoteOut(
        seq=note.seq,
        character=note.character,
        text=note.text,
        matched_positions=list(note.matched_positions),
        recorded_at=note.recorded_at,
    )


def scene_detail(state: domain.SceneState) -> SceneDetail:
    cues = domain.build_cues(state.lines)
    return SceneDetail(
        id=state.id,
        title=state.title,
        max_skip=state.max_skip,
        created_at=state.created_at,
        lines=[
            LineOut(
                index=index,
                character=line.character,
                text=line.text,
                cue=line.cue,
            )
            for index, line in enumerate(state.lines)
        ],
        cues=[cue_out(cue) for cue in cues],
        possible_positions=list(state.possible_positions),
        notes=[note_out(note) for note in state.notes],
        confirmed_cue_nos=domain.confirmed_cue_nos(state),
        pending_cue=cue_out_optional(domain.pending_cue(state)),
        due_unconfirmed_count=domain.due_unconfirmed_count(state),
        cue_total=len(cues),
        note_count=len(state.notes),
    )


def scene_summary(state: domain.SceneState) -> SceneSummary:
    cues = domain.build_cues(state.lines)
    pending = domain.pending_cue(state)
    return SceneSummary(
        id=state.id,
        title=state.title,
        max_skip=state.max_skip,
        created_at=state.created_at,
        line_count=len(state.lines),
        cue_total=len(cues),
        confirmed_cue_count=len(domain.confirmed_cue_nos(state)),
        due_unconfirmed_count=domain.due_unconfirmed_count(state),
        note_count=len(state.notes),
        pending_cue_no=pending.cue_no if pending is not None else None,
    )


def pending_state(view) -> PendingCueState:
    """由轮询快照（同一份已提交状态）直接组装响应。

    也兼容直接传入 :class:`domain.SceneState` 的旧调用方式（仅用于单元
    测试或离线查看；HTTP 轮询走存储层的单条索引查询）。
    """

    if isinstance(view, domain.SceneState):
        return PendingCueState(
            pending_cue=cue_out_optional(domain.pending_cue(view)),
            due_unconfirmed_count=domain.due_unconfirmed_count(view),
            confirmed_cue_count=len(domain.confirmed_cue_nos(view)),
            cue_total=len(domain.build_cues(view.lines)),
        )
    return PendingCueState(
        pending_cue=cue_out_optional(view.cue),
        due_unconfirmed_count=view.due_unconfirmed_count,
        confirmed_cue_count=view.confirmed_cue_count,
        cue_total=view.cue_total,
    )
