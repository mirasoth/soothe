# ask / plan / agent 交互模式状态机分析

**Status**: r2（已按读码复核修订）— 分析稿；P0/P1/P2 已由 [RFC-LOOP-031](../specs/loop/RFC-LOOP-031-interaction-mode-authority-and-follow-on-durability.md)（决策 D1–D10）与 [IG-839](../impl/IG-839-interaction-mode-authority-and-follow-on-durability.md)（任务 + 验证）落地实施。
**Date**: 2026-12-12
**Origin**: loop `c5a4` 事故（plan 模式选 Approve 后无法进入执行、仍停留 plan）修复后的系统性复盘：把 ask / plan / agent 三种交互模式之间的**全部状态转换机**列清，并在每条转换路径上找 bug 与优化点。

标注约定：

- ✔ = 直接读当前工作树代码复核过（附文件:行号）。路径省略前缀：`sloop/` = `packages/soothe/src/soothe/sloop/`，`cli/` = `packages/soothe-cli/src/soothe_cli/`，`daemon/` = `packages/soothe-daemon/src/soothe_daemon/`。
- ◦ = 由已读代码推理得出、未实机复现；落地修复前应先写失败用例钉住。

---

## 0. TL;DR — 同一个"模式"在系统里有五份副本

| # | 副本 | 位置 | 生命周期 | 写入者 |
|---|------|------|----------|--------|
| M1 | 客户端 sticky composer mode（`auto`/`bypass`/`manual`/`plan`/`ask`） | `cli/tui/composer_mode.py:17-38` ✔ | 会话级，Shift+Tab 循环，跨 turn 粘住 | 用户 / `apply_composer_mode` |
| M2 | 队列行 `LoopInputMessage.interaction_mode` | `daemon/runtime/loop_dispatcher.py:66` ✔ | 每条 durable 队列行，JSON 持久化、重启重放；**入队时即归一**（`daemon/protocol/router.py:180-187, 261`）✔ | router `_queue_options_from_daemon_message` |
| M3 | graph channel `interaction_mode` | `sloop/stations/preprocess/enter_loop.py:14-36` ✔ | goal 级；**唯一写入者是 `enter_loop`**（`enter_loop.py:50-58`）✔ | `node_init_or_resume` |
| M4 | `ctx.interaction_mode` | `sloop/orchestrator/runtime_context.py:74` ✔ | 每 turn 构造（`sloop/strange_loop.py:1083`）✔ + 热切换改写（`strange_loop.py:345`）✔ | turn 构造 / `set_clarification_mode` |
| M5 | per-step configurable `soothe_interaction_mode` | `sloop/utils/config_keys.py:18` ✔，读点 `sloop/decompose/middleware.py:156, 301-304` ✔ | 每 step thread；由 live provider 注入（`sloop/engine/execute/executor.py:384-388, 416-420`）✔ | executor |

**核心裂缝**：resume turn 走 `Command(resume=…)` / orphan `goto`（`sloop/orchestrator/runner.py:123-157, 182-202`）✔，**不经过 `enter_loop`**，所以**在 resume turn 上** M3 是被 resume 的旧值、M4 是本 turn 的新值（来自 wire，即 composer 当前 badge）。而读点分属两个权威源：

- `root_eval` 读 **M4**（`sloop/stations/decompose/root_eval.py:472`：`getattr(ctx, "interaction_mode", None) in _READONLY_MODES`）✔
- `route_after_root_eval` 读 **M3**（`sloop/orchestrator/routing.py:97`：`state.get("interaction_mode") == "plan"`，**且只认 plan**）✔
- `finalize` 的 ask producer 读 **M3**（`sloop/stations/completion/finalize.py:957`）✔

非 resume 的新 turn 会重新进 `enter_loop`，两者一致；问题只出现在 resume turn 上。

---

## 1. 状态与事件

### 1.1 状态

| 状态 | 含义 | 关键守卫 |
|------|------|----------|
| `agent`（含 `auto`/`bypass`/`manual` 子模式） | 全工具可变执行 | 无只读闸门 |
| `plan` | 只读起草 + plan review 闸门 | `root_eval` 短路 finalize（`root_eval.py:472-484`）✔；`route_after_root_eval` → `PLAN_REVIEW`（`routing.py:97-99`）✔ |
| `ask` | 只读问答 | 只有 `root_eval` 短路（M4）✔；**routing 无任何 ask 分支**（`routing.py:94-102`）✔ |
| parked（clarification） | relay inbox 有未答 head | `_pending_clarification(state)`（`routing.py:27-38`）✔；CE goal `awaiting_clarification` 时 `_finalize_ce_goal_if_unparked` 拒绝完成（`finalize.py:62-95`）✔ |
| parked（follow-on） | daemon 内存 `_pending_follow_ons[loop_id]`（`daemon/server/core.py:117-120`）+ durable `follow_on_park` 行（pickup 前有效）✔ | `daemon/server/handlers.py:127-153` ✔ |
| handed_off / completed | goal boundary 终态；boundary marker 持久化 `pending_follow_on` | `daemon/query/engine.py:1340-1346, 1692-1715, 1939-1972` ✔ |

### 1.2 事件

| 事件 | 产生点 | 消费点 |
|------|--------|--------|
| `loop_input`（含 `interaction_mode` / `clarification_mode` / `clarification_answer` / `clarification_answers`） | CLI `send_turn`（`cli/tui/textual_adapter.py:3510-3522`）✔，字段来自 sticky M1（`cli/tui/app/_execution.py:1348-1351, 1386`）✔ | router 归一 → dispatcher → `handlers.py:471-495` → engine |
| `/plan`、`/ask` 前缀 | `cli/tui/composer_mode.py:65-87` ✔ | TUI 单 turn 覆盖（`textual_adapter.py:3490-3494`）✔ |
| `loop_set_clarification_mode`（热切换） | 客户端，仅 agent 子模式才推（`cli/tui/app/_messages_mixin.py:1239-1244`）✔ | `router.py:2541-2620`：只允许 `mode∈{auto,manual}`、`interaction_mode∈{None,bypass}`，plan/ask 明确拒绝 ✔ |
| `loop_follow_on`（confirm/dismiss） | 客户端 follow-up bar（`cli/tui/widgets/messages/mode_followup_bar.py:283-331`）✔ | `router.py:2622-2656`（`as_mode∈{agent,plan}`）✔ → `handlers.py:155-196` ✔ |
| `completed`（携带 `follow_on`） | `finalize.py:456-473`（plan approve，无 summary）/ `finalize.py:970-986`（普通完成）✔ | `engine.py:1692-1715` ✔ |
| `follow_on_park` | engine | `handlers.py:127-139` ✔ |
| clarification 答案 | 客户端 | relay → `await_user`（`sloop/stations/sidecars/await_user.py:122-131, 239-263`）✔ |

### 1.3 主要转换路径

1. **agent → plan/ask**：M1 sticky 或 `/plan`、`/ask` 前缀 → M2 行（入队时归一）→ runner 按模式选 CoreAgent 图（`packages/soothe/src/soothe/runner/_runner_strange_loop.py:661-678`）✔ → `enter_loop` 写 M3 = M4。
2. **plan → plan review → approve → exec goal**：`route_after_root_eval` → `PLAN_REVIEW` → `route_after_plan_review`（`routing.py:145-159`）✔ → approve 时 `ctx.scratch.follow_on`（`sloop/plans/plan_mode_review.py:353-361`，`interaction_mode="agent"` / `origin_mode="plan"` / `confirmation="auto"`）✔ → `node_goal_completion` 短路 `_finalize_plan_mode_approve`（`finalize.py:706-713`）✔ → daemon 统一入队分支（`engine.py:1692-1715`）✔。
3. **plan → refine / reject**：pending → `AWAIT_USER`；reject → `plan_rejected_terminal` → FINALIZE 且无 follow-on（`routing.py:152-154`）✔。
4. **ask → 完成 → follow-on（user-confirmed）**：`finalize.py:956-969`（读 M3）→ `confirmation="user"` → daemon **park** 而非入队（`engine.py:1696-1711`）✔ → 客户端 bar → `loop_follow_on`。
5. **任意模式 → clarification park → 答案 resume**：`Command(resume=)`（绕过 `enter_loop`）→ `await_user` 消费 head；execute-origin + human 答案时 stash `ctx.clarification_handoff_answer`（`await_user.py:256-261`）✔ → `finalize` 用 `_answered_follow_on` 铸 user-confirmed handoff（`finalize.py:612-657`）✔。答案对应的 goal 若已不处于 parked 态，走 orphan 转换成新 goal（`handlers.py:435-453`）✔。
6. **follow-on park → confirm → 新 goal turn**：`handlers.py:155-196`，入队 `interaction_mode="plan" if as_mode=="plan" else None`、`_approved_plan_path=pending["plan_path"]`、`_auto_enqueued_exec=True` ✔。
7. **park → 有机输入取代**：非答案、非自动入队、非 auto-resume 的输入触发 `_void_parked_follow_on`（`handlers.py:464-470, 198-227`）✔ 弹内存槽 + 删 durable park 行。
8. **热切换**：`router` 校验 → runner `set_clarification_mode` → `StrangeLoop.set_clarification_mode` 同时换 policy 与 `ctx.interaction_mode`（`strange_loop.py:299-351`）✔；**不写 M3**。

---

## 2. 问题清单

### P0（保护失效）

**P0-1 resume turn 上 M3/M4 权威分裂** ✔
见 §0。`enter_loop` 是 M3 唯一写入者，resume 不经过它。具体后果取决于两者组合，其中 ask 侧是实打实的保护缺口（见 P0-2 与 P1-6）；plan 侧因 `routing.py:97` 读 M3 仍会被送进 `PLAN_REVIEW`，缺口较小。

**P0-2 澄清答案 turn 携带 sticky 模式，可摘掉 goal 的只读保护** ✔（路径已读码确认，未实机复现）
CLI 不区分答案 turn：`_execution.py:1348-1351` 无条件用 sticky `_composer_mode` 解析 wire，`1356-1358` 的 `sending_answer` 只用于决定是否 attach，不改变 `interaction_mode`（`1386`）；daemon 侧 `handlers.py:487` 也原样透传。于是：
- goal 在 `ask` 模式下 park（根 leaf 的 ask_user），用户把 composer 切到 `auto`/`bypass` 再作答 → resume turn 的 M4 = `None`/`bypass`，`root_eval.py:472` 不再短路 → 跑完整 Eval，可能给出 `dispatch` → `routing.py:97-102` 无 ask 分支 → **DISPATCH → EXECUTE**，在一个 ask-origin 的 goal 里执行。
- 反向：agent goal park，用户在 sticky=`plan` 下作答 → M4 = `plan` → `root_eval` 直接 finalize，答案只变成一段回声。

### P1（行为偏差 / 竞态）

**P1-1 follow-on park 的持久性在 pickup 之后失效** ✔
park 是 durable dispatcher 行，但 worker 在 pickup 时就删掉它（`loop_dispatcher.py:439-450`），之后只剩内存 `_pending_follow_ons`。而 boundary marker 其实**已经持久化**了 `pending_follow_on`（`engine.py:1970`、`daemon/display/loop_card_manager.py:614-650`），只是没有任何代码从它恢复 registry：重启后 `loop_fetch` 读到空槽（`router.py:2697-2701`）→ 重连客户端不再挂 bar（`cli/tui/app/_history.py:80`、`_messages_mixin.py:245-257`）→ 用户确认过的 handoff 静默丢失。

**P1-2 `FollowOn.interaction_mode` 恒为 `"agent"`，daemon 的 declared-mode 回落是 no-op** ✔
三个 producer 全部硬编码 `interaction_mode="agent"`：`plan_mode_review.py:358`、`finalize.py:654`（answered）、`finalize.py:966`（ask）。因此 `handlers.py:175-176` 的 `declared_mode` 回落永远等于 `"agent"`；真正携带来源信息的是 `origin_mode`（客户端 bar 已在用，`mode_followup_bar.py:145-150`）✔。该回落是 c5a4 修复时加的，当时以为 producer 会声明目标模式——要么让 producer 真声明，要么删掉。

**P1-3 attach-only 路径的 UI 标签按 sticky 渲染而非真实 turn 模式** ✔
`textual_adapter.py:3423` 在分支之前无条件写 `adapter.interaction_mode`（来自 sticky），而 attach-only 分支（`3476-3484`）不发 wire。具体错位：bar 上选"Draft a plan"（`as_mode="plan"`）后，`_apply_mode` 先把 composer 复位成 `auto`（`mode_followup_bar.py:317-319`）再 attach（`323-326`）→ 真实 turn 是 plan，UI 却按 auto 渲染标题与 `[Plan]` 前缀。

**P1-4 热切换只改 M4、不改 M3** ✔（原 P0-3，降级：未发现保护失效）
`strange_loop.py:345` 无条件赋值（`None` 也写）。可达组合是只读 goal 运行中切到 agent 子模式（`_messages_mixin.py:1239-1244` 会推热切换）：M3 仍为 `plan`/`ask`，M4 变成 `bypass`/`None`。plan 侧被 `routing.py:97` 的 M3 闸门兜住（仍进 `PLAN_REVIEW`），所以没有越权执行；代价是 `root_eval` 对只读 goal 跑一次完整 Eval，日志里的 mode 也与 goal 实际模式不符。ask 侧的后果并入 P1-6。

**P1-5 wired-subagent 分支跳过 plan review** ✔ 路由 / ◦ "intake-only 即只读"
`route_after_enter`（`routing.py:56-63`）与 `route_after_wired_subagent`（`105-114`）没有 plan/ask 闸门，`routing.py:88-92` 自称的"plan goal 只能经 plan review 才能往下走"的不变量在该分支不成立。缓解因素：该分支被命名为 "intake-only"（`routing.py:106`、`sloop/stations/sidecars/delegate.py:391`），若确为只读则不会产生可变执行 ◦——需要确认该 subagent 的 runnable 无写工具。确定的偏差是：带 wired subagent 的 plan goal 不会产出计划、不进 review、直接终态，也没有 follow-on。

**P1-6 ask 没有 station、也没有路由守卫** ✔
plan 有 `PLAN_REVIEW` 站 + `route_after_root_eval` 兜底；ask 只有 `root_eval` 对 M4 的短路这一道防线，`routing.py:94-102` 完全不认 ask。任何让 M4 不等于 `ask` 的路径（P0-2、P1-4）都会让 ask goal 进入正常 dispatch，没有第二道防线。

**P1-7 follow-on registry 是单槽，可能覆盖未确认的 handoff** ◦
`_pending_follow_ons: dict[str, dict]`（`core.py:120`），`handlers.py:137` 直接赋值。多数情况下旧 park 会被有机输入 void 掉（`handlers.py:464-470`），所以覆盖需要"旧 park 仍在 + 新 turn 是答案 turn / 自动入队 turn"的组合：例如 goal 终结时同时留下 follow-on park 与一个未答澄清（`_follow_up_bar_due` 的注释说明二者可并存，`textual_adapter.py:3103-3106`），用户作答后新 goal 再次终结并产出 handoff → 旧的被静默覆盖。

**P1-8 plan approve 可能在 CE goal 仍 parked 时发出 `completed` + `follow_on`** ◦
`_finalize_plan_mode_approve` 用 try/except 包住 `_finalize_ce_goal_if_unparked`（`finalize.py:445-449`）后无条件 emit（`456-473`）。park 守卫只拦 CE 侧完成、不拦 wire 事件，daemon 会照常入队 exec goal。可达性取决于 approve 时 CE goal 能否同时处于 `awaiting_clarification`，未复现。

### P2（清理 / 崩溃窗口 / 一致性）

- **park void 的崩溃窗口**（原 P1-2、P1-3，降级）：void 与 confirm 都在单 loop worker 上串行（`loop_dispatcher.py:432-454`），没有并发竞态。剩下的只是崩溃窗口：`_void_parked_follow_on` 先 pop 内存槽再删 durable 行（`handlers.py:208-216`），中间崩溃 → 重启重放旧 park 行，bar 复现一个已被取代的 handoff。`delete_parked_follow_on` 只删 `follow_on_park` 类行（`daemon/persistence/loop_input_store.py:55-61`）不影响上述结论（confirm 行按 FIFO 先于 void 被消费）。✔
- `finalize.py:981` 的 `scratch.follow_on` 分支是死代码：`node_goal_completion` 在 `706-713` 已因 `scratch.follow_on` 短路，走不到 `980-984`。（原 P1-7"producer 优先级丢答案"据此撤回：plan approve 与 answered handoff 不会在同一处相遇，且 `await_user.py:256` 明确排除 plan-review origin。）✔
- `STANDALONE_WORKING_MODES`（`composer_mode.py:38`）✔ 全仓零消费点 — 死代码。
- `FollowOn.interaction_mode`（`sloop/state/schemas.py:328-331`）✔ 与 `origin_mode` 语义重叠，实际只有 `origin_mode` 被消费。
- 模式白名单三处各自维护：`router.py:184`、`router.py:2588`、`composer_mode.py:31`。

---

## 3. 建议修法（按优先级）

1. **单一权威**（P0-1）：让 `route_after_root_eval` 与 `finalize` 的 ask producer 读 `ctx.interaction_mode`，M3 只作展示镜像；或在 `runner.py:182-202` 构造 resume `Command` 的统一入口同步写 channel。
2. **答案 turn 不携带 sticky 模式**（P0-2）：`clarification_answer=True` 时 CLI 不发 `interaction_mode`（daemon 侧同样忽略），resume turn 继承被 resume goal 的模式。
3. **ask 加路由守卫**（P1-6）：`route_after_root_eval` / `route_after_enter` 对 ask 给出与 plan 对称的处理。
4. **从 boundary marker 恢复 follow-on registry**（P1-1，顺带 P2 崩溃窗口）：启动与 `loop_fetch` 时从 ledger 的 `pending_follow_on` 回填，不再依赖 pickup 后即删的 dispatcher 行。
5. **attach-only 的 UI 标签取服务端 turn 模式**（P1-3）。
6. **热切换与 wired 分支对只读 goal 明确拒绝**（P1-4、P1-5）：只读 goal 运行中热切换返回 `applied: False`；`route_after_enter` 对 plan/ask 走与 `route_after_root_eval` 相同的守卫。
7. **`FollowOn` 契约收敛**（P1-2 + 死代码）：删 `interaction_mode` 字段或让 producer 真声明；删 `finalize.py:981` 死分支与 `STANDALONE_WORKING_MODES`。
8. **approve 时 CE goal parked 不带 `follow_on`**（P1-8）；follow-on registry 以 `follow_on_id` 为键或在槽被占用时拒绝新 park（P1-7）。

---

## 4. 修订记录（r1 → r2）

r1 中以下结论经复核后修正，ID 已重排：

| r1 | r2 | 修正 |
|----|----|------|
| P0-3 热切换 | P1-4（降级） | plan/ask 不能作为热切换目标；M3 闸门仍兜住 plan 侧，未发现保护失效。 |
| P0-4 wired 绕过 PLAN_REVIEW | P1-5（降级） | 该分支是 intake-only，缺的是 review 而非可变执行通道。 |
| P1-2 park/void 竞态 | P2 | 两者在同一 worker 串行，无竞态；只剩崩溃窗口。 |
| P1-3 void 不覆盖 confirm 行 | 并入 P2 | confirm 行按 FIFO 先于 void 消费，不构成独立问题。 |
| P1-7 producer 优先级丢答案 | 撤回 → 死代码 P2 | `finalize.py:706-713` 已短路，两个 producer 不会相遇。 |
| P1-8 drain 时才解析模式 | 撤回 | 错误：模式在入队时归一（`router.py:180-187`）。 |
| P1-4 / P1-9 / P1-10 | P1-7 / P1-3 / P1-8 | 重排，内容按读码补充。 |

## 5. 备注

- 本文档只做分析，未改动任何生产代码；c5a4 的修复（relay 清空、plan 正文持久化、follow-up bar 默认执行、审批入队不丢、`handlers.py:175-176` 回落）仍是未提交状态。
- 工作树有并行 session 在改动，行号可能漂移，落地前请重新定位。
- 修复前建议每个 P0 先写失败用例：P0-2 需要"ask goal park → 切 composer → 作答"的组合场景。
