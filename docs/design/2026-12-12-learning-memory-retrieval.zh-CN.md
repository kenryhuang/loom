# Learning Memory 混合检索与决策反馈设计

首版实现的配置及限制见[运行指南](learning-memory-operations.zh-CN.md)。实际实现采用命名空间独立的 SQLite 事务索引、本地静态词向量和已有审计表。下文的远程服务、预算预留和多代发布属于后续设计。

2026-12-12 · 设计提案 · 代码基线 `1892f48` · 适用于 Loom Memory V2 与统一规划引擎

**决策摘要**　保留 SQLite Memory V2 对版本、来源和有效性的裁决权。先修正全文排序，再增加可选的向量召回。规划、执行、故障恢复共用一个检索入口，各自提供不同的查询和上下文预算。只有经过独立评价的使用结果才允许小幅调整后续排序。每一步都可以单独验证和回退。

本文中表结构、配置、接口、阈值和实验指标均为拟议设计。现有实现见[记忆治理](memory-v2.zh-CN.md)、[运行时记忆](runtime-memory.md)和下方源码链接。

## 1. 期望改变的三个决策

以“降低批量导入超时率”为例，同一条经验在不同决策点有不同用途。

| 时机 | 需要回答的问题 | 期望行为 | 验证方式 |
|---|---|---|---|
| 规划下一阶段 | 历次失败是否集中在写入环节？ | 看到过去并发落盘时等待锁的教训，优先安排能区分写入和网络瓶颈的调查 | 盲评计划是否覆盖关键风险，检查有没有新增未经授权的需求 |
| 执行与恢复 | 当前出现 `SQLITE_BUSY`，哪条经验适用？ | 精确匹配错误码，同时找回不同措辞的教训。先核对当前后端和事务行为，再决定如何处理 | 比较重复失败率、恢复后验收结果和调用开销 |
| 后续选择 | 哪条教训值得继续展示？ | 多次独立复核有帮助的版本在相似场景中小幅提前，修订版重新积累反馈 | 对比冻结策略下的排序和实际任务结果 |

该目标不会授权历史经验改变用户目标、工具权限、预算或验收条件。知识合并与事实置信度仍由现有治理流程维护。首版不引入自动执行工作流、模型微调、在线大模型重排或新的常驻数据库服务。

## 2. 基线与关键缺口

| 现有路径 | 需要保留或修正的行为 |
|---|---|
| [终态写入](../../src/loom/autonomy/results.py) 与 [Deep Eval 发布](../../src/loom/memory/ingestion.py) | 宿主直接写入执行结果，异步评估发布 facts、lessons、workflows。二者可能来自同一个 run，不能算两次独立验证 |
| [全文索引](../../src/loom/memory/repository.py) 与 [查询](../../src/loom/memory/query.py) | 七字段合并去重，中文二元组与英文词按 OR 匹配。当前先按置顶、审核、时间取 200 条，再按标题和摘要重排，旧的强相关项可能永远进不了候选 |
| [外部索引](../../src/loom/memory/indexes.py) | 有 outbox、版本回查、可选 LightRAG 适配器。普通 search 尚未调用外部索引，当前适配器会传完整 record，需要改为最小字段投影 |
| [统一规划](../../src/loom/autonomy/planning.py) | 默认 V2 读取交付证据和历史尝试，缺少单独的经验输入。旧版规划中的 build_snapshot 不能代表 V2 |
| [执行快照](../../src/loom/autonomy/context.py) 与 [请求边界](../../src/loom/llm/managed_step.py) | 自主执行按工作包目标检索，普通 Session 按目标和最近请求检索。保持快照复用，增加有界的错误和环境信号 |
| [使用反馈](../../src/loom/autonomy/method_feedback.py) | 目前按 record_id 关联，只有 memory_id/version_id 的报告可能漏记。相同 record_id 在不同评估中的引用也可能混淆 |
| [读取策略](../../src/loom/memory/store.py) | MemoryStore 没有向查询服务传 environment，带条件的记忆可能一直无法匹配。检索工具与自动注入需要共享同一可信环境 |

## 3. 组件和数据流

```mermaid
flowchart TD
    R[终态事实 / Deep Eval / 人工修订] --> A[(Memory V2)]
    A --> O[事务内 outbox]
    O --> W[后台索引发布器]
    W --> F[分字段 FTS5]
    W --> V[可选向量索引]
    P[规划 / 执行 / 恢复 / 主动搜索] --> Q[宿主生成查询]
    Q --> F
    Q --> V
    F --> C[按版本收集候选]
    V --> C
    C --> G[权威回查与适用性校验]
    A --> G
    G --> S[融合排序 / 去重 / 预算]
    S --> M[冻结 MemoryPacket]
    M --> D[规划或执行请求]
    D --> E[曝光 / 使用报告 / 结果 / 独立复核]
    E --> B[离线生成版本化排序信号]
    B --> S
```

- **权威库**保存原始观察、支持关系、不可变版本、人工操作和有效期。外部索引只返回候选身份及排名，提示中的文字从权威库生成。
- **检索服务**在一次请求内固定 namespace、环境、策略版本、索引代次和读取时间。不得跨 workspace 或从无作用域的规划请求搜索全库。
- **决策层**只消费冻结后的包。候选列表、向量、分数和未通过校验的记录留在诊断侧。
- **评估层**分别记录“已检索”“实际提供给模型”“模型报告使用”“结果已复核”。只用最后一类生成可上线的排序信号。

## 4. 核心接口与查询构造

保留 `MemoryStore.search(query, limit=6)`、`memory_search`、`memory_read` 的外部契约。新增内部 `retrieve(request) -> RetrievalResult`，由宿主传入 scope 和权限，工具参数仍只接受现有白名单。

```text
RetrievalRequest
  scope          workspace | session_id，由宿主按现有 namespace_id 解析
  purpose        plan | review | execute | recover | manual
  objective      当前具体目标
  signals        已校验的错误码、工具名、标识符、当前受阻条件
  environment    宿主观察到的白名单键值及其来源
  binding        agent/run/work/plan 标识、预算归属、请求边界 ID
  limits         条数、序列化字符、模型剩余 token、截止时间
  policy         策略版本和允许的召回通道

RetrievalResult
  packet         兼容现有 records/conflicts/instruction/source 与 packet_digest
  trace          query_digest、各路名次、排除原因、耗时、降级、策略与索引版本
```

| purpose | 形成查询的材料 | 建议最大条数 / 记录字符 | 重点 |
|---|---|---:|---|
| plan | 目标、未覆盖要求、当前可用能力 | 3 / 3000 | 风险、前置条件和曾有效的方法 |
| review | 当前阶段、缺口、最近受阻原因 | 3 / 3000 | 反例、避免重复无效尝试 |
| execute | 工作包目标、已绑定资源的类型、关键标识符 | 6 / 6000 | 可操作的事实和方法 |
| recover | 原目标、工具名、规范化错误码及失败摘要 | 6 / 6000 | 失败教训与适用条件，替换原包 |
| manual | 模型明确提交的 query | 1–6 / 6000 | 独立搜索，不改写自动查询 |

1. 优先使用用户目标和当前阶段缺口。普通 Session 继续保留最近两次请求用于理解“继续”。自主 Agent 使用已绑定工作目录，无工作目录的执行限定当前 Session，规划缺少两者时直接返回空包。
2. 从结构化的工具结果提取首个新错误签名 `(tool, error_code, normalized_family)`。过滤凭证、用户数据、随机 ID、长路径和整段日志。信号不足时沿用目标。每个 run 最多触发 3 次额外自动恢复查询，相同故障连续出现只查一次，恢复成功后清除故障上下文。
3. 环境键由宿主提供，例如运行时、实际后端、经验证的版本和分支。未知条件不推断为满足，类型按统一规范比较。用户文本或模型不得自行声明环境或 namespace。无可信来源时只允许无条件版本。
4. 词法查询保留标识符，语义查询用短自然语言描述目标与障碍。去掉仅由模板产生的重复文字。未经允许不向外部服务发送原始 prompt、工具输出、引用、源码及历史对话。

## 5. 两路召回

### 5.1 词法通道

每个 namespace 使用独立、可重建的本地索引文件，按哈希生成路径，限制与服务数据目录相同的访问权限。隔离各工作区词频统计，避免其他项目挤占候选名额。旧 `memory_fts` 继续维护，供兼容、Library、后台整合与紧急回退使用。

```sql
CREATE VIRTUAL TABLE fts_ranked USING fts5(
    version_id UNINDEXED, title, summary, scope, trigger_text,
    preconditions, steps, tags, identifiers, tokenize='unicode61'
);
CREATE TABLE lexical_keys(
    version_id TEXT PRIMARY KEY, fts_rowid INTEGER UNIQUE NOT NULL,
    content_digest TEXT NOT NULL
);
```

**建索引**　分字段处理文本，中文保留二元组，拉丁文本统一大小写并提取词。保留重复词频，每字段限制长度。将错误码、文件名和函数名同时生成规范化整词及拆分词。完整标识符以带前缀的十六进制 UTF-8 编码写入 identifiers，避免点、斜线和下划线被再次切分。规范化版本写入索引指纹。

**查询**　先保留明确的错误码和标识符，再从目标和信号中按字段优先级、词频区分度选择最多 128 个去重词。过滤“解决”“处理”等泛词，不能只凭泛词命中。对每个词做 FTS 字面量转义，禁止拼接原始 MATCH 表达式。无有效词时跳过词法通道。数字、符号和短代码走标识符通道。

```sql
SELECT version_id, bm25(fts_ranked, 0, 5, 3, 1, 4, 3, 2, 2, 8) AS relevance
FROM fts_ranked
WHERE fts_ranked MATCH ?
ORDER BY relevance ASC, version_id ASC
LIMIT ?;
```

这里的权重依次对应建表列，首列不参与索引。SQLite FTS5 的 BM25 数值越小越靠前。**先按匹配质量选候选**，时间和人工标记不再预先截断候选。明确错误码查询额外保留最多 5 个完整标识符匹配，合并进词法列表并去重，不作为第三路重复计分。

### 5.2 语义通道

首版建议用独立 SQLite 文件存归一化 float32 向量，按 namespace 和模型指纹分区。小规模先做精确点积检索，得到可复测的基准。仅当实际规模或延迟超过预算，再引入近似最近邻索引，与精确结果对比 Recall@50。暂不引入独立向量数据库或图谱服务。

- 复用 [knowledge/store.py](../../src/loom/knowledge/store.py) 的 embedding profile、批量请求、向量合法性和归一化逻辑，抽出共享客户端。保持知识库文档和 Memory 版本的身份与存储隔离。[LightRAGMemoryAdapter](../../src/loom/memory/indexes.py) 留作可选实验通道。
- 一条版本对应一条向量。按固定模板编码 kind、标题、摘要、触发条件、适用范围、前置条件与流程关键步骤。保留否定、版本、失败原因的不确定性。太长时先缩减步骤，禁止截断改变条件含义，无法安全表示时只走词法通道。
- `fingerprint = digest(provider_id, endpoint_id, model_revision, dimension, normalization, template_version, redaction_version)`。查询和文档必须使用同一向量空间。长度、维度、有限性和非零范数不合格时拒绝该批结果，禁止混用不同指纹。
- 建议表 `vectors(version_id PRIMARY KEY, content_digest, input_digest, dimension, vector_blob)`。批量顺序扫描，用有界堆取内积最高的候选。为每个指纹在独立标注集上校准最低相似度，未校准只允许影子模式，避免强行返回最近但无关的内容。
- 默认关闭远程 embedding。启用时单独声明允许发送的字段、服务端点、预算和可用命名空间。无授权或没有可用配置时走本地全文。Library 浏览、详情、历史读取不发起模型请求。

### 5.3 增量发布、一致性和删除

复用 [Repository.bump](../../src/loom/memory/repository.py) 在权威事务内写入的 `memory_outbox` 以及 `memory_index_state`、`memory_index_entries`。扩展 [MemoryIndexProjection](../../src/loom/memory/indexes.py) 的发布协议，增加无网络的词法适配器和向量适配器。

1. **全量构建**。在一致快照捕获 namespace 的最大 outbox ID 与待建版本清单。分批读取不可变内容，生成新代索引，随后重放该 ID 之后的变更。全量重建不能依赖旧 outbox 仍完整保留。
2. **增量更新**。按 `(namespace, backend, fingerprint)` 单写者租约顺序处理。每批按 version_id 去重，重读权威状态，执行幂等 upsert/delete。索引可以包含未来适用、条件受限和争议版本供候选发现，最终适用性由读取时检查。拒绝、撤回、失去全部来源或已重定向的版本进入删除路径。已过期的内容定期清理。
3. **原子发布**。批次带预期水位与 fencing token，先持久化不可变新代或事务快照，再在权威库对水位做比较交换，提交活动代指针和变动条目的 digest。未改动条目保留上次写入代次，不能要求所有条目都等于最新批次号。读者固定一个已提交代次，旧代等待读者释放后回收。崩溃遗留代次可重放或清除，失败不推进水位。
4. **新鲜度**。词法索引落后时对未发布版本用同步维护的旧 FTS 补查，按版本去重并标记降级。积压超过 200 个版本或无法证明水位连续时回退整个词法请求。向量落后仅影响语义覆盖。时间边界和依赖关系在最终回查时计算，定时核对漏删、重新生效和无 outbox 的变化。
5. **撤回优先**。源被删除或人工拒绝后，即使发布器完全停止，下一次读取也必须拒绝旧命中。清除缓存、派发物理删除并记录延迟，对备份、外部服务保留期和不可删除副本单独披露。不能保证按要求删除的外部提供方不得启用。

## 6. 统一校验、融合和上下文选择

### 6.1 读取顺序

1. 两路并行取候选，每路目标 50 个合格版本。按 namespace、version_id、索引绑定及 content_digest 回查。外部查询在数据库事务外完成。
2. 在同一权威读快照中复用 [query.py](../../src/loom/memory/query.py) 的过滤规则与依赖检查。确认 runtime_v2、无重定向、当前支持、时间窗口、复核时限、无 runtime_blocked、条件匹配、依赖有效且无环。冲突组独立生成最多 3 条警告，不注入争议主张。外部文本永不进入包。
3. 删除失效项后按原序重编号。候选不足时允许有界扩页，每路最多扫描 300 个候选。扩页后统一重做最终校验，跨代或超时使用已验证子集。无可用记录时允许空包。权威库异常时不给任何缓存历史内容。
4. 以 version_id 融合。同一 memory_id 出现多个可用版本时选择与当前环境最吻合的版本，无法区分且结论冲突时只报冲突。每个来源 run 的宿主执行记录最多 1 条，优先保留包含适用条件的独立教训，避免重复占用预算。

### 6.2 初始排序公式

先做最低相关性过滤，再按倒数排名融合（RRF）。下面参数是可调起点，必须同策略版本一起冻结。

```text
base = sum(w_i * 61 / (60 + rank_i)) / sum(w_i for enabled_and_healthy_channels)
score = base * (1 + exact + human + purpose_fit + utility)
```

- 词法和语义权重初始均为 1，名次从 1 开始，未命中通道对分子贡献 0。仅在一次请求内比较，不跨模式比较裸分数。
- `exact` 为准确命中明确错误码或完整标识符的 0.10 奖励。恢复场景优先为最强的合格精确错误码命中保留 1 个名额。
- `human` 对已置顶、已确认或已纠正取最高奖励 0.08、0.04 或 0.04。置顶只在合格且相关的候选内生效。此处改变了现有置顶绝对优先语义，先在影子对照中单独报告被挤出的置顶项，切换前更新 UI 文案。
- `purpose_fit` 对匹配当前故障触发条件的 lesson，或匹配当前任务约束的 workflow 加 0.04。仅有类别相同不加分。
- `utility` 默认为 0，第 8 节的独立反馈通过试验后限制在 ±0.05。平分时依次按人工标记、独立支持数、观察时间、version_id 排序。无观察时间排后。
- 只有泛词、向量低于校准阈值或明显不适用时不返回。禁止依靠额外加分复活被排除的记录。按序整条装包，保留 source、scope、conditions、confidence、validation、必要限制和冲突。无法完整装入则跳过，禁止截掉反例后注入。

例如某条教训在两路分别排第 8 和第 2，基础分约 0.9405。另一条只在词法排第 1，基础分为 0.5。若后者匹配本次精确错误码，恢复预留位仍可保住它。该例也说明双路命中优势很大，必须单独检查错误码及稀有标识符的回归。

### 6.3 一次检索示例

工作包目标是“降低批量导入超时率”，工具刚返回 `SQLITE_BUSY`。宿主已确认后端为 SQLite，尚未确认部署版本。下列候选和名次用于说明算法。

| 候选 | 词法 / 语义名次 | 权威检查 | 最终处理 |
|---|---|---|---|
| A · SQLITE_BUSY 曾出现在批量写入阶段 | 1 / 未命中 | 已证实来自同工作区，条件满足 | 保留精确错误码位，提醒检查当前错误来源 |
| B · 并发落盘时长事务曾阻塞其他写入 | 8 / 2 | 支持有效，触发条件吻合 | 高分教训，提示先核实锁等待与事务边界 |
| C · 某个旧版本上的配置规避方法 | 2 / 1 | 要求具体版本，当前未知 | 排除，不能按语义相似度绕过条件 |
| D · 删除来源后仍残留的高分旧向量 | 未命中 / 3 | 已无有效支持 | 排除并通知发布器清理 |

名次列展示各通道的原始顺序，实际计算前按 6.1 节重新编号。最终模型看到 A、B 的摘要、限制和版本引用。若它核实了当前锁等待，并在检查后报告采纳 B，系统记录动作与结果。只有复核认定 B 确实帮助本次诊断，才增加 B 在恢复场景的 helpful 计数。即使最终导入成功，A 也不会连带加分。

## 7. 接入规划与执行

### 7.1 统一规划引擎 V2

在 [ObjectiveCoordinator.advance](../../src/loom/autonomy/planning.py) 获取规划租约后、数据库事务外查询。先让 `prepare_evidence → fit_payload → model_context` 完成原有证据投影，再从实际剩余输入预算加入 `memory_context`。空间不足优先减少记忆，不能挤出验收证据、用户要求或当前阶段合约。

- 规划提示允许根据经验识别需要核实的假设、前置条件、失败风险及调查顺序。保持工作包描述面向结果。经验不能创建 requirement、声称覆盖已完成、直接生成验收凭证或授权执行。
- 记忆不写入 `evidence[]`、`source_refs`、`acceptance_support` 或依赖输入。更新 [规划协议](../../src/loom/autonomy/plan_compiler.py) 与校验，允许单独的可选 `memory_refs[]`，只接受本次包中存在的版本对，记录受影响的规划选择。保留旧协议解析，递增协议版本。
- 将**最终发送的包**和决策引用保存到 `plan_input` 及规划运行记录。恢复已有 decision 时加载原快照并核对摘要，不得先用新检索覆盖原 input_snapshot_ref。旧决策没有包则视为空。
- 保持 `input_key` 的业务触发语义。普通记忆新增、索引追平、反馈刷新不唤醒规划器。提交时在同一事务复核已引用版本，若撤回或失效，将草案标为 superseded，释放租约，在原业务触发下允许一次不带记忆的重试。重试使用独立 attempt 身份，保留旧草案，防止同一 rid 循环。已提交计划不因排序变化被重写。

### 7.2 执行和恢复

自主 Agent 在 [build_snapshot](../../src/loom/autonomy/context.py) 中调用统一检索，由 [RuntimeMemory.attach](../../src/loom/memory/runtime.py) 原样消费，禁止重复查询。普通 Session 由 attach 直接检索。对于自主执行，扩展 `agent_context` RPC，由服务端依据当前 run 的已完成操作和绑定提取信号。普通执行由宿主从已提交的 observation 构造相同格式。

- [before_llm](../../src/loom/llm/managed_step.py) 是自动包唯一替换边界。查询材料变化、授权变化、知识 epoch、失效时间边界、策略或索引代次变化时重新选包。缓存命中仍需检查当前可用性。工具回放及未完成的模型交换沿用既有决策，下一次新请求再刷新。
- 自动包只通过一次 `deep_eval_memory` 消息传递，继续标记为不可信历史参考。可选工具仍遵守 harness 白名单和工具预算。明确的 `memory_read` 保留历史版本读取能力和状态提示，不能把历史读取重新登记为当前有效。
- Agent 的远程 embedding 经服务端预算和鉴权入口统一处理，执行进程只传受限查询和绑定。复用 worker 到服务的 RPC，禁止将服务密钥写入描述符、提示或 trace。独立 CLI 默认仅本地全文读取，不启动发布器或外部调用。
- 每次新请求前检查序列化后的整体字符与 token 预算，包括政策文本、冲突提示和上下文。先丢低分记录再丢普通记忆包，保留显式指导和当前任务。现有 6000 字符限制只覆盖 records，不能把它当作总 token 上限。

## 8. 反馈如何改变下一次选择

### 8.1 统一身份和事件

新增只追加事件表 `memory_decision_events`，以 `event_id` 幂等写入。字段包括 namespace、agent、run 或 plan_run、request_id、packet_id、memory_id、version_id、purpose、phase、disposition、source_group、action_refs、review_origin、policy_version、created_at。一次请求可有多条记录，唯一键覆盖请求、版本、事件类型与稳定操作 ID。修正事件引用原事件，不覆盖历史。

| 阶段 | 可信来源 | 对排序的影响 |
|---|---|---|
| retrieved | 检索器返回候选或包 | 只诊断召回 |
| exposed | 最终 provider 请求或工具结果确实携带该版本 | 计算曝光，未发送、被裁剪和影子结果均排除 |
| reported | agent_record_use、规划 memory_refs | 记录采纳、拒绝与原因。采纳需校验本 run 完成的调用，规划则校验本次决策 |
| outcome | 宿主落库的验收、失败类型、成本、是否再次失败 | 评估任务结果，不能由整体成败推断单条记忆有用 |
| reviewed | 人工复核或有独立可重复验证的对照评估 | 才可形成 helpful、harmful 或 unknown 标签 |

修复 [record_use](../../src/loom/autonomy/context.py) 与 [method_feedback.reconcile](../../src/loom/autonomy/method_feedback.py) 的身份关联。统一使用 `(namespace_id, memory_id, version_id)`，并检查确实在该次自动包或可见工具结果中出现。旧引用按 `(namespace, evaluation_id, record_id, content_digest)` 回查曝光快照，只在唯一映射时归并。歧义标为 unknown，不能把旧版本使用归给最新修订。保留原始事件和因果状态 `unknown`。

### 8.2 有界的排序反馈

按 namespace、版本、purpose 与受控任务族分组。以独立任务根去重，同一目标重试、同一 trace 的多次复盘和重复报告只计一次。标签冲突暂记 unknown。规划反馈不外推给执行。同一记忆发生修订、合并、拆分后不自动转移分数。

```text
h = 独立 helpful 根数
d = 独立 harmful 根数
n = h + d
utility = 0                              当 n < 10 或反馈策略未发布
utility = 0.05 * (h - d) / (n + 20)      其余情况
```

例如 h=12、d=3，调整为 +0.0129。未采纳、模型自评、任务成功、被检索次数均不作正负标签。严重错误直接提交人工复核或争议处理。新增排序信号不能替代失效处理。反馈只在离线批次生成，保存训练截止时间、集合摘要、策略版本、评测报告和上一版指针。撤销复核或删除来源后及时停用受影响分组，重新计算。

先观察曝光位置和长尾覆盖，离线评估被频繁展示的记忆是否挤出新经验。试验按任务根固定分组，共享 workspace 时以 workspace 分组或冻结只读语料，防止两组相互写入。试验只估计**策略整体效果**，不宣称单条记忆有因果收益。

## 9. 运维、预算与配置

下列为拟新增的服务侧配置示例，尚未接入解析器。升级时默认 `legacy`。任一新通道可独立停用，无需清空知识。

```yaml
memory_retrieval:
  mode: shadow                 # legacy | shadow | lexical | hybrid
  shadow_target: lexical       # lexical | hybrid
  planner_enabled: false
  recovery_enabled: false
  feedback_policy: "off"       # off 或已发布的策略 ID
  lexical_candidates: 50
  vector_candidates: 50
  embedding_profile_id: null
  remote_embedding: false
  remote_namespaces: []
  vector_deadline_ms: 200
  max_recovery_queries_per_run: 3
```

- **影子模式**只异步记录新旧比较，生产请求继续用旧包。额外费用、权限和删除策略与正式模式相同。开启 hybrid 要求明确的 profile、固定模型版本、校准结果及预算来源。配置不全时展示原因并运行 lexical。
- **费用**复用 [BudgetLedger](../../src/loom/autonomy/budget.py) 的 reserve/settle。查询按调用 Agent 归属，后台建索引按来源绑定计费，明确区分 query 与 index。缺少归属的共享历史回填使用单独显式额度，否则延后。跨 Agent 批次不得混账。按请求身份幂等预留，提供方未返回用量时保留估算，已发出的超时请求也记账。禁止收到暂停后新增调用。
- **延迟**向量通道独立超时，复用短时查询向量缓存，按 namespace、查询摘要、授权和指纹隔离。同一请求合并并发调用。连续故障后短时熔断，后台限速探测，禁止在模型请求前连续重试。全文路径不依赖外部服务。
- **降级**向量超时、模型变化或预算不足 → 新全文；新全文损坏或未就绪 → 旧全文；权威库不可用 → 空包并记录原因。权限、作用域和有效性校验在所有回退路径均适用。只读接口继续返回明确错误，禁止用其他 namespace 或过期缓存填充结果。
- **可观测性**Learning 页面增加索引进度、水位差、最后成功时间、降级原因、各路贡献、实际曝光和已复核使用情况。Trace 用 request_id、packet_digest 和版本引用连接决策。默认不持久化明文查询、向量和完整落选文本，审计快照沿用原访问权限。按保留策略清理诊断数据和派生缓存。

## 10. 评测、发布和回退

### 10.1 离线基准

构造至少 300 条人工标注查询，覆盖中英文、同义改写、跨语言、短错误码、路径、过期、条件缺失、冲突、无相关记录及大工作区。每条记录保留查询时刻、namespace、可信环境、候选版本与 0–3 级相关性。标注池取各方案候选并集加随机样本，隐藏来源、排名和模型。按时间和来源根划分开发与盲测集，屏蔽当前 run 及未来产生的知识。恢复历史时需重建当时的支持与审核状态，无法重建时只使用冻结快照。

| 对照 | 要回答的问题 |
|---|---|
| 旧 FTS → 分字段 BM25 | 200 条截断与无关泛词问题是否解决？ |
| BM25 → 向量单路 → RRF 混合 | 同义召回的提升是否值得延迟与费用？ |
| 混合 → 加场景信号 → 加反馈 | 哪一项独立改善最终装包质量？ |
| 同一执行策略，切换规划记忆 | 是否减少遗漏前置条件、重复调查和无效工作包？ |
| 同一规划策略，切换恢复记忆 | 相同错误重复率、完成成本和验收结果如何变化？ |

**建议发布门槛，尚无实测结论**

- 作用域泄漏、已撤回内容注入、伪造验收引用、未授权外发、回放重复执行均为零。任一出现立刻停用相关路径。
- 在有相关答案的盲测集上，候选用 Recall@50，最终包用 nDCG@6，规划用 nDCG@3。无答案单独报告错误注入率。混合相对 BM25 的语义子集 Recall@50 目标提升至少 10 个百分点，总体 nDCG@6 不下降，错误码 Top-1 下降不超过 1 个百分点。报告样本量、置信区间、各语言和长尾切片，样本不足不自动放量。
- 在相同硬件按 1k、10k、100k 版本测试冷启动、热查询、并发与持续写入。10k 初始目标为本地全文 P95 ≤ 80ms、混合请求 P95 ≤ 300ms。同步记录向量维度、超时率、索引落后、内存峰值与计费量，禁止只统计成功请求。
- 在线先冻结策略做小规模对照，按实际触发分母报告规划盲评价、任务验收率、同错误再次出现率、恢复到验收的调用数、每次成功的 token 和费用。预先登记最小可检测效果与停止条件。主要指标改善且验收率、成本满足预设容忍区间才推广，曝光率和采纳率仅作诊断。

### 10.2 分阶段交付

| 阶段 | 改动与建议落点 | 通过条件及回退 |
|---|---|---|
| P0 基线 | `memory/query.py` 拆分校验与打包，`autonomy/context.py` 和 `method_feedback.py` 修复版本关联，增加离线回放器 | 固定输入复现旧包、用量与作用域测试通过。新事件仅旁路记录 |
| P1 全文 | `memory/indexes.py`、新增 `memory/lexical.py` 和发布器，按 namespace 重建 | 影子对照通过后切 lexical。保留旧索引，全量失败切 legacy |
| P2 决策 | `autonomy/planning.py`、`plan_planner.py`、`plan_compiler.py`、`memory/runtime.py` 与服务 RPC | 先分别开启规划和故障恢复，分别对照；不依赖向量。关闭开关继续原有执行 |
| P3 语义 | 新增 `memory/vector.py` 与 `memory/retrieval.py`，复用 embedding 客户端和预算，加入 RRF | 只在校准达标的命名空间启用。关闭语义通道保留 lexical |
| P4 反馈 | 新增离线反馈聚合、策略登记与 Learning 诊断视图 | 等独立复核充足后试验；撤回策略指针即令 utility 归零 |

数据库遵守 [schema.py](../../src/loom/memory/schema.py) 的离线升级约束。新增事件表、索引发布租约和策略元数据采用增量 DDL，升级前备份并在副本验证，服务启动只检查小型元数据。索引重建异步执行，不扫描历史大 JSON 阻塞启动。切换前核对数量、摘要、删除与水位，保留上一代和旧读取逻辑。回退时停止新发布者、恢复策略和读路径，保留已发送快照与历史引用，不反向改写记忆。

### 10.3 必测场景

- 排名与语言：旧的强匹配排在 200 条新弱匹配之前，单个泛词不触发，同义无交集、整词错误码、包含 MATCH 语法的用户输入和零结果。
- 一致性：跨作用域同名、环境缺失、过期边界、依赖环、争议、人工纠正、合并、删除一个或全部来源、旧向量高分命中及查询期间撤回。
- 故障：建库中途重启、双发布者竞态、代次切换、超时、维度变化、无预算、向量损坏、权威库读失败、CLI 只读。
- 决策：无工作区规划、规划超长、历史引用冒充交付证据、恢复已有 decision、工具回放、重复错误抑制、模型请求中仅有一个包。
- 反馈：同 record_id 不同 evaluation、仅版本对报告、引用未曝光版本、任务失败但教训有效、同源重试、撤销标签、冷启动和未经授权的策略切换。

## 附录：最小可复现实验

以下 Python 片段在仓库根目录执行，复用上文两段 SQL。只验证 SQLite 排序、简单的排名融合与单通道回退。向量名次为手工输入，不能据此推断真实语义模型质量。

```python
from pathlib import Path
import re
import sqlite3

doc = Path("docs/design/2026-12-12-learning-memory-retrieval.zh-CN.md").read_text()
ddl, search = re.findall(r"```sql\n(.*?)\n```", doc, re.S)
db = sqlite3.connect(":memory:")
db.executescript(ddl)

def add(version, title, summary):
    db.execute("INSERT INTO fts_ranked VALUES(?,?,?,?,?,?,?,?,?)",
               (version, title, summary, "", "", "", "", "", ""))

add("old", "sqlite busy", "transaction failure")
for i in range(250):
    add(f"new-{i}", "sqlite", "general notes")
query = '"sqlite" OR "busy"'
rows = db.execute(search, (query, 50)).fetchall()
assert len(rows) == 50 and rows[0][0] == "old"
assert db.execute(search, ('"unknown"', 50)).fetchall() == []

def rrf(*ranks):
    return sum(61 / (60 + rank) for rank in ranks if rank) / len(ranks)

assert rrf(8, 2) > rrf(1, None)
assert rrf(1) == 1
print("OK", rows[0][0], round(rrf(8, 2), 4))
```
