"""SQLite 持久化层。

每场戏的剧本、可能位置和口令游标存在 ``scenes`` 表；听记按顺序存
``notes`` 表，便于复盘。所有读写都在进程内互斥锁下完成，避免两个
并发请求同时做"读-改-写"导致状态被覆盖。
"""

from __future__ import annotations

import threading
from datetime import datetime, timezone
from uuid import uuid4

from sqlalchemy import (
    JSON,
    ForeignKey,
    Integer,
    String,
    create_engine,
    delete,
    event,
    select,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker
from sqlalchemy.pool import StaticPool

from . import domain
from .domain import Cue, HeardNote, SceneState, ScriptLine


def utcnow() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def _apply_sqlite_pragmas(dbapi_connection, _record) -> None:  # noqa: ANN001
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA synchronous=NORMAL")
    cursor.close()


class Base(DeclarativeBase):
    pass


class SceneRow(Base):
    __tablename__ = "scenes"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    title: Mapped[str] = mapped_column(String(200))
    max_skip: Mapped[int] = mapped_column(Integer)
    lines: Mapped[list] = mapped_column(JSON)
    possible_positions: Mapped[list] = mapped_column(JSON)
    next_cue_index: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[str] = mapped_column(String(40))


class NoteRow(Base):
    __tablename__ = "notes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    scene_id: Mapped[str] = mapped_column(
        ForeignKey("scenes.id"), index=True
    )
    seq: Mapped[int] = mapped_column(Integer)
    character: Mapped[str] = mapped_column(String(200))
    text: Mapped[str] = mapped_column(String(2000))
    matched_positions: Mapped[list] = mapped_column(JSON)
    recorded_at: Mapped[str] = mapped_column(String(40))


def _to_state(row: SceneRow, note_rows: list[NoteRow]) -> SceneState:
    lines = [
        ScriptLine(
            character=item["character"],
            text=item["text"],
            cue=item.get("cue"),
        )
        for item in row.lines
    ]
    notes = [
        HeardNote(
            seq=item.seq,
            character=item.character,
            text=item.text,
            matched_positions=tuple(item.matched_positions),
            recorded_at=item.recorded_at,
        )
        for item in note_rows
    ]
    return SceneState(
        id=row.id,
        title=row.title,
        max_skip=row.max_skip,
        lines=lines,
        created_at=row.created_at,
        possible_positions=sorted(row.possible_positions),
        next_cue_index=row.next_cue_index,
        notes=notes,
    )


class Store:
    """一场联排 API 的全部持久状态。"""

    def __init__(self, url: str) -> None:
        connect_args = {}
        engine_kwargs = {}
        is_file_sqlite = False
        if url.startswith("sqlite"):
            connect_args["check_same_thread"] = False
            connect_args["timeout"] = 30
            if url in {"sqlite://", "sqlite:///:memory:"}:
                # 内存库必须复用同一条连接，否则每个会话看到的是空库。
                engine_kwargs["poolclass"] = StaticPool
            else:
                is_file_sqlite = True

        self.engine = create_engine(
            url, connect_args=connect_args, future=True, **engine_kwargs
        )
        if is_file_sqlite:
            # 文件库开启 WAL，读写互不阻塞；进程内还有 RLock 串行化写。
            event.listen(self.engine, "connect", _apply_sqlite_pragmas)
        self._sessions = sessionmaker(
            bind=self.engine, expire_on_commit=False, future=True
        )
        self._lock = threading.RLock()
        Base.metadata.create_all(self.engine)

    # -- 场次 ---------------------------------------------------------
    def create_scene(
        self, *, title: str, max_skip: int, lines: list[ScriptLine]
    ) -> SceneState:
        state = SceneState(
            id=str(uuid4()),
            title=title,
            max_skip=max_skip,
            lines=list(lines),
            created_at=utcnow(),
        )
        row = SceneRow(
            id=state.id,
            title=state.title,
            max_skip=state.max_skip,
            lines=[
                {"character": line.character, "text": line.text, "cue": line.cue}
                for line in state.lines
            ],
            possible_positions=[-1],
            next_cue_index=0,
            created_at=state.created_at,
        )
        with self._lock, self._sessions() as session:
            session.add(row)
            session.commit()
        return state

    def list_scenes(self) -> list[SceneState]:
        with self._lock, self._sessions() as session:
            rows = session.scalars(
                select(SceneRow).order_by(SceneRow.created_at, SceneRow.id)
            ).all()
            result: list[SceneState] = []
            for row in rows:
                notes = session.scalars(
                    select(NoteRow)
                    .where(NoteRow.scene_id == row.id)
                    .order_by(NoteRow.seq)
                ).all()
                result.append(_to_state(row, list(notes)))
            return result

    def get_scene(self, scene_id: str) -> SceneState | None:
        with self._lock, self._sessions() as session:
            row = session.get(SceneRow, scene_id)
            if row is None:
                return None
            notes = session.scalars(
                select(NoteRow)
                .where(NoteRow.scene_id == scene_id)
                .order_by(NoteRow.seq)
            ).all()
            return _to_state(row, list(notes))

    def delete_scene(self, scene_id: str) -> bool:
        with self._lock, self._sessions() as session:
            row = session.get(SceneRow, scene_id)
            if row is None:
                return False
            session.execute(delete(NoteRow).where(NoteRow.scene_id == scene_id))
            session.delete(row)
            session.commit()
            return True

    # -- 听记 ---------------------------------------------------------
    def add_note(
        self, scene_id: str, character: str, text: str
    ) -> tuple[SceneState, HeardNote] | None:
        """记录一次听记。

        场次不存在返回 ``None``；听记接不上时 :class:`domain.NoteRejected`
        会在任何写入之前抛出，数据库状态保持原样。
        """

        with self._lock, self._sessions() as session:
            row = session.get(SceneRow, scene_id)
            if row is None:
                return None
            note_rows = list(
                session.scalars(
                    select(NoteRow)
                    .where(NoteRow.scene_id == scene_id)
                    .order_by(NoteRow.seq)
                ).all()
            )
            state = _to_state(row, note_rows)
            note = domain.apply_heard_note(
                state, character, text, recorded_at=utcnow()
            )
            row.possible_positions = list(state.possible_positions)
            session.add(
                NoteRow(
                    scene_id=scene_id,
                    seq=note.seq,
                    character=note.character,
                    text=note.text,
                    matched_positions=list(note.matched_positions),
                    recorded_at=note.recorded_at,
                )
            )
            session.commit()
            return state, note

    # -- 口令 ---------------------------------------------------------
    def confirm_cue(
        self, scene_id: str, cue_no: int
    ) -> tuple[SceneState, Cue] | None:
        """确认当前口令；错误编号或未到点时不写入。"""

        with self._lock, self._sessions() as session:
            row = session.get(SceneRow, scene_id)
            if row is None:
                return None
            note_rows = list(
                session.scalars(
                    select(NoteRow)
                    .where(NoteRow.scene_id == scene_id)
                    .order_by(NoteRow.seq)
                ).all()
            )
            state = _to_state(row, note_rows)
            cue = domain.confirm_current_cue(state, cue_no)
            row.next_cue_index = state.next_cue_index
            session.commit()
            return state, cue
