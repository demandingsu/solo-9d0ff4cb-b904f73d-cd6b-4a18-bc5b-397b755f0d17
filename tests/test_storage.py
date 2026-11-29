"""存储层并发与持久化测试。"""

from __future__ import annotations

import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from app import domain
from app.storage import Store, _PENDING_SQL


def seed(store: Store) -> str:
    scene = store.create_scene(
        title="并发场",
        max_skip=1,
        lines=[
            domain.ScriptLine("林", "灯还没灭。"),
            domain.ScriptLine("周", "那就再等等。", "雨声渐强"),
            domain.ScriptLine("林", "我听见脚步声了。"),
        ],
    )
    store.add_note(scene.id, "林", "灯还没灭。")
    store.add_note(scene.id, "周", "那就再等等。")
    return scene.id


def test_only_one_concurrent_confirmation_wins():
    store = Store("sqlite://")
    scene_id = seed(store)

    def attempt(_: int):
        try:
            store.confirm_cue(scene_id, 1)
            return True
        except domain.CueRejected:
            return False

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(attempt, range(8)))

    assert results.count(True) == 1
    state = store.get_scene(scene_id)
    assert state is not None
    assert state.next_cue_index == 1


def test_state_survives_engine_restart(tmp_path):
    db_path = tmp_path / "nested" / "scene.db"
    db_path.parent.mkdir(parents=True)
    url = f"sqlite:///{db_path}"

    first = Store(url)
    scene_id = seed(first)
    first.confirm_cue(scene_id, 1)
    first.engine.dispose()

    second = Store(url)
    state = second.get_scene(scene_id)
    assert state is not None
    assert state.next_cue_index == 1
    assert state.possible_positions == [1]
    assert [note.text for note in state.notes] == ["灯还没灭。", "那就再等等。"]


def test_delete_scene_removes_notes(tmp_path):
    db_path = tmp_path / "scene.db"
    store = Store(f"sqlite:///{db_path}")
    scene_id = seed(store)
    assert store.delete_scene(scene_id) is True
    assert store.get_scene(scene_id) is None
    assert store.delete_scene(scene_id) is False


# -- 轮询快路径 ---------------------------------------------------------


def pending_view(store: Store, scene_id: str):
    view = store.get_pending_view(scene_id)
    assert view is not None
    return view


def seed_two_cues(store: Store) -> str:
    """两句台词、两条口令，且已记到第一条口令所在行。"""

    scene = store.create_scene(
        title="两条口令",
        max_skip=0,
        lines=[
            domain.ScriptLine("甲", "一", "口令一"),
            domain.ScriptLine("甲", "二", "口令二"),
        ],
    )
    store.add_note(scene.id, "甲", "一")
    return scene.id


def test_pending_view_matches_domain_on_small_scene():
    store = Store("sqlite://")
    scene_id = seed(store)
    view = pending_view(store, scene_id)
    state = store.get_scene(scene_id)
    assert state is not None
    assert (view.cue.cue_no if view.cue else None) == (
        domain.pending_cue(state).cue_no
        if domain.pending_cue(state)
        else None
    )
    assert view.due_unconfirmed_count == domain.due_unconfirmed_count(state)
    assert view.confirmed_cue_count == len(domain.confirmed_cue_nos(state))
    assert view.cue_total == len(domain.build_cues(state.lines))


def test_due_count_updates_when_more_cues_cross_even_if_head_unchanged():
    store = Store("sqlite://")
    scene_id = seed_two_cues(store)
    before = pending_view(store, scene_id)
    assert before.cue.cue_no == 1
    assert before.due_unconfirmed_count == 1

    store.add_note(scene_id, "甲", "二")
    after = pending_view(store, scene_id)
    assert after.cue.cue_no == 1  # 队首没换
    assert after.due_unconfirmed_count == 2  # 积压数仍要更新

    store.confirm_cue(scene_id, 1)
    final = pending_view(store, scene_id)
    assert final.cue.cue_no == 2
    assert final.due_unconfirmed_count == 1


def test_confirmed_cue_advances_to_next_due_cue_in_order():
    store = Store("sqlite://")
    scene = store.create_scene(
        title="两条口令",
        max_skip=0,
        lines=[
            domain.ScriptLine("甲", "一", "口令一"),
            domain.ScriptLine("甲", "二", "口令二"),
        ],
    )
    store.add_note(scene.id, "甲", "一")
    store.add_note(scene.id, "甲", "二")
    view = pending_view(store, scene.id)
    assert (view.cue.cue_no, view.due_unconfirmed_count) == (1, 2)
    store.confirm_cue(scene.id, 1)
    view = pending_view(store, scene.id)
    assert (view.cue.cue_no, view.due_unconfirmed_count) == (2, 1)
    store.confirm_cue(scene.id, 2)
    view = pending_view(store, scene.id)
    assert view.cue is None
    assert view.due_unconfirmed_count == 0
    assert view.confirmed_cue_count == 2


def test_rejected_note_does_not_change_pending_view():
    store = Store("sqlite://")
    scene_id = seed(store)
    before = pending_view(store, scene_id)
    with pytest.raises(domain.NoteRejected):
        store.add_note(scene_id, "周", "根本没有这句。")
    after = pending_view(store, scene_id)
    assert after == before


def test_rejected_confirm_does_not_change_pending_view():
    store = Store("sqlite://")
    scene_id = seed_two_cues(store)
    before = pending_view(store, scene_id)
    with pytest.raises(domain.CueRejected):
        store.confirm_cue(scene_id, 2)  # 编号不符，未到点也不该动
    assert pending_view(store, scene_id) == before

    store.confirm_cue(scene_id, 1)
    store.add_note(scene_id, "甲", "二")
    store.confirm_cue(scene_id, 2)
    exhausted = pending_view(store, scene_id)
    with pytest.raises(domain.CueRejected):
        store.confirm_cue(scene_id, 2)  # 已全部确认
    assert pending_view(store, scene_id) == exhausted


def test_pending_view_unknown_scene_is_none():
    store = Store("sqlite://")
    assert store.get_pending_view("no-such-scene") is None


def test_pending_query_cost_is_independent_of_scene_size(tmp_path):
    """SQLite VM 指令数不随剧本行数/历史听记/积压口令增长。"""

    def sqlite_opcodes(store: Store, scene_id: str) -> int:
        with store._read_engine.connect() as connection:
            dbapi = connection.connection.driver_connection
            # 预热：首条语句可能附带 schema 解析等一次性工作。
            connection.execute(_PENDING_SQL, {"scene_id": scene_id}).first()
            count = [0]

            def progress() -> int:
                count[0] += 1
                return 0

            dbapi.set_progress_handler(progress, 1)
            try:
                connection.execute(
                    _PENDING_SQL, {"scene_id": scene_id}
                ).first()
            finally:
                dbapi.set_progress_handler(None, 0)
            return count[0]

    def make(line_count: int, path) -> tuple[Store, str]:
        store = Store(f"sqlite:///{path}")
        lines = [
            domain.ScriptLine(
                "甲",
                f"第{index}句",
                f"口令{index}" if index % 5 == 0 else None,
            )
            for index in range(line_count)
        ]
        scene_id = store.create_scene(
            title="长场", max_skip=0, lines=lines
        ).id
        # 只记到第 200 句，既有大量积压口令，又留下大量未到点口令/未听记行。
        for index in range(min(line_count, 200)):
            store.add_note(scene_id, "甲", f"第{index}句")
        return store, scene_id

    small_store, small_id = make(20, tmp_path / "small.db")
    large_store, large_id = make(4000, tmp_path / "large.db")
    try:
        small = pending_view(small_store, small_id)
        large = pending_view(large_store, large_id)
        assert small.cue.cue_no == large.cue.cue_no == 1
        assert large.due_unconfirmed_count == 40
        assert sqlite_opcodes(small_store, small_id) == sqlite_opcodes(
            large_store, large_id
        )
    finally:
        small_store.engine.dispose()
        small_store._read_engine.dispose()
        large_store.engine.dispose()
        large_store._read_engine.dispose()


def test_polling_does_not_wait_for_inflight_write(tmp_path):
    """写事务尚未提交时，轮询立即返回旧的已提交状态。"""

    store = Store(f"sqlite:///{tmp_path / 'poll.db'}")
    scene_id = seed_two_cues(store)
    before = pending_view(store, scene_id)

    started = threading.Event()
    release = threading.Event()

    def hold_write() -> None:
        with store.engine.connect() as connection:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            connection.exec_driver_sql(
                "UPDATE scene_progress SET due_total = 0 WHERE scene_id = ?",
                (scene_id,),
            )
            started.set()
            release.wait(10)
            connection.rollback()

    writer = threading.Thread(target=hold_write)
    writer.start()
    try:
        assert started.wait(5)
        start = time.perf_counter()
        during = pending_view(store, scene_id)
        elapsed = time.perf_counter() - start
    finally:
        release.set()
        writer.join()

    assert elapsed < 1.0
    assert during == before  # 未提交的写入不可见
    # 回滚后读数不变，且后续写入正常可见。
    assert pending_view(store, scene_id) == before
    store.add_note(scene_id, "甲", "二")
    after = pending_view(store, scene_id)
    assert after.cue.cue_no == 1
    assert after.due_unconfirmed_count == 2


def test_legacy_volume_backfills_projection_before_first_poll(tmp_path):
    """旧数据卷没有投影表时，启动即补齐，首次轮询也走索引读。"""

    db_path = tmp_path / "legacy.db"
    raw = sqlite3.connect(db_path)
    raw.executescript(
        """
        CREATE TABLE scenes (
            id VARCHAR(36) PRIMARY KEY, title VARCHAR(200), max_skip INTEGER,
            lines JSON, possible_positions JSON, next_cue_index INTEGER,
            created_at VARCHAR(40)
        );
        CREATE TABLE notes (
            id INTEGER PRIMARY KEY AUTOINCREMENT, scene_id VARCHAR(36),
            seq INTEGER, character VARCHAR(200), text VARCHAR(2000),
            matched_positions JSON, recorded_at VARCHAR(40)
        );
        """
    )
    raw.execute(
        "INSERT INTO scenes VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            "legacy-1",
            "旧场",
            1,
            '[{"character":"林","text":"灯还没灭。","cue":null},'
            '{"character":"周","text":"那就再等等。","cue":"雨声渐强"},'
            '{"character":"林","text":"我听见脚步声了。","cue":null},'
            '{"character":"周","text":"别回头。","cue":"雷声"}]',
            "[1]",
            0,
            "2026-01-01T00:00:00Z",
        ),
    )
    raw.execute(
        "INSERT INTO notes (scene_id, seq, character, text, "
        "matched_positions, recorded_at) VALUES (?, ?, ?, ?, ?, ?)",
        ("legacy-1", 1, "林", "灯还没灭。", "[0]", "t"),
    )
    raw.commit()
    raw.close()

    store = Store(f"sqlite:///{db_path}")
    try:
        view = pending_view(store, "legacy-1")
        assert view.cue.cue_no == 1
        assert view.cue.label == "雨声渐强"
        assert view.due_unconfirmed_count == 1
        assert view.cue_total == 2
        # 旧场次确认后照常推进。
        store.confirm_cue("legacy-1", 1)
        assert pending_view(store, "legacy-1").confirmed_cue_count == 1
    finally:
        store.engine.dispose()
        store._read_engine.dispose()
