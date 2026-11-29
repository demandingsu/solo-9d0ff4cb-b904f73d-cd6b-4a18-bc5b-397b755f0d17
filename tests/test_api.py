"""HTTP 端到端测试：覆盖 /docs 演示所用的完整流程。"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import create_app

SCRIPT = {
    "title": "第三场 · 雨夜",
    "max_skip": 1,
    "lines": [
        {"character": "林", "text": "灯还没灭。"},
        {"character": "周", "text": "那就再等等。", "cue": "雨声渐强"},
        {"character": "林", "text": "我听见脚步声了。"},
        {"character": "周", "text": "别回头。", "cue": "雷声"},
    ],
}


@pytest.fixture()
def client():
    app = create_app("sqlite://")
    with TestClient(app) as test_client:
        yield test_client


def make_scene(client, **overrides) -> dict:
    payload = {**SCRIPT, **overrides}
    response = client.post("/scenes", json=payload)
    assert response.status_code == 201, response.text
    return response.json()


def note(client, scene_id: str, character: str, text: str):
    return client.post(
        f"/scenes/{scene_id}/notes",
        json={"character": character, "text": text},
    )


def confirm(client, scene_id: str, cue_no: int):
    return client.post(
        f"/scenes/{scene_id}/cues/confirm", json={"cue_no": cue_no}
    )


def pending(client, scene_id: str) -> dict:
    response = client.get(f"/scenes/{scene_id}/cues/pending")
    assert response.status_code == 200, response.text
    return response.json()


def test_create_scene_numbers_cues_and_exposes_docs(client):
    scene = make_scene(client)
    assert [cue["cue_no"] for cue in scene["cues"]] == [1, 2]
    assert [cue["line_index"] for cue in scene["cues"]] == [1, 3]
    assert scene["possible_positions"] == [-1]
    assert scene["pending_cue"] is None
    assert scene["confirmed_cue_nos"] == []
    # 文档可访问
    assert client.get("/docs").status_code == 200
    assert client.get("/openapi.json").status_code == 200


def test_create_scene_validation():
    app = create_app("sqlite://")
    with TestClient(app) as client:
        bad = client.post(
            "/scenes",
            json={
                "title": "空场",
                "max_skip": -1,
                "lines": [{"character": "林", "text": "灯。"}],
            },
        )
        assert bad.status_code == 422
        no_lines = client.post(
            "/scenes", json={"title": "无行", "max_skip": 0, "lines": []}
        )
        assert no_lines.status_code == 422
        blank = client.post(
            "/scenes",
            json={
                "title": "空词",
                "max_skip": 0,
                "lines": [{"character": "林", "text": "   "}],
            },
        )
        assert blank.status_code == 422


def test_full_flow_confirm_then_crossed_cues_are_backfilled(client):
    scene = make_scene(client)
    sid = scene["id"]

    # 记录到口令 1 之前的口令行
    first = note(client, sid, "林", "灯还没灭。")
    assert first.status_code == 201, first.text
    assert first.json()["scene"]["possible_positions"] == [0]
    assert pending(client, sid)["pending_cue"] is None

    second = note(client, sid, "周", "那就再等等。")
    assert second.status_code == 201
    # 行 1 已到点，但未跨过行 1 之后的全部位置？可能位置 [1]，行 1 已到达
    assert pending(client, sid)["pending_cue"]["cue_no"] == 1
    assert pending(client, sid)["due_unconfirmed_count"] == 1

    # 等确认期间继续往后记，跨过第二条口令
    assert note(client, sid, "林", "我听见脚步声了。").status_code == 201
    fourth = note(client, sid, "周", "别回头。")
    assert fourth.status_code == 201
    state = pending(client, sid)
    assert state["pending_cue"]["cue_no"] == 1  # 仍然只给最早一条
    assert state["due_unconfirmed_count"] == 2

    # 用错误编号确认被拒
    wrong = confirm(client, sid, 2)
    assert wrong.status_code == 409
    assert wrong.json()["detail"]["expected_cue_no"] == 1

    # 按序补齐
    ok1 = confirm(client, sid, 1)
    assert ok1.status_code == 200, ok1.text
    assert ok1.json()["confirmed_cue"]["label"] == "雨声渐强"
    assert ok1.json()["scene"]["confirmed_cue_nos"] == [1]
    assert pending(client, sid)["pending_cue"]["cue_no"] == 2

    ok2 = confirm(client, sid, 2)
    assert ok2.status_code == 200
    assert ok2.json()["confirmed_cue"]["label"] == "雷声"
    assert pending(client, sid)["pending_cue"] is None
    assert confirm(client, sid, 2).status_code == 409


def test_note_that_does_not_connect_returns_422_and_changes_nothing(client):
    scene = make_scene(client)
    sid = scene["id"]
    note(client, sid, "林", "灯还没灭。")
    note(client, sid, "周", "那就再等等。")
    before = client.get(f"/scenes/{sid}").json()

    rejected = note(client, sid, "周", "根本不存在的台词。")
    assert rejected.status_code == 422
    body = rejected.json()["detail"]
    assert body["error"] == "note_not_connectable"
    assert body["possible_positions"] == [1]

    after = client.get(f"/scenes/{sid}").json()
    assert after["possible_positions"] == before["possible_positions"]
    assert after["notes"] == before["notes"]
    assert after["confirmed_cue_nos"] == before["confirmed_cue_nos"]
    assert after["pending_cue"] == before["pending_cue"]

    # 口令照旧可以确认
    assert confirm(client, sid, 1).status_code == 200


def test_note_beyond_max_skip_rejected(client):
    scene = make_scene(client, max_skip=1)
    sid = scene["id"]
    note(client, sid, "林", "灯还没灭。")
    # 行 3 与行 0 之间漏 2 句
    assert note(client, sid, "周", "别回头。").status_code == 422


def test_zero_skip_ignores_skipped_lines(client):
    scene = make_scene(client, max_skip=0)
    sid = scene["id"]
    assert note(client, sid, "林", "灯还没灭。").status_code == 201
    assert note(client, sid, "林", "我听见脚步声了。").status_code == 422
    assert note(client, sid, "周", "那就再等等。").status_code == 201
    assert pending(client, sid)["pending_cue"]["cue_no"] == 1


def test_duplicate_lines_need_all_positions_past_cue(client):
    payload = {
        "title": "重复",
        "max_skip": 2,
        "lines": [
            {"character": "甲", "text": "再说一遍。"},
            {"character": "乙", "text": "好。", "cue": "第一声"},
            {"character": "甲", "text": "再说一遍。"},
        ],
    }
    scene = make_scene(client, **payload)
    sid = scene["id"]
    state = note(client, sid, "甲", "再说一遍。")
    assert state.status_code == 201
    # 两个可能位置，最早还没越过行 1
    assert state.json()["scene"]["possible_positions"] == [0, 2]
    assert pending(client, sid)["pending_cue"] is None

    state = note(client, sid, "甲", "再说一遍。")
    assert state.status_code == 201
    assert state.json()["scene"]["possible_positions"] == [2]
    assert pending(client, sid)["pending_cue"]["cue_no"] == 1


def test_blank_cue_is_treated_as_no_cue(client):
    scene = make_scene(
        client,
        title="空口令",
        max_skip=0,
        lines=[
            {"character": "林", "text": "甲。", "cue": "   "},
            {"character": "林", "text": "乙。", "cue": "真口令"},
        ],
    )
    assert [cue["label"] for cue in scene["cues"]] == ["真口令"]
    assert scene["cues"][0]["line_index"] == 1


def test_404s(client):
    missing = "11111111-1111-1111-1111-111111111111"
    assert client.get(f"/scenes/{missing}").status_code == 404
    assert note(client, missing, "林", "灯还没灭。").status_code == 404
    assert client.get(f"/scenes/{missing}/cues/pending").status_code == 404
    assert confirm(client, missing, 1).status_code == 404
    assert client.get(f"/scenes/{missing}/cues").status_code == 404
    assert client.delete(f"/scenes/{missing}").status_code == 404
