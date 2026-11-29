"""对真实 uvicorn 服务跑一遍演示流程，验证 /docs 里要展示的行为。

用法：
    python scripts/demo_walkthrough.py http://127.0.0.1:8000
"""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request


def call(base: str, method: str, path: str, body: dict | None = None):
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(
        base + path,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"} if data else {},
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            raw = response.read()
            return response.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"null")


def show(label: str, value) -> None:
    print(f"{label}: {json.dumps(value, ensure_ascii=False)}")


def main(base: str) -> int:
    checks: list[tuple[str, bool]] = []

    def check(name: str, condition: bool) -> None:
        checks.append((name, condition))
        print(("PASS " if condition else "FAIL ") + name)

    status, health = call(base, "GET", "/healthz")
    check("healthz", status == 200 and health == {"status": "ok"})

    status, scene = call(
        base,
        "POST",
        "/scenes",
        {
            "title": "第三场 · 雨夜",
            "max_skip": 1,
            "lines": [
                {"character": "林", "text": "灯还没灭。"},
                {"character": "周", "text": "那就再等等。", "cue": "雨声渐强"},
                {"character": "林", "text": "我听见脚步声了。"},
                {"character": "周", "text": "别回头。", "cue": "雷声"},
            ],
        },
    )
    check("创建场次", status == 201)
    sid = scene["id"]
    show("口令", scene["cues"])

    def note(character: str, text: str):
        return call(
            base,
            "POST",
            f"/scenes/{sid}/notes",
            {"character": character, "text": text},
        )

    status, result = note("林", "灯还没灭。")
    check("记第一句", status == 201 and result["scene"]["possible_positions"] == [0])
    status, pending = call(base, "GET", f"/scenes/{sid}/cues/pending")
    check("此时无口令到点", pending["pending_cue"] is None)

    status, result = note("周", "那就再等等。")
    check("记到口令 1 所在行", status == 201)
    status, pending = call(base, "GET", f"/scenes/{sid}/cues/pending")
    show("待确认", pending)
    check("口令 1 到点", pending["pending_cue"]["cue_no"] == 1)

    status, result = note("周", "根本不存在的台词。")
    check("听记接不上退回 422", status == 422)
    status, after = call(base, "GET", f"/scenes/{sid}")
    check("退回后可能位置不变", after["possible_positions"] == [1])

    status, _ = note("林", "我听见脚步声了。")
    check("等待确认时仍可记台词", status == 201)
    status, _ = note("周", "别回头。")
    check("跨过口令 2", status == 201)
    status, pending = call(base, "GET", f"/scenes/{sid}/cues/pending")
    check(
        "仍只给最早未确认口令",
        pending["pending_cue"]["cue_no"] == 1
        and pending["due_unconfirmed_count"] == 2,
    )

    status, body = call(base, "POST", f"/scenes/{sid}/cues/confirm", {"cue_no": 2})
    check("错误编号被拒 409", status == 409)
    status, body = call(base, "POST", f"/scenes/{sid}/cues/confirm", {"cue_no": 1})
    check("确认口令 1", status == 200 and body["confirmed_cue"]["label"] == "雨声渐强")
    status, pending = call(base, "GET", f"/scenes/{sid}/cues/pending")
    check("随后给出跨过的口令 2", pending["pending_cue"]["cue_no"] == 2)
    status, body = call(base, "POST", f"/scenes/{sid}/cues/confirm", {"cue_no": 2})
    check("确认口令 2", status == 200 and body["confirmed_cue"]["label"] == "雷声")
    status, pending = call(base, "GET", f"/scenes/{sid}/cues/pending")
    check("全部确认完", pending["pending_cue"] is None)

    status, scenes = call(base, "GET", "/scenes")
    check("场次出现在列表中", status == 200 and any(s["id"] == sid for s in scenes))

    failed = [name for name, ok in checks if not ok]
    print()
    if failed:
        print(f"失败 {len(failed)} 项: {', '.join(failed)}")
        return 1
    print(f"全部 {len(checks)} 项通过；场次 {sid}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"))
