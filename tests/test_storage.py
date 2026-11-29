"""存储层并发与持久化测试。"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

from app import domain
from app.storage import Store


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
