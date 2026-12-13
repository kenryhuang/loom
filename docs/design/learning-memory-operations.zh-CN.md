# Learning Memory 运行指南

适用于 Memory V2 服务目录。相关设计见[混合检索与决策反馈](2026-12-12-learning-memory-retrieval.zh-CN.md)。这里列出当前代码实际支持的配置。检索升级独立于记忆提取、人工标注、Library 浏览和知识整合。

## 1. 启用与回退

默认沿用 legacy 检索。将以下 JSON 保存到 `loom serve --data-dir` 指定目录的 `memory-retrieval.json`，与 `service.sqlite` 同级。示例启用分字段全文检索、统一规划和执行恢复。

```json
{
  "mode": "lexical",
  "planner_enabled": true,
  "recovery_enabled": true,
  "lexical_candidates": 50,
  "vector_candidates": 50,
  "vector_deadline_ms": 200,
  "feedback_policy": ""
}
```

启动服务时根据模式加载后台发布器。已有历史库仍遵循 [Memory V2 离线迁移流程](../review/2026-11-13-memory-offline-migration.zh-CN.md)。本功能不要求导出或重写已发布的记忆内容。由 legacy 切到新模式需重启服务以启动发布器。也可以用以下命令预构建和检查索引。

```sh
DB=.loom/service/service.sqlite
uv run python -m loom.memory.admin --database "$DB" sync
uv run python -m loom.memory.admin --database "$DB" status
```

| 模式 | 运行时行为 |
|---|---|
| legacy | 现有 SQLite FTS5 与关键词排序。两个决策开关默认关闭 |
| shadow | 仍返回旧包，后台按配置对照新排序，禁用新增规划与恢复注入。每进程最多一个对照，繁忙时跳过，比较结果见 `loom.memory.retrieval` 的 INFO 日志 |
| lexical | 分字段 FTS5 与 BM25，单独保留完整标识符，人工标记对合格结果加权 |
| hybrid | 词法与本地向量候选按版本回查，按 RRF 合并，应用受限加分和版本去重。向量不可用时保留全文 |

无效配置会警告并使用默认策略。回退时替换成 `{"mode":"legacy"}` 并重启服务。保留旧 FTS、历史版本和当时发出的请求快照。新排序不修改原有的事实置信度、人工操作和验收记录。

## 2. 索引与边界

- 派生索引位于服务目录的 `memory-index/`。每个 workspace 一个 SQLite 文件，未绑定工作区时按 session 隔离。文件仅包含派生检索内容，仍须按服务数据保护。文件名由库名与 namespace 哈希生成。
- 首次同步从当前投影重建，后续按 `memory_outbox` 中的版本变化增量更新。每个文件通过 SQLite 单写事务原子提交 FTS、向量和水位。服务每两秒检查一次。若权威 epoch 与索引不一致，整个请求退回旧查询。Learning 页面显示运行时索引状态，Library 搜索继续使用原筛选逻辑。
- 所有候选须在权威库复核作用域、内容摘要、证据支持、有效期、冲突、依赖及环境要求。运行期自动提供宿主的 `platform`（Python 的 `sys.platform`），未知条件排除。到期按读取时刻判断，索引物理清理可滞后。恢复旧数据库备份时，先停止服务并执行 `rebuild`，避免复用另一条历史的索引。
- `rebuild` 强制重建所有 namespace。SQLite 文件本身无法打开时，停服后隔离 `memory-index` 目录再重建。不要移动或删除 `service.sqlite`。索引落后时的 `index_not_ready` 与向量不可用时的 `vector_unavailable` 可在包的 `retrieval` 字段查看。
- 规划最多 3 条、记录合计 3000 字符。执行最多 6 条、合计 6000 字符。缺少工作区的规划不会聚合 Session。可选 `memory_refs` 仅允许本次提供的版本对，不能填入 `source_refs`。提交时撤回的引用触发无记忆重试。普通知识更新不会反复唤醒规划器。
- 运行期从已完成的工具失败观察中提取工具名、错误码和形如 `SQLITE_BUSY` 的标识符。每个检查点观察序列最多取三种故障签名。重复故障沿用相同查询，成功观察会清除提示。不会把整段报错放入检索请求。

## 3. 可选向量通道

当前采用**离线静态词向量**。服务端和执行 worker 使用同一可读的本地模型文件，按需安装 `uv sync --extra memory-vectors`，运行时保留该 extra。无需外部向量服务。没有接入远程 embedding、LightRAG 或自动下载模型。

在上面的配置里改为 `"mode": "hybrid"`，增加以下两个字段。阈值仅用于示例，应按本地语料校准。

```json
{
  "vector_model": "/absolute/path/to/embeddings.npz",
  "vector_min_score": 0.8
}
```

文件由两个 NumPy 数组组成。使用已有可信词向量导出，禁止对象数组和 pickle。

```python
import numpy as np

def save_model(filename, vocabulary):
    # vocabulary 将分词后的字符串映射为等长、有限的浮点向量
    np.savez(filename, tokens=np.asarray(list(vocabulary), dtype=str),
             vectors=np.asarray(list(vocabulary.values()), dtype=np.float32))
```

`tokens` 必须是一维无重复 Unicode 数组，`vectors` 的形状为 [词数, 维度]，维度 1–8192。词表需覆盖小写英文词和中文二元组，详见 [terms](../../src/loom/memory/lexical.py)。模型按词向量均值做 L2 归一化，使用 float32 精确点积扫描。词表外查询、无阈值、文件变更或超时均可回退。替换模型文件应使用原子替换并重新同步。扫描预算不含进程首次导入 NumPy 和冷加载模型的全部成本。

## 4. 离线评测

使用冻结的脱敏数据副本，按原工作区绝对路径选择 namespace。无工作区时用 `--session <session_id>` 替代 `--workspace`。样本文件为 JSON 数组，相关性按版本标注 0–3，空对象表示预期无命中。

```json
[
  {"query":"检查导入超时", "purpose":"plan", "relevance":{"mv:替换成实际版本":3}},
  {"query":"SQLITE_BUSY", "purpose":"recover", "relevance":{"mv:替换成实际版本":2}},
  {"query":"无关请求", "relevance":{}}
]
```

```sh
uv run python -m loom.memory.admin --database "$DB" evaluate --workspace "$PWD" --input cases.json
```

输出三种策略的 Recall@50、最终装包 nDCG、无答案误注入率、P95 和 fallback 数。缺少向量模型时 hybrid 的结果包含降级，不能作为语义能力的测量。对比时固定快照和模型，分开统计不同语言、错误码和不同决策场景。没有代表性人工标签时，不自动推广新策略。

## 5. 发布或撤销排序反馈

```sh
uv run python -m loom.memory.admin --database "$DB" reports --workspace "$PWD"
uv run python -m loom.memory.admin --database "$DB" publish --workspace "$PWD" --input reviews.json
```

`reports` 提供使用记录 ID 和决策信息。独立人工复核后准备完整的 `reviews.json`。仅由有权管理该服务目录的人操作。命令检查标签声明及关联关系，不认证复核者身份。

```json
[
  {"use_id":"use_替换为报告ID", "origin":"human", "label":"helpful", "reason":"逐项对照工具证据，确实定位了锁等待"}
]
```

- 标签为 `helpful`、`harmful` 或 `unknown`。执行报告要求实际请求中出现、关联已完成的工具调用、已采纳且有本次执行结果。规划报告要求已提交的决策明确引用对应版本。未报告、任务成功或单纯出现不产生奖励。
- 按 namespace、purpose、version_id 隔离。执行按 Goal 去重，规划按长期目标去重。相同根出现矛盾标签时不计分。至少 10 个有效根后，加权幅度为 `0.05 × (正例数 - 负例数) / (20 + 有效根数)`。
- 发布命令在 `memory_events` 保存不可变批次并返回 `feedback_policy`。评估通过后才将该 ID 写入配置启用。批次只对发布时指定的作用域生效。撤销时清空该字段或恢复旧 ID。修订、合并、拆分后的新版本不会继承旧版本权重。若复核依据失效，请撤下对应批次并重新发布。

