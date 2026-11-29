"""轮询接口的实测开销：长短场次对比 + 读写交错。

用法：
    PYTHONPATH=. python3 scripts/bench_pending.py

不经过 HTTP，直接测 ``Store.get_pending_view``（与
``GET /scenes/{id}/cues/pending`` 走同一条查询），避免网络噪声。
"""

from __future__ import annotations

import statistics
import tempfile
import threading
import time
from pathlib import Path

from app import domain
from app.storage import Store, _PENDING_SQL


def _seed(path: Path, line_count: int, note_count: int) -> tuple[Store, str]:
    """建一场：每 5 行一条口令，听记推进到第 200 行，积压大量到点口令。"""

    store = Store(f"sqlite:///{path}")
    lines = [
        domain.ScriptLine(
            "甲", f"第{index}句", f"口令{index}" if index % 5 == 0 else None
        )
        for index in range(line_count)
    ]
    scene_id = store.create_scene(title="长场", max_skip=0, lines=lines).id

    listen_until = min(line_count, 200)
    for index in range(listen_until):
        store.add_note(scene_id, "甲", f"第{index}句")

    # 历史听记只影响 notes 表；直接补行，避免用 O(n^2) 的逐笔写入拖慢准备。
    remaining = max(0, note_count - listen_until)
    if remaining:
        with store.engine.begin() as connection:
            connection.exec_driver_sql(
                "INSERT INTO notes(scene_id, seq, character, text, "
                "matched_positions, recorded_at) "
                "SELECT ?, ?, '甲', '补录', '[0]', 't' FROM ("
                "  WITH RECURSIVE c(x) AS ("
                "    SELECT 1 UNION ALL SELECT x+1 FROM c WHERE x < ?"
                "  ) SELECT x FROM c"
                ")",
                (scene_id, listen_until + 1, remaining),
            )
    return store, scene_id


def _time_query(store: Store, scene_id: str, runs: int = 400) -> dict:
    samples: list[float] = []
    with store._read_engine.connect() as connection:
        for _ in range(runs):
            start = time.perf_counter()
            connection.execute(_PENDING_SQL, {"scene_id": scene_id}).first()
            samples.append((time.perf_counter() - start) * 1000)
    samples.sort()
    return {
        "p50_ms": statistics.median(samples),
        "p95_ms": samples[int(len(samples) * 0.95)],
        "max_ms": samples[-1],
    }


def _opcodes(store: Store, scene_id: str) -> int:
    """SQLite 虚拟机指令数：与数据量无关则说明查询计划未随规模变差。"""

    with store._read_engine.connect() as connection:
        dbapi = connection.connection.driver_connection
        count = [0]

        def progress() -> int:
            count[0] += 1
            return 0

        dbapi.set_progress_handler(progress, 1)
        try:
            connection.execute(_PENDING_SQL, {"scene_id": scene_id}).first()
        finally:
            dbapi.set_progress_handler(None, 0)
        return count[0]


def _write_interleaved_latency(store: Store, scene_id: str, runs: int = 50):
    """写事务保持未提交时轮询，测轮询是否被写阻塞。"""

    latencies: list[float] = []
    started = threading.Event()
    release = threading.Event()

    def hold_write() -> None:
        with store.engine.connect() as connection:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            connection.exec_driver_sql(
                "UPDATE scene_progress SET due_total = due_total WHERE scene_id = ?",
                (scene_id,),
            )
            started.set()
            release.wait(10)
            connection.rollback()

    writer = threading.Thread(target=hold_write)
    writer.start()
    started.wait(5)
    try:
        view = store.get_pending_view(scene_id)
        for _ in range(runs):
            start = time.perf_counter()
            store.get_pending_view(scene_id)
            latencies.append((time.perf_counter() - start) * 1000)
    finally:
        release.set()
        writer.join()
    latencies.sort()
    return view, {
        "p50_ms": statistics.median(latencies),
        "max_ms": latencies[-1],
    }


def main() -> int:
    tmp = Path(tempfile.mkdtemp())
    cases = [
        ("短场 50 行 / 2k 听记", 50, 2000),
        ("长场 5000 行 / 200k 听记", 5000, 200_000),
    ]
    stores: list[Store] = []
    print(f"{'场景':<24}{'口令总数':>10}{'积压':>8}{'SQLite指令':>12}"
          f"{'p50(ms)':>10}{'p95(ms)':>10}{'max(ms)':>10}")
    try:
        for index, (label, line_count, note_count) in enumerate(cases):
            store, scene_id = _seed(tmp / f"case{index}.db", line_count, note_count)
            stores.append(store)
            view = store.get_pending_view(scene_id)
            timing = _time_query(store, scene_id)
            print(
                f"{label:<24}{view.cue_total:>10}{view.due_unconfirmed_count:>8}"
                f"{_opcodes(store, scene_id):>12}"
                f"{timing['p50_ms']:>10.3f}{timing['p95_ms']:>10.3f}"
                f"{timing['max_ms']:>10.3f}"
            )

        store = stores[-1]
        scene = store.get_scene(
            store.list_scenes()[-1].id
        )
        assert scene is not None
        view, during = _write_interleaved_latency(store, scene.id)
        print()
        print(
            "写事务未提交时轮询（长场）："
            f"p50={during['p50_ms']:.3f}ms max={during['max_ms']:.3f}ms，"
            f"读到积压={view.due_unconfirmed_count}（旧值）"
        )
        return 0
    finally:
        for store in stores:
            store.engine.dispose()
            if store._read_engine is not None:
                store._read_engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
