"""SQLite 持久化层。

* ``scenes`` 保存剧本、当前可能位置和口令游标。
* ``notes`` 保存全部听记，便于复盘。
* ``cues`` 把剧本里的口令按场次展开成行，并建立
  ``(scene_id, line_index, cue_no)`` 索引。
* ``scene_progress`` 每场一行，缓存轮询所需的派生量：
  ``frontier``（可能位置最小值）、``due_total``（已到点的最大口令编号）、
  ``next_cue_index`` 和 ``cue_total``。

轮询 ``GET .../cues/pending`` 只读 ``scene_progress`` 和 ``cues``，不碰
剧本 JSON 和听记表，单条 SQL 即可算出响应里的口令与全部计数，因此响应
耗时与剧本行数、历史听记数、积压口令数都无关（只随索引深度对数增长）。

写操作仍在进程内互斥锁下串行完成；文件 SQLite 打开 WAL，轮询使用独立的
只读连接，不取这把锁，也不会等待正在匹配的听记或正在确认的口令提交。
内存 SQLite 只有一条共享连接，轮询只能与写互斥（仅供测试）。
"""

from __future__ import annotations

import threading
from bisect import bisect_right
from dataclasses import dataclass
from datetime import datetime, timezone
from uuid import uuid4

from sqlalchemy import (
    JSON,
    ForeignKey,
    Index,
    Integer,
    String,
    create_engine,
    delete,
    event,
    select,
    text,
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
    cursor.execute("PRAGMA busy_timeout=30000")
    cursor.close()


def _apply_sqlite_read_pragmas(dbapi_connection, _record) -> None:  # noqa: ANN001
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA busy_timeout=30000")
    cursor.execute("PRAGMA query_only=ON")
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


class CueRow(Base):
    """剧本口令的物化视图：每场按编号一行，供轮询按索引直接取。"""

    __tablename__ = "cues"
    __table_args__ = (
        # 覆盖 (scene_id, line_index) 的查找，并顺带带出 cue_no：
        # 求"最后一个到点口令"和"当前口令是否到点"都只走索引。
        Index("ix_cues_scene_line", "scene_id", "line_index", "cue_no"),
    )

    scene_id: Mapped[str] = mapped_column(
        ForeignKey("scenes.id"), primary_key=True
    )
    cue_no: Mapped[int] = mapped_column(Integer, primary_key=True)
    line_index: Mapped[int] = mapped_column(Integer)
    label: Mapped[str] = mapped_column(String(200))


class SceneProgressRow(Base):
    """每场一行的进度投影，轮询的派生量全部在这里。"""

    __tablename__ = "scene_progress"

    scene_id: Mapped[str] = mapped_column(
        ForeignKey("scenes.id"), primary_key=True
    )
    cue_total: Mapped[int] = mapped_column(Integer)
    frontier: Mapped[int] = mapped_column(Integer)
    due_total: Mapped[int] = mapped_column(Integer)
    next_cue_index: Mapped[int] = mapped_column(Integer)


@dataclass(frozen=True)
class PendingView:
    """轮询响应的最小快照，一次 SQL 查询内取齐。"""

    cue: Cue | None
    due_unconfirmed_count: int
    confirmed_cue_count: int
    cue_total: int


# 一条语句同时取出进度和"下一条口令"（LEFT JOIN 保证即使没有口令也有行）。
_PENDING_SQL = text(
    """
    SELECT p.cue_total        AS cue_total,
           p.due_total        AS due_total,
           p.next_cue_index   AS next_cue_index,
           p.frontier         AS frontier,
           c.cue_no           AS cue_no,
           c.line_index       AS line_index,
           c.label            AS label
      FROM scene_progress AS p
      LEFT JOIN cues AS c
             ON c.scene_id = p.scene_id
            AND c.cue_no = p.next_cue_index + 1
     WHERE p.scene_id = :scene_id
    """
)


def _cue_tuples(lines_payload: list[dict]) -> list[tuple[int, int, str]]:
    """从持久化的剧本 JSON 展开 ``(cue_no, line_index, label)``。"""

    result: list[tuple[int, int, str]] = []
    for line_index, item in enumerate(lines_payload):
        label = item.get("cue")
        if label is not None:
            result.append((len(result) + 1, line_index, label))
    return result


def _due_total(cues: list[tuple[int, int, str]], frontier: int) -> int:
    """行号不超过 ``frontier`` 的最后一条口令编号（口令按行号递增）。"""

    if not cues:
        return 0
    line_indices = [item[1] for item in cues]
    position = bisect_right(line_indices, frontier)
    return cues[position - 1][0] if position else 0


def _frontier(possible_positions: list[int]) -> int:
    return min(possible_positions) if possible_positions else -1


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

        # 独立的只读引擎：连接固定 AUTOCOMMIT，每次 SELECT 都看最新已提交
        # 快照，既不取写锁，也不会挂着读事务阻塞后续写入。
        self._read_engine = None
        if is_file_sqlite:
            self._read_engine = create_engine(
                url,
                connect_args=connect_args,
                isolation_level="AUTOCOMMIT",
                future=True,
            )
            event.listen(
                self._read_engine, "connect", _apply_sqlite_read_pragmas
            )

        Base.metadata.create_all(self.engine)
        self._migrate_missing_progress()

    # -- 迁移 ---------------------------------------------------------
    def _materialize_progress(
        self, session, scene: SceneRow
    ) -> SceneProgressRow:
        """为一场（通常是旧版本留下的）补齐 ``cues`` 与进度行。"""

        cues = _cue_tuples(scene.lines)
        session.execute(delete(CueRow).where(CueRow.scene_id == scene.id))
        for cue_no, line_index, label in cues:
            session.add(
                CueRow(
                    scene_id=scene.id,
                    cue_no=cue_no,
                    line_index=line_index,
                    label=label,
                )
            )
        progress = SceneProgressRow(
            scene_id=scene.id,
            cue_total=len(cues),
            frontier=_frontier(scene.possible_positions),
            due_total=_due_total(cues, _frontier(scene.possible_positions)),
            next_cue_index=scene.next_cue_index,
        )
        session.add(progress)
        return progress

    def _migrate_missing_progress(self) -> None:
        """启动时给旧数据卷里的场次补投影，使旧场次首次查询同样是索引读。"""

        last_id = ""
        while True:
            with self._lock, self._sessions() as session:
                rows = list(
                    session.scalars(
                        select(SceneRow)
                        .outerjoin(
                            SceneProgressRow,
                            SceneProgressRow.scene_id == SceneRow.id,
                        )
                        .where(
                            SceneProgressRow.scene_id.is_(None),
                            SceneRow.id > last_id,
                        )
                        .order_by(SceneRow.id)
                        .limit(100)
                    ).all()
                )
                if not rows:
                    return
                for scene in rows:
                    self._materialize_progress(session, scene)
                session.commit()
                last_id = rows[-1].id

    def _progress_for(self, session, scene: SceneRow) -> SceneProgressRow:
        """取进度行；遇到未迁移的场次就地补齐。"""

        progress = session.get(SceneProgressRow, scene.id)
        if progress is not None:
            return progress
        progress = self._materialize_progress(session, scene)
        session.flush()
        return progress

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
        cues = _cue_tuples(row.lines)
        with self._lock, self._sessions() as session:
            session.add(row)
            session.flush()
            session.add_all(
                CueRow(
                    scene_id=state.id,
                    cue_no=cue_no,
                    line_index=line_index,
                    label=label,
                )
                for cue_no, line_index, label in cues
            )
            session.add(
                SceneProgressRow(
                    scene_id=state.id,
                    cue_total=len(cues),
                    frontier=-1,
                    due_total=0,
                    next_cue_index=0,
                )
            )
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
            session.execute(delete(CueRow).where(CueRow.scene_id == scene_id))
            session.execute(
                delete(SceneProgressRow).where(
                    SceneProgressRow.scene_id == scene_id
                )
            )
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
            progress = self._progress_for(session, row)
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
            # 队首未换也要更新积压数：新听记可能让更多口令越过到点线。
            frontier = _frontier(state.possible_positions)
            due_total = session.execute(
                select(CueRow.cue_no)
                .where(
                    CueRow.scene_id == scene_id,
                    CueRow.line_index <= frontier,
                )
                .order_by(CueRow.line_index.desc(), CueRow.cue_no.desc())
                .limit(1)
            ).scalar()
            progress.frontier = frontier
            progress.due_total = due_total or 0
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
            progress = self._progress_for(session, row)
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
            progress.next_cue_index = state.next_cue_index
            session.commit()
            return state, cue

    # -- 轮询 ---------------------------------------------------------
    def get_pending_view(self, scene_id: str) -> PendingView | None:
        """一次索引查询取出待确认口令与全部计数。

        文件库走独立只读连接，不取写锁：即使有听记正在匹配或口令正在
        确认，也会立即返回最近一次已提交的状态。场次不存在返回 ``None``。
        """

        row = self._fetch_pending_row(scene_id)
        if row is None:
            # 旧场次尚未迁移：补齐后重试一次（启动时通常已经迁移完）。
            with self._lock, self._sessions() as session:
                scene = session.get(SceneRow, scene_id)
                if scene is None:
                    return None
                if session.get(SceneProgressRow, scene_id) is None:
                    self._materialize_progress(session, scene)
                    session.commit()
            row = self._fetch_pending_row(scene_id)
            if row is None:
                return None

        cue_total = int(row.cue_total)
        # 防御性夹取：任何历史脏数据都不能让计数与口令总数互相矛盾。
        next_index = min(max(int(row.next_cue_index), 0), cue_total)
        due_total = min(max(int(row.due_total), 0), cue_total)
        due_unconfirmed = max(0, due_total - next_index)
        due_unconfirmed = min(due_unconfirmed, cue_total - next_index)

        cue: Cue | None = None
        if (
            row.cue_no is not None
            and next_index < cue_total
            and row.line_index <= row.frontier
        ):
            cue = Cue(
                cue_no=int(row.cue_no),
                line_index=int(row.line_index),
                label=row.label,
            )

        return PendingView(
            cue=cue,
            due_unconfirmed_count=due_unconfirmed,
            confirmed_cue_count=next_index,
            cue_total=cue_total,
        )

    def _fetch_pending_row(self, scene_id: str):
        if self._read_engine is not None:
            # 文件库：独立只读连接 + AUTOCOMMIT，不取锁、不等待写事务。
            with self._read_engine.connect() as connection:
                return connection.execute(
                    _PENDING_SQL, {"scene_id": scene_id}
                ).first()
        # 内存库只有一条共享连接，只能与写互斥。
        with self._lock, self.engine.connect() as connection:
            return connection.execute(
                _PENDING_SQL, {"scene_id": scene_id}
            ).first()
