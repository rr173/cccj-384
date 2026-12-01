# 镜面导向展签布置系统（Mirror-Sign Planner）

在整数格点房间中，为“镜面 + 有方向展签”的光路规则求解**覆盖全部人群规则的最优正式布局**，
并为该布局计算**每一步后都满足改造期引导/禁视要求的最短单格施工序列**；
提供本地 HTTP 服务、操作回执、追加式历史查询、现场封屏后的即时重算，以及附随的有限格点验证。

- 纯 Python 3.9+ 标准库实现，**无第三方依赖**。
- 全部 42 项内置有限格点断言 + 21 个 unittest（含真实 HTTP 端到端）通过。
- 自带一个手工推演的 8×6 样例 `examples/sample_museum.json`，最优解与光路均可逐格复核。

---

## 1. 快速开始

```bash
# 一键全量验证（内置断言 + unittest + HTTP 端到端演示）
bash scripts/run_checks.sh
# 或
make check

# 只跑内置有限格点验证
python3 cli.py selftest
make selftest

# 跑 unittest（核心算法 + 启动真实 HTTP 服务测试）
python3 -m unittest discover -s tests -v
make test

# 启动本地 HTTP 服务（默认 0.0.0.0:8080，可用 PORT 或 --port 覆盖）
./start.sh 8080
python3 server.py --port 8080
make serve PORT=8080

# 命令行求解一个输入文件
python3 cli.py solve examples/sample_museum.json --out /tmp/answer.json
python3 cli.py validate examples/sample_museum.json

# 端到端 HTTP 流程演示（进程内起服务并走完全部接口）
python3 scripts/demo_http.py
python3 scripts/demo_http.py --url http://127.0.0.1:8080
```

服务启动后：

- `GET http://127.0.0.1:8080/health` → `{"ok": true, ...}`
- `GET http://127.0.0.1:8080/api/docs` → 接口目录与操作类型
- `GET http://127.0.0.1:8080/api/example` → 内置样例输入

---

## 2. 输入格式（模拟输入 JSON）

顶层就是题目描述的模拟输入；也允许包一层 `{"input": {...}}` 或 `{"puzzle": {...}}`。
字段名做了大量别名兼容（见 `museum_signs/model.py`），下面是规范字段。

```json
{
  "name": "场景名",
  "grid": {"width": 8, "height": 6},          // 或 width/height、cols/rows、size:[w,h]、bounds
  "walls": [[6, 0], [1, 5]],                   // 墙：不可穿透，光线撞到即无签
  "occupied": [[3, 5]],                        // 被占格/障碍物：同样不可穿透
  "reflection_table": {                        // 反射表（权威数据，必须覆盖四个方向）
    "/": {"N": "E", "E": "N", "S": "W", "W": "S"},
    "\\": {"N": "W", "W": "N", "S": "E", "E": "S"}
  },
  "observers": [                               // 观察点；一个点可有多个指定观察方向
    {"id": "O1", "cell": [0, 2], "directions": ["E"]},
    {"id": "O3", "cell": [0, 0], "directions": ["E", "S"]}
  ],
  "mirror_slots": [[0, 1], [2, 2], [6, 3]],    // 镜件可安装格位
  "pieces": [                                  // 镜件台账（物理件，身份唯一、不能同时在两格）
    {"id": "m0", "orientations": ["/", "\\"], "pinned": true},
    {"id": "m1", "orientations": ["/", "\\"]}
  ],
  "labels": [                                  // 输入明确列出的全部签文本/位置/方向
    {"id": "L_ding", "text": "青铜鼎", "cell": [5, 0],
     "direction": "E", "substitute": false},
    {"id": "L_sub", "text": "替代展签·备用", "cell": [7, 4],
     "direction": "W", "substitute": true}     // 替代签：目标布局应尽量少用
  ],
  "current": {                                 // 当前占用格（改造前现状）
    "mirrors": [
      {"cell": [6, 3], "piece_id": "m0", "orientation": "\\", "pinned": true},
      {"cell": [2, 2], "piece_id": "m1", "orientation": "\\"}
    ],
    "labels": ["L_ding", "L_jia", "L_ad", "L_fun", "L_map"]
  },
  "groups": [                                  // 各人群的全量（末态）规则
    {"id": "family", "name": "亲子组", "observers": ["O1"],
     "must_see": ["青铜鼎"], "forbidden": ["广告屏"]},
    {"id": "visitor", "name": "散客组", "observers": ["O3"],
     "must_see": ["导览图"], "forbidden": []}
  ],
  "renovation_rules": [                         // 改造期每一步都要满足的规则；省略时等同全量 groups
    {"id": "family_during", "observers": ["O1"],
     "must_see": ["青铜鼎"], "forbidden": ["广告屏"]}
  ],
  "options": {"label_direction_mode": "arrival",
             "max_layout_solutions": 4000, "max_nodes": 3000000,
             "max_sequence_states": 200000, "time_budget_sec": 20}
}
```

要点：

- **坐标**：整数格点 `[x, y]`，`x` 向东、`y` 向南；方向令牌兼容 `N/E/S/W`、
  `north/right/down/left`、`0/1/2/3` 与 `上/右/下/左/北/东/南/西`。
  坐标也接受 `{"x":..,"y":..}`、`{"col":..,"row":..}`、`"x,y"`。
- **反射表**：`table[orientation][in_dir] = out_dir`；方向键同样可别名。
  朝向令牌默认不透明，仅 `/`、`\`（含 `slash/backslash/斜/反斜`）做别名归一。
  若未给 `pieces`，系统进入**方位槽模式**：每个格位独立选择“空 / 任一表中朝向”，
  镜件可互换、不做身份唯一性约束；给了 `pieces` 则进入**台账模式**：每个物理件
  至多位于一个格。
- **签的方向**：`label.direction` 表示“能读到该签的到达航向”。默认 `arrival` 语义：
  光线以该航向进入签格才读到文本；`options.label_direction_mode="facing"` 时改为
  签面朝观察者（到达航向为签方向的反方向）。无 `direction` 的签为全向可读。
  方向不匹配时签仍是**终点**（光线终止），但状态为 `unreadable`、不计可见文本。
- **规则作用域**：`group.observers` 限定观察点（缺省为全部），`group.directions`
  可进一步限定方向。一个点的多个方向取**并集命中**：任一 `must_see` 文本被任一
  作用域内光线读到即满足；任一 `forbidden` 文本被任一光线命中即整组失败
  （对应“多个方向命中，禁止项任一个命中就失败”）。
- 规则引用了签目录中不存在的文本时会给出 warning（该 `must_see` 永远不可达，
  求解自然判定无可行布局）；结构错误（越界、表不完整、重复 id、未知观察点等）
  返回 `400` 与错误码。

---

## 3. 光路模拟（确定性、可审计）

每条 `(观察点, 方向)` 光线逐格推进，进入一个格时按以下优先级判定：

1. 走出有限矩形 → `boundary`（无可见签）；
2. 格在 `walls` → `wall`；在 `occupied` → `occupied`（撞墙/被占格不能穿透）；
3. 该格有**活动签** → 有方向终点：方向匹配则 `visible` 并返回文本；否则 `unreadable`；
4. 该格有**镜件** → 按反射表改变航向，记录 `(格, 进入航向)`；
5. 普通空格 → 航向不变。

循环判定：状态键为 `(当前格, 进入该格的航向)`；重复进入同一格同一方向即
`loop`（确定性周期，无可见签）。每次追踪都返回完整 `path`（每格的航向、种类、
镜件朝向/出射方向、签文本与可读性），响应中的 `final_evaluation.rays[*].path`
可逐格复核。

---

## 4. 正式布局的选择（目标层级）

布局变量是每个决策格（镜位 ∪ 签位 ∪ 现状占用格）的陈设：空、某镜件+朝向、
或某个签。固定/钉死格（`pinned`）的状态在所有候选中保持不变；台账模式下
同一 `piece_id` 不得出现在两格。

候选布局按题目给定的字典序目标排序，取第一个**存在安全施工序列**的方案：

1. **替代签数最少**：末态活动签中 `substitute=true` 的签数量；
2. **改动当前占用格数最少**：与 `current` 相比，每个“当前已占用格”若陈设的
   身份或朝向不同（含拆除）计 1 格；当前为空而新安装的格不计入本项；
   方位槽模式只比较朝向；
3. **格与编号字典序**：按 `(x, y)` 数值排序格，每格的规范码为
   `(种类秩, 件/签编号字符串, 朝向字符串)`（空为 `(0,"","")`，镜 `(1,id,ori)`，
   签 `(2,id,dir)`），整个签名元组按 Python 字典序取最小。

搜索采用**目标分层 + 字典序 DFS**：按 `(替代签数 s, 改动格数 c)` 从小到大逐档
精确搜索，档内按格坐标顺序与选项规范码顺序做字典序 DFS，并用“剩余容量”
做精确档剪枝；因此找到的第一个可行叶就是该最优档的字典序最小布局。
节点/时间预算只用于在响应 `search_stats.truncated` 中如实标记，绝不返回
启发式近似答案。样例在约 0.02–0.14s 内完成。

> 选择正式布局时，只在“有安全序列”的方案里比较上述布局目标；
> 不能用一条经过坏状态的可达路径所对应的坏图替代正式布置。

---

## 5. 安全施工序列（单格操作）

操作均为**单格操作**，每步恰好一个：

| kind | 含义 | 关键字段 |
|---|---|---|
| `install_mirror` | 安装镜件 | `cell, piece_id?, orientation` |
| `remove_mirror` | 拆除镜件 | `cell`（可带 `piece_id` 校验） |
| `rotate_mirror` | 原地转向 | `cell, orientation`（新朝向） |
| `install_label` | 安装签 | `label_id`（格由签目录决定） |
| `remove_label` | 拆除签 | `cell` 或 `label_id` |

- **搬移 = 先拆后装**两步；物理件唯一性在每一步状态中强制；件不能同时在两格。
- **已钉死的件**（件台账 `pinned` 或现状 `pinned:true`，以及封屏追加的 `pin_cells`）
  禁止任何操作，接口返回 `PINNED_CELL_IMMUTABLE`（HTTP 409）。
- **临时件**：目录中的任意件都可在中途安装、随后拆除（最终状态必须精确等于目标）；
  BFS 自然会探索这类临时绕行。
- **每一步之后**的状态都用 `renovation_rules` 评估；任一改造期引导/禁视项不满足，
  该后继状态不会进入搜索，直接执行时返回 `STEP_VIOLATES_DURING_RULES`（409）
  且**不改变现状**。基线（开工前现状）本身允许不满足末态全量规则——它正是要
  改造的对象；规范约束的是“每一步之后”。响应仍会报告 `start_compliant`。
- 序列择优：在状态图上以 `(操作数, 操作编号序列)` 为键做 best-first 搜索。
  系统先把实例中所有可能的单格操作按 `(格 x, 格 y, 操作种类秩, 编号, 朝向)`
  排序并编号为稳定的 `OP-0001…`（零填充）；等长最短序列中取 OP 编号元组
  字典序最小者。每个返回步骤含 `step / op(op_id,code,…) / before / after /
  rule_check`。

---

## 6. 会话、回执、历史与封屏重算

`POST /api/sessions` 用输入创建有状态会话：立即求解并保存正式布局与推荐序列。
会话维护：

- 权威当前布局 `state_map`：**只有确认的单格操作能改变它**；
- 追加式事件流 `events`（`session_created / operation_confirmed /
  operation_rejected / layout_completed / seal / replan`）；
- 每份确认操作的**回执** `receipt`：`receipt_id (R-<会话尾>-<序号>)`、
  单调 `seq`、操作描述、前后陈设、该步规则校验、UTC 时间戳；
- 可选审计 JSONL：`runtime_data/history/<session_id>.jsonl`。

执行操作：

```bash
# 执行当前推荐序列的第 1 步（每次都可用 {"step":1} 推进最新推荐）
curl -s -X POST localhost:8080/api/sessions/$SID/operations \
  -H 'Content-Type: application/json' -d '{"step": 1}'

# 或显式单格操作
curl -s -X POST localhost:8080/api/sessions/$SID/operations \
  -H 'Content-Type: application/json' \
  -d '{"type":"rotate_mirror","cell":[2,2],"orientation":"/"}'
```

服务端会再次做完整合法性校验（含“上一步确认不保证下一步仍可走”的状态漂移
防护）与改造期规则校验；失败返回 409 并把拒绝尝试写入历史。成功后返回回执，
若尚未到目标则从**已确认的实时状态**重新计算到已承诺目标的最短安全续程。

**现场封屏** `POST /api/sessions/{sid}/seal` 立即变更事实并触发全量重算
（已确认操作与回执绝不撤销）：

```bash
curl -s -X POST localhost:8080/api/sessions/$SID/seal \
  -H 'Content-Type: application/json' \
  -d '{"reason":"现场封屏","seal_labels":["L_ad"],"block_cells":[[7,4]]}'
```

支持的补丁字段（可任意组合，也可直接给原始输入键）：

- `block_cells` / `seal_cells` / `add_walls` → 追加墙（不可穿透）；
- `add_occupied` / `add_blocked` → 追加被占格；
- `seal_slots` / `remove_slots` → 撤回镜位；
- `seal_labels` / `remove_labels` → 从签目录下架签；
- `pin_cells` → 把现场格上的件追加为钉死；
- `rules` / `groups` → 替换末态全量规则；
- `renovation_rules` / `during_rules` → 替换改造期规则；
- `reflection_table` → 合并/替换反射表；
- 其他原始输入键按深合并处理。

封屏后以“当前已确认布局”为新基线重新跑布局目标搜索与安全序列；
响应含 `seal_event` 与完整 `replan`。`POST /api/sessions/{sid}/replan`
可在不封屏时手动从实时状态全量重优化。

历史查询：

```bash
curl -s localhost:8080/api/sessions/$SID/history                 # 全部事件
curl -s 'localhost:8080/api/sessions/$SID/history?type=operation_confirmed&limit=10'
curl -s localhost:8080/api/sessions/$SID/receipts                # 仅确认回执
curl -s localhost:8080/api/sessions/$SID                         # 实时状态+当前计划
curl -s localhost:8080/api/sessions                               # 会话列表
```

---

## 7. 无状态求解接口

```bash
curl -s -X POST localhost:8080/api/solve \
  -H 'Content-Type: application/json' \
  --data @examples/sample_museum.json | python3 -m json.tool | less
```

成功响应关键字段：

- `selected_layout` / `objectives`：最优正式布局与其三级目标值；
- `safe_sequence`：`found, operation_count, sequence_key(OP 编号序列),
  operations[*]{step,op,before,after,rule_check}`；
- `final_evaluation`：全量规则下每条光线的状态/文本/完整路径与每组判定；
- `during_evaluation_at_target`：末态对改造期规则的满足情况；
- `candidates_checked`：按目标顺序尝试过的候选及其安全序列结论；
- `search_stats`：节点/叶/可行数/各目标档/截断标记/耗时；
- `validation_checks`、`warnings`、`normalized`（归一化后的规范输入）。

无可行布局时 HTTP 200 + `{"ok":false,"error":"NO_FEASIBLE_LAYOUT",...}`；
有可行布局但预算内无安全序列时 `NO_SAFE_SEQUENCE`；输入结构错误为 HTTP 400
及错误码（`BAD_CELL / OUT_OF_BOUNDS / NO_REFLECTION_TABLE /
INCOMPLETE_REFLECTION_TABLE / DUPLICATE_ID / UNKNOWN_OBSERVER ...`）。

其他接口：`POST /api/validate`（有限格点结构校验）、`POST /api/selftest`
（运行内置验证并返回报告）、`GET /api/example`、`GET /api/docs`、`GET /health`。
所有响应带 CORS 头，`OPTIONS` 预检放行。

---

## 8. 有限格点验证与测试结果

- `python3 cli.py selftest`：**42/42 断言通过**，覆盖
  - 直行命中、`/` 与 `\` 反射方向、边界/墙/被占格终止；
  - 四镜矩形环的 `(格,航向)` 重复环检测；
  - 有方向签的朝向匹配/反面不可读；方向别名；
  - 最小样例的最优布局与单步安装序列；
  - 内置 8×6 样例的三级目标、m1 转向、钉死 m0 不动、四条光线文本、
    会话执行→回执→封屏下架 L_ad→重算拆除→历史/回执全链路；
  - 搬移 = 拆除+安装两步及每步规则校验。
- `python3 -m unittest discover -s tests`：**21 个测试全部通过**，其中
  `tests/test_http.py` 在随机端口真实启动 HTTP 服务，覆盖 health/docs/example、
  validate 与 400、solve（含包装别名）、selftest、会话全流程、409 拒绝、
  封屏重算、回执/历史过滤、404 路由。
- `python3 scripts/demo_http.py`：打印完整 HTTP 工作流 transcript，全部检查 PASS。

内置样例的手算光路（y 向下，表为经典 `/`、`\`）：

| 观察点 | 方向 | 光路 | 读到文本 |
|---|---|---|---|
| O1 `(0,2)` | E | `(2,2) m1 需 /：E→N → (2,0) m2 /：N→E → (5,0) L_ding(向E)` | 青铜鼎 |
| O2 `(7,5)` | W | `(4,5) m3 \：W→N → (4,3) m5 /：N→E → (6,3) m0(钉死) \：E→S → (6,4) L_jia(向S)` | 甲骨文 |
| O3 `(0,0)` | S | `(0,1) m4 \：S→E → (7,1) L_map(向E)` | 导览图 |
| O3 `(0,0)` | E | 经 `(2,0) m2 /` 后 N 出界 | 无（符合预期） |

现状中 `m1` 在 `(2,2)` 被错置为 `\`，使 O1 南下撞到 `(2,3) L_ad(向S)` 读到
**广告屏**（亲子组禁项）；唯一最优改动是把 m1 原地转向 `/`（1 步），
不使用任何替代签、不触碰钉死件。封屏下架 `L_ad` 后，重算追加一步
`REMOVE_LABEL@2,3:L_ad`。

---

## 9. 代码结构

```
workspace/
├── server.py            # HTTP 服务入口（python3 server.py --port 8080）
├── app.py               # 同上别名
├── cli.py               # validate / solve / selftest / serve 命令行
├── start.sh             # 启动脚本（以 python3 -I 隔离模式运行）
├── Makefile / package.json
├── scripts/
│   ├── demo_http.py     # 端到端 HTTP 演示（可连已有服务）
│   └── run_checks.sh    # 一键全部验证
├── examples/
│   └── sample_museum.json
├── tests/
│   ├── test_core.py     # 引擎/优化/序列/会话 unittest
│   └── test_http.py     # 真实 HTTP 端到端 unittest
├── museum_signs/
│   ├── model.py         # 输入归一化、别名、有限格点校验、领域类型
│   ├── engine.py        # 确定性光线追踪 + 人群规则评估
│   ├── optimize.py      # 分层字典序精确布局搜索（惰性候选）
│   ├── sequence.py      # 单格操作目录编号 + 最短安全序列 BFS
│   ├── solver.py        # 布局选择与序列衔接的端到端编排
│   ├── session.py       # 会话、回执、历史、封屏/重算、操作校验
│   ├── api.py           # stdlib http.server REST 接口
│   └── selftest.py      # 内置有限格点验证场景
└── runtime_data/        # 运行期审计 JSONL（自动创建）与服务日志
```

## 10. 边界与默认假设

- 面向“有限格点”（样例 48 格；搜索带节点/时间预算并如实标记截断）。
- 仅使用 Python 标准库；Python ≥ 3.9（开发验证环境 3.11）。
- HTTP 为单进程 `ThreadingHTTPServer` + 内存会话（每会话另写 JSONL 审计）；
  重启进程后内存会话清空，但 `runtime_data/history/*.jsonl` 留有事件审计。
- 光路与规则语义在第 3 节给出了确定性定义；若评测输入采用不同的签朝向约定，
  可在输入 `options.label_direction_mode` 切换，或在 `engine.py` 单点调整。
