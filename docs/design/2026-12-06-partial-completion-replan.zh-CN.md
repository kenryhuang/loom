# 部分完成的验收修复与自动重规划

状态：已实现（2026-12-06）

## 1. 背景与证据

自主 Agent 调度的工作包大量停在"部分完成"。对 `runs/service/service.sqlite` 中 31 个 `acceptance=unknown` 的终态工作包归因：

| 终止原因 | 数量 | 机制 |
|---|---|---|
| Active time budget exceeded | 10 | 验证与执行共享 run 时间预算；思考模型单次验证 180s 超时上限 |
| 旧分页验证协议耗尽 | 约 8 | "每页必须覆盖每条标准恰好一次""选择 1–24 个来源 ID"——来自已删除的 `acceptance_batches.py`/`acceptance_selection.py` |
| 新流程协议耗尽（重构后仍发生） | 3 | `evidence_observations` 输出截断 ×2；定义审查 "Coverage requires actual requirement references" ×1 |
| 能力/证据获取 | 约 4 | shell_execute 不可用、verify 超时、语义判据所需文件全文未进入有界证据视图 |

保留逐条判定明细的样本中，gate 阻断时判据通过率为 6/8、6/8、7/8、7/9：大多数条件已满足，仅 1–2 条无法确认，但完成判定是全有或全无（`passed = all(satisfied) and not issues`），整个工作包被判 unknown/failed。

同时，部分完成之后没有自动续规划通道：工作包进入 blocked/failed 后，`ObjectiveCoordinator.cycle` 只尝试恢复原契约（`scheduler.recover`），验收内容类失败被 `recovery.assess` 归为 manual 模式后抛出，stage 无限期等待人工 skip/revise。HEAD 上曾有"recovery reassemble → host 追加 execution_gap 答案 → 自动重规划"的路径，2026-12-01 verify 重设计删除了执行层自动重组，`planning.py` 的 `reconcile_execution_repair` 随之失去生产者而悬空。

## 2. 目标、非目标、反目标

**目标**

- 消除新 verify 流程中剩余的纯协议性失败：截断、串行校验、可补而未补的证据缺口。
- 部分完成（验收内容类失败）后，宿主自动把已验证的缺口交给 planner 重规划剩余目标，不再整目标停摆等人工。

**非目标**

- 不改变业务判定规则：`validate_assessment` 的交叉不变量（satisfied 需可用证据、violated 需反例、verified_sources 需全部满足且无未决问题）不变。
- 不调整时间/token 预算策略；ACTIVE_TIME_BUDGET 本就可自动恢复，属于执行策略。
- 不引入"部分通过"状态；工作包完成判定保持全有或全无。

**反目标**（出现即失败）

- 把已满足判据子集记为通过、或以任何形式放宽冻结契约。
- 执行层自动重启/改写任务来迎合验收（这是 2026-12-01 设计明确删除的行为，不恢复）。
- planner 文本获得用户权威；自动重规划不得跳过规划校验与编译器来源检查。

## 3. Q1：三处协议修复

### 3.1 分页观察的选择性引用（截断）

现象：`fit_evidence` 分页后 `observe_evidence` 协议要求 `evidence_ids` 非空且为页内 ID 子集；模型倾向枚举整页近百条 60+ 字符的 ID，超出 `page_max_output_tokens=4096` 被截断，纠错 1 次后仍截断，协议耗尽导致 run 停止。

改法（`tasks/business_assessment.py`、`tasks/acceptance.py`）：

- PAGE_PROMPT 增加明确指令：只引用观察实际依赖的证据 ID；禁止枚举整页；无观察可引用时返回空观察并在 limitations 说明限制。
- `fit_evidence` 的页观察校验放宽一处：observations 为空时允许 `evidence_ids` 为空（无观察则无引用；空观察不产生任何验收结论，host 侧安全）。其余校验不变。
- `page_max_output_tokens` 默认值 4096 → 8192（`observe_evidence` 专用上限，`assess_business` 的 8192 不变）。
- 不限制每页行数（避免推高页数撞 `max_evidence_pages=16`）。

### 3.2 定义审查诊断聚合

现象：`validate_review`（`tasks/success_contract.py`）的四类缺陷串行 raise（reviews 未逐条覆盖、来源覆盖不完整、sufficient 无引用、引用未知 requirement），模型每次纠错只能看到第一个错误，下一次纠错才暴露下一个，纠错预算（1 次）耗尽后 definition_blocked。设计文档已要求草案协议一次汇总诊断，review 漏了。

改法：聚合全部四类问题为一次 `DefinitionError`（issues 逐条带 path/message），校验规则本身不变。

### 3.3 未决判据的定向补证

现象：语义判据需要 scoped 文件全文进入证据视图；扩展轮只在 `evidence_gap` issue 自带 targets 时触发 `acquire_paths`，模型不报 targets 或报的是 method_issue 时无补证机会。

改法（`tasks/business_assessment.py` 的 `assess_candidate` 扩展轮）：把"status 为 undetermined/not_evaluated 的判据所对应方法的 scope 路径"自动并入 targets（kind=workspace_path，按 kind+value 去重）；触发条件同步拓宽——存在未决判据且有可获取的 scope 路径时即进入一次扩展，不再要求必须存在 `evidence_gap` issue（方法级 blocked 常被模型标为 method_issue，窄触发会漏掉）。走已有 `acquire_paths`（保持 ≤6 文件、合计 ≤128 KiB、只读、工作区边界校验，以及绑定不变则安全的既有检查）。扩展轮仍至多一次（`range(2)`），额外的一次 `assess_business` 调用由既有 `require_model_budget`（max_model_calls=24）记账约束。只追加，不改变既有 targets 语义；`digest(expanded) == digest(observed)` 的无新信息停止条件保留。

## 4. Q2：执行缺口自动转入重规划

### 4.1 触发点与谓词

触发点放在规划层，执行层只报告：

- `tasks/recovery.py`：无改动（manual 模式分类保留）。
- `autonomy/scheduling.py` 的 `recover()`：manual 模式且非 MODEL_OUTPUT_LIMIT 的抛出点，在 ServiceError 上附带 `details=dict(recovery=recovery_report)`（结构化起因），错误码与消息不变。
- `autonomy/planning.py` 的 `work_gate()`：保持现有 blocker 行为；附加检测——异常 details 携带 recovery report，且其 causes 满足谓词时，尝试自动重规划请求。

谓词（全部满足才自动请求）：

1. agent 为 engine 2；该工作包属于当前未终止 stage（`plan_id` 匹配）。
2. causes 中至少一个属于验收内容类：`business_violation`、`evidence_gap`、`evidence_unavailable`、`method_issue`、`definition_issue`，或以 `ACCEPTANCE_` 前缀的判定 reason_code。
3. causes 中不含需要人工核对的执行事实：`EXECUTION_UNKNOWN`、`ACCEPTANCE_BINDING_UNAVAILABLE`、`ACCEPTANCE_SOURCE_CHANGED`。
4. 同一 fingerprint（`digest(work_id, terminal_run_id, 排序后的 cause codes)`）未出现在 `state['gap_replans']`。
5. 当天 `gap_replans` 记录数 < `objective['stage_planning']['max_replans_without_progress']`（默认 2，可配 1–5）。按天计数而不复用 `no_progress`，因为 `commit()` 发布新 stage 会重置 `no_progress`，无法构成真实上限。
6. `state` 当前没有未消费的 `revision_requested`。

不满足 4/5/6 时行为与今天完全一致：只挂 blocker 等人工。

### 4.2 携带内容

向 `state['answers']` 追加一条 host 答案（复用既有类型，不接新协议）：

```
dict(type='execution_gap', producer='host', work_package_id, run_id,
     reason=原终止原因,
     causes=[{code, 简述}]（来自 recovery report，含 issue 的 required_fact/suggested_action/targets），
     satisfied=[该次 gate 事件中 status=satisfied/passed 的判据 ID 清单]（仅作事实，不构成通过），
     at=时间戳)
```

同时：`state.update(revision_requested=True, state='ready', last_input=None, next_review_at='', revision+1)`，`gap_replans` 追加 `dict(fingerprint, at)`，`wake(agent)` 让下一拍立即进入 `advance()`；发 `plan.execution_gap.requested` 事件。工作包 blocker 保留并标记 `details['auto_replan']=True` 供 UI 展示。

satisfied/gap 清单从该 session 的持久化验收状态读取（`acceptance.results` 的逐判据 status + `acceptance.contract.requirements` 的文本映射；与 `recovery.assess` 同源），读不到时为空列表，不阻塞请求。所有携带文本截断到 500 字符以内，causes 至多 8 条，satisfied 至多 12 条（契约判据上限）。

### 4.3 planner 侧衔接

- `advance()` 的 payload 已含 `answers`、`prior_attempts`（未成功工作包的候选报告）、`evidence`；无需新通道。
- 生命周期与现有语义一致：`commit()` 发布新计划时即消费 `revision_requested`（`revision_requested=False`），新 stage 的工作包照常派发；`reconcile_execution_repair`（现有，不改）只覆盖请求挂起期间的竞态——当前 stage 的工作包在重规划发生前已全部成功且有 recorded verdict（例如人工恢复了原执行），则直接释放请求、不再重规划。
- `plan_planner.py` PROMPT 增加一段（与既有 skip_work 说明并列）：host 的 execution_gap 条目报告一次已终止尝试的已验证缺口——未满足判据、缺失事实、该次已展示的判据；下一计划应显式处理剩余判据（改方法、重拆分或说明暂缓理由）；已展示判据只是该次观察，不构成验收关闭。
- planner 的正常出路不变：propose_stage（重规划剩余，编译器照常校验要求来源与覆盖）、request_input、wait。propose_stage 提交新计划时 `commit()` 的 `retire()` 正常取消旧工作包（其 session 为暂停态，满足 retire 前提）。

### 4.4 权限边界

- 宿主只搬运已验证事实，不改成功定义、不批准任何定义修订。
- `definition_issue` 类起因也会触发自动重规划，但 planner 无法自我批准定义变更，只能提案待用户授权或 request_input；不会循环（fingerprint 去重 + no_progress 上限）。

## 5. 备选方案与取舍

| 方案 | 取舍 | 决定 |
|---|---|---|
| Q2 触发点放 scheduling.py recover() 内直接改 planning state | 执行层越权改规划状态；HEAD 旧实现如此，本次特意分开 | 否定 |
| Q2 触发点放 planning.py work_gate（规划层消费执行层结构化报告） | 层次干净；错误携带 details 即可 | **采用** |
| Q1 截断改"限制每页证据行数" | 确定性上界，但页数可能撞 max_evidence_pages=16 产生新失败 | 否定 |
| Q1 截断改 prompt + 提高页输出上限 | 不动分页结构；8192 token 足够覆盖观察+选择性引用 | **采用** |
| 恢复 HEAD 的 reassembly（执行层带修补 spec 重启） | 设计文档明确删除；改变任务来通过验收 | 否定 |
| 取消全有或全无，引入部分通过 | 直接削弱验收语义，违背 12-01 设计 | 否定 |

## 6. 测试与回归

- Q1-A：断言 PAGE_PROMPT 含选择性引用指令且禁止枚举；`page_max_output_tokens` 默认 8192。
- Q1-B：构造同时含 reviews 缺漏、来源覆盖缺漏、sufficient 无引用的 review，断言一次 DefinitionError 的 issues 覆盖全部三类。
- Q1-C：评估结果含 undetermined 判据且 issue 无 targets 时，断言扩展轮 evidence 获取收到对应方法的 scope 路径（fake gate，不触发真实模型）。
- Q2：work_gate 级测试——(a) 验收内容类 manual 失败 → revision_requested、答案入库、fingerprint 记录、agent 唤醒；(b) 同 fingerprint 二次失败 → 不重复请求；(c) 当天 gap_replans 达上限 → 只挂 blocker；(d) 含 EXECUTION_UNKNOWN 起因 → 不自动请求；(e) 非当前 stage 的工作包 → 不自动请求；(f) 请求挂起期间当前 stage 的工作包全部成功且有 recorded verdict → `reconcile_execution_repair` 在重规划发生前直接释放请求（沿用 `test_execution_repair_reconciliation_preserves_unresolved_requests` 的模式）。同时保持既有断言：执行层不被触碰（`test_verifier_problems_remain_manual_without_reassembly` 中 session 仍 paused、task_spec 不变）。
- 回归：tasks/acceptance、autonomy（scheduling/planning/stages）相关测试子集；注意仓库已有 5 个在干净 HEAD 即失败的用例，跑全量前先核对清单，不误判回归。

## 7. 明确不做（复述）

预算策略、判定交叉不变量、部分通过状态、执行层自动重启、旧检查点兼容——均不在本次范围。
