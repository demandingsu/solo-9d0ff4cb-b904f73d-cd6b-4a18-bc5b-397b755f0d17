"""状态机语义测试：不经过 HTTP，直接验证衔接、到点和确认规则。"""

from __future__ import annotations

import pytest

from app import domain
from app.domain import (
    CueRejected,
    NoteRejected,
    SceneState,
    ScriptLine,
    apply_heard_note,
    build_cues,
    confirm_current_cue,
    due_unconfirmed_count,
    pending_cue,
)


def make_scene(max_skip: int = 1) -> SceneState:
    """四句台词、两条口令：

    0 林 灯还没灭。
    1 周 那就再等等。      cue 1 雨声渐强
    2 林 我听见脚步声了。
    3 周 别回头。          cue 2 雷声
    """

    return SceneState(
        id="scene-1",
        title="第三场 · 雨夜",
        max_skip=max_skip,
        lines=[
            ScriptLine("林", "灯还没灭。"),
            ScriptLine("周", "那就再等等。", "雨声渐强"),
            ScriptLine("林", "我听见脚步声了。"),
            ScriptLine("周", "别回头。", "雷声"),
        ],
        created_at="2026-01-01T00:00:00Z",
    )


def test_cues_are_numbered_in_script_order():
    cues = build_cues(make_scene().lines)
    assert [(c.cue_no, c.line_index, c.label) for c in cues] == [
        (1, 1, "雨声渐强"),
        (2, 3, "雷声"),
    ]


def test_first_note_limited_by_max_skip_from_opening():
    scene = make_scene(max_skip=1)
    assert domain.match_heard_note(scene, "林", "我听见脚步声了。") == []  # 行 2，漏 2 句
    assert domain.match_heard_note(scene, "周", "那就再等等。") == [1]


def test_gap_between_notes_limited_by_max_skip():
    scene = make_scene(max_skip=1)
    apply_heard_note(scene, "林", "灯还没灭。", "t")
    assert scene.possible_positions == [0]
    # 行 3 与 0 之间漏 2 句，越限
    assert domain.match_heard_note(scene, "周", "别回头。") == []
    # 行 2 之间漏 1 句，恰好允许
    assert domain.match_heard_note(scene, "林", "我听见脚步声了。") == [2]


def test_zero_max_skip_requires_consecutive_lines():
    scene = make_scene(max_skip=0)
    apply_heard_note(scene, "林", "灯还没灭。", "t")
    assert domain.match_heard_note(scene, "林", "我听见脚步声了。") == []
    assert domain.match_heard_note(scene, "周", "那就再等等。") == [1]


def test_duplicate_lines_keep_all_positions_and_need_all_past_cue():
    lines = [
        ScriptLine("甲", "再说一遍。"),
        ScriptLine("乙", "好。", "第一声"),
        ScriptLine("甲", "再说一遍。"),
    ]
    scene = SceneState(
        id="dup", title="重复", max_skip=2, lines=lines, created_at="t"
    )
    apply_heard_note(scene, "甲", "再说一遍。", "t")
    assert scene.possible_positions == [0, 2]
    # 最早就位在行 0，未越过口令所在行 1，口令未到点
    assert pending_cue(scene) is None
    assert due_unconfirmed_count(scene) == 0
    apply_heard_note(scene, "甲", "再说一遍。", "t")
    # 行 0 无法再从 0/2 接上（不会后退），行 2 可由 0 接上
    assert scene.possible_positions == [2]
    assert pending_cue(scene).cue_no == 1
    assert due_unconfirmed_count(scene) == 1


def test_cue_due_only_when_every_position_reaches_its_line():
    scene = SceneState(
        id="dup2",
        title="重复",
        max_skip=2,
        lines=[
            ScriptLine("甲", "开场。"),
            ScriptLine("乙", "嗯。", "口令一"),
            ScriptLine("甲", "收尾。"),
        ],
        created_at="t",
    )
    apply_heard_note(scene, "乙", "嗯。", "t")
    assert scene.possible_positions == [1]
    assert pending_cue(scene).cue_no == 1
    # 新听记把可能位置压到行 0 是不可能的（不许后退），构造场景验证取最小值
    scene.possible_positions = [0, 1]
    assert pending_cue(scene) is None
    scene.possible_positions = [1, 2]
    assert pending_cue(scene).cue_no == 1


def test_only_earliest_due_cue_is_offered_and_confirm_advances_in_order():
    scene = make_scene(max_skip=1)
    apply_heard_note(scene, "林", "灯还没灭。", "t")
    apply_heard_note(scene, "周", "那就再等等。", "t")
    assert pending_cue(scene).cue_no == 1
    assert due_unconfirmed_count(scene) == 1

    apply_heard_note(scene, "林", "我听见脚步声了。", "t")
    apply_heard_note(scene, "周", "别回头。", "t")
    # 两条都到点，但一次只给一条
    assert pending_cue(scene).cue_no == 1
    assert due_unconfirmed_count(scene) == 2

    with pytest.raises(CueRejected) as wrong:
        confirm_current_cue(scene, 2)
    assert wrong.value.code == "cue_not_current"
    assert wrong.value.expected_cue_no == 1

    assert confirm_current_cue(scene, 1).cue_no == 1
    assert pending_cue(scene).cue_no == 2
    assert confirm_current_cue(scene, 2).cue_no == 2
    assert pending_cue(scene) is None
    with pytest.raises(CueRejected) as exhausted:
        confirm_current_cue(scene, 3)
    assert exhausted.value.code == "no_pending_cue"


def test_confirming_cue_not_yet_due_is_rejected_without_advancing():
    scene = make_scene(max_skip=1)
    apply_heard_note(scene, "林", "灯还没灭。", "t")
    with pytest.raises(CueRejected) as exc:
        confirm_current_cue(scene, 1)
    assert exc.value.code == "cue_not_due"
    assert scene.next_cue_index == 0


def test_rejected_note_rolls_back_positions_and_cue_cursor():
    scene = make_scene(max_skip=1)
    apply_heard_note(scene, "林", "灯还没灭。", "t")
    apply_heard_note(scene, "周", "那就再等等。", "t")
    before_positions = list(scene.possible_positions)
    before_notes = len(scene.notes)
    before_cursor = scene.next_cue_index

    with pytest.raises(NoteRejected) as exc:
        apply_heard_note(scene, "周", "根本没有这句。", "t")
    assert exc.value.possible_positions == [1]
    assert scene.possible_positions == before_positions
    assert len(scene.notes) == before_notes
    assert scene.next_cue_index == before_cursor


def test_notes_can_cross_cues_while_waiting_and_are_backfilled_in_order():
    scene = make_scene(max_skip=1)
    apply_heard_note(scene, "林", "灯还没灭。", "t")
    apply_heard_note(scene, "周", "那就再等等。", "t")
    assert pending_cue(scene).cue_no == 1  # 正在等确认
    # 不确认，继续记到结尾
    apply_heard_note(scene, "林", "我听见脚步声了。", "t")
    apply_heard_note(scene, "周", "别回头。", "t")
    assert due_unconfirmed_count(scene) == 2
    # 先补 1，再给 2
    assert confirm_current_cue(scene, 1).label == "雨声渐强"
    assert pending_cue(scene).cue_no == 2
    assert confirm_current_cue(scene, 2).label == "雷声"


def test_normalization_ignores_spacing_and_fullwidth():
    scene = make_scene(max_skip=1)
    apply_heard_note(scene, " 林 ", " 灯还没灭。 ", "t")
    assert scene.possible_positions == [0]
    assert domain.match_heard_note(scene, "周", "那就再等等。") == [1]


def test_cue_on_first_line_is_due_after_first_matching_note():
    scene = SceneState(
        id="front",
        title="开场即口令",
        max_skip=0,
        lines=[ScriptLine("旁白", "雨夜。", "开场雷"), ScriptLine("林", "谁？")],
        created_at="t",
    )
    apply_heard_note(scene, "旁白", "雨夜。", "t")
    assert pending_cue(scene).cue_no == 1
    assert pending_cue(scene).line_index == 0


def test_no_matching_position_for_unrelated_character():
    scene = make_scene(max_skip=5)
    with pytest.raises(NoteRejected):
        apply_heard_note(scene, "路人", "灯还没灭。", "t")
