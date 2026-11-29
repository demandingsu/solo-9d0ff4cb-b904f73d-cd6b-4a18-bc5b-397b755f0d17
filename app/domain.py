"""联排听记与口令交付的纯状态机。

坐标约定
--------
* 台词行从 0 开始编号。
* 口令挂在某一行的后面（``line_index`` = 该行编号）。
* 位置 ``-1`` 表示"开场、还没有听到任何一句"。
* "可能位置" 是场记当前能听清的那句台词所有可能落入的行号。
  因为剧本里可能有重复台词，一次听记可能对应多行。
* 两次听记之间漏听的句数 = ``j - i - 1``；开场第一次听记
  相对位置 ``-1``，漏听句数 = ``j``。相邻两个位置都必须满足
  漏听上限，因此只接受 ``0 <= j - i - 1 <= max_skip`` 的候选行。
"""

from __future__ import annotations

import re
import unicodedata
from bisect import bisect_left
from dataclasses import dataclass, field
from typing import Sequence

_WHITESPACE = re.compile(r"\s+")


class SceneNotFound(LookupError):
    """场次不存在。"""


class NoteRejected(ValueError):
    """听记无法与任何可能位置衔接；调用方不得修改场次状态。"""

    def __init__(self, possible_positions: Sequence[int]) -> None:
        self.possible_positions = list(possible_positions)
        super().__init__("听记无法与当前任何可能位置衔接")


class CueRejected(ValueError):
    """口令不能按当前状态确认；调用方不得修改场次状态。"""

    def __init__(
        self,
        message: str,
        *,
        code: str = "cue_not_current",
        expected_cue_no: int | None = None,
    ) -> None:
        self.code = code
        self.expected_cue_no = expected_cue_no
        super().__init__(message)


def normalize_heard(value: str) -> str:
    """听记比对用的规范化：统一全半角、合并空白、去掉首尾空白。

    不做大小写折叠；"原词"按字面比对，只有排版差异被忽略。
    """

    return _WHITESPACE.sub(" ", unicodedata.normalize("NFKC", value).strip())


@dataclass(frozen=True)
class ScriptLine:
    """剧本中的一行台词及其后可选的音效口令。"""

    character: str
    text: str
    cue: str | None = None


@dataclass(frozen=True)
class Cue:
    """按剧本顺序自动编号的音效口令。"""

    cue_no: int
    line_index: int
    label: str


@dataclass(frozen=True)
class HeardNote:
    """场记的一次听记。"""

    seq: int
    character: str
    text: str
    matched_positions: tuple[int, ...]
    recorded_at: str


@dataclass
class SceneState:
    """一场联排的剧本与当前演算状态。

    ``next_cue_index`` 是下一个尚未确认的口令在口令列表中的下标。
    由于只允许按顺序确认，它同时等于已确认口令数。
    """

    id: str
    title: str
    max_skip: int
    lines: list[ScriptLine]
    created_at: str
    possible_positions: list[int] = field(default_factory=lambda: [-1])
    next_cue_index: int = 0
    notes: list[HeardNote] = field(default_factory=list)


def build_cues(lines: Sequence[ScriptLine]) -> list[Cue]:
    """按行序抽取口令并自动编号（1 起）。"""

    cues: list[Cue] = []
    for index, line in enumerate(lines):
        if line.cue is not None:
            cues.append(Cue(cue_no=len(cues) + 1, line_index=index, label=line.cue))
    return cues


def due_cues(scene: SceneState) -> list[Cue]:
    """所有"到点"的口令，按编号顺序。

    到点条件：**所有**可能位置都到达或越过口令所在行，即
    ``min(possible_positions) >= cue.line_index``。
    """

    if not scene.possible_positions:
        return []
    frontier = min(scene.possible_positions)
    return [cue for cue in build_cues(scene.lines) if cue.line_index <= frontier]


def pending_cue(scene: SceneState) -> Cue | None:
    """当前唯一允许交付核对的口令。

    只在最早一条未确认口令已经到点时返回它；否则返回 ``None``。
    """

    cues = build_cues(scene.lines)
    if scene.next_cue_index >= len(cues):
        return None
    candidate = cues[scene.next_cue_index]
    if min(scene.possible_positions) >= candidate.line_index:
        return candidate
    return None


def due_unconfirmed_count(scene: SceneState) -> int:
    """已到点但还没确认的口令数量（含当前待确认的一条）。"""

    cue_list = build_cues(scene.lines)
    if scene.next_cue_index >= len(cue_list):
        return 0
    frontier = min(scene.possible_positions)
    return sum(
        1
        for cue in cue_list[scene.next_cue_index :]
        if cue.line_index <= frontier
    )


def confirmed_cue_nos(scene: SceneState) -> list[int]:
    """已确认的口令编号列表（必然是从 1 开始的连续编号）。"""

    return [
        cue.cue_no for cue in build_cues(scene.lines)[: scene.next_cue_index]
    ]


def _matches_hypothesis(index: int, previous: Sequence[int], max_skip: int) -> bool:
    """候选行是否能从某个更早的可能位置按漏听上限接上。"""

    insertion = bisect_left(previous, index)
    if insertion == 0:
        return False
    nearest_earlier = previous[insertion - 1]
    return index - nearest_earlier - 1 <= max_skip


def match_heard_note(
    scene: SceneState, character: str, text: str
) -> list[int]:
    """找出本次听记所有可能的落点。

    角色名与原词（规范化后）都必须与剧本行一致；并且每一行都要能从
    上一轮某个可能位置向后接上，漏听句数不超过 ``max_skip``。
    返回按行号升序的列表，可能为空。
    """

    wanted_character = normalize_heard(character)
    wanted_text = normalize_heard(text)
    previous = sorted(scene.possible_positions)

    matches: list[int] = []
    for index, line in enumerate(scene.lines):
        if normalize_heard(line.character) != wanted_character:
            continue
        if normalize_heard(line.text) != wanted_text:
            continue
        if _matches_hypothesis(index, previous, scene.max_skip):
            matches.append(index)
    return matches


def apply_heard_note(
    scene: SceneState, character: str, text: str, recorded_at: str
) -> HeardNote:
    """接受一次听记；无任何可衔接落点时抛 :class:`NoteRejected` 且不改状态。"""

    matched = match_heard_note(scene, character, text)
    if not matched:
        raise NoteRejected(scene.possible_positions)

    scene.possible_positions = matched
    note = HeardNote(
        seq=len(scene.notes) + 1,
        character=character.strip(),
        text=text.strip(),
        matched_positions=tuple(matched),
        recorded_at=recorded_at,
    )
    scene.notes.append(note)
    return note


def confirm_current_cue(scene: SceneState, cue_no: int) -> Cue:
    """凭编号确认当前唯一待确认的口令。

    编号不匹配、口令尚未到点或已全部确认时抛 :class:`CueRejected`，
    不修改状态。成功后游标前移，下一次调用 :func:`pending_cue` 就可能是
    下一条（如果它也已到点，会立刻可交付）。
    """

    cue = pending_cue(scene)
    if cue is None:
        cue_list = build_cues(scene.lines)
        if scene.next_cue_index >= len(cue_list):
            raise CueRejected(
                "所有口令均已确认，没有待交付的口令",
                code="no_pending_cue",
            )
        waiting = cue_list[scene.next_cue_index]
        raise CueRejected(
            f"口令 {waiting.cue_no} 尚未到点，不能确认",
            code="cue_not_due",
            expected_cue_no=waiting.cue_no,
        )

    if cue_no != cue.cue_no:
        raise CueRejected(
            f"当前待确认口令编号为 {cue.cue_no}，不能用口令 {cue_no} 确认",
            expected_cue_no=cue.cue_no,
        )

    scene.next_cue_index += 1
    return cue
