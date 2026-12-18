# Evolving Profile v7 架构

[English](ARCHITECTURE-v7.md) · [v6 架构](ARCHITECTURE-v6.md) · [更新日志](../CHANGELOG-7.0.md)

v6 的四根支柱（统一模型路由、事件驱动调度、事件总线与双时态投影、代码与数据分离）在 7.0 里原样保留。
7.0 在它们之上加了一条**闭环**：写进去的东西有生命周期，读出来的东西带标注，送出去之后有回执，回执能变成信号，信号能被评测和效用统计吃掉，
评测的结论再回头约束"替模型做判断"的机制。本文按这条闭环说明各部分各自做什么、开关在哪、证据边界在哪。

> 默认值以代码与随附配置为准；逐项开关见 [CONFIG-REFERENCE-中文.md](CONFIG-REFERENCE-中文.md)。
> 标"默认关"的部分带开关交付，数据不足以证明有效，见 [证据边界](../CHANGELOG-7.0.md#证据边界)。

## 全链路

```mermaid
flowchart TB
    subgraph W["写入"]
        IN["宿主转录 / 导入"] --> RET["保留与提取<br/>(同来源逐字重导入不重复写)"]
        RET --> AUTH["来源权威等级<br/>转述不升权，衍生取上游最低"]
    end

    subgraph S["取代判定与存储"]
        AUTH --> CAND["确定性候选<br/>同主体 + 同属性槽 + 值不同"]
        CAND --> JUDGE["受预算管控的模型裁决<br/>+ 权威闸门"]
        JUDGE -->|取代| CHAIN["旧值指向新值<br/>superseded_by_id"]
        JUDGE -->|并存 / 冲突| KEEP["并存或标冲突"]
        CHAIN --> DB[("PostgreSQL + pgvector<br/>原始层只追加，不物理删除")]
        KEEP --> DB
        DB --> MM["心智模型<br/>条目化分页，单页 ≤ 1 万字符"]
    end

    subgraph R["检索各臂"]
        Q["提问 + 可选 as_of / include_superseded"] --> A1["语义臂<br/>(可选精确扫描)"]
        Q --> A2["关键词臂<br/>(可选中文二元组列)"]
        Q --> A3["图臂"]
        Q --> A4["时间臂"]
        Q --> A5["数值臂 (可选)"]
        DB --> A1
        DB --> A2
        DB --> A3
        DB --> A4
        DB --> A5
    end

    A1 --> FUSE["融合<br/>RRF，可按臂加权；并列按 id 稳定排序"]
    A2 --> FUSE
    A3 --> FUSE
    A4 --> FUSE
    A5 --> FUSE
    FUSE --> LIFE["生命周期过滤与标注<br/>(默认隐藏被取代旧值)"]

    subgraph D["标注投递"]
        LIFE --> ANN["标注不拒绝<br/>置信度 / 来源等级 / 时间 / 降级原因 / 取代与冲突说明"]
        ANN --> HARD["仅硬过滤：被取代旧值、逐字重复、权限与作用域禁区"]
        HARD --> LAY["注入排布<br/>固定前缀 → 候选 → 路由护栏；已送达固定块去重"]
        TIER["能力分档<br/>强 / 中 / 弱"] -.投递参数.-> LAY
    end

    LAY --> HOST["宿主模型"]
    HOST --> RCPT["回执轨迹<br/>宿主、模型、候选集及分数、策略、代码版本"]
    HOST --> SIG["结果信号<br/>测试失败、回滚、纠正、重问、肯定"]

    subgraph E["评测与效用"]
        RCPT --> EVAL["记忆侧评测<br/>五组题 + 朴素基线 + 统计准入"]
        SIG --> UTIL["效用重放与信用<br/>(默认关，样本不足)"]
        RCPT --> UTIL
        EVAL --> GATE["变更门禁 (可选)"]
    end

    subgraph M["规则、机制与模型分档"]
        EVAL --> FLY["飞轮<br/>规则卡、回放、机械检查、日落"]
        UTIL --> FLY
        FLY --> REG["机制登记表<br/>补的短板 / 开关 / 复验 / 到期"]
        REG --> TIER
        EVAL -.对照结论.-> TIER
    end

    LLM["统一模型调用入口 call_model<br/>预算、退避、前后台优先级"] -.被所有后台模型步骤使用.-> JUDGE
    LLM -.-> UTIL
    LLM -.-> FLY
```

## 1. 写入与取代链（工作流 E）

- **来源权威**（`api/evolving_profile_api/engine/memories/source_authority.py`）：每条记忆带来源等级——用户本人陈述、用户确认过、
  系统归纳、助手陈述（用户未确认）、外部文本转述、旧数据（来源未标注）。转述不升权，衍生内容取上游中最低的等级。
  低权威的新说法不能取代高权威的旧说法，只记为"冲突"。
- **取代判定**（`supersession_rules.py`、`supersession_pass.py`、`supersession_adjudicate.py`）：先用确定性规则从同一非枢纽实体、同一属性槽
  （总价、日期、版本、人数）找出值不同的相邻记录对，再交给受预算管控的模型判"取代 / 并存 / 冲突"，最后过权威闸门。写入与取代按批记账，可按批回退。
- **归并只追加**：开关打开后，归并产生的观察不再物理删除，改打取代标记；语义去重覆盖前先留历史快照，合并方回指保留者。
- **同来源重导入保护**（`exact_dedup.py`）：来源相同（会话、内容哈希或文档相同）且文本与事实类型都逐字相同的事实，不再写第二份。
  不同会话里的相同文本仍保留，因为那是独立的再次提及。
- **心智模型**（`api/evolving_profile_api/engine/reflect/mm_pages.py`）：降为条目化只读审阅视图，按章节边界分页，单页不超过 1 万字符；刷新时模型看到整篇文档的大纲加最相关章节的全文，
  不再被要求重写整篇。
- 以上除心智模型分页外共用开关 `EVOLVING_PROFILE_API_MEMORY_SUPERSESSION_ENABLED`，代码默认关；分页另有 `EVOLVING_PROFILE_API_MENTAL_MODEL_ENTRIES`，默认关。

## 2. 检索各臂与融合（工作流 D）

| 臂 | 做什么 | 7.0 的变化 |
| --- | --- | --- |
| 语义臂 | 向量近邻 | 可选精确扫描，绕过近似索引的漏召 |
| 关键词臂 | 全文检索 | 可选改查中文二元组列 `search_vector_cjk_v1` |
| 图臂 | 实体与链接扩展 | 种子来自语义臂；融合时可降权，避免重复投票 |
| 时间臂 | 按时间窗口与衰减 | 支持 `as_of`：只取那个时点已知且尚未被取代的记录 |
| 数值臂 | 金额、日期、版本、百分比、编号精确匹配 | 7.0 新增，默认关 |

融合默认仍是 RRF。7.0 新增按臂加权（`EVOLVING_PROFILE_API_RECALL_FUSION_WEIGHTS`，如 `graph:0.5`）；并列时按 id 打破先后，
保证同一查询两次结果完全一致（`..._STABLE_ORDERING`，默认开）；可选 `coverage` 报告说明各臂候选数、饱和臂与各截断点。
融合分只用于排序和标注，不用于拒绝候选。

## 3. 标注投递（工作流 C）

`host-adapter/lib/recall_delivery.py` 有两档：

- `legacy`：相关度闸门拒绝低相关候选，首页 6 条。与 6.2 逐字节相同。
- `annotate`：低相关候选保留、排在后面，逐条带置信度、来源等级、时间、降级原因与取代或冲突说明，包头给置信分布。
  只硬过滤三类：被取代旧值（`include_superseded` 可打开）、逐字重复、权限与作用域禁区。

`host-adapter/lib/injection_layout.py` 负责每轮注入的排布：`check_id` 绑定在最前，其后是跨轮保持不变的固定前缀，候选偏好按相关度展开，
路由护栏放末尾；本会话已送达且未变化的固定块用一行标记代替，每 12 轮重送一次。

**按能力分档**（`config/model-tiers.json`、`host-adapter/lib/model_tiers.py`）：强 / 中 / 弱三档定义条数、预览长度、是否展开低置信、使用说明长短、
偏好展开条数、路由建议是"提示"还是"必须"。裁决顺序是本机对照 > 人工覆盖 > 已知模型静态档 > 榜单先验 > 默认（默认与未识别模型落中档，
中档与 `annotate` 的当前取值一致）。**读路径只有在 `EVOLVING_PROFILE_MODEL_TIER_DELIVERY` 打开时才按档取参（默认关）；弱档的检索参数与中档相同，只有呈现方式不同。**用了哪一档会记进回执轨迹。

## 4. 回执、信号与评测（工作流 B）

- **回执轨迹**（`host-adapter/lib/turn_trace.py`）：只追加的按日 jsonl，记录每轮宿主、模型、候选集及分数、投递档位、策略与配置哈希、代码版本，按 `check_id`
  把注入与工具调用串起来。
- **结果信号**（`host-adapter/lib/outcome_signals.py`）：确定性规则，从宿主转录里提取"这一轮事后有没有出问题"，存本地 SQLite。
- **评测运行器**（`host-adapter/lib/memory_eval.py`、`host-adapter/lib/eval_stats.py`）：五组题、朴素基线、补跑规则、统计准入（Wilson、McNemar、序贯 e 值、三态裁决）；
  一次全量不调模型。详见 [EVALUATION-中文.md](EVALUATION-中文.md)。
- **变更门禁**（`scripts/eval-gate.py`、`config/eval-gate.json`）：触及受保护路径的提交需要先过锚点题与抽样；钩子样例不自动安装。

## 5. 效用与飞轮（工作流 K、J）

- **效用闭环**（`host-adapter/lib/utility_*.py`）：夜间配对重放（带记忆 / 不带记忆）、异源盲评、根因分流、五档信用按宿主家族分开、降级建议与看板。
  默认 dry-run；后验采样、策略路由、本地仲裁器默认关。读路径上唯一的连接是标注：信用库存在时，每条候选加一个紧凑的 `utility_hint`（不过滤、不改顺序；库不存在就没有开销）。
- **飞轮**（`host-adapter/lib/flywheel_*.py`）：规则卡（理由、适用条件、到期复核）、冻结快照与三态回放、机械检查一票否决、攒批与防来回改、规则依赖图与二分定位、
  日落、换模型流水线骨架。会改变行为的开关默认关。
- **知识库自动复盘**（`host-adapter/lib/kb_auto_reflect.py`，默认开）：摩擦信号攒够门槛后自动起草按条修订、另一家模型互审、过闸门直接生效，黄金题下降自动撤销；信号指向主库内容文档时同样起草融合修订；每条被考察的信号都落到“修订 / 关闭 / 暂缓”之一（关闭与暂缓也过互审）；人只保留撤销（自动复盘的修订 7 天内可撤销）。触发复用 `inbox_autoapply` 的已有入口，不装新定时任务。

## 6. 机制登记与模型分档（工作流 J14–J16）

`config/mechanism-registry.json` 登记 EP 里所有"替模型做判断或限制它怎么做"的机制，每条写明：补的是哪个模型短板、属于哪一类
（`model_workaround`、`safety_invariant`、`data_contract`、`resource_limit`、`product_feature`）、怎么关、默认在哪些档开启、复验日与到期日。
`host-adapter/mechanism-registry.py check` 查三类问题：代码里有开关但没登记、登记了但开关不存在、已过到期日未复验。
`model_workaround` 类 90 天未续验会被建议休眠（默认只出清单）。换模型时，这张表是"做有它/没它对照"的清单；对照没有增益的机制应下线。

设计原则：EP 里的机制分两类。一类给模型它不可能自己知道的东西（偏好、历史、私有知识、证据），模型越强越值钱，长期保留；
另一类替模型做判断或限制它怎么做，是在补某一代模型的短板，必须登记、能关、定期对照。拿不准时按"给信息、不下结论"设计。

## 7. 统一模型调用入口（工作流 A）

进程外的所有后台模型调用走 `guidance/llm_budget_guard.py` 的 `call_model(request, timeout, *, caller, priority)`：先判当日预算，
后台调用在降档或硬上限时被拒绝（`BudgetPaused`，退出码 75，重跑即续），后台让前台，429/5xx/超时按 `Retry-After` 或带抖动的指数退避重试，
记录调用方与用量。host-adapter 侧经 `host-adapter/lib/llm_entry.py` 转发；API 进程内沿用自带的受预算管控封装。
守门测试 `guidance/test_llm_single_entry.py` 在任何文件直连模型接口地址时失败。计日统一按 Asia/Shanghai（`EVOLVING_PROFILE_TZ` 可覆盖）。

## 8. 知识平面、纪要与过程记忆

- **知识库治理**（`host-adapter/lib/kb_governance.py`）：四分支路由与可撤销的合并账本、提案自查、依赖与漂移检查、零结果分流、复核节奏、矛盾扫描。
- **情景纪要**（`events/`）：六栏纪要、条目增量更新、确定性时间换算、结构化交接卡、调度器（`summarize_pending.py`）、确定性的日 / 周 / 项目汇总、带到期取出查询的前瞻意图存储、主动决策函数。读路径上：钩子在压缩后送交接卡，并（在宿主钩子进程的环境里设了 `EP_FORWARD_INTENTS` / `EP_PROACTIVE_MODE` 时）经 `host-adapter/lib/forward_entry.py` 在注入前调用到期意图查询与主动决策，到期意图作为独立小块注入；两个变量默认都不设，所以默认什么都不送。
- **过程记忆**：`agent_recall` 相关度分类缓存（默认开，输出逐字节不变）；可选的派生检索视图（把原始工具回执挡在检索之外）；追加式日志写；崩溃残留的临时文件会被隔离；提炼门槛、按时机加载、版本字段、可信度分流、冲突裁决顺序已接到各自的写或读位置，默认关。

## 9. 与 v6 的关系

v6 文档保留：[ARCHITECTURE-v6.md](ARCHITECTURE-v6.md)。v6 的模型路由、调度器、事件总线与代码数据分离仍是 7.0 的底座，
本文没有重复描述。

## 10. 宿主：适配上限、信号、剥离与归因

- **能力矩阵**（`config/host-capabilities.v1.json`，机器可读）：每个宿主的注入上限（`limits.inline_context_chars`）、有哪些钩子与信号、哪些验证过、哪些是已知缺口。`host-adapter/lib/host_fit.py` 读取上限；矩阵里没有的宿主取保守默认（见 `EVOLVING_PROFILE_HOST_FIT_UNKNOWN_LIMIT`）。
- **适配上限**（`host_fit.fit_injection`）：过长的注入按固定顺序缩小（已送达的固定块换标记、原先的四步、任务状态值、低置信预览、偏好改编号、减候选，最后才硬截断）。绑定头、交接卡与路由尾部永不丢，结果保证不超过上限。
- **压缩之后**：Claude 桥接给第一条提问打标记（`EVOLVING_PROFILE_POST_COMPACT`，带计数）并清掉已送达块的账本；Codex 报 `source=compact`；读路径随后注入交接卡（`lib/handoff_entry.py` → `events/handoff.py`）。本身就是压缩续接摘要的用户消息不会被记录，共享的桌面端转换器与它的降级路径都是这样。
- **统一的宿主块剥离**（`host-adapter/lib/host_block_strip.py`，只依赖标准库）：把 EP 自己注入的块（成对、自闭合去重标记、带属性、嵌套）与 `system-reminder` 块从"记为用户原话"的内容里去掉：开头的块一律剥，中段与结尾的 EP 块只在能对上本会话送达记录时才剥，所以用户贴的样例会保留。Codex 读取器、WorkBuddy 读取器与 Claude 桌面端转换器共用它；代码围栏里的文字保留。Codex 的注入落在 `developer` 角色，捕获从不读它，所以这里剥离只是第二道防线。
- **归因。** `lib/host_identity.py` 规范化宿主别名与模型标识（去掉思考档位后缀、过滤 `<synthetic>` 占位）；共用客户端与控制器带 `X-EP-Host` / `X-EP-Host-Model`（评测或探针流量另带 `X-EP-Synthetic`）；API 把它们记进 LLM 追踪与审计元数据（`HOST_ATTRIBUTION`、`AUDIT_SYNTHETIC_MARK`），并提供 `GET …/llm-requests/by-host`。认不出的调用方记成 `unidentified:<入口名>`，不会猜一个宿主。
- **探针**（`host-adapter/lib/host_integration/probes.py`、`scripts/ep-injection-probe.py`）：为每个宿主生成要执行的确切命令，并把钩子链路端到端跑一遍；宿主算不算"已验证"仍要有人在该宿主里发一句话。

## 11. 偏好第二轮

写入侧有三道防线（一次性要求不进稳定层、"暂时"不记成永久、推断型偏好要独立信号否则落情境层；词表可配置且识别否定）。发布时可以先把新候选与现行偏好做预筛，只让模型判少数看起来矛盾的配对（并存、取代、待定；每次落地都记日志、可回退），把结果信号证据（按修复成本加权：用户亲手改稿最强、沉默接受最弱）并入置信输入，分项评审里还对"用户自己的原话"设下限。回填步骤（作用域、维度、升级、抽样重评）是 dry-run 的批处理工具，逐条写日志。只读的有效性报告把每条偏好的注入与之后的纠正对起来，但没有对照组就不下结论。读取侧的治理字段与"硬谓词"默认关。

## 12. 生命周期贯穿导出、导入与备份

取代链、暖层、已撤下记忆归档与取代墓碑随 bank 导出（归档 v2）一起走，由导入器重映射标识后恢复；管理命令的备份清单多了两张表；OpenAPI 规范与 TypeScript 客户端由代码重新生成，并有守门测试。见 [DEPLOYMENT-中文.md](DEPLOYMENT-中文.md#导出导入与备份)。

以上各项的已知缺口集中在一页：[KNOWN-LIMITATIONS-中文.md](KNOWN-LIMITATIONS-中文.md)。
