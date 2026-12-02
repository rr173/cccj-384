# 镜面导向展签布置系统（Mirror-Sign Planner）

在整数格点房间中，为“镜面 + 有方向展签”的光路规则求解**覆盖全部人群规则的最优正式布局**，
并为该布局计算**每一步后都满足改造期引导/禁视要求的最短单格施工序列**；
提供本地 HTTP 服务、操作回执、追加式历史查询、现场封屏后的即时重算，以及附随的有限格点验证。

在上述施工会话能力之上，本版本新增**多展厅共享库房可移动镜件借用**：
运营登记库房实体镜件与受管展厅的既有施工会话，展厅提交带区间与有序需求的预约单，
系统按受理顺序与字典序做精确配齐/换件/待补判定，用不可回退整数时钟办理领还，
并把借用状态、受管会话占位与回执持久化，重启后可查询、可继续。

- 纯 Python 3.9+ 标准库实现，**无第三方依赖**。
- 全部 42 项内置有限格点断言 + 36 个 unittest（含真实 HTTP 端到端与借用并发/重启）通过；
  另有 `scripts/verify_borrowing.py` 的 76 项借用全规则 transcript 检查通过。
- 自带一个手工推演的 8×6 样例 `examples/sample_museum.json`，最优解与光路均可逐格复核；
  另附借用流程最小展厅 `examples/borrowing_hall.json`。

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

# 共享镜件借用：76 项全规则可复跑验证（注册→预约→时钟→领还→门禁→
# 逾期待补→并发竞争→真实快照重启），默认使用临时数据目录
python3 scripts/verify_borrowing.py
make borrow-verify
python3 -m unittest tests.test_borrowing -v   # 借用专项 15 个测试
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

## 8. 共享库房镜件借用（多展厅预约 / 整数时钟 / 领还 / 幂等 / 重启恢复）

在既有“单格施工会话”之上新增一个共享库房借用子系统（实现：`museum_signs/borrowing.py`，
HTTP 路由在 `museum_signs/api.py`）。它不改变原有光路求解、单格操作与改造期可见性校验，
只在“库房实体镜件 ↔ 受管展厅会话”之间增加预约、承诺、领还与门禁。

### 8.1 角色与不变量

- **库房实体镜件（piece asset）**：运营用实体编号登记（如 `K1`），登记后全部在库；
  编号是全局共享命名空间，可被多个展厅的声明集合引用。
- **受管展厅（managed hall）**：一个展厅对应一个**已存在的施工会话** `S-...`
  （先 `POST /api/sessions` 用任意展厅 puzzle 创建）。纳管时提交该会话**可使用的库房镜件编号集合**；
  纳管瞬间这些镜件必须都在库房，否则 `PIECE_NOT_IN_WAREHOUSE_AT_ONBOARD`。
  纳管后该会话的 `Session.lock` 被替换为借用服务的全局可重入锁，安装借用件走借用门禁，
  其余单格操作与规则校验原封不动；**未纳管会话完全照常使用**。
- **预约单（order）**：属于一个展厅（`hall_id` 即会话 id），携带半开借用区间
  `[start, end)`（整数时钟）与**按顺序排列的需求**，每项给一组可接受镜件编号。
  约束：整单各需求使用不同实体；同一需求整区间固定同一件；同一实体的承诺区间不得重叠
  （半开区间 `[s1,e1)` 与 `[s2,e2)` 重叠当且仅当 `s1 < e2 且 s2 < e1`，端点相接可复用）。
- **状态机**（`status`）：

  | 状态 | 含义 |
  |---|---|
  | `booked` | 已受理、未领取、当前分配完整（区间内可整单领取） |
  | `wait_supplement` | 已受理、未领取，但当前无法整单配齐（**待补**，`assignment` 含 `null`） |
  | `picked_up` | 已在预约时段内整单领取，编号锁定给该单/该展厅 |
  | `overdue` | 已领取且时钟到达 `end` 仍未归还；实体被隔离，真正归还前不参与任何分配 |
  | `returned` | 整单所有镜件均已离开展厅布局，库房确认归还（终态） |
  | `expired` | 未领单在 `end`（`clock >= end`）到期失效（终态） |
  | `cancelled` | 未领单被取消（终态） |

  实体的派生位置 `in_stock / checked_out / overdue` 由其当前持有单推导，不另设可变台账。

### 8.2 分配、换件与“待补”判定（确定性、可审计）

每次受理新单、推进时钟、归还或取消后，都在同一把锁内对**所有仍有效的未领单**
（`booked` + `wait_supplement`，按受理序号 `seq` 排序）重跑精确分配器
`canonical_allocation`（带记忆化 DFS 与节点预算，超预算才退化为同序贪心并在响应中标注
`exact_allocation:false`；常规规模恒为精确解）：

1. **受理门槛**：新单只有在它与全部仍有效未领单能**一起完整配齐**时才返回 `201`；
   否则 `409 RESERVATION_NOT_FEASIBLE`，且**不写任何状态**，已有承诺不变。
2. **换件**：受理新单时，分配器对整个未领集合求最优解，既有未领单的分配允许改变
   （“未领出的单可以换件以腾出组合”）；每次变动写 `order_reassigned` 事件并在响应
   `reassigned` 中给出 `{order_id, old, new}`。已领取单的分配冻结为固定区间承诺。
3. **稀缺时 FIFO 保全**：存在逾期隔离实体（`overdue` 单的全部编号进入 `forbidden`，
   对任何分配不可用）等约束导致无法全部配齐时，按受理顺序最大化保全位向量
   （早先整单优先；某单无法配齐则标 `wait_supplement`，不占用资源，后续单继续）。
4. **字典序平局**：在保全结果相同的等价分配中，把编号按
   “受理顺序 → 单内需求顺序”展平，取元组字典序最小。
   例如重叠区间下 O1 需求 `[A,B]→[B,C]`、O2 仅 `[A]` 时，A 被迫给 O2，
   规范序列为 `[B,C,A]`。
5. 时钟推进的转移：未领单 `end <= clock` → `expired`；已领单 `end <= clock` → `overdue`；
   随后重判。归还会解除隔离并重判（待补单可自动恢复 `booked`）；取消会释放需求并重判；
   登记新实体也会触发重判。

### 8.3 时钟、领取、安装门禁、拆除与归还

- 时钟是服务内单个整数 `clock`（初值 0），只能经
  `POST /api/borrowing/clock/advance {"to": N}`（或 `{"advance": n}`，`n>=0`）
  **显式推进、不可回退**；`to < clock` 返回 `409 CLOCK_ROLLBACK_FORBIDDEN`。
  每次推进都执行 8.2 的转移与重判，响应含 `adjudication` 摘要。
- **领取** `POST /api/borrowing/orders/{oid}/pickup`：
  - 仅 `booked` 且 `start <= clock < end` 可领（否则 `OUTSIDE_RESERVATION_WINDOW`；
    已过期/取消/领取分别有对应 409）；
  - 分配必须完整，且每件编号当前**实际在库**（没有任何未归还的领取单持有它），
    否则 `PIECE_NOT_IN_WAREHOUSE`；
  - 成功后整单转 `picked_up`，生成领取回执 `BPR-<oid>`，这些编号即被锁定。
- **安装门禁**（复用既有操作入口 `POST /api/sessions/{sid}/operations`，不新增操作类型）：
  对受管会话提交 `install_mirror` 且 `piece_id` 属于该厅声明的库房编号时，
  除原有的格位/占用/朝向/唯一性与**改造期规则校验**外，还必须满足
  “该展厅存在一张 `picked_up` 且包含该件、且 `start <= clock < end` 的单”。
  不满足分别返回 `409 BORROW_NOT_CHECKED_OUT` / `BORROW_DEADLINE_PASSED`，
  并按既有机制写入 `operation_rejected` 历史；校验通过则跳过“件必须在 puzzle 台账中”
  的目录检查（库房实体是独立台账），其余校验一条不少。
  安装仍走原回执与续程重算逻辑。
- **拆除**：`remove_mirror`（可带 `piece_id` 校验）完全按原施工规则确认
  （含改造期 `rule_check`），拆除后该件从会话 `state_map` 消失即“不在场”。
- **归还** `POST /api/borrowing/orders/{oid}/return`：库房只有在该单**所有**镜件
  都不出现在所属会话当前布局中时才确认；仍有件在场返回
  `409 PIECE_STILL_IN_HALL` 并列出 `present:[{piece_id,cell,orientation}]`。
  成功生成归还回执 `BRR-<oid>`，单转 `returned`，随后自动重判。逾期单也必须先拆净
  才能归还；归还后其隔离解除。

### 8.4 并发一致性与竞争顺序

HTTP 为 `ThreadingHTTPServer`，每个请求一线程。借用服务持有一把 `threading.RLock`；
纳管时把对应 `Session.lock` 直接替换为这把锁。因此：

- 预约受理/重判、时钟推进、领还、幂等记录与快照写入互斥；
- 受管会话的施工确认（含安装门禁、状态提交、回执、续程、持久化）与借用动作共用同一把锁；
- “归还 vs 安装”竞争被串行化为**其中一个完整先后顺序**：
  归还先拿到锁则看到全部不在场 → 归还成功，随后安装因单已 `returned` 被门禁拒绝；
  安装先拿到锁并确认 → 归还看到件仍在格内 → `PIECE_STILL_IN_HALL`。
  `tests/test_borrowing.py::test_07...` 与验证脚本第 10 节以 8 轮屏障竞争断言
  “两者恰好一个成功”且结局与加锁顺序一致（实测两种顺序都会出现）。

### 8.5 请求编号幂等（领还 + 受管会话施工确认）

- 请求编号可放在请求体 `request_id` / `request_no` / `idempotency_key` /
  `client_request_id`，或请求头 `Idempotency-Key` / `X-Request-Id`
  （头优先）。
- 作用域为同一操作入口：`operations:<sid>`、`pickup:<oid>`、`return:<oid>`，
  以及注册/时钟/建单/取消各自的 scope。
- 同一编号 + 规范化请求体哈希相同：直接返回**首次成功的原始响应**
  （同一回执号、同一时间戳、同一分配），HTTP 状态也沿用首次；
  同一编号 + 不同内容：`409 IDEMPOTENCY_CONFLICT`。
- 幂等记录随快照持久化，重启后重放仍得到原成功结果。未带编号的请求不做去重。

### 8.6 持久化与重启

- 借用状态原子快照：`$MIRROR_SIGN_DATA/borrowing_state.json`
  （写 `*.tmp` 后 `os.replace`），内容含时钟、受理序号、实体、展厅声明、全部订单、
  幂等记录、借用事件，以及**每个受管会话的完整恢复数据**：
  原始 puzzle 输入、已确认 `state_map`、事件流与施工回执、`committed_goal`、
  `active_sequence`、计数、`pinned_extra` 等。
- 追加审计：`$MIRROR_SIGN_DATA/borrowing_events.jsonl`
  （`pieces_registered / hall_managed / order_created / order_reassigned /
  order_expired / order_overdue / order_picked_up / order_returned /
  order_cancelled / adjudication / clock_advanced / borrowing_state_restored`）；
  每个会话原有的 `history/<sid>.jsonl` 审计照旧。
- 服务启动时 `BorrowingService(store)` 自动加载快照并把受管会话重建进 `SessionStore`
  （共享同一把锁与门禁），因此重启后可 `GET` 每单状态/当前分配、会话布局与回执，
  并继续推进时钟、领还与施工操作。`start.sh` 默认导出
  `MIRROR_SIGN_DATA=/workspace/runtime_data`；测试与验证脚本一律使用临时目录，
  不污染交付数据目录。

### 8.7 HTTP 接口一览

规范前缀 `/api/borrowing`；兼容别名前缀 `/api/loans`，以及
`/api/borrowing/reservations...`（等同 `/api/borrowing/orders...`）。
完整目录见 `GET /api/docs`。

| 方法与路径 | 说明 / 关键字段 |
|---|---|
| `GET /api/borrowing/state` | 总览：`clock`、`pieces[]`（含派生 `location/status/holder_order_id`）、`halls[]`（含 `installed_borrowed_pieces`）、`orders[]`、`last_adjudication` |
| `GET /api/borrowing/clock` | 当前整数时钟 |
| `POST /api/borrowing/clock/advance` | `{"to":N}` 或 `{"advance":n}`；返回 `adjudication` |
| `GET /api/borrowing/pieces` | 已登记实体及在库/借出/逾期派生状态 |
| `POST /api/borrowing/pieces` | 登记实体：`{"pieces":["K1",...]}` 或 `{"items":[{"id":"K1","note":...}]}` |
| `GET /api/borrowing/halls` | 受管展厅、声明集合、会话计数与当前已装借用件 |
| `POST /api/borrowing/halls` | 纳管既有会话：`{"session_id":"S-..","piece_ids":["K1",...]}` |
| `GET /api/borrowing/orders?hall_id=&status=` | 订单列表 |
| `POST /api/borrowing/orders` | 建单（见 8.2 请求体）；`201`，响应含 `order`、`allocation.canonical_sequence/assignments`、`reassigned` |
| `GET /api/borrowing/orders/{oid}?timeline=1` | 单状态与 `assignment`；`timeline=1` 附该单事件 |
| `POST /api/borrowing/orders/{oid}/cancel` | 取消未领单并重判（支持请求编号） |
| `POST /api/borrowing/orders/{oid}/pickup` | 时段内整单领取（支持请求编号/头） |
| `POST /api/borrowing/orders/{oid}/return` | 拆净后确认归还并重判（支持请求编号/头） |
| `GET /api/borrowing/events?type=&limit=` | 借用事件审计 |
| `POST /api/sessions/{sid}/operations` | 原有单格操作入口；受管会话的借用件安装自动过门禁；支持 `request_id`/`Idempotency-Key` |

常见错误码：`BAD_REQUEST/BAD_CLOCK/BAD_INTERVAL/INTERVAL_IN_PAST/BAD_REQUIREMENTS/
BAD_PIECE_ID/UNKNOWN_WAREHOUSE_PIECE/PIECE_NOT_DECLARED_FOR_HALL`（400）；
`SESSION_NOT_FOUND/ORDER_NOT_FOUND`（404）；
`DUPLICATE_PIECE/HALL_ALREADY_MANAGED/PIECE_NOT_IN_WAREHOUSE_AT_ONBOARD/
CLOCK_ROLLBACK_FORBIDDEN/RESERVATION_NOT_FEASIBLE/OUTSIDE_RESERVATION_WINDOW/
ORDER_WAIT_SUPPLEMENT/ORDER_EXPIRED/ORDER_CANCELLED/ORDER_RETURNED/
ORDER_ALREADY_PICKED_UP/ORDER_ALREADY_RETURNED/ORDER_NOT_PICKED_UP/
ORDER_NOT_CANCELLABLE/PIECE_NOT_IN_WAREHOUSE/PIECE_STILL_IN_HALL/
IDEMPOTENCY_CONFLICT/BORROW_NOT_CHECKED_OUT/BORROW_DEADLINE_PASSED`（409）。
其中 `BORROW_*` 经施工操作入口返回并写入会话拒绝历史。

### 8.8 本地调用说明（curl 全流程）

```bash
# 1) 启动服务（数据目录可隔离；默认 ./start.sh 使用 /workspace/runtime_data）
MIRROR_SIGN_DATA=/tmp/borrow-demo-data python3 server.py --port 18080
# 或 ./start.sh 18080

B=http://127.0.0.1:18080

# 2) 运营登记库房实体镜件（初始全部在库）
curl -s -X POST $B/api/borrowing/pieces -H 'Content-Type: application/json' \
  -d '{"pieces":["K1","K2"]}'

# 3) 用既有施工输入创建展厅会话（仓库自带最小样例）
SID=$(curl -s -X POST $B/api/sessions -H 'Content-Type: application/json' \
  --data @examples/borrowing_hall.json | python3 -c 'import sys,json;print(json.load(sys.stdin)["session"]["session_id"])')
echo "hall session: $SID"

# 4) 纳管该展厅并声明可用库房镜件
curl -s -X POST $B/api/borrowing/halls -H 'Content-Type: application/json' \
  -d "{\"session_id\":\"$SID\",\"piece_ids\":[\"K1\",\"K2\"]}"

# 5) 提交预约：[0,10)，两项有序需求（第二项只接受 K2）→ 规范分配 [K1,K2]
OID=$(curl -s -X POST $B/api/borrowing/orders -H 'Content-Type: application/json' \
  -d "{\"hall_id\":\"$SID\",\"start\":0,\"end\":10,
       \"requirements\":[{\"acceptable\":[\"K1\",\"K2\"]},{\"acceptable\":[\"K2\"]}]}" \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["order"]["order_id"])')
echo "order: $OID"

# 6) 推进不可回退整数时钟到区间内
curl -s -X POST $B/api/borrowing/clock/advance -H 'Content-Type: application/json' -d '{"to":1}'

# 7) 整单领取（请求编号保证重送安全）
curl -s -X POST $B/api/borrowing/orders/$OID/pickup -H 'Content-Type: application/json' \
  -d '{"request_id":"demo-pickup-1"}'

# 8) 受管会话按原单格操作安装两件（门禁校验已领且未逾期 + 原规则校验）
curl -s -X POST $B/api/sessions/$SID/operations -H 'Content-Type: application/json' \
  -d '{"type":"install_mirror","cell":[1,1],"piece_id":"K1","orientation":"/","request_id":"demo-op-1"}'
curl -s -X POST $B/api/sessions/$SID/operations -H 'Content-Type: application/json' \
  -d '{"type":"install_mirror","cell":[2,2],"piece_id":"K2","orientation":"\\"}'

# 9) 未拆净前归还被拒；按原施工规则拆除后再确认归还
curl -s -X POST $B/api/borrowing/orders/$OID/return -H 'Content-Type: application/json' -d '{}'  # 409 PIECE_STILL_IN_HALL
curl -s -X POST $B/api/sessions/$SID/operations -H 'Content-Type: application/json' \
  -d '{"type":"remove_mirror","cell":[1,1],"piece_id":"K1"}'
curl -s -X POST $B/api/sessions/$SID/operations -H 'Content-Type: application/json' \
  -d '{"type":"remove_mirror","cell":[2,2],"piece_id":"K2"}'
curl -s -X POST $B/api/borrowing/orders/$OID/return -H 'Content-Type: application/json' \
  -d '{"request_id":"demo-return-1"}'

# 10) 查询每单状态/当前分配与总览
curl -s $B/api/borrowing/orders/$OID | python3 -m json.tool
curl -s $B/api/borrowing/state | python3 -m json.tool
```

重启验证：停掉服务进程后用**同一个** `MIRROR_SIGN_DATA` 再次启动，
`GET /api/borrowing/state`、`GET /api/sessions/$SID`、`GET /api/sessions/$SID/receipts`
仍可查到时钟、订单、分配、已确认占位与回执，并可继续领还/施工。

### 8.9 可复跑验证

```bash
make check                 # 42 内置断言 + 36 unittest + 两个 HTTP transcript（含借用 76 项）
python3 -m unittest tests.test_borrowing -v   # 借用专项 15 个测试（真实 HTTP + 临时数据目录）
make borrow-verify         # scripts/verify_borrowing.py 全规则 transcript（默认 8 轮竞争）
python3 scripts/verify_borrowing.py --rounds 12 --data-dir /tmp/bv --keep-data
```

`tests/test_borrowing.py` 覆盖：分配器字典序/区间/ FIFO 待补纯函数；注册与 400/409；
建单交换与拒绝不变量；领取窗口、幂等重放/冲突、安装门禁、拆除、归还门禁全链路；
逾期隔离→待补→归还重判恢复；未领到期失效；取消重判；时钟不可回退；
8 轮归还/安装竞争的线性化断言；**同数据目录新建服务模拟重启**后的状态/回执/幂等恢复与续操作；
未纳管会话不受影响。`scripts/verify_borrowing.py` 额外以带 `[PASS]/[FAIL]` 的
transcript 形式打印完整业务流程并在任一检查失败时以非零码退出。

---

## 9. 有限格点验证与测试结果

- `python3 cli.py selftest`：**42/42 断言通过**，覆盖
  - 直行命中、`/` 与 `\` 反射方向、边界/墙/被占格终止；
  - 四镜矩形环的 `(格,航向)` 重复环检测；
  - 有方向签的朝向匹配/反面不可读；方向别名；
  - 最小样例的最优布局与单步安装序列；
  - 内置 8×6 样例的三级目标、m1 转向、钉死 m0 不动、四条光线文本、
    会话执行→回执→封屏下架 L_ad→重算拆除→历史/回执全链路；
  - 搬移 = 拆除+安装两步及每步规则校验。
- `python3 -m unittest discover -s tests`：**36 个测试全部通过**（原 21 个 + 借用专项 15 个），其中
  `tests/test_http.py` 在随机端口真实启动 HTTP 服务，覆盖 health/docs/example、
  validate 与 400、solve（含包装别名）、selftest、会话全流程、409 拒绝、
  封屏重算、回执/历史过滤、404 路由；
  `tests/test_borrowing.py` 在随机端口 + 临时数据目录覆盖第 8 节全部规则
  （分配算法纯函数、HTTP 全链路、幂等、竞争线性化、快照重启）。
- `python3 scripts/demo_http.py`：打印原有镜面规划 HTTP 工作流 transcript，全部检查 PASS。
- `python3 scripts/verify_borrowing.py`：共享借用全规则 transcript，**76/76 检查通过**
  （默认 8 轮竞争，实测两种加锁顺序均出现；含真实快照重启段）。
- `bash scripts/run_checks.sh`（或 `make check`）：依次跑 selftest → 36 个 unittest →
  原 HTTP demo → 借用验证，任一失败即非零退出。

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

## 10. 代码结构

```
workspace/
├── server.py            # HTTP 服务入口（python3 server.py --port 8080）
├── app.py               # 同上别名
├── cli.py               # validate / solve / selftest / serve 命令行
├── start.sh             # 启动脚本（默认 MIRROR_SIGN_DATA=/workspace/runtime_data）
├── Makefile / package.json
├── scripts/
│   ├── demo_http.py     # 原有镜面规划端到端 HTTP 演示（可连已有服务）
│   ├── verify_borrowing.py  # 共享借用 76 项全规则可复跑验证（含竞争与重启）
│   └── run_checks.sh    # 一键全部验证（selftest + unittest + 两个 transcript）
├── examples/
│   ├── sample_museum.json      # 8×6 手工样例
│   └── borrowing_hall.json     # 借用流程最小受管展厅输入
├── tests/
│   ├── test_core.py     # 引擎/优化/序列/会话 unittest
│   ├── test_http.py     # 原有真实 HTTP 端到端 unittest
│   └── test_borrowing.py# 共享借用：分配器 + HTTP 全链路 + 竞争 + 重启（15 个）
├── museum_signs/
│   ├── model.py         # 输入归一化、别名、有限格点校验、领域类型
│   ├── engine.py        # 确定性光线追踪 + 人群规则评估
│   ├── optimize.py      # 分层字典序精确布局搜索（惰性候选）
│   ├── sequence.py      # 单格操作目录编号 + 最短安全序列 BFS
│   ├── solver.py        # 布局选择与序列衔接的端到端编排
│   ├── session.py       # 会话、回执、历史、封屏/重算、操作校验、借用门禁挂钩
│   ├── borrowing.py     # 共享借用：实体/展厅登记、时钟、预约分配器、领还、
│   │                    #   幂等、FIFO 待补重判、快照持久化与重启恢复
│   ├── api.py           # stdlib http.server REST 接口（含 /api/borrowing 路由）
│   └── selftest.py      # 内置有限格点验证场景
└── runtime_data/        # 运行期数据（自动创建）
    ├── borrowing_state.json    # 借用状态 + 受管会话快照（重启恢复的权威文件）
    ├── borrowing_events.jsonl  # 借用事件追加审计
    ├── history/<S-*.jsonl>     # 各施工会话事件/回执审计
    └── server.log
```

## 11. 边界与默认假设

- 面向“有限格点”（样例 48 格；搜索带节点/时间预算并如实标记截断）。
- 仅使用 Python 标准库；Python ≥ 3.9（开发验证环境 3.11）。
- HTTP 为单进程 `ThreadingHTTPServer`；借用子系统用一把可重入锁把预约、领还、
  时钟与受管会话确认串行化，保证并发结果一致与归还/安装的完整先后序。
- 原有施工会话（未纳管）仍为内存态 + 每会话 JSONL 审计，重启后内存会话清空、
  审计留存；**纳管的借用展厅会话**及其已确认占位、施工回执、借还/预约/时钟/幂等
  记录则写入 `borrowing_state.json` 快照，重启后自动重建并可继续操作
  （已用真实子进程重启验证）。测试与 `verify_borrowing.py` 默认使用临时数据目录。
- 借用编号与展厅 puzzle 自带的镜件台账（如样例 `m0..m5`）是两套标识：
  只有在 `POST /api/borrowing/halls` 声明过的库房编号才走借用门禁；
  会话自身台账件的安装/转向/拆除语义完全不变。
- 光路与规则语义在第 3 节给出了确定性定义；若评测输入采用不同的签朝向约定，
  可在输入 `options.label_direction_mode` 切换，或在 `engine.py` 单点调整。
