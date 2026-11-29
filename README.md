# 广播剧联排场记口令 API

联排时演员会跳词，场记仍要把到点的音效口令按顺序交给音效师核对。
这个 FastAPI 服务负责：录入分场剧本、记下听清的台词、推算所有可能的
剧本位置、判断哪些口令已经"到点"，并保证一次只交付一条、按编号确认。

## 轮询提速的设计

`GET /scenes/{id}/cues/pending` 是音效师等口令时被反复调用的热路径。
它不再读取剧本 JSON 和全部听记，而是：

* 建场时把口令物化到 `cues` 表（`(scene_id, line_index, cue_no)` 索引）；
* 每次写操作在同一次事务里更新每场一行的 `scene_progress`：
  `frontier`（可能位置最小值）、`due_total`（已到点的最大口令编号）、
  `next_cue_index`、`cue_total`；
* 轮询用**一条** `LEFT JOIN` 语句同时取出口令和四个计数，响应里的所有
  字段都来自同一次查询的同一份已提交快照；
* 文件库的轮询走独立的只读连接（AUTOCOMMIT），不取写锁，也不等待正在
  匹配的听记或正在确认的口令提交；`WAL` 下写事务未提交时读到的仍是旧值；
* 进程启动后第一次轮询前，旧数据卷会自动补齐 `cues` 与 `scene_progress`，
  旧场次之后的每次轮询同样只走索引。

因此单次轮询的 SQLite 虚拟机指令数、扫描行数与剧本行数、历史听记数、
积压口令数都无关（实测短场 50 行与长场 5000 行同为 32 条指令、
p50 约 0.11 ms）。写操作仍串行执行，保证确认与听记互不覆盖。

## 启动

```bash
docker compose up --build
```

打开 <http://localhost:8000/docs> 即可在 Swagger UI 里逐项演示。

数据存放在 Docker 卷 `cue-data`（容器内 `/app/data/scene_cues.db`），
`docker compose down` 不会丢；要清空请加 `-v`。

本地不用 Docker 也可以：

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --reload
```

## 演示步骤（在 /docs 里按顺序点）

1. `POST /scenes` 用默认示例创建一场：四句台词、两条口令
   （"雨声渐强"挂第 2 句后，"雷声"挂第 4 句后），`max_skip = 1`。
2. `POST /scenes/{scene_id}/notes` 记 `林 / 灯还没灭。` → 可能位置 `[0]`，
   `pending_cue` 仍为 `null`。
3. 再记 `周 / 那就再等等。` → 口令 1 到点，`GET .../cues/pending` 返回它。
4. 不确认，继续记 `林 / 我听见脚步声了。` 和 `周 / 别回头。`
   → 两条口令都到点，但 pending 仍只给口令 1；`due_unconfirmed_count = 2`。
5. 用 `{"cue_no": 2}` 确认 → 409；用 `{"cue_no": 1}` 确认 → 成功后
   pending 立刻变成口令 2，跨过的口令按序补齐。
6. 记一句剧本里没有的台词 → 422，场次可能位置与口令游标都不变。

## 规则实现

* **口令编号**：按剧本行序自动编号（从 1 开始），也挂在具体行之后
  （`line_index`）。
* **听记衔接**：从"开场"（位置 `-1`）或上一笔的**所有**可能位置往后找
  能接上的行。角色名和原词（规范化空白与全半角后）都必须一致；相邻两笔
  之间漏听的句数（`j - i - 1`，开场为 `j`）不得超过 `max_skip`。
  重复台词会保留为多个可能位置。
* **到点**：所有可能位置都到达或越过口令所在行，即
  `min(possible_positions) >= cue.line_index`。
* **一次一条**：`GET /cues/pending` 只返回最早到点且未确认的一条；
  `POST /cues/confirm` 必须带当前编号，编号不符、未到点或已全部确认
  返回 409，状态不变。
* **等确认时继续记**：听记接口不要求先确认口令；期间跨过的口令会在
  之后按编号顺序逐条交付。
* **退回**：听记对不上任何可能位置返回 422，可能位置、听记列表和口令
  游标都不变。

## API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/scenes` | 录入一场：`title`、`max_skip`、`lines[{character,text,cue?}]` |
| GET | `/scenes` | 场次列表与进度摘要 |
| GET | `/scenes/{id}` | 详情：剧本、可能位置、听记、待确认口令 |
| DELETE | `/scenes/{id}` | 删除场次及其听记 |
| POST | `/scenes/{id}/notes` | 记一句听清的台词 |
| GET | `/scenes/{id}/cues` | 按剧本顺序列出全部口令 |
| GET | `/scenes/{id}/cues/pending` | 当前唯一可交付的口令 |
| POST | `/scenes/{id}/cues/confirm` | 凭 `cue_no` 确认当前口令 |
| GET | `/healthz` | 健康检查 |

## 测试

```bash
pip install -r requirements-dev.txt
pytest
```

真实服务走查（服务已启动时）：

```bash
python scripts/demo_walkthrough.py http://127.0.0.1:8000
```

轮询开销自测（长短场次 + 读写交错）：

```bash
PYTHONPATH=. python scripts/bench_pending.py
```
