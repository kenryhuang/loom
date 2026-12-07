# 部分完成的验收修复与自动重规划 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 消除新 verify 流程剩余的三处纯协议性失败，并在部分完成（验收内容类失败）后由宿主自动把缺口交给 planner 重规划剩余目标。

**Architecture:** Q1 在 `tasks/business_assessment.py` / `tasks/success_contract.py` / `tasks/acceptance.py` 做三处协议层修复（选择性引用、诊断聚合、定向补证拓宽）。Q2 在执行层 `autonomy/scheduling.py` 的 manual 失败抛出点附带结构化 recovery report，由规划层 `autonomy/planning.py` 的 `work_gate` 消费并追加 host `execution_gap` 答案触发 `revision_requested`；执行层不做任何自动重启。

**Tech Stack:** Python 3.11, pytest, 既有测试夹具（`tests/acceptance_fakes.py` 的 `response()`、autonomy 的 `unified` 夹具模式）。

**Spec:** [docs/design/2026-12-06-partial-completion-replan.zh-CN.md](../../design/2026-12-06-partial-completion-replan.zh-CN.md)

## Global Constraints

- **不做 git commit**：工作区有用户进行中的 verify 重构未提交；所有改动留在工作树，由用户统一处理。每个 Task 以测试通过为收尾，不写提交步骤。
- `PAGE_PROMPT` 的第一个句子 `Inspect this bounded evidence page` 必须保持原样——`tests/acceptance_fakes.py:56` 的 `response()` 靠 `startswith('Inspect this bounded evidence')` 路由。
- 不动 `validate_assessment` 的交叉不变量（satisfied 需可用证据、violated 需反例等）。
- 不动预算策略（max_model_calls=24、600s、run 3600s 等数值除 `page_max_output_tokens` 外不变）。
- 工作包完成判定保持全有或全无，不引入"部分通过"。
- 测试命令统一用 `.venv/bin/python -m pytest`。
- 既有失败测试勿误判为回归（见 memory：test_end_to_end / test_execution_flow / test_stage_end_to_end 等的 5 项在干净 HEAD 即失败）。

## Review Focus

1. **分页观察 prompt 前缀被改动** → 所有验收夹具路由失效；Task 1 的既有测试 `test_large_evidence_is_observed_without_page_acceptance` 必须通过来钉住。
2. **`validate_review` 聚合后收到非 dict 垃圾值**（协议损坏）→ 不能 AttributeError，要抛出含 schema issues 的 DefinitionError；Task 2 有对应测试。
3. **模型长文本撑爆 host 答案** → gap answer 的每条文本截断 500 字符、causes ≤8、satisfied ≤12；Task 4 有超长输入测试。
4. **自动重规划自身出异常**（如 planner state 损坏）→ 不能拖垮调度器，blocker 照常写入并发 `plan.execution_gap.error` 事件；Task 4 有 monkeypatch 注入异常测试。
5. **blocker 对外语义不变** → 自动重规划只在 `blocker['details']` 加 `auto_replan` 标记，code/message/recovery 不变（UI 与既有断言不受影响）；Task 4 测试断言。

---

### Task 1: 分页观察选择性引用与输出上限（Q1-A）

**Files:**
- Modify: `src/loom/tasks/business_assessment.py:32-35`（PAGE_PROMPT）、`:69-76`（fit_evidence 内 validator）
- Modify: `src/loom/tasks/acceptance.py:24`（DEFAULTS）
- Test: `tests/tasks/test_acceptance_batches.py`

**Interfaces:**
- Produces: 模块级函数 `validate_observations(value: dict, ids: list) -> dict`（business_assessment.py），在 `value['observations']` 为空时允许空 `evidence_ids`，否则要求非空且为 `ids` 子集，违例 `raise ValueError('Evidence observations need registered source citations')`。

- [ ] **Step 1: 写失败测试**

在 `tests/tasks/test_acceptance_batches.py` 追加：

```python
def test_empty_page_observation_needs_no_citations(tmp_path):
    assembly, context, runtime = setup_gate(tmp_path, evidence_view_tokens=3500)
    prepare(assembly, context, runtime)

    async def empty_page(rt, stage, prompt, payload, protocol, validate):
        return validate(dict(observations=[], limitations=['Nothing on this page bears on the requirements'],
                             evidence_ids=[]))

    rows = [dict(id='source', content='A relevant fact. ' * 1300)]
    gate = assembly.acceptance
    gate.structured = empty_page
    result = asyncio.run(fit_evidence(gate, runtime, rows))
    assert result and all(o['observations'] == [] for o in result)


def test_observations_without_any_citation_are_rejected():
    from loom.tasks.business_assessment import validate_observations
    import pytest
    with pytest.raises(ValueError, match='registered source citations'):
        validate_observations(dict(observations=['saw something'], limitations=[], evidence_ids=[]), ['a'])
    with pytest.raises(ValueError, match='registered source citations'):
        validate_observations(dict(observations=[], limitations=[], evidence_ids=['unknown']), ['a'])


def test_page_output_budget_default_is_8192():
    from loom.tasks.acceptance import DEFAULTS
    assert DEFAULTS['page_max_output_tokens'] == 8192
```

`fit_evidence` 内部对每页调用 `gate.structured(runtime, 'observe_evidence', PAGE_PROMPT, ...)`；替换为 async fake 后不再触碰模型。

- [ ] **Step 2: 跑测试确认失败**

Run: `.venv/bin/python -m pytest tests/tasks/test_acceptance_batches.py -x -q`
Expected: FAIL（`validate_observations` 不存在 / ImportError；DEFAULTS 断言 4096 != 8192）

- [ ] **Step 3: 实现**

1. `src/loom/tasks/acceptance.py` DEFAULTS：`"page_max_output_tokens": 4096` → `8192`。
2. `src/loom/tasks/business_assessment.py`：
   - PAGE_PROMPT 中 `Cite only the supplied evidence IDs.` 一句替换为：`Cite only the supplied evidence IDs your observations actually rely on, and never enumerate the page. When nothing on this page bears on the requirements, return empty observations and explain the limitation.`（首句 `Inspect this bounded evidence page` 不动）。
   - 新增模块级 `validate_observations(value, ids)`（签名见 Interfaces）；`fit_evidence` 内原来的闭包 `validate` 改为调用它。

- [ ] **Step 4: 跑测试确认通过**

Run: `.venv/bin/python -m pytest tests/tasks/test_acceptance_batches.py tests/tasks/test_acceptance.py -q`
Expected: 全 PASS（含既有的 `test_large_evidence_is_observed_without_page_acceptance`，它钉住 prompt 前缀兼容）

---

### Task 2: 定义审查诊断聚合（Q1-B）

**Files:**
- Modify: `src/loom/tasks/success_contract.py:110-134`（validate_review）
- Test: `tests/tasks/test_success_definition_diagnostics.py`

**Interfaces:**
- 不变：`validate_review(value, requirements, intent) -> dict`，违例抛 `DefinitionError(message, issues=[{path, message}, ...])`；改动仅是四类缺陷聚合到一次抛出。

- [ ] **Step 1: 写失败测试**

在 `tests/tasks/test_success_definition_diagnostics.py` 追加：

```python
def test_review_reports_all_defects_in_one_rejection(tmp_path):
    assembly, _, _ = setup_gate(tmp_path)
    gate = assembly.acceptance
    draft = response('Define the minimum', dict(intent=gate.intent))
    requirements = draft['requirements']
    review = dict(
        reviews=[dict(requirement_id=requirements[0]['id'], accepted=True, reason='ok')],  # 缺其余 requirement
        coverage=[dict(source_id=gate.intent['sources'][0]['id'], requirement_ids=[], sufficient=True, reason='no refs')],  # sufficient 无引用
        blockers=[], method_notes=[])
    with pytest.raises(DefinitionError) as caught:
        validate_review(review, requirements, gate.intent)
    text = str(caught.value)
    assert 'exactly once' in text and 'every original user source' in text and 'no requirement references' in text


def test_review_aggregation_survives_schema_garbage(tmp_path):
    assembly, _, _ = setup_gate(tmp_path)
    gate = assembly.acceptance
    draft = response('Define the minimum', dict(intent=gate.intent))
    with pytest.raises(DefinitionError):
        validate_review(['not', 'a', 'dict'], draft['requirements'], gate.intent)
```

（`response`、`validate_review` 需在文件头部 import 区补充：`from loom.tasks.success_contract import validate_review`；`response` 已在 import 中则复用。）

- [ ] **Step 2: 跑测试确认失败**

Run: `.venv/bin/python -m pytest tests/tasks/test_success_definition_diagnostics.py::test_review_reports_all_defects_in_one_rejection -x -q`
Expected: FAIL——当前第一个 raise 只含 "Review must address each proposed requirement exactly once"，缺另外两类

- [ ] **Step 3: 实现**

`validate_review` 改为：先收 schema_issues；value 不是 dict 时直接以这些 issues 抛 DefinitionError（防 AttributeError）；然后把四类检查（reviews 恰好每条一次、coverage 覆盖每个 source、sufficient 必须有引用、coverage 引用须为已知 requirement）全部 append 到同一 issues 列表，最后一次抛出。保留全部既有 message 文案。

- [ ] **Step 4: 跑测试确认通过**

Run: `.venv/bin/python -m pytest tests/tasks/test_success_definition_diagnostics.py tests/tasks/test_acceptance.py -q`
Expected: 全 PASS

---

### Task 3: 未决判据的定向补证（Q1-C）

**Files:**
- Modify: `src/loom/tasks/business_assessment.py:130-147`（assess_candidate 扩展轮）
- Test: `tests/tasks/test_acceptance_expansion.py`（新建）

**Interfaces:**
- Consumes: Task 1 的 `validate_observations`（无接口变化）；既有 `acquire_paths(gate, candidate, binding, targets)`。
- Produces: 无新签名；`assess_candidate` 行为变化——存在 undetermined/not_evaluated 判据且其方法声明了 scope 路径时，即使无 evidence_gap issue 也进入一次扩展。

- [ ] **Step 1: 写失败测试**

新建 `tests/tasks/test_acceptance_expansion.py`：

```python
"""Targeted acquisition fires for undetermined criteria, not only evidence_gap issues."""
import asyncio
import json

from tests.acceptance_fakes import method
from tests.tasks.test_acceptance import Judge, prepare, setup_gate


def test_undetermined_criterion_scope_paths_are_acquired(tmp_path):
    (tmp_path / 'notes.txt').write_text('scoped file content marker')
    judge = Judge(criteria=[method(scope=['notes.txt'])])
    calls = []

    def flaky(prompt, payload, value):
        if prompt.startswith('Assess only the supplied'):
            calls.append(payload)
            if len(calls) == 1:
                req = payload['contract']['requirements'][0]['id']
                return dict(results=[dict(requirement_id=req, status='undetermined', reason='Full source not in view', evidence_ids=[])],
                            issues=[dict(kind='method_issue', requirement_ids=[req], reason='Need the scoped file',
                                         required_fact='Full content of notes.txt', suggested_action='Read it', targets=[])],
                            verified_sources=[])
        return value

    judge.transform = flaky
    assembly, context, runtime = setup_gate(tmp_path, judge)
    prepare(assembly, context, runtime)
    assert asyncio.run(assembly.acceptance.verify(context, runtime, 'candidate report')) is True
    assert len(calls) == 2
    assert 'scoped file content marker' in json.dumps(calls[1]['evidence'], ensure_ascii=False)


def test_no_scope_no_expansion(tmp_path):
    judge = Judge()
    calls = []

    def stuck(prompt, payload, value):
        if prompt.startswith('Assess only the supplied'):
            calls.append(payload)
            req = payload['contract']['requirements'][0]['id']
            return dict(results=[dict(requirement_id=req, status='undetermined', reason='No usable evidence', evidence_ids=[])],
                        issues=[dict(kind='method_issue', requirement_ids=[req], reason='Wrong strategy',
                                     required_fact='A fact', suggested_action='Observe differently', targets=[])],
                        verified_sources=[])
        return value

    judge.transform = stuck
    assembly, context, runtime = setup_gate(tmp_path, judge)
    prepare(assembly, context, runtime)
    assert asyncio.run(assembly.acceptance.verify(context, runtime, 'candidate report')) is False
    assert len(calls) == 1
```

注意点：`Judge(criteria=[...])` 在夹具里作为 draft 的 methods 传入（`response()` 会补 `requirement_ids`）。`undetermined` 行必须带 issue，否则 `validate_assessment` 拒绝。第二次 assess 走 `response()` 默认 satisfied 路径。

- [ ] **Step 2: 跑测试确认失败**

Run: `.venv/bin/python -m pytest tests/tasks/test_acceptance_expansion.py -x -q`
Expected: 第一个测试 FAIL——`len(calls) == 1`（method_issue 不触发扩展）

- [ ] **Step 3: 实现**

`assess_candidate` 扩展轮改为：

```python
gaps = [i for i in assessment['issues'] if i['kind'] == 'evidence_gap']
undetermined = {r['requirement_id'] for r in assessment['results'] if r['status'] in {'undetermined', 'not_evaluated'}}
scope_targets = [dict(kind='workspace_path', value=p) for m in methods
                 if set(m.get('requirement_ids') or ()) & undetermined for p in m.get('scope', [])]
if expansion or not (gaps or scope_targets):
    break
targets = list({(t['kind'], t['value']): t for t in [*[t for i in gaps for t in i['targets']], *scope_targets]}.values())
```

（其余证据扩展与 `acquire_paths` 调用、`digest` 停止条件不变。）

- [ ] **Step 4: 跑测试确认通过**

Run: `.venv/bin/python -m pytest tests/tasks/test_acceptance_expansion.py tests/tasks/test_acceptance_batches.py tests/tasks/test_acceptance_feedback.py -q`
Expected: 全 PASS

---

### Task 4: 执行缺口自动转入重规划（Q2）

**Files:**
- Modify: `src/loom/autonomy/scheduling.py:299-303`（manual 模式抛出点附带 details）
- Modify: `src/loom/autonomy/planning.py`（work_gate + 新增 maybe_gap_replan；顶部 import 区）
- Modify: `src/loom/autonomy/plan_planner.py:75-77`（PROMPT 增加 execution_gap 说明）
- Test: `tests/autonomy/test_execution_gap_replan.py`（新建）

**Interfaces:**
- Consumes: `recovery.assess` 的 report（`dict(causes=[{code, details}], mode, source_key, original_objective)`）；`planning_state` / `stage_policy` / `wake` / `digest`（均已有）。
- Produces:
  - `ObjectiveCoordinator.maybe_gap_replan(self, db, aid, work, exc) -> bool`：谓词满足时追加 host `execution_gap` 答案、置 `revision_requested`、记录 `state['gap_replans']`（`[dict(fingerprint, at)]`）、`wake(agent)`、发 `plan.execution_gap.requested` 事件，返回 True；否则 False，无副作用。
  - 答案形状：`dict(type='execution_gap', producer='host', work_package_id, run_id, reason, satisfied=[{requirement_id, text}], gaps=[{code, reason, required_fact, suggested_action}], at)`；所有文本 ≤500 字符，satisfied ≤12 条，gaps ≤8 条。
  - 谓词（全部满足）：details 携带 recovery report；causes 含验收内容类（`business_violation`/`evidence_gap`/`evidence_unavailable`/`method_issue`/`definition_issue` 或 `ACCEPTANCE_` 前缀）且不含 `EXECUTION_UNKNOWN`/`ACCEPTANCE_BINDING_UNAVAILABLE`/`ACCEPTANCE_SOURCE_CHANGED`；agent 为 engine 2；工作包属当前未终止 stage 且 plan_id 匹配；state 无未消费 `revision_requested`；同 fingerprint 未请求过；当天 gap_replans 数 < `max_replans_without_progress`。

- [ ] **Step 1: 写失败测试**

新建 `tests/autonomy/test_execution_gap_replan.py`。夹具镜像 `test_unified_planning.py` 的 `unified`（`agent_plan_provider=lambda *_: proposal()`），辅助函数：

```python
def pause_with_acceptance_gap(service, sid, *, causes_kind='business_violation'):
    def blocked(state, emit, db):
        state['acceptance'] = dict(
            state='needs_repair', reason='Business rule contradicted',
            contract=dict(requirements=[dict(id='req-0', description='交付实现依据')]),
            results=[dict(requirement_id='req-0', status='violated', reason='Counterexample observed')],
            issues=[dict(kind=causes_kind, requirement_ids=['req-0'], reason='Counterexample observed',
                         required_fact='A correct result', suggested_action='Repair the outcome', targets=[])],
            decision=dict(reason_code='ACCEPTANCE_REPAIR_LIMIT'))
        state['run'] = dict(id='r1', state='suspended', reason='Acceptance did not pass',
                            active_seconds=10, steps=2, checkpoint={'saved': True})
        state['task']['state'] = 'paused'
    service.store.update(sid, blocked)
```

核心测试分两层。端到端（advance 两次：发布 stage + 派发，再 pause，再 advance 触发 recover→work_gate）：

```python
def test_acceptance_gap_requests_replan_without_touching_execution(unified):       # (a)
```

(a) 的断言要点：

```python
state = objective_planning_state(facade, aid)          # 读 agent_objective_planning 行的辅助函数
assert state['revision_requested'] is True and state['state'] == 'ready'
answer = state['answers'][-1]
assert (answer['type'], answer['producer']) == ('execution_gap', 'host')
assert answer['gaps'][0]['code'] == 'business_violation'
assert answer['run_id'] == 'r1' and answer['satisfied'] == []   # 该次无 satisfied 判据
assert any(r['fingerprint'] for r in state['gap_replans'])
work = facade.store.snapshot(aid)['work_packages'][0]
assert work['blocker']['details']['auto_replan'] is True
assert work['blocker']['code'] == 'EXECUTION_INPUT'          # 对外语义不变（Review Focus 5）
session = service.snapshot(work['session_id'])
assert session['task']['state'] == 'paused'                  # 执行层不被触碰
with facade.store.sessions.read() as db:
    kinds = [json.loads(r[0])['type'] for r in db.execute(
        "SELECT body FROM agent_events WHERE agent_id=?", (aid,))]
assert 'plan.execution_gap.requested' in kinds               # 事件即唤醒证据
```

谓词矩阵与健壮性用**直接调用** `facade.supervisor.unified.work_gate(aid, work, exc)` 驱动（构造带 `details=dict(recovery=...)` 的 ServiceError），不走完整调度：

```python
def test_same_fingerprint_requests_once(unified):                                   # (b) 连续两次同因调用只追加一条答案
def test_daily_gap_replan_cap_falls_back_to_blocker(unified):                       # (c) 预置两条当日 gap_replans 后不再请求
def test_execution_unknown_never_auto_replans(unified):                             # (d) causes 含 EXECUTION_UNKNOWN
def test_stale_stage_membership_never_auto_replans(unified):                        # (e) work.plan_id 与当前 stage 不符
def test_gap_replan_failure_still_parks_blocker(unified, monkeypatch):              # Review Focus 4：monkeypatch maybe_gap_replan 抛异常，blocker 照常写入且发 plan.execution_gap.error
def test_oversized_gap_content_is_clipped(unified):                                 # Review Focus 3：超长 reason/required_fact 截断到 500
def test_reconcile_releases_gap_request_when_works_already_succeeded(unified, monkeypatch):  # (f) 镜像 test_unified_planning.py:181 的 recorded-verdict 夹具：请求挂起期间当前 stage 全部成功 → reconcile 释放请求且不再调用 planner
```

另加 PROMPT 测试：

```python
def test_planner_prompt_explains_host_execution_gaps():
    from loom.autonomy.plan_planner import PROMPT
    assert 'execution_gap' in PROMPT and 'never close acceptance' in PROMPT
```

- [ ] **Step 2: 跑测试确认失败**

Run: `.venv/bin/python -m pytest tests/autonomy/test_execution_gap_replan.py -x -q`
Expected: FAIL——revision_requested 仍为 False（无自动请求）

- [ ] **Step 3: 实现**

1. `scheduling.py`：manual 模式第二处 raise 改为
   ```python
   error = ServiceError("Recovery needs external dependencies or unknown execution results handled first", 409, code=Code.EXECUTION_INPUT)
   error.details = dict(recovery=dict(causes=recovery_report['causes'], mode=recovery_report['mode'],
                                      source_key=recovery_report['source_key']))
   raise error
   ```
   （不带 `source`——内含整份 task/acceptance，会撑爆 blocker details。）
2. `planning.py`：`work_gate` 在 blocker 写入后调用 `self.maybe_gap_replan(db, aid, current, exc)`，返回 True 时给 `blocker['details']['auto_replan'] = True`（注意在比较/写入 blocker 之前完成标记）；`maybe_gap_replan` 调用包 `try/except Exception`，异常时发 `plan.execution_gap.error` 事件并吞掉（blocker 已保留原始失败）。
3. `maybe_gap_replan` 按 Interfaces 的谓词实现；satisfied/text 从 `self.store.sessions._load(db, work['session_id'])` 的 `acceptance` 状态读取（`results` + `contract.requirements` 文本映射），读取失败按空列表继续。
4. `plan_planner.py` PROMPT：在 skip_work 段落（第 75–77 行）后追加：
   ```
   Host execution_gap entries in answers report a terminated attempt's verified acceptance gaps: the unsatisfied
   criteria with their missing facts, plus the criteria that attempt already demonstrated. Re-plan the remaining
   criteria with a viable method or decomposition, or explain what must wait. Demonstrated criteria are observations
   from that attempt only and never close acceptance on their own.
   ```

- [ ] **Step 4: 跑测试确认通过**

Run: `.venv/bin/python -m pytest tests/autonomy/test_execution_gap_replan.py tests/autonomy/test_acceptance_recovery.py -q`
Expected: 全 PASS（`test_verifier_problems_remain_manual_without_reassembly` 钉住执行层不变）

---

### Task 5: 回归与文档收尾

**Files:**
- Modify: `docs/design/index.md`（设计文档条目已加，确认即可）
- Modify: `docs/design/2026-12-06-partial-completion-replan.zh-CN.md`（状态行改为"已实现"）

- [ ] **Step 1: 全量受影响套件回归**

Run: `.venv/bin/python -m pytest tests/tasks/ tests/autonomy/ -q`
Expected: 全 PASS；若失败先对照 memory 既有失败清单（test_end_to_end、test_execution_flow、test_stage_end_to_end、test_research_sources、test_concurrency 等），现象一致则点名记录、不当回归处理。

- [ ] **Step 2: 静态检查**

Run: `.venv/bin/python -m ruff check src/loom/tasks/business_assessment.py src/loom/tasks/success_contract.py src/loom/tasks/acceptance.py src/loom/autonomy/scheduling.py src/loom/autonomy/planning.py src/loom/autonomy/plan_planner.py tests/tasks/test_acceptance_expansion.py tests/autonomy/test_execution_gap_replan.py && git diff --check`
Expected: 无输出/通过

- [ ] **Step 3: 更新设计文档状态行**

`docs/design/2026-12-06-partial-completion-replan.zh-CN.md` 首行状态改为：`状态：已实现（2026-12-06）`。
