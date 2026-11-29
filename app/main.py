"""FastAPI 应用入口。

启动：
    uvicorn app.main:app --reload
文档：
    http://localhost:8000/docs
"""

from __future__ import annotations

import os
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from . import domain, schemas
from .storage import Store

APP_TITLE = "广播剧联排场记口令 API"
APP_DESCRIPTION = """
联排时场记听记台词、按到点顺序向音效师交付口令。

**规则**

* 口令挂在某一行台词之后，按剧本顺序自动编号（从 1 开始）。
* 每次听记提交"角色 + 原词"；服务从开场或上一笔的**所有**可能位置
  向后匹配，相邻两笔之间（以及开场到第一笔之间）漏听的句数不得超过
  `max_skip`。
* 只有当**所有**可能位置都已到达或越过某条口令所在行时，该口令才算
  **到点**。
* 每次只返回**最早到点且未确认**的一条口令；必须凭当前编号确认，
  才会给出下一条。
* 等待确认期间仍可继续记台词，期间跨过的口令会在之后按编号顺序补齐。
* 听记对不上任何可能位置时整笔退回，位置和口令游标都保持不变。
"""


def _prepare_sqlite_dir(url: str) -> None:
    prefix = "sqlite:///"
    if not url.startswith(prefix):
        return
    raw = url[len(prefix) :]
    if raw in {"", ":memory:"} or raw.startswith("file:"):
        return
    Path(raw).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)


def create_app(database_url: str | None = None) -> FastAPI:
    url = database_url or os.environ.get(
        "DATABASE_URL", "sqlite:///./data/scene_cues.db"
    )
    _prepare_sqlite_dir(url)
    store = Store(url)

    app = FastAPI(
        title=APP_TITLE,
        description=APP_DESCRIPTION,
        version="1.0.0",
        contact={"name": "场记台"},
        license_info={"name": "MIT"},
    )
    app.state.store = store

    @app.exception_handler(domain.NoteRejected)
    async def _note_rejected(
        request: Request, exc: domain.NoteRejected
    ) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content={
                "detail": {
                    "error": "note_not_connectable",
                    "message": "这笔听记无法与当前任何可能位置衔接；"
                    "场次状态和口令游标均未改变，请核对角色与原词后重试",
                    "possible_positions": exc.possible_positions,
                }
            },
        )

    @app.exception_handler(domain.CueRejected)
    async def _cue_rejected(
        request: Request, exc: domain.CueRejected
    ) -> JSONResponse:
        return JSONResponse(
            status_code=409,
            content={
                "detail": {
                    "error": exc.code,
                    "message": str(exc),
                    "expected_cue_no": exc.expected_cue_no,
                }
            },
        )

    def _get_or_404(scene_id: str) -> domain.SceneState:
        state = store.get_scene(scene_id)
        if state is None:
            raise HTTPException(status_code=404, detail="场次不存在")
        return state

    # -- 场次 ---------------------------------------------------------
    @app.post(
        "/scenes",
        response_model=schemas.SceneDetail,
        status_code=201,
        tags=["场次"],
        summary="录入一场剧本",
        responses={
            201: {"description": "场次已创建"},
            422: {"description": "请求体校验失败"},
        },
    )
    def create_scene(payload: schemas.SceneCreate) -> schemas.SceneDetail:
        state = store.create_scene(
            title=payload.title,
            max_skip=payload.max_skip,
            lines=[
                domain.ScriptLine(
                    character=line.character, text=line.text, cue=line.cue
                )
                for line in payload.lines
            ],
        )
        return schemas.scene_detail(state)

    @app.get(
        "/scenes",
        response_model=list[schemas.SceneSummary],
        tags=["场次"],
        summary="场次列表",
    )
    def list_scenes() -> list[schemas.SceneSummary]:
        return [schemas.scene_summary(scene) for scene in store.list_scenes()]

    @app.get(
        "/scenes/{scene_id}",
        response_model=schemas.SceneDetail,
        tags=["场次"],
        summary="场次详情（含听记、可能位置和待确认口令）",
        responses={404: {"description": "场次不存在"}},
    )
    def get_scene(scene_id: str) -> schemas.SceneDetail:
        return schemas.scene_detail(_get_or_404(scene_id))

    @app.delete(
        "/scenes/{scene_id}",
        status_code=204,
        tags=["场次"],
        summary="删除场次",
        responses={404: {"description": "场次不存在"}},
    )
    def delete_scene(scene_id: str) -> None:
        if not store.delete_scene(scene_id):
            raise HTTPException(status_code=404, detail="场次不存在")

    # -- 听记 ---------------------------------------------------------
    @app.post(
        "/scenes/{scene_id}/notes",
        response_model=schemas.NoteRecorded,
        status_code=201,
        tags=["听记"],
        summary="记一句听清的台词",
        description="听记接不上任何可能位置时返回 422，场次状态与口令游标不变。",
        responses={
            404: {"description": "场次不存在"},
            422: {
                "model": schemas.ErrorBody,
                "description": "听记无法衔接，整笔退回",
            },
        },
    )
    def add_note(
        scene_id: str, payload: schemas.NoteIn
    ) -> schemas.NoteRecorded:
        result = store.add_note(scene_id, payload.character, payload.text)
        if result is None:
            raise HTTPException(status_code=404, detail="场次不存在")
        state, note = result
        return schemas.NoteRecorded(
            note=schemas.note_out(note), scene=schemas.scene_detail(state)
        )

    # -- 口令 ---------------------------------------------------------
    @app.get(
        "/scenes/{scene_id}/cues/pending",
        response_model=schemas.PendingCueState,
        tags=["口令"],
        summary="查看当前可交付的口令",
        description=(
            "只返回最早到点且未确认的一条；没有到点口令时 "
            "`pending_cue` 为 null，`due_unconfirmed_count` 可能仍大于 0。"
        ),
        responses={404: {"description": "场次不存在"}},
    )
    def get_pending_cue(scene_id: str) -> schemas.PendingCueState:
        view = store.get_pending_view(scene_id)
        if view is None:
            raise HTTPException(status_code=404, detail="场次不存在")
        return schemas.pending_state(view)

    @app.post(
        "/scenes/{scene_id}/cues/confirm",
        response_model=schemas.CueConfirmed,
        tags=["口令"],
        summary="凭当前口令编号确认",
        description=(
            "只能确认当前展示的编号。成功后下一笔调用 pending 即会给出"
            "下一条已到点口令；编号不符或口令尚未到点返回 409，状态不变。"
        ),
        responses={
            404: {"description": "场次不存在"},
            409: {
                "model": schemas.ErrorBody,
                "description": "编号不是当前待确认口令，或已没有待确认口令",
            },
        },
    )
    def confirm_cue(
        scene_id: str, payload: schemas.ConfirmCueIn
    ) -> schemas.CueConfirmed:
        result = store.confirm_cue(scene_id, payload.cue_no)
        if result is None:
            raise HTTPException(status_code=404, detail="场次不存在")
        state, cue = result
        return schemas.CueConfirmed(
            confirmed_cue=schemas.cue_out(cue),
            scene=schemas.scene_detail(state),
        )

    @app.get(
        "/scenes/{scene_id}/cues",
        response_model=list[schemas.CueOut],
        tags=["口令"],
        summary="按剧本顺序列出全部口令",
        responses={404: {"description": "场次不存在"}},
    )
    def list_cues(scene_id: str) -> list[schemas.CueOut]:
        state = _get_or_404(scene_id)
        return [schemas.cue_out(cue) for cue in domain.build_cues(state.lines)]

    @app.get("/healthz", tags=["运维"], summary="健康检查")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    return app


app = create_app()
