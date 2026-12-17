# EP 7.0 配置与开关参考

[English](CONFIG-REFERENCE.md) · [更新日志](../CHANGELOG-7.0.md) · [架构](ARCHITECTURE-v7-中文.md)

本表列出 7.0 新增的开关与配置项。"默认"指代码默认值或仓库随附配置的值；你自己的运行配置缺字段时按代码默认值。
"关掉的后果"指把这一项设成关后系统的行为。布尔环境变量接受 `1/true/yes/on` 为开（各模块略有差异，以对应模块的说明为准）。
数据门、影子、默认关的含义见[更新日志](../CHANGELOG-7.0.md#怎么读这份日志)。

配置的权威来源是代码与随附配置文件；机制登记表可用下面的命令核对：

```bash
python3 host-adapter/mechanism-registry.py list      # 全部登记机制与开关
python3 host-adapter/mechanism-registry.py check     # 找"有开关没登记 / 登记了没开关 / 过期未复验"
```

## 1. API 进程（环境变量，前缀 `EVOLVING_PROFILE_API_`，改后重启 API 与后台 worker）

| 名字 | 默认 | 作用 | 关掉的后果 |
| --- | --- | --- | --- |
| `MEMORY_SUPERSESSION_ENABLED` | 关 | 取代链总开关：读路径过滤已被取代旧值、`include_superseded` / `as_of` 生效、来源权威标注、同来源重导入保护、依赖复核、归并只追加、取代判定挂在归并任务尾部 | 读写路径与 6.2 一致；已写入的取代标记仍在库里但不再被读路径使用 |
| `MENTAL_MODEL_ENTRIES` | 关 | 心智模型条目化与分页（单页 ≤ 1 万字符），刷新只给模型相关章节全文 | 心智模型整篇刷新，文档字节与 6.2 相同；超长文档仍会刷新失败 |
| `RECALL_CJK_BM25` | 关 | 关键词臂改查中文二元组列（英文仍按词），排序用长度归一化 `ts_rank` | 关键词臂对中文整句几乎不命中（6.2 行为） |
| `NATIVE_CJK_BANKS` | 空（= 全部库） | 启用中文列的库名单，逗号分隔；这是 6.2 时配置过、此前没有代码读取的变量，7.0 起生效 | 名单外的库不走中文列 |
| `RECALL_CJK_BM25_COLUMN` | `search_vector_cjk_v1` | 中文列名（只允许小写字母、数字、下划线）；列不存在时告警并回落到 `search_vector` | — |
| `RECALL_VALUE_CHANNEL` | 关 | 数值通道：金额、日期、版本、百分比、编号精确匹配，作为第五路进融合 | 没有数值臂 |
| `RECALL_VALUE_CHANNEL_LIMIT` | 200 | 数值臂每类事实的候选上限 | — |
| `RECALL_SEMANTIC_EXACT` | 关 | 语义臂用精确扫描代替近似索引 | 用近似索引，最差情况有漏召；规模大时更省时间 |
| `RECALL_STABLE_ORDERING` | **开** | 分数相等时按 id 打破并列（SQL、Python 排序、融合、图臂预算截断） | 并列项次序可能随运行变化，同一查询两次结果可能不同 |
| `RECALL_FUSION_WEIGHTS` | 空（= 原 RRF） | 按臂加权的融合，如 `graph:0.5,value:1`；臂名限 `semantic,bm25,graph,temporal,value`；写错的项被忽略并告警，权重 0 表示丢弃该臂的票 | 恢复等权 RRF |
| `RECALL_COVERAGE_REPORT` | 关 | 召回响应里附 `coverage`：范围总数、各臂候选数、饱和臂、各截断点、是否穷尽 | 响应不带覆盖信息 |
| `RECALL_ALIAS_EXPANSION` | 关 | 查询时别名展开：查询里提到的实体名或别名，把它的其他名称并入关键词臂与数值臂（`RECALL_ALIAS_MAX_TERMS`，默认 12，限制并入的词数）。作者本机题库离线对比净效果为负，没有测过就不要开 | 不做别名展开 |
| `RECALL_QUERY_REWRITE` | 关 | 首轮检索偏弱时（语义臂最高分低于 `RECALL_QUERY_REWRITE_MIN_TOP_SCORE` 0.89，或语义臂与关键词臂的共同候选少于 `RECALL_QUERY_REWRITE_MIN_AGREEMENT` 1 条，或候选总数少于 `RECALL_QUERY_REWRITE_MIN_CANDIDATES` 5 条）让模型给 `RECALL_QUERY_REWRITE_VARIANTS`（3）个改写并合并；`RECALL_QUERY_REWRITE_TIMEOUT` 8 秒，`RECALL_QUERY_REWRITE_DAILY_CALLS` 每进程每天 300 次；任何失败都只是没有变体 | 不改写，不调模型 |
| `RECALL_POOL_FOLLOWS_BUDGET` | 关 | 重排器为透传型时，候选池跟随调用方的 token 预算，不用固定的配置值 | 候选池大小固定 |
| `RECALL_EMBEDDING_GUARD` | 关 | 检索前比较 bank 戳记的嵌入模型标识与运行中的模型；不一致时跳过稠密类检索臂（语义、图、时间）并在响应里写明；未戳记的 bank 行为不变。戳记是显式运维动作（`api/tools/stamp_embedding_model.py`） | 不校验 |
| `RECALL_SUFFICIENCY_SIGNAL` | 关 | 响应里附 `signals.sufficiency`（`sufficient`/`partial`/`insufficient`/`not_applicable`）：数值、时间、版本问点与多对象问句里每个对象是否出现在返回候选里。只标注 | 没有该信号 |
| `RECALL_CROSS_LAYER_CHECK` | 关 | 对前 10 条结果附 `signals.cross_layer`：事实、观察、原文三层一致（`consistent`）、冲突（`conflict`）或只有一层（`single_layer`）。只标注 | 没有该信号 |
| `EMBEDDING_MODEL_TAG` | 空 | 手动设置、混进嵌入模型标识的标签，用于同名模型权重被替换的情况 | — |

调用方参数（不是开关，是每次调用可传）：`include_superseded`（布尔，默认 false）与 `as_of`（ISO 时间，只写日期时按当天 23:59:59+08:00）。

## 2. 读路径交付与注入（`config/recall-policy.json` 的 `delivery` 段，host-adapter 读取）

| 名字 | 默认 | 作用 | 关掉的后果 |
| --- | --- | --- | --- |
| `delivery.mode` | 随附配置 `annotate`；你的配置**没有 `delivery` 段时为 `legacy`** | `annotate`：标注不拒绝；`legacy`：相关度闸门拒绝低相关候选、首页 6 条，与 6.2 逐字节相同 | 改回 `legacy` 即回 6.2 行为 |
| `delivery.annotate.max_results` | 60 | annotate 档首页条数 | 更少条数，体积更小，命中率估计下降（60→40 约降 1/3 体积，估计命中率约 75%→59%，估算值） |
| `delivery.annotate.api_max_tokens` | 6000 | 向 API 取回的 token 预算 | — |
| `delivery.annotate.char_budget` | 24000 | 整包字符预算；超出时每条压到不少于 `min_item_chars`，不删条目 | — |
| `delivery.annotate.preview_chars` | 1200 | 单条预览长度；过长时保留关键句而不是只截开头 | — |
| `delivery.annotate.min_item_chars` | 240 | 压缩时单条最少保留字符 | — |
| `delivery.annotate.compact_rows` | 随附配置为 `true` | 过半行取值相同的字段提到包头 `row_defaults`；重复的文档 id 与项目名换短别名（全名放包头）；时间只留日期 | 每行重复全部字段，体积约增三分之一 |
| `delivery.annotate.low_confidence_preview_chars` | 120 | 低置信候选只给命中词附近的关键句，最多这么多字符（120 是作者本机开发集上"不掉命中的最短值"） | 低置信候选用完整的 `preview_chars` |
| `delivery.model_tiers` | 空数组 | 按规范化后的模型标识覆盖投递档，如 `[{"match": "正则", "mode": "legacy"}]`，先匹配先用 | 全部走 `delivery.mode` |
| `delivery.injection.mode` | 随附配置 `annotate`；缺省 `legacy` | 每轮注入排布：固定前缀跨轮不变、已送达固定块去重、候选偏好按相关度展开 | `legacy`：6.2 的注入方式 |
| 环境变量 `EVOLVING_PROFILE_RECALL_DELIVERY_MODE` | 未设 | 临时覆盖 `delivery.mode`（评测 A/B 用） | — |
| 环境变量 `EVOLVING_PROFILE_INJECTION_MODE` | 未设 | 临时覆盖 `delivery.injection.mode` | — |

## 3. 能力分档（`config/model-tiers.json`；命令行 `host-adapter/model-tiers.py`）

| 名字 | 默认 | 作用 | 关掉的后果 |
| --- | --- | --- | --- |
| `delivery.<strong/medium/weak>.annotate.*` | 强 80 条 / 36000 字 / 预览 1800；中 60 / 24000 / 1200；弱 30 / 12000 / 800 | 每档的投递参数，键与 `delivery.annotate` 同名 | **读路径尚未按档取参，当前所有模型走同一档投递** |
| `delivery.<档>.injection.usage_note` | 强 `brief` / 中 `standard` / 弱 `stepwise` | 使用说明长短 | 同上，尚未接线 |
| `delivery.<档>.injection.route_enforcement` | 强 `advisory` / 中、弱 `required` | 路由建议是提示还是必须 | 同上 |
| `delivery.<档>.injection.expand_low_confidence`、`preference_expand_limit`、`preference_pick` | 见文件 | 是否展开低置信候选、偏好展开条数与挑选方式 | 同上 |
| `defaults.unidentified` / `defaults.unseen` | `medium` | 认不出的模型、没见过的新模型的默认档 | 改成 `strong` 更激进 |
| `known_models` | 按模型家族给出的临时档（`provisional`） | 已知模型的静态初始档，依据写在每条 `basis` 里；**没有榜单数据背书，是作者的家族判断** | 删除即全部落默认档 |
| `overrides` | 空 | 人工覆盖档位，优先于已知模型与榜单先验，低于本机对照 | — |
| `prior.enabled` | 关 | 公开榜单先验：只给没见过的新模型定初始档并提醒"出现了更强的模型"；各来源 URL 与格式都**未验证**，需自行核实许可后逐个启用 | 不抓榜单 |
| `review.auto_apply` | 关 | 本机对照的调档建议是否自动写入 `calibration.json` | 只出建议 |
| `review.interval_days` | 30 | 定期复核间隔 | — |

## 4. 机制登记与日落（`config/mechanism-registry.json`）

| 名字 | 默认 | 作用 | 关掉的后果 |
| --- | --- | --- | --- |
| `sunset.review_days` | 90 | `model_workaround` 类机制多少天未续验后建议休眠 | — |
| `sunset.auto_dormant` | 关 | 到期后自动休眠；关时只出清单 | 只出清单，不自动关闭任何机制 |
| `mechanisms[*]` | 50 项 | 逐个登记：补的短板、类别、开关位置、默认开的档、复验日、到期日 | — |

## 5. 偏好治理（`guidance/preference_governance.json` 的 `switches`；环境变量 `EP_PREF_<开关名大写>` 覆盖；`EP_PREF_GOVERNANCE_CONFIG` 指定另一份配置）

| 开关 | 默认 | 作用 | 关掉的后果 |
| --- | --- | --- | --- |
| `review_provider_error_as_unreviewed` | 开 | 评审网关失败记为"未评审"、可重试，不再记成"不支持" | 网关失败的候选被当作不通过 |
| `review_mode_scored` | 关 | 分项打分评审（证据硬条件 + 三项 0–1 分，≥ 0.7 过）；打开后评审签名变化，缓存候选会重评一次（估算约 95 万 token） | 沿用旧的"六项全真才过"评审 |
| `review_recheck_queue` | 开 | 不通过的候选写入可复审队列并注明缺什么 | 不写队列 |
| `write_guards` | 开 | 写入三道防线：一次性不升格、"暂时"不记永久、推断型需独立信号 | 新发布不做这三项检查 |
| `conflict_auto_supersede` | 关 | 冲突裁决为"取代"时自动标记旧条目（目前**没有调用方**，未接入发布链路） | — |
| `governance_view_fields` | 关 | 读取结果每条附 `governance` 字段（短句、适用条件、例外、作用域、层级、维度、证据强度等） | 读取结果没有该字段 |
| `hard_predicates_always` | 关 | 读取结果顶层附 `hard_predicates`（"忘掉某事"类与用户明确禁令），不经相关度筛选 | 没有该字段 |
| `assistant_compensation_filter` | 关 | 助手补偿规则只给目标助手家族的宿主；生活类偏好不进编码宿主 | 补偿规则对所有宿主可见 |

## 6. 知识库治理（知识平面 `config.json` 的 `governance` 段；缺省全取默认）

| 名字 | 默认 | 作用 | 关掉的后果 |
| --- | --- | --- | --- |
| `route_enabled` | 关 | 四分支路由（取代、并列、融合、新建）、合并账本、别名、取代标记 | 提案按原流程写入 |
| `dedupe_enabled` | 关 | 新文档提案被现有文档覆盖 ≥ `dedupe_containment`（0.9）且长度 ≥ `dedupe_min_chars`（40）时自动驳回 | 不做重复驳回 |
| `signals_enabled` | 开 | 使用信号（被读、被纠正、被撤销）进复盘与台账，只读 | 复盘不带使用信号 |
| `reports_enabled` | 开 | 零结果分流等只读报告随复盘返回 | 复盘不带这些字段 |
| `cadence_enabled` | 关 | 复核节奏影子清单（按易变性 high/medium/low/timeless → 30/90/180/365 天） | 不出清单 |
| `contradiction_enabled` | 关 | 生效后的增量矛盾检查；还需配置 `contradiction_model`，否则只 dry-run；每次最多 `contradiction_max_calls`（20）次模型调用 | 不检查 |

## 7. 飞轮（知识平面 `config.json` 的 `flywheel` 段；缺省全取默认）

| 名字 | 默认 | 作用 | 关掉的后果 |
| --- | --- | --- | --- |
| `card_enabled`、`reports_enabled`、`sunset_list_enabled`、`resident_list_enabled` | 开 | 规则卡字段读取校验与只读报告、到期休眠清单、缺对照清单 | 对应报告不产出 |
| `replay_snapshot_enabled` | 开 | 回放结果附冻结快照、三态判读（只加字段，不改判定） | 回放结果没有这些字段 |
| `replay_runs` | 3 | 补丁对照每例运行次数 | — |
| `gate_enabled` | 关 | 规则修订合入前的机械检查一票否决；关着时照跑、结果挂在证据里但不拦 | 不拦截 |
| `gate_rule_budget` / `gate_run_tests` / `gate_separation_enabled` | 40 / 关 / 关 | 每份文档现行条目上限；是否跑相关测试；"诊断、起草、审计分开"（已决定不做，只留开关） | — |
| `batch_enabled`、`batch_min_signals`、`batch_max_signals`、`cooldown_days` | 关、5、10、7 | 攒批再改：不够批量不出修订建议 | 来一条改一条 |
| `structural_review_patches`、`structural_review_window_days` | 3、30 | 同一领域窗口内补丁次数达到即提醒结构复审 | — |
| `auto_dormant_enabled`、`sunset_days` | 关、90 | 到期自动休眠（只产出应写回台账的新状态，不自己写文件） | 只出清单 |
| `discover_enabled`、`discover_reask_hours` | 关、48 | 夜间自发现（影子） | 不产出 |
| `inject_audit_enabled` | 关 | 缺陷注入体检（影子） | 不产出 |
| `judge_deterministic_first`、`judge_exclude_executor_family`、`judge_rotation_days`、`judge_candidates` | 开、开、7、`["codex-default"]` | 裁判纪律：确定性检查优先，裁判与执行模型不同家族，按周期轮换 | — |
| `niche_profile_enabled`、`coalition_prune_enabled` | 关 | 只留开关，打开无效果 | — |

## 8. 效用闭环（`config/utility.json`）

| 名字 | 默认 | 作用 | 关掉的后果 |
| --- | --- | --- | --- |
| `replay.nightly_max_turns` / `replay.nightly_max_tokens` | 12 / 40 万 | 每晚重放的轮数与 token 上限（按期望值累计，运行时再按实际用量卡一次） | — |
| `replay.high_leverage_fraction` / `replay.control_fraction` | 0.12 / 0.05 | 高杠杆轮次与随机对照的比例 | — |
| `replay.first_delivery_leverage` | 关 | 把"新记忆首次送达"算作高杠杆轮次；现有回执太短，区分度不够 | — |
| `judge.require_different_family` / `judge.swap_positions` | 开 / 开 | 裁判须与执行模型不同家族；A/B 位置互换各判一次 | — |
| `demotion.suggest_enabled` / `demotion.apply_enabled` | 开 / 关 | 降级建议清单 / 是否真的降级（门槛：≥ 5 次样本、累计 ≤ -4） | 不应用降级 |
| `thompson_ranking.enabled`（K5） | 关 | 后验采样排序，每轮至多 1 个探索位；还需 `gate_open` 且每条记忆 ≥ 3 次样本 | 排序不变 |
| `policy_router.enabled`（K7） | 关 | 策略路由，只影子记录"如果用会选哪个"；需 ≥ 200 条影子决策且优于固定策略 | 不路由 |
| `arbiter.enabled`（K8） | 关 | 本地树模型仲裁器；标签 ≥ 500 才允许训练 | 不使用 |
| 环境变量 `EP_UTILITY_REPLAY_BASE_URL` / `_API_KEY` / `_MODEL`，`EP_UTILITY_JUDGE_BASE_URL` / `_API_KEY` / `_MODEL` | 未设 | 重放与裁判所用模型接口，只从环境变量读，不进仓库 | 无法执行 `run --execute` |

## 9. 记忆侧评测与门禁

| 名字 | 默认 | 作用 | 关掉的后果 |
| --- | --- | --- | --- |
| `config/eval-gate.json` 的 `protected_paths` | 见文件 | 触及这些路径的提交必须过门禁 | 不设则不拦 |
| `eval-gate.json` 的 `insufficient_evidence` | `warn` | 证据不足时只警告；改 `block` 则拒绝 | — |
| 环境变量 `EP_EVAL_AS_OF` | `native` | `native`：把题目的 `as_of` 直接交给读路径；`post_filter`：旧做法，取回后按时间过滤 | — |
| 环境变量 `EP_SYNTHETIC_TYPE` | 评测进程自动设为 `eval` | 标记这是测试或评测产生的合成流量，下游据此不把它当真实用户流量 | — |
| 环境变量 `EP_EVAL_GATE_PYTHON`、`EP_EVAL_GATE_ARGS` | `python3`、空 | 提交钩子样例用的解释器与追加参数 | — |
| 环境变量 `EVOLVING_PROFILE_TURN_TRACE` | 开（`1`） | 写回执轨迹；设 `0` 关闭 | 不写轨迹，效用与被动统计没有数据 |
| 环境变量 `EVOLVING_PROFILE_TURN_TRACE_ROOT` | `<状态根>/audit/turn-traces` | 轨迹目录 | — |

## 10. 情景纪要与主动记忆（`events/`，环境变量）

| 名字 | 默认 | 作用 | 关掉的后果 |
| --- | --- | --- | --- |
| `EP_EPISODE_SIX_COLUMN` | 0 | session 层纪要走六栏生成与增量更新 | 沿用旧纪要生成路径，一字不改 |
| `EP_FORWARD_INTENTS` | 0 | 前瞻意图抽取与到期取出（还需执行 `events/ddl/002_forward_intents.sql`） | 不抽取，`due_intents` 返回空 |
| `EP_PROACTIVE_MODE` | `off` | `off` 不判断不写盘；`shadow` 只记不发；`live` 才可能交付 | 不判断 |
| `EP_PROACTIVE_INTERRUPT` | 0 | 强打断（还需 mode=`live`），否则降为轻简报 | 不打断 |
| `EP_PROACTIVE_COOLDOWN_H` / `EP_PROACTIVE_LOG` | 6 / `<状态根>/proactive/decisions.jsonl` | 同键冷却小时数 / 决策日志路径 | — |
| `EP_HANDOFF_MAX_CHARS` | 1200 | 交接卡长度上限；禁令不会被截断 | — |
| `EP_SUMMARY_ROOT` | `<状态根>/summaries` | 交接卡查找纪要的根目录 | — |

## 11. 过程记忆（host-adapter，环境变量）

| 名字 | 默认 | 作用 | 关掉的后果 |
| --- | --- | --- | --- |
| `EVOLVING_PROFILE_PROCESS_RELEVANCE_MEMO` | **开**（`1`） | `agent_recall` 相关度分类缓存，输出逐字节不变 | 设 `0`/`false`/`off`/`no` 退回原行为，单次约慢 2.5 倍 |
| `EVOLVING_PROFILE_PROCESS_DISTILL_GATE` | 0 | 提炼门槛：至少两次独立实例、有失败到成功对照、有意外度 | 模块已实现，**尚未接进读写路径** |
| `EVOLVING_PROFILE_PROCESS_LOAD_POLICY` | 0 | 按时机加载：成功经验任务开始前，排障经验仅在对应故障时 | 同上，未接线 |
| `EVOLVING_PROFILE_PROCESS_LAYER_FIELDS` | 0 | 新技能写入 `layer`、`skill_lineage`、`skill_version`、`supersedes` 字段 | 同上，未接线 |
| `EVOLVING_PROFILE_PROCESS_CONFLICT_ORDER` | 0 | 读路径是否调用冲突裁决（当前指令 > 安全与遗忘 > 环境真相 > 技能与偏好 > 背景） | 同上，未接线 |

## 12. 运维与可靠性

| 名字 | 默认 | 作用 | 关掉的后果 |
| --- | --- | --- | --- |
| `EVOLVING_PROFILE_TZ` | `Asia/Shanghai` | EP 计日时区（今天/本周、预算日切、注入时间） | 设别的时区则"今天"的边界改变；launchd 定时仍按系统时区 |
| `EVOLVING_PROFILE_OFFLEDGER_PAUSE_TIERS` | `downgrade,hard_cap` | 后台模型调用在哪些预算档被拒绝（`BudgetPaused`，退出码 75） | 去掉某档则该档不再拒绝后台调用 |
| `EVOLVING_PROFILE_OFFLEDGER_LLM_USAGE` | `<状态根>/state/offledger-llm-usage.jsonl` | 进程外模型调用用量日志，API 会计入同一日用量 | — |
| `EVOLVING_PROFILE_LLM_PRIORITY_DIR` | `<状态根>/state/llm-priority` | 前台调用的在飞标记目录，后台调用据此让路 | — |
| 预算日用量档（API 设置里的 `warn_tokens`、`downgrade_tokens`、`hard_cap_tokens`） | 代码默认 800 万、1500 万、2500 万 token | 每日后台 token 护栏 | — |
| `EVOLVING_PROFILE_GUIDANCE_RUN_SECONDS` | 500 | guidance worker 单次运行时间预算 | — |
| `EVOLVING_PROFILE_PUBLISH_RUN_SECONDS` | 240 | 偏好发布评审的时间预算；超时退出码 79，预算拒绝退出码 75，已付费评审都保留 | — |
| `EVOLVING_PROFILE_GUIDANCE_KEEP_RUN_FILES` | 未设 | 设 `1` 保留 worker 运行产生的大文件（默认运行结束后清理） | — |
| `EVOLVING_PROFILE_SOURCE_MAP_CACHE`、`EVOLVING_PROFILE_SOURCE_MAP_CACHE_SECONDS` | 未设、3600 | 观察重建时复用来源记忆缓存的路径与有效期 | 每次运行重新取全部来源 |
| `EVOLVING_PROFILE_OBSERVATION_RESULT_CACHE` | `<状态根>/guidance-v1/observation-result-cache.json` | 观察重建结果缓存 | — |
| `EVOLVING_PROFILE_HOST_ID`、`EVOLVING_PROFILE_MODEL_ID` | 未设 | 显式指定宿主与模型标识；识别不出时记 `unidentified:<入口名>` | — |

## 13. 数据库迁移

| 文件 | 是否必须 | 说明 |
| --- | --- | --- |
| `api/evolving_profile_api/alembic/versions/a7c1d2e3f4b5_supersession_columns_in_alembic.py` | 建议；对已有取代列的库是空操作 | 把 6.2.3 用独立 SQL 加的取代列纳入 alembic 链；幂等；降级是空操作 |
| `events/ddl/002_forward_intents.sql` | 仅启用 `EP_FORWARD_INTENTS` 时 | 前瞻意图表 |
| `events/ddl/003_proactive_decisions.sql` | 仅把主动决策日志写进库时（可选） | 默认写追加文件 |

## 14. 工具暴露、宿主身份与发版工具

| 名称 | 默认 | 作用 | 关掉的后果 |
| --- | --- | --- | --- |
| `EVOLVING_PROFILE_TOOL_SURFACE_MODE` | 未设（= `legacy`） | 宿主看到哪份 MCP 工具清单：`legacy`（原有工具）、`both`（新旧都列，旧工具描述指向新入口）、`facade`（四个入口 `ep_find`、`ep_read`、`ep_status`、`ep_write` 加未映射的写类工具）。旧名在任何模式下都能调用。优先级：本变量 > `tool-surface.json` 里该宿主的值 > 其 `default` > `legacy`；非法值回落 `legacy` | `legacy`：原有工具清单 |
| `EVOLVING_PROFILE_TOOL_SURFACE_CONFIG` | 状态根目录下的 `tool-surface.json` | 按宿主选暴露方式的文件路径，如 `{"default": "legacy", "hosts": {"codex": "both"}}` | — |
| `EVOLVING_PROFILE_TOOL_ROUTER_MODE` | `auto` | `auto`：内部路由器决定 `ep_find` 查哪几类记忆；`all`：不判别，五类主来源全查 | — |
| `EVOLVING_PROFILE_POST_COMPACT`、`EVOLVING_PROFILE_COMPACT_SEQ` | 由 Claude 桥接设置 | 压缩后第一次提问时设为 `1` 与递增序号；读路径可据此拼交接卡 | 不设：没有压缩后信号 |
| `EVOLVING_PROFILE_AGENT_NAME` | 未设 | 只用于归因的调用方名称（不触发宿主命名空间绑定） | 归因回落到 `unidentified:<入口名>` |
| `config/trace-retention.json`（状态根目录，可选） | 内置默认 | 覆盖 `scripts/ep-trace-lifecycle.py` 的保留策略：回执轨迹 180 天后压缩（不删）；评测结果保留；worker 运行归档超过 90 天只列删除候选，加 `--enable-delete` 才放行 | 用默认 |
| `benchmarks/run_7_0.py` | dry-run | 打印命令、API 开关组合与预估词元；只有同时给 `--execute --budget-tokens N --api-started-with 组合` 才会运行，一次一个组合，对独立的 API 实例 | 不运行 |
