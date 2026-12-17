# EP 7.0 更新日志

版本：`7.0.0`　发布日期：`[[待发版补：发布日期]]`　基线：EP 6.2.11

7.0 的目标是让 EP 从"存得全、取得出"走向"送出去的记忆有用、改动的好坏量得出来、库里的东西有出口"。
这一版没有堆新功能的数量，重点在三件事：先建尺子（评测地基），再用尺子改读路径和写路径，最后把
"替模型做判断"的机制登记起来，能关、能对照、能退役。

英文摘要见文末。

## 怎么读这份日志

- **默认开 / 默认关**：指"仓库随附的配置与代码默认值"。你自己的运行配置如果没有对应字段，以代码默认值为准。
- **数据门**、**影子**、**默认关**：证据不足以证明有效的机制，带开关交付，默认不启用。每节会写明是哪一种。
- **证据边界**：所有实测数字来自作者本机的单用户环境，样本量很小，不能外推。统一汇总在
  [证据边界](#证据边界)一节，每节里的数字都在那里有对应说明。
- 所有开关、环境变量与默认值的完整清单见 [docs/CONFIG-REFERENCE-中文.md](docs/CONFIG-REFERENCE-中文.md)。

## 按合并补全的变更清单（7.0.0）

下面按 `git log --first-parent` 从 7.0 基线到发版时的每一次合并整理，按使用者关心的类别分组，每条一句话说清行为变化与开关默认值。
前面按工作流写的各节里，凡与本清单不一致的（例如"尚未接进读写路径""没有对应代码"），**以本清单为准**。所有开关的完整取值见 [docs/CONFIG-REFERENCE-中文.md](docs/CONFIG-REFERENCE-中文.md)。

### 读路径

- **读路径：标注而不拒绝、注入排布、评测打分**：拿不准的候选照样给，带置信度、来源与时间标注，由模型取舍；注入块按固定排布，随附配置默认 `annotate`。
- **读路径第二轮**：预览按档分层、相同取值的字段提到包头（紧凑行）、按时点读取（`as_of`）时的打分可固定时刻、给偏好条目带上作用域信号；对应开关都在召回策略配置里，随附默认 `annotate`。
- **检索第一批**：中文全文臂、数值通道、加权融合、精确扫描、覆盖报告全部默认关；稳定排序默认开（只打破并列）。
- **检索第二批**：别名挖掘（默认 dry-run）、查询改写、覆盖上限标注、嵌入模型校验，全部默认关。
- **控制器的取代历史**：召回接口支持 `include_superseded`，默认不带被取代的旧值，要看历史才打开。
- **派生的生命周期过滤**：读取时按取代链与撤回标记过滤被推翻的观察；撤回与合并的观察在列表、图浏览与统计里是否可见，另由单独开关决定，细节见配置参考。
- **统一接线**：宿主上限内的分步降级（`EVOLVING_PROFILE_HOST_FIT_DEGRADE`，默认开）、按模型档投递（`EVOLVING_PROFILE_MODEL_TIER_DELIVERY`，默认关）、偏好治理字段的读取、压缩之后的交接卡注入（`EVOLVING_PROFILE_POST_COMPACT_HANDOFF`，默认开）、钩子点名与内部路由对齐（`EVOLVING_PROFILE_HOOK_ROUTE_ALIGN`，默认开）、前缀与本轮分段稳定（`EVOLVING_PROFILE_PREFIX_TURN_SPLIT`，默认开）、效用提示标注（`EP_UTILITY_ANNOTATE`，默认开，没有效用数据时不产生标注）。

### 写路径

- **取代链**：新值取代旧值，旧记录指向新记录并默认被检索过滤，写入带来源权威闸门与重复导入保护；总开关 `EVOLVING_PROFILE_API_MEMORY_SUPERSESSION_ENABLED` 代码默认关。
- **积压裁决、只追加归并、失败旧账、心智模型分页**：积压裁决与失败旧账工具默认 dry-run；归并只追加、不物理删除；心智模型条目化与分页默认关，关闭时文档字节不变。
- **积压裁决的三处收紧**：不可信的版本步长保留为冲突、同日取代记为冲突、只有版本对才自动隐藏，其他取值只做冲突标注（对应三次修复）。
- **API 补齐**：宿主归因请求头、合成会话的审计标记、嵌入模型校验、温层表、采样表、链式取代，都随取代链与各自开关生效，默认不改变现有行为。
- **库间迁移带上取代链**：记忆库导出与导入（档案格式第 2 版）会带走取代链、温层与取代墓碑，OpenAPI 与客户端已重新生成。
- **逻辑备份表清单补全**：管理命令的备份表清单加入取代墓碑与温层表，恢复后不再丢这两张表。

### 过程记忆

- **相关度缓存与四个新模块**：`agent_recall` 的相关度分类缓存默认开、输出不变；提炼门槛、按时机加载、分层与版本回滚、冲突裁决顺序都带开关，默认关。
- **第二轮**：可检索的 SQLite 视图（`EVOLVING_PROFILE_PROCESS_SEARCH_VIEW`）、预排序（`..._PRERANK`）、跨模型对比（`..._CROSS_MODEL`）默认关；模板化经验的去重工具默认 dry-run 且可按批回退；技能效果审计只读；暂存日志为可选路径。
- **增量日志写**：`EVOLVING_PROFILE_PROCESS_JOURNAL` 默认关，打开后新增记录只追加一行日志、不再整库重写，可用 `process-journal.py compact` 压实。
- **残留临时文件清理**：写到一半被杀留下的临时文件超过一小时且无人持有时移入隔离目录（不删除），默认开，`EVOLVING_PROFILE_PROCESS_TMP_SWEEP=0` 关闭。
- **分层、门槛、信任分流接线**：技能版本字段与回滚（`..._LAYER_FIELDS`）、提炼门槛（`..._DISTILL_GATE`）、非可信分区（`..._TRUST_ROUTING`）已接进写路径，全部默认关；配对证据工具只读。
- **上下文索引缓存**：`EVOLVING_PROFILE_CONTEXT_INDEX_CACHE` 默认开，常驻进程在空闲后自动释放。
- **日志与基线的合并修正**：旧代码整文件重写基线之后，日志里更早的画像快照不再把新值盖回去；历史导入与分层回滚改为在锁内严格读取；日志与检索视图同开时，带画像的写入也走视图增量。
- **去重回退按原样还原**：每批回退按"原本有没有这个键"逐键还原，多批覆盖同一代表条目时互不破坏。

### 偏好

- **偏好治理第一批**：分项评分评审、写入守卫、作用域回填、治理视图字段；评审出错记为未评审、复核队列、写入守卫默认开，评分评审等其余开关默认关。
- **偏好第二轮**：冲突配对（`conflict_pairing`）、结果信号加权合并（`signal_evidence_merge`）、复核抽样、分类步骤、有效性统计、结果信号影响晋升（`signal_affects_promotion`），开关都在偏好治理配置里，默认关。

### 纪要与主动记忆

- **六栏纪要、交接卡、前瞻意图、主动动作**：`EP_EPISODE_SIX_COLUMN=0`、`EP_FORWARD_INTENTS=0`、`EP_PROACTIVE_MODE=off`、`EP_PROACTIVE_INTERRUPT=0`，全部默认关。
- **纪要汇总**：日、周、项目层的六栏汇总按确定性规则从下层条目合并、不对摘要再做摘要（`EP_EPISODE_ROLLUP`，默认关；"同一件事的不同表述"合并需要模型，另有 `EP_EPISODE_ROLLUP_LLM`，默认关）。
- **纪要调度入口、意图存储与到期查询、主动判断、原始事件兜底**：纪要按调度入口生成，前瞻意图默认存成状态目录下的追加文件、可查到期项，主动判断对每一轮给出决定并写决策日志（默认不判断）；交接卡在没有纪要时可退回原始事件（`EP_HANDOFF_RAW_FALLBACK`，默认开）。

### 知识库

- **知识库治理层**：路由、合并账本、漂移检查、零结果分诊；只读统计默认开，路由、去重、复核节奏、矛盾扫描默认关；合并可用 `kb-governance.py undo` 还原。
- **知识库合并提案改按新增句子判断**：比较的是新增内容而不是整篇相似度；属于知识库治理的去重，`dedupe_enabled` 默认关。
- **评测门禁的已知失败锚点**：门禁配置可列出已知失败的锚点题作为基线，只对新增的失败拒绝；列表默认为空。

### 宿主与工具

- **工具收敛**：路由器与四个入口（`ep_find` 等）和 `ep` 命令行；`EVOLVING_PROFILE_TOOL_SURFACE_MODE` 默认 `legacy`，对外仍是原有工具，路由默认 `auto`。
- **宿主适配**：宿主与模型归因、压缩信号、桌面转录剥离、客户端同步、配置契约与迁移脚本（默认只报告）、探针（默认只打印命令）。
- **共享的宿主块剥离**：Codex 与 WorkBuddy 共用一份提醒块剥离逻辑并带一致性测试，属于修正，无开关。
- **桌面转录的中段剥离**：消息中间出现的宿主注入块也会剥掉，并加入"没有整条丢用户消息"的不变量测试，属于修正，无开关。
- **控制台**：开关页、宿主归因、合成会话过滤、心智模型分页、效用面板；状态服务与控制台新增 7.0 的各项投影页面。
- **摘要请求带上客户端标识**：事件摘要的请求头加了 User-Agent，修复被 CDN 网关拒绝的问题。
- **宿主生成来源标记工具、写入失败队列接线、桌面桥回退跳过**：把来自宿主压缩摘要的记忆标成"二手转述"的工具默认 dry-run，只写标记、不删不改正文；提交失败的写入进入可重放的待重试队列（`EVOLVING_PROFILE_RETAIN_FAILED_QUEUE`，默认开）；桌面桥的降级转换路径跳过压缩摘要并留下可搜索的告警。

### 运维与发版

- **评测地基**：记忆侧评测运行器、统计准入、每轮轨迹、结果信号表、硬门禁（提交钩子不会自动安装）。
- **模型分档与机制登记**：按模型能力分档、机制登记表与日落清单；日落默认只出清单，不自动休眠。
- **效用闭环与飞轮**：配对重放（默认 dry-run，`run --execute` 才调模型）、规则卡、重放快照、机械门禁、依赖图；后验采样、策略路由、本地仲裁默认关。
- **发版工具**：`release-check`、回滚计划（只生成不执行）、注入链路探针、备份覆盖检查、保留策略（只压缩不删）、公开基准跑法（默认 dry-run）。
- **运维补齐**：备份演练、写入失败重试队列、无用配置扫描、人工抽检与随机抽审（默认关）、桌面续写摘要跳过、缺失用户原话补录（默认只打印）。
- **机制登记补登**：偏好第二轮、纪要汇总、前瞻意图与主动判断等新增开关都已登记，并带"补的是哪个模型短板"。
- **备份范围补全**：过程记忆的增量日志、非可信分区、提炼门槛留痕、前瞻意图、偏好冲突回执、合成会话登记与主动决策日志进入备份清单，三个新状态目录进入覆盖扫描。
- **回滚计划补强**：执行前检查所有目标目录；回滚前默认只打印的"数据层预处理"（压实过程记忆日志、导出再移走被撤回或合并的观察）；写明数据库迁移只增不改、不回退。
- **发布仓清理**：回滚计划与发版清单不再引用仓库外的目录与工具（备份根改为必填参数或环境变量 `EP_DEPLOY_MANIFESTS_ROOT`）；密钥扫描新增"私有项目目录名"规则；脚本头里的本机统计数字已删除。
- **文档**：更新日志、7.0 架构说明、配置参考、评测指南，以及发版占位清单与来源措辞（两轮）。

## 一、评测地基（工作流 B）

**改了什么**

- 新增记忆侧评测运行器 `host-adapter/memory-eval.py`：对一份题库的每一题调用 EP 真实读路径，同时跑一个
  "朴素基线"（只按问题关键词做原文检索，不经任何加工）作净值对照；按组（开发集 `dev`、留出集 `holdout`、
  库外题 `out_of_bank`、历史锚点 `anchor`、陷阱题 `trap`）分开报分。
- 只用确定性判分（命中指定出处 `source_hit`、答案含/不含指定字符串 `contains`、应当弃答 `abstain`），一次全量评测
  不调用任何模型，所以 0 模型 token。
- 先每题跑 1 次，只对"与上一次结果不一致"或"与基线不一致"或读路径出错的题补到 3 次；输出稳定修复、稳定回归、
  不稳定题数与噪声底（`memory-eval.py noise` 同一版本连跑两次测翻转率）。
- 统计准入库 `host-adapter/lib/eval_stats.py`：Wilson 区间、小样本收缩、精确 McNemar 配对检验、可随时早停的
  序贯 e 值、三态裁决（通过 / 不通过 / 证据不足）。默认放行规则：至少 6 题修好且 0 题改坏，或至少 8 修好且至多 1 改坏，
  且改坏的题不是稳定回归。
- 回执补字段：`host-adapter/lib/turn_trace.py` 把每轮的宿主、模型、候选集及分数、投递档位、策略与配置哈希、代码版本、
  注入与工具调用，按 `check_id` 串成只追加的按日轨迹，任一历史轮次都能还原当时的检索状态。
- 结果信号表 `host-adapter/outcome-signals.py`：从各宿主转录里增量提取"这一轮事后有没有出问题"的确定性信号
  （测试或构建失败与恢复、同文件反复编辑、被撤销的改动、用户纠正、重问、明确肯定等），存本地 SQLite，不调模型。
- 硬门禁 `scripts/eval-gate.py` 与提交钩子样例 `scripts/hooks/pre-commit-eval-gate.sh`：提交触及
  `config/eval-gate.json` 里受保护路径时，跑锚点题加固定小抽样并与基线比较；锚点题失败一律拒绝。
- 夹具：仓库只带虚构夹具 `host-adapter/fixtures/memory-golden-fixture.jsonl`，真实题库放状态目录，不进仓库。

**默认**：评测与信号提取都是按需运行的命令，不影响线上读写；门禁钩子**不会自动安装**。

**怎么用 / 回退**：见 [docs/EVALUATION-中文.md](docs/EVALUATION-中文.md)。不想要就不跑、不装钩子即可。

**已知限制**

- 作者本机自建题库 289 题（开发集 169、留出集 53、库外题 26、锚点 20、陷阱题 21），题目全部取自单个用户的真实历史，
  不进仓库，也无法替你复现；你需要用自己的数据建题库。
- 作者没有做"留出集对 Agent 不可见"的隔离：留出集只是单独报分，不是严格盲测。因此开发集分数只作参考，结论以留出集为准，
  而留出集只有 53 题，置信区间很宽。
- 变更门禁在作者本机尚未启用：锚点题最近一次线上评测是 17/20（读路径第二轮之后，按新判分规则；按旧规则折算 16/20），仍没有全过，启用即会拒绝所有受保护路径的变更。
- 评测一次全量不调用模型，但会给线上 API 增加读负载并在审计表里留约 600 行 recall 审计；评测连的是运行中的 API，不是冻结副本；"噪声底"（同一版本连跑两次的翻转率）命令已有，作者本机还没有测过。

## 二、写路径与生命周期（工作流 E）

**改了什么**

- **取代链**：事实可以被新值取代。新旧互斥时，旧记录指向新记录（`superseded_by_id`），默认检索过滤已被取代的旧值；
  读接口新增 `include_superseded`（要看历史就打开）与 `as_of`（按某个时点读当时的状态）。取代判定先用确定性规则找候选
  （同一主体、同一属性槽，如版本、价格、数量、日期，值不同），再由受预算管控的模型裁决，最后过来源权威闸门。
- **来源权威与污点继承**：记录带来源等级（用户本人陈述、用户确认过、系统归纳、助手陈述·用户未确认、外部文本转述、旧数据·来源未标注），
  转述不升权，衍生内容取上游最低等级；低权威的新说法不能取代高权威的旧说法，只记为"冲突"。
- **同来源重导入不再重复写入**：宿主按重叠批次重复导入同一会话时，逐字相同且来源相同的事实不再写第二份，也不再重复强化。
- **依赖复核**：上游记忆被取代时，依赖它的衍生记忆标为待复核（不删除）。
- **归并只追加**：开关打开后，归并产生的观察不再被物理删除，而是改打取代标记；语义去重覆盖前留历史快照，合并方回指保留者。
- **心智模型分页**：心智模型降为条目化的只读审阅视图，按条目分页，单页上限 1 万字符；刷新时只把相关章节全文交给模型，
  不再让模型整篇重写。这是为了解决整篇文档（最大约 10.6 万字符）超出输入上限导致刷新反复超长、超时的问题。
- **失败旧账清理**：`api/tools/failure_ledger.py`（默认 dry-run）把归并与心智模型刷新的失败记录分类并处理；
  同时修复了"节省模式下输出上限过低，导致单条记忆被永久标为归并失败"的缺陷。
- **存量回填工具** `api/tools/supersession_backfill.py`：默认 dry-run；分批、断点续跑、按批回退。

**默认与开关**

- 取代链、读路径过滤、来源权威标注、重导入保护、依赖复核、归并只追加，**共用同一个开关**
  `EVOLVING_PROFILE_API_MEMORY_SUPERSESSION_ENABLED`，代码默认**关**。关闭时读写路径与 6.2 一致。
- 心智模型条目化与分页：`EVOLVING_PROFILE_API_MENTAL_MODEL_ENTRIES`，代码默认**关**；关闭时文档字节不变。
- 回填与失败旧账工具都是手动运行的命令，默认 dry-run，不加 `--apply` 不写库。

**怎么开 / 回退**

- 开：在 API 的环境文件里设上述变量为 `true` 后重启 API 与后台 worker。
- 回退：把变量改回 `false` 并重启。回填写入的取代标记用 `supersession_backfill.py --rollback <批号>` 按批清除并还原。
- 数据库：取代列在 6.2.3 时是用独立 SQL 加的，7.0 补了迁移 `a7c1d2e3f4b5`，把这些列纳入 alembic 链。它是**幂等**的
  （`IF NOT EXISTS`），已跑过 6.2.3 脚本的库执行它不改变任何东西；降级是空操作。详见[破坏性变更与迁移注意](#破坏性变更与迁移注意)。

**实测与限制**

- 作者本机主库用回填工具把 7300 条完全重复的记忆标为"被保留条取代"（`supersession_scope=duplicate`），记忆总行数不变，
  没有物理删除；可按批回退。重复组 3652 个，保留条优先选来源权威最高、其次最早得知者。
- 同主体同属性值互斥的候选对约 690–790 对（版本号演进、项目总价改口等是真阳性，但也有大量"同一实体下不同子项的金额"
  的假阳性）。模型裁决已实现，估算约 37–43 万 token，**需要你自己决定何时执行**；对再筛掉的候选抽样 30 对，其中 1 对其实是真取代、被误筛了。
- 本机主库里没有可靠的"何时为真"字段：很多记忆的时间只在正文里，`mentioned_at` 与事件时间常不一致，所以 `as_of`
  读的是已知时间字段，对缺时间字段的记忆不一定准。
- 来源权威等级存量映射时，约 6.2 万条被映射为"旧数据·来源未标注"。这意味着绝大多数存量不会因权威比较而被保护或被压制。

## 三、读路径：标注不拒绝、注入排布、按能力分档（工作流 C）

**改了什么**

- **召回交付改为"标注不拒绝"**（`delivery.mode`，`annotate` 档）：以前相关度闸门会把"字面相关度低"的候选整批拒绝，
  出现"检索发现候选，却一条也不返回"。现在这些候选**保留**，排在高置信候选之后，每条带置信度（高/中/低）、
  来源等级、时间、被降级的原因、取代或冲突说明，包头写明置信分布；全部为低置信时包头明确提示。
  取舍交给模型。
- 只有三类候选仍被硬过滤：已被取代的旧值（可用 `include_superseded` 打开）、逐字重复、权限或作用域禁区与已撤回的记录。
- 首页上限放宽到 60 条、API 取回预算 6000 token、整包字符预算 24000（超出时每条压到至少 240 字，不删条目）。
  60 这个拐点是看开发集曲线定的（见 [docs/EVALUATION-中文.md](docs/EVALUATION-中文.md)）。
- **每轮注入重排**（`delivery.injection.mode`）：固定前缀在前并跨轮保持不变，本会话已送达且未变化的固定块换成一行标记
  （每 12 轮重送一次，压缩或新会话时清零）；候选偏好按与本轮提问的相关度展开，不相关的只列编号和适用条件；
  路由护栏与 `check_id` 绑定放末尾。
- **按能力分档**：`config/model-tiers.json` 定义强/中/弱三档的投递参数（条数、预览长度、是否展开低置信、使用说明长短、
  偏好展开条数、路由建议是"提示"还是"必须"），并给出四层裁决顺序：本机对照 > 人工覆盖 > 已知模型静态档 > 榜单先验 > 默认。
  默认与未识别模型都落中档，中档取值与 `annotate` 档当前行为完全一致。
- 新增工具参数：`user_recall` 与 `user_research` 接受 `include_superseded` 与 `as_of`；`user_recall` 的 `max_results`
  上限由 20 提高到 60。
- **读路径第二轮（压体积、改判分）**：①紧凑行 `compact_rows`：过半行取值相同的字段（置信度、来源等级、类型、降级原因等）提到包头 `row_defaults`，多条共用的文档 id 与项目名换短别名（全名放包头），时间只留日期；②低置信候选只给命中词附近的关键句（`low_confidence_preview_chars`，默认 120，取开发集上"不掉命中的最短值"）；③带 `as_of` 的题的判分规则：含旧值的候选只有在库里已被取代、且取代时刻不晚于 `as_of` 时才判"返回了被取代的值"，库里没有取代链的记为 `must_not_unlinked` 而不判失败；④候选偏好的相关度判定补上作用范围信号（结构化作用范围与任务有交集，或 `applies_when` 的条件实词出现在提问或任务目标里）。

**默认与开关**

- 仓库附带的 `config/recall-policy.json` 里 `delivery.mode` 与 `delivery.injection.mode` 为 `annotate`。
  **如果你自己的运行配置里没有 `delivery` 段，行为仍是旧的 `legacy` 档**，所以只更新代码不会改变你现有的运行行为。
- 环境变量 `EVOLVING_PROFILE_RECALL_DELIVERY_MODE`、`EVOLVING_PROFILE_INJECTION_MODE` 可临时覆盖（评测 A/B 用）。
- 按能力分档的"配置与裁决"已落地（`host-adapter/model-tiers.py`），但**读路径尚未按档取参**：分档投递需要把
  `config/model-tiers.json` 的 `delivery` 段接到 `recall_delivery.py` 与注入路径，本版没有接线，所以当前所有模型走同一档投递。

**怎么回退**：把你运行配置里 `delivery` 段删掉（或把两个 `mode` 改成 `legacy`）即回到 6.2 行为；`legacy` 档逐字节不变，有快照测试守着。

**实测（作者本机、单用户，样本量见[证据边界](#证据边界)）**

| 指标 | 改前（legacy） | 改后（annotate） |
| --- | --- | --- |
| 出处命中率·开发集（169 题） | 42% | 72%（122/169） |
| 出处命中率·留出集（53 题） | 49% | 74%（39/53） |
| 出处命中率·锚点（20 题） | 35% | 75%（15/20） |
| "检索发现候选却一条不返回"（开发+留出+锚点） | 26 题 | 0 |
| 返回体积中位数 | 约 4100 字符 | 约 26000 字符 |
| 读路径端到端延迟 p50（开发集） | 约 1.1 秒 | 约 1.5 秒 |

**之后几次评测（同一题库、同一口径；单人私有题库，不是公开基准）**

| 阶段 | 开发集（169） | 留出集（53） | 锚点（20） | 返回体积中位（字符） |
| --- | --- | --- | --- | --- |
| 基线（6.2 行为，题库入口已修正） | 71 | 26 | 7 | 约 4,100 |
| annotate 档上线后 | 122 | 39 | 15 | 约 26,000 |
| 再打开中文全文臂、数值通道、加权融合、精确扫描 | 137 | 43 | 16 | 约 25,500 |
| 读路径第二轮（紧凑行、分层预览、新判分规则） | 150 | 45 | 17 | 约 15,700 |

最后一行里有开发集 17 题、留出集 3 题、锚点 1 题是靠新判分规则判过的，按旧规则折算分别是 133、42、16；它和上一行之间线上 API 与库也有别的变化，不能把差全算在第二轮代码上。后两次评测期间机器上有并行评测，延迟数字（p50 约 1.7 秒升到 3.2–4.6 秒）偏高，空闲时没有重测。

- 命中率的口径是"期望出处是否出现在返回的候选里"，不等于"模型答对"。留出集 53 题、锚点 20 题的置信区间很宽
  （留出集 95% 区间约 0.60–0.84）。
- **代价要如实写**：返回体积约为原来的 6 倍（约 1 万 token）。第二轮把中位数压到约 15,700 字符（开发集；留出集 15,831、锚点 17,232），**目标 1.2 万字符没有达到**：60 条 × 每条（id、日期、约 100 字正文、结构）加顶层固定字段，下限约 1.1–1.2 万，再往下只能删 id、删时间或减条数，会牺牲可回读性或命中，所以没有做。如果你的上下文很紧，可以在 `delivery.annotate` 里调小 `max_results` 与 `char_budget`；
  按开发集曲线估算，60 条改 40 条体积约降 1/3，命中率估计从约 75% 降到约 59%（是估算值，没有实跑）。
- **库外题与陷阱题的口径变了**：旧口径把"返回为空"算作正确弃答；annotate 档总会给出低置信候选，所以旧口径下这两组的弃答率
  从 69% 和 33% 降到 0%。我们新增了"没有高置信候选且包头标明低置信"的新口径，在这个口径下两组仍是 100%，
  但新口径偏宽，只能当作"不得下降"的护栏，不能用来衡量改进。
- 第一次 annotate 评测里有 2 道带 `as_of` 的开发集时间线题被判"返回了被取代的值"。第二轮查明：这 10 道带 `as_of` 的题（含另外 8 道）含旧值的记忆在库里**都没有被标为取代**，缺的是写路径的取代链，不是读路径出错；判分规则因此改成不判失败、另记 `must_not_unlinked`。这个缺口仍在：带 `must_not` 的 26 道题里 21 道命中该指标。
- 偏好相关度判断是词面的，可能漏判语义相关的偏好：补了作用范围信号后，1500 份入口回执里判为相关的候选偏好比例是 15.7%→17.2%；人工复核 20 条仍被判无关的，明确该给 5 条、两可 5 条、确实无关 10 条。被判为无关的偏好仍以编号和适用条件出现，可按编号读取，但模型不一定会去读。
  该机制已登记为 `entry_preference_relevance`，可单独关。
- 约 94% 的候选被标为低置信，包括命中目标的候选：置信度现在区分度弱，只适合当排序与提示信号，不要当"对/错"。
- "固定前缀跨轮字节不变"只在数据没变的轮次成立：目录地图里各主题条数随入库实时变化，宿主长度上限也会让地图在"省略/恢复"间切换。
  在 1170 轮真实注入样本的离线重放里，每轮总字符平均减少约 4.5%。

## 四、检索（工作流 D）

**改了什么**（均在 API 的 `engine/search/` 下，全部挂开关）

- **中文全文臂**：关键词臂以前按空白切词，中文整句成一个超长词，几乎不可能命中。现在可改查库里已有的中文二元组列
  `search_vector_cjk_v1`（英文仍按词），排序用长度归一化的 `ts_rank`。
- **数值通道**：金额、日期、版本、百分比、编号等做精确匹配，作为第五路进融合。
- **融合修正**：旧融合里图检索臂的种子来自语义臂，同一批文档拿到两张高度相关的票，会把语义臂排前的目标挤出前 100。
  现在融合支持按臂加权（如 `graph:0.5`）。
- **精确语义扫描**：绕过近似索引做精确扫描，消除近似索引最差 10% 的漏召。
- **可复现**：分数并列时按 id 决定先后（SQL、Python 排序、融合、图臂预算截断），同一查询两次结果完全一致。
- **覆盖报告**：`RecallResponse.coverage` 给出范围总数、各臂候选数、饱和臂、各截断点与是否穷尽。

**默认**：中文全文臂、数值通道、加权融合、精确扫描、覆盖报告**默认关**（作者本机的 API 环境已把这五项打开）；稳定排序**默认开**（它只打破并列，属于缺陷修复）。
7.0 没有为它新增迁移：中文列与索引在作者本机的库里已存在（此前的中文索引上线时建立），代码按 `information_schema` 探测，库里没有该列时自动回落到原关键词列，所以在没有该列的库上打开开关也不会报错，但也得不到中文全文的效果。

**怎么开 / 回退**：在 API 环境文件里设 `EVOLVING_PROFILE_API_RECALL_CJK_BM25=true` 等（完整清单见
[docs/CONFIG-REFERENCE-中文.md](docs/CONFIG-REFERENCE-中文.md)），重启 API。删掉变量或设 `false` 即回到原行为。

**实测**

线上打开这五项后重跑同一题库全量：开发集 122→137/169、留出集 39→43/53、锚点 15→16/20；对朴素基线的净值 +156→+176。这是单人私有题库上的结果，不是公开基准，留出集只有 53 题，区间很宽。

此前的离线估算（240 题：开发集 167、留出集 53、锚点 20，仅含有出处标注的题），复算各臂名次，看"正确出处是否进融合后前 20 名"：

| 组 | 现状（四臂 RRF） | 全部打开后 |
| --- | --- | --- |
| 开发集（167 题） | 92 | 139 |
| 留出集（53 题） | 27 | 41 |
| 锚点（20 题） | 11 | 17 |

- 离线估算基于线上 API 的 trace 重放，口径（前 20 名）与线上评测（出处是否出现在返回候选里）不同，方向一致；调参只看开发集，留出集与锚点单独列出。
- 数值通道只在 10/240 题里抽到数值，单独命中 7 题，增益很小，但不伤其他题。
- 精确扫描 vs 近似索引：约 9 万行规模下，每类取 1000 条时近似索引并不更快（p50 0.58 秒对 0.59 秒，p95 1.08 秒对 1.19 秒），
  精确扫描消除最差情况的漏召（top100 重合最差 0.903 → 1.0）。规模涨到几十万行时需要重测。
- 中文臂的代价：每题 p50 约 0.13 秒、p95 约 0.62 秒。
- 仍有 18 道题在所有检索臂里都排在 100 名外或不可见，几乎全是偏好与规则类，问法与记忆措辞差太远；别名扩展帮不上，目前没有任何一题被确证修复，唯一的希望是第二轮的查询改写（要真实模型预算才能测）。
- 时间衰减默认用调用时刻的 `now`，跨天重放分数会漂移；第二轮加了 `scoring_now` 参数可固定。

**检索第二轮（代码已合入，全部默认关闭，效果没有测）**

- **别名挖掘**（`api/tools/mine_entity_aliases.py`，默认 dry-run，`--apply` 写入并带批号可回退）：按声明句式、首字母缩写、拼写变体、中英对照四类证据挖实体别名；作者本机 dry-run 挖到 682 条候选，抽样 30 条判对 28 条；写入阈值默认 0.85。检索侧别名展开（`RECALL_ALIAS_EXPANSION`）在离线对比里净效果为负（被扩展的 27 题里 5 题变好、11 题变差），**建议保持关闭**。
- **查询改写**（`RECALL_QUERY_REWRITE`）：只在首轮低置信时触发（离线触发率开发集 16.6%、留出集 22.6%、锚点 15.0%），走 API 进程内受预算管控的调用，每次约 270 token，进程内日上限 300 次；任何失败都只是"没有变体"，召回照常。**效果没测**（要真实模型预算）。
- **截断标注**：`coverage` 增加 `limits` 与 `cut_ids`。实测内部候选池上限与重排上限在 6000 token 预算下从不卡住，真正的截断点是调用方的 token 预算；`RECALL_POOL_FOLLOWS_BUDGET` 让候选池跟随预算，默认关，在 6000 预算下 0/242 题受益。
- **嵌入模型校验**（`RECALL_EMBEDDING_GUARD`）：bank 级模型标识戳记加检索前校验，不一致时跳过稠密类检索臂（关键词臂与数值臂照常）；戳记是显式运维动作（`api/tools/stamp_embedding_model.py`，默认只读），召回时绝不自动盖章。写入侧没拦。
- **充分性与跨层互验信号**（`RECALL_SUFFICIENCY_SIGNAL`、`RECALL_CROSS_LAYER_CHECK`）：只标注，不改结果集；没有标注样本评估。
- 约 2.3 万行记忆没有向量是**暖层设计**（向量存在暖层表，由中文全文臂覆盖），不是缺陷。

## 五、偏好治理（工作流 F）

**改了什么**（均在 `guidance/` 下，配置 `guidance/preference_governance.json`，环境变量 `EP_PREF_<开关名大写>` 可覆盖）

- **评审改分项打分**：证据是硬条件（至少一条有效、带原文的来源，且不全是助手的话），之后"用户本人表达 / 可泛化 / 清楚且带条件"
  三项 0–1 分，总分达到 0.7 才通过；一次性或临时表达是否决项。网关失败不再记为"不支持"，而记为"未评审"、可重试。
  不通过的候选写进可复审队列，注明缺什么就能过。
- **写入三道防线**：一次性指令不升格；"暂时/这次"不记成永久；推断型偏好要两个以上独立信号（同一宿主同一天只算一次，跨宿主加权）
  才进稳定层，否则落到"情境层"，不弹确认、不阻塞。
- **信号按修复成本定权**：用户直接改稿最强，沉默验收最弱。
- **冲突处理**：条件互不相交就并存，否则取代（只改旧条目状态，不删不改正文，可回退）。
- **三层作用域与八个维度**：稳定 / 情境（按项目或任务）/ 瞬态；维度在原五维基础上增加"自主权与委托""认识论与反奉承""状态切换与硬红线"
  三个标签（只在治理视图里出现，不改原有分类字段）。
- **助手补偿规则隔离**：只为纠正某个助手历史失误而写的规则，标注目标助手和退役条件，默认可只给目标助手家族的宿主。
- **读取侧新增字段**：每条偏好可附 `governance` 字段（短句、适用条件、例外、作用域、层级、维度、证据强度、确认时间等），
  并可单列"硬谓词"（"忘掉某事"类和用户明确的禁令），不经相关度筛选。
- **存量清理工具** `guidance/preference_backfill.py`：补作用域与维度、裁决待复核、重评；默认 dry-run，可按批回退。

**默认**：`review_provider_error_as_unreviewed`、`review_recheck_queue`、`write_guards` 默认**开**（只影响新评审与新发布）；
`review_mode_scored`、`conflict_auto_supersede`、`governance_view_fields`、`hard_predicates_always`、`assistant_compensation_filter` 默认**关**。

**怎么回退**：开关都可用环境变量或配置关闭；批处理用 `--rollback <批号>`；关 `review_mode_scored` 即回旧评审提示词。

**实测与限制（作者本机）**

- 存量作用域补齐：223 条里 195 条由确定性规则补齐并已在作者本机写入（批日志可用 `preference_backfill.py --rollback <批号>` 回退）；另 28 条作用域与 51 条待复核需要模型，没有执行。
- 实测生效偏好 223 条（不是此前估计的 249）；"102 条待复核"实际是 51 条条目 × 2 行审计，要裁决的是 51 条。
  只有 60/223 条有结构化字段，作用域里领域字段几乎全空（1/223），所以存量清理能补的东西很多。
- 旧评审规则在一轮 208 条候选里通过 0 条；离线回放显示主因不是证据缺失，而是"全部主张都要两条独立来源支持"的全有或全无规则。
  新规则能否让合理的候选通过，**要等模型评审真正跑过才知道**，离线回放只能给确定性部分的结论。
- 回放里 187/208 条的来源记忆没有"谁说的"元数据，新规则把它们交给模型判断，模型判断得准不准**未验证**。
- 单次误导表达的构造样本（20 条）进入稳定层为 0，但样本是按同一套规则写的，有自证嫌疑。
- 冲突处理的代码与测试齐全，但**尚未接入发布链路**（需要"新候选与已有哪条冲突"的配对判断，要用模型）；
  结果信号表也尚未在发布时自动合入。

## 六、知识库治理（工作流 I）

**改了什么**（`host-adapter/lib/kb_governance.py`，命令行 `kb-governance.py`、`kb-method-quality.py`，配置在知识平面 `config.json` 的 `governance` 段）

- **四分支路由与合并账本**：提案可取代、并列、融合或新建；账本只追加，任一合并可一步撤销（`git revert` 该条的全部提交并摘掉补的别名）。
  取代必须由调用方显式给出被取代文档的 `supersedes_kb_id`，系统不从正文里猜。
- **提案自查**：新文档提案被某篇现有文档覆盖 90% 以上时自动驳回并记录。
- **只读报告**：文档依赖与级联复核、漂移检查（已退役的说法还被现行文档当现在时使用）、零结果分流（缺别名 / 缺内容 / 软零结果）、
  使用信号（被读、被纠正、被撤销）、复核节奏（按易变性分四级）、方法论质量五项度量。
- **矛盾扫描**：只有代码和假对象测试，需要你配置判官模型，每次扫描最多问 20 次，调用走统一预算入口。

**默认**：`signals_enabled`、`reports_enabled` 默认**开**（只读）；`route_enabled`、`dedupe_enabled`、`cadence_enabled`、
`contradiction_enabled` 默认**关**。建议先开 `dedupe_enabled`，再开 `route_enabled`。

**回退**：删除 `governance` 配置项即回默认；已发生的合并或取代用 `kb-governance.py undo <编号>` 还原。

**限制**：三个知识库共 456 篇（作者本机）的只读体检里，易变性标注覆盖率是复核节奏的瓶颈（340 篇没标，全部落到"中"）；
共读日志太少，"共读簇扩展"（I10）与"索引侧剥离元数据"（I9）只做了调查与设计，没有实现；
"说明书按触发时机分层"（I12）需要走提案修订控制面文档，没有在代码里做。

## 七、情景纪要与交接卡（工作流 G）

**改了什么**（`events/`）

- **六栏纪要**：意图不变量、决策与理由、证据锚点、已否决的路、阻塞与下一步、时间与进行状态；每个条目必须带指向本次材料的锚点，
  校验不过会带问题清单重试一次，仍不过则保留可通过的条目并标 `schema_incomplete`。
- **条目增量更新**：只多了新回合时，只把"当前条目的精简 JSON 加新回合原文"交给模型，要增删改操作；条目只改状态不物理删除；
  需要重修时只读原始回合，不对摘要再做摘要。
- **时间换算交给代码**：`events/timeparse.py` 把"下周三""月底""N 天后"等换算为绝对时间，模型只抽原话。
- **结构化交接卡** `events/handoff.py`：目标、禁令、决定、进展、下一步、已否决，禁令永不被长度上限截断。
- **前瞻意图寄存器**（`events/intents.py`）与**四档主动动作**（`events/proactive.py`）：只提供函数和假对象测试，读路径与写路径调用点都没有接。

**默认**：`EP_EPISODE_SIX_COLUMN=0`、`EP_FORWARD_INTENTS=0`、`EP_PROACTIVE_MODE=off`、`EP_PROACTIVE_INTERRUPT=0`，全部**关**。
这些功能的数据库定义文件 `events/ddl/002_forward_intents.sql`、`003_proactive_decisions.sql` 在启用对应功能时才需要执行，本版不要求。

**限制**：存量 200 篇纪要全是旧格式，无法靠规则区分出意图与决策，所以交接卡对存量只能降级；要完整卡需对该会话重生成六栏纪要。
六栏只覆盖 session 层，day / week / project 层仍是旧提示词。提示词质量只能在真实模型上验证，假对象测试只验证结构与校验逻辑。
主动动作是"影子"功能：没有数据证明它不会过度打扰，启用前应先在影子模式观察。

## 八、过程记忆（工作流 H）

**改了什么**

- **`agent_recall` 提速**：同一次调用里，相关度分类按（问题、正文、来源上下文、范围核验）缓存，输出逐字节不变。
  同进程单次耗时由约 10.5 秒降到约 4.2 秒；用 35 个查询逐字节对比结果一致。**默认开**，
  `EVOLVING_PROFILE_PROCESS_RELEVANCE_MEMO=0` 关闭。
- 另有 4 个模块**已实现、默认关、尚未接进读写路径**：提炼门槛（至少两次独立实例、有失败到成功的对照、有意外度）、
  按时机加载（成功经验任务开始前加载，排障经验只在对应故障出现时加载）、三层溯源与技能按版本回滚、冲突裁决顺序
  （当前指令 > 安全与遗忘 > 环境真相 > 技能与偏好 > 背景）。
- 附一个只读审计脚本 `host-adapter/process-memory-audit.py`。

**限制（作者本机的存量审计）**

- 存量 648 条整理层与技能层候选里，**没有任何一条**满足全部确定性提炼条件：75 条是单次偶然，573 条有多实例但没有"失败到成功"的独立验证。
  这是数据采集问题，不是门槛太严；写入侧需要把"同现场的失败回执"和"之后的测试通过回执"绑成一对。
- 当前可检索的过程记忆里，原始工具回执类噪声有 15102 条，有内容的只有约 850 条（排障经验 662、成功经验 189）。
- 过程记忆自建评测 40 题（开发 25、留出 11、库外 4）的基线命中是开发集 12/25、留出集 4/11，主要瓶颈是排序而不是召回面
  （未命中的 20 题里 11 题的出处其实在候选里，只是排在第 9–44 位），这部分没改。
- 向量**没有**按嵌入模型版本分开存放（两个同为 384 维的不同模型会悄悄混用同一列），分表是需要 API 迁移的独立任务，本版没做。
- 技能治理（拆分、退役、合并）、按（技能，模型）记有效性、跨模型对比蒸馏、并发写暂存只有调查与设计，没有实现。

## 九、飞轮与机制登记（工作流 J）

**改了什么**

- **机制级登记表** `config/mechanism-registry.json`：EP 里所有"替模型做判断或限制它怎么做"的机制逐个登记——
  补的是哪个模型短板、属于哪一类（`model_workaround` / `safety_invariant` / `data_contract` / `resource_limit` / `product_feature`）、
  怎么关、默认在哪些档开启、复验日期与到期日。当前登记 50 项。命令行 `host-adapter/mechanism-registry.py`：
  `list`、`check`（找三类问题：代码里有开关没登记、登记了但开关不存在、已过到期日未复验）、`sunset`、`renew`、`export-delivery`。
- **日落**：`model_workaround` 类 90 天未续验会被建议休眠；默认只出清单，不自动休眠。
- **规则卡**（`host-adapter/lib/flywheel_card.py`）：在已有规则台账上补结构化理由、适用条件、到期复核日期；
  计分按"失败侧加权、有用只认回放里去掉就复发"，不把"用了没被纠正"记成成功。先旁路运行。
- **回放升级**：冻结快照、三态判读、记录所用模型；**机械检查一票否决**（格式、容量、逐字重复、引用存在）；
  攒批再改与防来回改；规则依赖图与二分定位（植入坏规则能在对数步内定位）；换模型流水线骨架。
- **夜间自发现**与**缺陷注入体检**：只做了不需要模型的部分与接口，属于影子功能。

**默认**：只读统计与清单类默认开（`card_enabled`、`reports_enabled`、`sunset_list_enabled`、`resident_list_enabled`、
`replay_snapshot_enabled`）；会改变行为的开关默认关（`gate_enabled`、`batch_enabled`、`auto_dormant_enabled`、
`discover_enabled`、`inject_audit_enabled` 等）。配置在知识平面 `config.json` 的 `flywheel` 段。

**限制（作者本机）**

- 53 条现行规则里 46 条是随说明书迁入的"创立条款"，从来没有失败案例；靠回填补不上"可追溯"。可追溯度只有约 0.04（2/53）。
- 53 条常驻规则里只有 1 条有"去掉会变差"的对照记录。
- 回放案例只有 5 个，没有任务型案例；每晚全量回放估算约 42–62 万 token，上限估算，没有实跑。
- 机制登记里 9 项当前没有关闭开关：其中 5 项属安全或数据正确性类，设计上不提供；另外 3 项是按能力分档要切换的措辞类机制（需要接线后才有开关），
  最后 1 项（本地原生记忆访问护栏）只对选择启用的原生会话生效。`check` 在发版前应当没有未登记项。
- 登记表的首次复验日都是初次盘点，只确认了位置与开关存在，**没有做过"有它/没它"的换代对照**，所以登记不等于验证有效。

## 十、效用闭环（工作流 K）

**改了什么**（`host-adapter/utility-replay.py`、`utility-report.py`、`host-adapter/lib/utility_*.py`、`config/utility.json`）

- **夜间配对重放**：挑高杠杆轮次（被纠正、测试失败、回滚等）加少量随机对照，一次"带记忆"一次"不带记忆"，没送达的记忆直接判零；
  整体有差异的才逐条单删，最多 4 条；两边不稳定补跑到 3 次。首要目标是抓"不带能做对、带了反而错"的负向反转。
- **判定**：编码轮次走确定性（被回滚算错、测试通过与否，需要外部沙箱运行器，本版未提供）；对话轮次走异源盲评
  （裁判与执行不同模型家族，先写理由后打分，A/B 位置互换各判一次）。
- **根因分流**：记忆的错 / 推理或工具的错 / 用户改主意 / 未定；拿不准一律"未定"。
- **五档信用**按宿主家族分开，带样本数与 Wilson 区间；样本不足 3 次标"样本不足"。
- **降级建议**：只出清单，默认不应用；主检索置信度极低时可兜底召回被降级的记忆。
- **看板** `utility-report.py`：各宿主相对"无记忆"的净胜率、有益/无效/有害占比、最有害 10 条，含被动版（无需重放）。

**默认**：重放默认只 dry-run（`run --execute` 才调模型）；后验采样（K5）、策略路由（K7）、本地仲裁器（K8）**默认关**；
降级只出清单（`demotion.apply_enabled=false`）。这些功能还**没有接进读路径**（接线说明在配置与报告里，需要你自己决定）。

**限制（作者本机）**

- 回执数据只有 5 天，今晚能选出的重放轮约 11 个，累计到 200 对配对要约 5 周；逐条记忆的信用多数长期是"样本不足"。
  K5、K7、K8 在单人规模下基本攒不够样本，所以只留开关。
- 被动版（没有重放，只比较注入与未注入的轮次事后被纠正的比例）：注入轮 7/123（5.7%）对未注入轮 4/113（3.5%），
  差 +2.2 个百分点，95% 区间 [-3.8, +8.1] **跨过 0**。这是相关而不是因果，现有数据**不能**说记忆让纠正变多或变少。
- 重放用的提问文本只有入口回执里最长 600 字的预览，没有会话前文；重放是无工具的单轮对话，不是完整带工具的代理回合。

## 十一、工具收敛（工作流 T）— 代码已合入，默认不切换

**改了什么**（`host-adapter/`）

- **内部路由器** `lib/tool_router.py`：一句话提问，判定查哪几类（事实、偏好、过程经验、知识库、纪要，辅助类目录、个人记录、RAG），事实类用单点、深度、字面还是全量盘点，要不要查全。复用钩子已有的路由信号，不另造一套。规则：调用方显式给的范围、类型、是否查全一律照办；事实类总在内（宁多勿漏）；记忆禁令照遵；主路径**零返回**时才并查邻近路径。已登记为机制 `tool_router`（补的是"模型要预先猜对该调哪个工具"），`EVOLVING_PROFILE_TOOL_ROUTER_MODE=all` 可关（不判别，五类主来源全查）。
- **四个入口** `ep_find`（找）、`ep_read`（读原文）、`ep_status`（看现状）、`ep_write`（写）：在进程内直接调旧工具的实现，多路并行、单路失败只记进覆盖信息；统一返回结构：结论三档（`hit`/`partial`/`none`）、条目编号（可直接交给 `ep_read`）、置信度、来源等级、时间、生命周期、`coverage`（计划类、实际查询类、逐路 returned/total/truncated/error）、翻页游标；入口层做类型校验，错误统一是"字段 + 期望 + 示例"的调用契约错误。30 个旧工具的功能都有对应写法，逐条参数化测试断言"新入口调到同一个旧实现、返回同一批编号"。
- **三态暴露** `legacy`（只列旧工具，**仓库默认**）、`both`（新旧都列，旧工具描述前加一行"建议改用 ep_find"）、`facade`（只列四个入口加 13 个未映射的写类工具，旧名仍可调用）。取值顺序：环境变量 `EVOLVING_PROFILE_TOOL_SURFACE_MODE` > `tool-surface.json` 里该宿主的值 > 其 `default` > `legacy`；旧名在任何模式下都照常可调，所以切换期间旧名调用零报错。活动日志新增 `via_alias`、`alias_of`、`tool_surface`、`argument_summary`（只记参数名与类型、长度，不记文本）用来统计旧名用量。
- **本机命令行 `ep`**：`find / read / status / route / guide / ledger / reflect / kb-status / surface / tools`，并转调知识库治理、机制登记、模型分档、评测、效用、飞轮、结果信号等脚本；被挪出对外工具清单的低频操作（台账、反思、说明书、路由检查、目录列表）都能在这里用。
- **占用统计**：受管宿主（30 个工具）工具声明加说明书的 token 数，`legacy` 14,466→`facade` 1,757（分词器实数，约 -87.9%）；Codex（43 个工具）18,788→6,079（-67.6%，`facade` 下仍列 13 个未映射的写类工具）。`both` 是过渡态，比现状多约 16%。复现：`ep tools --mode legacy --governed`、`ep tools --mode facade --governed`。
- **缺陷修复**：适配器把"task 传成字符串"当内部错误崩溃（盘点里 22 次），现在入口层先校验，按调用契约错误返回（四种坏参数形状有真起适配器进程的回归测试）；活动日志补参数摘要与多个工具的返回数。

**默认与开关**：暴露方式默认 `legacy`，**对外仍是原有 30 个工具，名字与参数不变**；新代码装上后不改变你现有的工具清单。要试，写 `tool-surface.json`（如 `{"default": "both"}` 或只给某个宿主）或设环境变量；改配置文件后宿主要开新会话或重连 MCP，环境变量要重启宿主。回退：改回 `legacy`（或删配置）。

**实测（作者本机、单用户私有题库，不是公开基准）**

| 指标 | 开发集（169） | 留出集（53，未参与调参） |
| --- | --- | --- |
| 路由器选对率（调参前→后） | 81.7%→94.1% | 66.0%→83.0% |
| 现状：题库里单工具选对率 | 71.0% | 52.8% |
| 命中：旧工具直调 / 经 `ep_find` | 137/169 / 137/169 | 43/53 / 43/53 |
| 逐题翻转（修好/弄坏） | 0 / 0 | 0 / 0 |
| 返回体积中位（字符） | 24,824→29,075（+17%） | 25,339→29,041（+15%） |
| 耗时中位 / P90 | 3.8→4.0 秒 / 5.8→13.4 秒 | 4.1→4.5 秒 / 6.7→13.7 秒 |

- 调参只看开发集；路由器漏查率开发集 5.9%、留出集 17.0%（主要是不带协作字眼的偏好题和排障说法）。偏好与过程的识别仍是关键词句式，没有用模型分类。
- 命中不变是预期：事实类总在内，离线评测里"多查一类"只体现为体积与耗时，收益要看线上"选错工具"的样本（模型不再需要预先猜对工具）。耗时 P90 翻倍来自过程类（`agent_recall` 单次中位 10 秒以上，已有提速但仍慢）。

**还没做**

- 宿主切换（`both`→`facade`）、把四入口契约接进钩子固定前缀、同步仍写着旧工具名的全局说明文件（`CLAUDE.md`、`AGENTS.md`、钩子注入的使用说明）：都没做，切换前必须做，否则说明和工具清单对不上。
- `memory-eval.py --via ep_find` 的一行接线没做，对照评测目前只在 `host-adapter/lib/tool_facade_eval.py` 自带的脚本里跑过。
- 切换前的观察期（`both` 模式下看旧名调用量与 T7 指标）没开始。

## 十二、运维与可靠性（工作流 A）

- **统一模型调用入口**：进程外的模型调用（guidance、host-adapter 后台、controller、事件摘要）一律走
  `guidance/llm_budget_guard.py` 的 `call_model(request, timeout, *, caller, priority)`：先判当日预算，后台调用在预算触线时被拒绝，
  后台让前台，429/5xx/超时按 `Retry-After` 或带抖动的指数退避重试（最多 5 次），并记录调用方、优先级与用量。
  host-adapter 侧通过 `host-adapter/lib/llm_entry.py` 转发。守门测试 `guidance/test_llm_single_entry.py` 在任何文件自己拼模型接口地址时失败。
  API 进程内沿用其自带的受预算管控封装。
- **预算护栏**：代码默认告警 800 万、降档 1500 万、硬上限 2500 万 token（每日，均可配置）。降档只有两种模式：`eco_same_model`
  与 `local_4b`（没有本机成员时按前者处理，绝不退化成"最后一个成员"的付费兜底）。
- **统一计日时区**：预算日切、"今天/本周"查询、注入模型的当前时间统一按 Asia/Shanghai，可用 `EVOLVING_PROFILE_TZ` 覆盖；
  不依赖系统时区。launchd 的 `StartCalendarInterval` 仍按系统时区触发，需自行换算。
- **宿主归因**：显式宿主与模型标识；识别不出时记 `unidentified:<入口名>`，不再误记成 codex。
- **偏好发布评审可续跑**（`guidance/publish_observation_guidance.py`、`guidance_worker.py`）：评审结果按候选内容缓存，
  有时间预算、预算触线时保留已付费的评审结果；大运行文件在运行结束后清理。起因是旧评审在预算耗尽后反复整体重建而零产出。
- **备份**：知识库仓库打成 git bundle 并入日常备份与受保护路径（`scripts/backup-kb-bundles.py`，健康检查会读它的状态文件）。
- **保留策略**（`scripts/ep-trace-lifecycle.py`）：回执轨迹 180 天后压缩进按日归档（读回逐字节一致才移除原文件，不删）；评测结果全部保留；`worker-runs` 归档 90 天后**只列删除候选**，删除默认关（`--enable-delete` 才放行），受保护路径永不删，每次保留最新 20 份。作者本机的 worker 运行归档是约 10.6 GB、2365 个包，且仍以 0.6–1.2 GB/天的速度增长，所以默认 90 天上限达不到"≤ 2 GB"的目标，建议缩短删除期或设总量上限。
- **未包含**：写入失败的持久化重试与重放在本仓库没有对应代码（作者本机 39 批丢失是用系统自带重试接口补回的）。

## 十三、宿主适配与归因（工作流 C6 / A6 / U）

**改了什么**

- **宿主能力矩阵** `config/host-capabilities.v1.json`（机器可读，有结构与一致性测试）：逐宿主列接入方式、钩子事件、注入上限、能否拿到用户输入、模型标识来源、压缩事件。查清了一批实情：Claude 注入受宿主 1 万字符上限约束；Antigravity 的"拿不到用户输入"其实是工具驱动的预调用没有用户输入，桥接现在对这类调用直接放行；Codex 没有桥接，压缩后信号无处承载；豆包的脚本为避开命名空间绑定清掉了宿主变量。
- **宿主与模型归因**：`lib/host_identity.py` 规范化宿主别名与模型标识（拆掉思考档位后缀、过滤 `<synthetic>` 占位值）；两个请求头 `X-EP-Host`、`X-EP-Host-Model` 的约定与取值函数已就绪；识别不出时记 `unidentified:<入口名>`，不再误记成 codex。**请求头的调用点、MCP 宿主识别回退、API 接收端不在本版里**（分散在别的文件，另行接线）。
- **Claude 桥接**：给每个适配器输入补 `host_id` 与 `model`（模型从带 model 的主代理事件缓存而来）；压缩后第一次提问带一次 `ep_post_compact` 信号（并设环境变量 `EVOLVING_PROFILE_POST_COMPACT`、`EVOLVING_PROFILE_COMPACT_SEQ`），PreCompact 清掉说明替身的送达标记；桌面端转录剥离器认 7.0 的去重自闭合标记（原来会在标记处停住，把整条用户消息当 EP 注入丢掉）。压缩后读路径要用这个信号去拼交接卡，本版**读路径还没接**。
- **配置契约与迁移脚本** `config/config-contract.v7.json` 与 `python3 -m lib.host_integration.config_contract`：默认只报告；`--write-missing` 先备份、只补缺的键、不改已有值、不凭空造文件；环境变量只报"设了/没设"，从不输出值。
- **探针** `python3 -m lib.host_integration.probes`：每宿主生成可复现的合成钩子输入命令，`verify` 按暗号核对回执里的宿主、模型、来源；默认只打印命令，探针工作区加合成标记，不进记忆库。逐宿主验证需要人在该宿主里发一句话，本版没有逐个验过。
- **客户端同步**：`evolving-client` 的 OpenAPI 规范可由 API 代码导出（`evolving-client/scripts/export-openapi.py`），重新生成后新增 `include_superseded`、`as_of`、`coverage` 与心智模型分页的类型。

**限制（作者本机）**

- 近 14 天 Claude 转录里 1685 次 EP 注入，有 207 次（12%）超过 1 万字符被宿主落盘，模型只看见前 2KB 预览，预览里没有路由护栏；近 30 天 706 次压缩里 348 次（49%）四步压缩用完仍超限。针对性的有序降级在单独的分支里，**不在本版里**。
- MCP 调用记录里仍有约 29% 的 `unknown`，多半是评测与探针进程，没有逐条证实。
- 豆包、Antigravity、Trae 的宿主脚本在仓库之外，改动无法随版本发布。

## 十四、发版工具与证明（工作流 L）

**改了什么**（`scripts/`、`benchmarks/`）

- **发版总检查** `scripts/release-check.py`：11 步（发布仓与运行副本一致性、密钥扫描、机制登记、模型调用单入口守门、各目录单元测试、评测门禁、占位清零、版本、迁移、服务健康、7.0 状态备份覆盖），默认不跑评测（`--with-eval` 才跑，约 25 分钟，写临时目录并清理）。
- **回滚计划** `scripts/release-rollback-plan.py`：读每次上线的备份清单，出"回到某次上线之前"的恢复计划脚本（上线前不存在的文件移到隔离目录不删除；重启命令被开关守着）。限制：上线备份只覆盖代码，不含配置与数据库，这两项走各自的备份与迁移回滚。
- **注入链路探针** `scripts/ep-injection-probe.py`：以子进程调钩子入口，检查返回合法、契约前缀、`check_id`、回执落盘、合成标记、MCP 读工具；失败写状态文件并接进既有健康巡检（默认周期 300 秒，最坏约 535 秒内告警）。探针关闭自动召回，所以不覆盖检索流水线本身。探针不会自动安装（只有 launchd 样例）。
- **备份与保留**：7.0 新增的评测题库与结果、结果信号库、回执轨迹、效用库、模型分档、机制状态、知识平面账本、偏好队列与回填前像，全部纳入加密备份与受保护路径（单一清单 `scripts/ep7_state_paths.py`，缺它备份会直接报错，宁可告警不静默漏备）；保留策略见上一节。
- **公开基准跑法** `benchmarks/run_7_0.py`：默认 dry-run，打印命令、需要的 API 开关组合与预估词元；要执行必须同时给 `--execute`、`--budget-tokens` 与 `--api-started-with`，一次一个开关组合，用独立 API 实例，不拿生产 API 当目标；`benchmarks/compare_results.py` 按题逐个配对并算精确 McNemar 检验。**没有跑过，本版没有任何公开基准分数。**预估：两个基准各 30 题、单个组合约 300 万词元，三个组合（6.2 等价、7.0 默认、7.0 读路径开关全开）共约 890 万词元（摄取侧是估算）。基准是英文题，中文关键词臂与数值通道预计看不出差别，钩子侧的投递与注入也不在被测路径上。
- **发版清单** `scripts/RELEASE-CHECKLIST-7.0.md`：上线顺序、验证、回滚入口、预算批处理占位、新状态怎么恢复。

**限制**：探针只在隔离沙箱里对真实运行副本代码跑通过，没有在真实状态目录里跑过；`release-check` 在作者本机的当前开发状态下仍有不通过项（未接受的 parity 差异、5 个未登记的环境开关、`VERSION` 还没升、占位未清零），这是预期的发版前状态。

## 破坏性变更与迁移注意

**新增配置项与文件**

- 新配置文件：`config/eval-gate.json`、`config/mechanism-registry.json`、`config/model-tiers.json`、`config/utility.json`、
  `config/host-capabilities.v1.json`、`config/config-contract.v7.json`、`guidance/preference_governance.json`；可选的 `tool-surface.json`（按宿主选工具暴露方式）与 `config/trace-retention.json`（保留策略覆盖）放在状态目录。
- `config/recall-policy.json` 新增 `delivery` 段（`mode`、`annotate`、`injection`、`model_tiers`、`mechanisms` 等）。
  **你自己的运行配置如果没有这一段，行为不变（legacy）。要用新读路径，请把这一段并入你的配置**。
- 知识平面 `config.json` 新增可选的 `governance` 与 `flywheel` 段，缺省全取默认。

**环境变量**（新增，完整列表见 CONFIG-REFERENCE）：`EVOLVING_PROFILE_API_MEMORY_SUPERSESSION_ENABLED`、`EVOLVING_PROFILE_API_MENTAL_MODEL_ENTRIES`、
`EVOLVING_PROFILE_API_RECALL_*`（8 个）、`EVOLVING_PROFILE_RECALL_DELIVERY_MODE`、`EVOLVING_PROFILE_INJECTION_MODE`、`EVOLVING_PROFILE_TZ`、
`EP_PREF_*`、`EP_EPISODE_SIX_COLUMN`、`EP_FORWARD_INTENTS`、`EP_PROACTIVE_*`、`EVOLVING_PROFILE_PROCESS_*`、`EP_UTILITY_*`、
`EVOLVING_PROFILE_API_RECALL_*` 第二轮 7 个与 `EVOLVING_PROFILE_API_EMBEDDING_MODEL_TAG`、`EVOLVING_PROFILE_TOOL_SURFACE_MODE`、`EVOLVING_PROFILE_TOOL_SURFACE_CONFIG`、`EVOLVING_PROFILE_TOOL_ROUTER_MODE`、`EVOLVING_PROFILE_POST_COMPACT`、`EVOLVING_PROFILE_COMPACT_SEQ`。

**数据库迁移**

| 文件 | 是否必须执行 | 说明 |
| --- | --- | --- |
| `api/evolving_profile_api/alembic/versions/a7c1d2e3f4b5_supersession_columns_in_alembic.py` | 升级到 7.0 时建议执行；对已有取代列的库是空操作 | 把 6.2.3 用独立 SQL 加的取代列纳入 alembic 链；幂等；降级是空操作。已有生产库的迁移版本号可能本来就落后代码，执行前请先核对 |
| `events/ddl/002_forward_intents.sql` | 仅启用前瞻意图时需要 | 本版默认不启用 |
| `events/ddl/003_proactive_decisions.sql` | 仅把主动决策日志写进库时需要（可选） | 默认写追加文件，不需要 |

7.0 没有其他表结构变更。心智模型条目化的内容都放在已有的 `structured_content` JSON 里。

**行为默认值变化**

- 默认开、会改变行为的只有三项：稳定排序（`EVOLVING_PROFILE_API_RECALL_STABLE_ORDERING`，只打破并列）、`agent_recall` 相关度缓存
  （输出逐字节不变）、`user_recall` 的 `max_results` 上限放宽（只在调用方传大值时有影响）。工具暴露方式默认 `legacy`，所以新入口默认不出现。
- 随附的 `config/recall-policy.json` 默认 `annotate`：直接用随附配置的新装，召回返回的是**更多、带标注的候选**，体积约为 6.2 的 6 倍。
- 后台模型调用在预算触线时会被**拒绝**而不是排队重试到耗尽（`BudgetPaused`，退出码 75，重跑即续）；自己写的脚本要走统一入口。
- 计日时区改为 Asia/Shanghai；如果你的系统在别的时区，"今天"的边界会变。

**回退**：所有新行为都挂开关，关掉即回到 6.2 行为；批量写入类工具都有 `--rollback`；数据库迁移是幂等的，降级为空操作。

## 证据边界

**这是什么证据**：全部实测数字来自作者本机的**单用户**环境和作者**自建的**题库，没有第三方复现，也没有跨用户样本。
题库 289 题取自同一个人的真实历史，其中开发集 169、留出集 53、库外题 26、锚点 20、陷阱题 21；题目含个人信息，不进仓库。

**可以相对放心的**：

- 读路径"标注不拒绝"改造前后的出处命中率与"发现候选却不返回"的变化。两次评测用同一个库、同一份题库，旧档重跑结果与基线逐组一致，
  新档数字在上线后的全量评测里被再次核对（开发集 122/169、留出集 39/53、锚点 15/20）。之后打开检索开关（137/169、43/53、16/20）与读路径第二轮（150/169、45/53、17/20，其中一部分靠新判分规则）各有一次全量评测，期间线上 API 与库还有别的变化。
  但留出集与锚点样本量小，区间很宽；开发集上定的参数（首页 60 条）只在开发集上调过，留出集没参与调参但也不是盲测。
- 评测一次全量不调用模型（0 模型 token），约 25 分钟。
- 7300 条重复记忆打取代标记的操作可回退，记忆总行数不变。

**需要打折看的**：

- 检索侧的"前 20 名题数"是**离线估算**；线上全量评测的口径不同（出处是否出现在返回候选里），方向一致但数字不能互相换算。
- 命中率衡量的是"出处是否在返回里"，不是"模型答对"。评测运行器会输出"相对朴素基线的净值"，但每次评测都输出这个数（作者本机约 +108 到 +192 题，是系统独对减基线独对），但基线很弱（命中率约 7%），净值大不代表相对强基线也大，本日志不据此下结论。
- 库外与陷阱题的旧口径"弃答率"在 annotate 档下降为 0，新口径偏宽，只能当护栏。
- 效用闭环没有任何有效的因果数据：重放累计 0 对；被动版区间跨 0。
- 工具收敛的"选对率"是路由器判出的类与题目所属类对得上的比例，题库里的"现状单工具选对率"是题库记录的调用工具与题目类型对得上的比例，两者都不等于"模型最终答对"。
- 没有任何公开基准分数；单人私有题库上的数字不能当作与其他系统的比较。
- 过程记忆、偏好治理、知识库治理里的百分比多来自规则或回放的"确定性部分"，模型环节没有验证。

**带开关交付、默认关、数据不足以证明有效的机制**：中文全文臂、数值通道、加权融合、精确扫描（检索）；取代链与归并只追加、心智模型条目化（写路径，
本机已按需开启但代码默认关）；分项评审、治理视图字段、硬谓词、补偿规则隔离（偏好）；路由、去重、复核节奏、矛盾扫描（知识库）；
六栏纪要、前瞻意图、主动动作（纪要）；提炼门槛、按时机加载、三层溯源、冲突裁决顺序（过程记忆）；
机械检查一票否决、攒批、自动休眠、夜间自发现、缺陷注入体检（飞轮）；后验采样、策略路由、本地仲裁器、降级应用（效用）；按能力分档的投递。

## English summary

**EP 7.0.0** (pre-release text; `VERSION`, the README badge and the release manifest are bumped at release and still read 6.2.11), `[[TBD-AT-RELEASE: date]]`, baseline EP 6.2.11. Theme: build the ruler first, then use it to change the read and write paths, then register every mechanism that "makes decisions for the model" so it can be switched off, compared and retired. Full detail is in the Chinese text above; this is the faithful short form.

- **Evaluation foundation.** A memory-side eval runner (`host-adapter/memory-eval.py`) runs a question bank through the real read path plus a naive raw-text baseline, reports per group (dev, holdout, out-of-bank, anchor, trap), uses deterministic scoring only (zero model tokens per full run), re-runs only discordant questions up to 3 times, and adds a statistics library (Wilson, McNemar, sequential e-value, three-state verdict). Per-turn retrieval receipts, an outcome-signal table and an opt-in commit gate are included. Only a synthetic fixture ships; the author's 289-question bank (169 dev, 53 holdout, 26 out-of-bank, 20 anchor, 21 trap) is private. Holdout is reported separately but is not blind.
- **Write path and lifecycle.** Supersession chain (`include_superseded`, `as_of`), source-authority levels with taint inheritance, re-import guard, dependency review, append-only consolidation, paged mental models (≤ 10,000 characters per page), failure-ledger cleanup. One switch (`EVOLVING_PROFILE_API_MEMORY_SUPERSESSION_ENABLED`) covers most of it; **off by default in code**. On the author's machine 7,300 exact-duplicate memories were marked superseded (no physical deletion, reversible by batch). A migration `a7c1d2e3f4b5` brings the supersession columns into the alembic chain; it is idempotent.
- **Read path.** "Annotate, don't reject": low-relevance candidates are kept, ranked after high-confidence ones, and carry confidence, source level, time, downgrade reason and supersession/conflict notes. Only superseded values, verbatim duplicates and permission/scope denials are filtered. Shipped config defaults to `annotate`; a config without a `delivery` section stays on `legacy`. Author's machine (single user): source-hit rate dev 42% → 72% (122/169), holdout 49% → 74% (39/53), anchors 35% → 75% (15/20); "candidates found but none returned" 26 → 0 questions; median payload ~4,100 → ~26,000 characters (a real cost; a second round with compact rows and shorter low-confidence previews brought it to ~15,700, still above the 12,000 target); p50 latency up by ~0.4 s. Later full runs on the same bank: 137/169, 43/53, 16/20 after the retrieval switches, then 150/169, 45/53, 17/20 after the second read-path round (part of that gain comes from a corrected scoring rule for time-dated questions). The old "empty reply = correct abstention" metric no longer applies in annotate mode.
- **Retrieval.** CJK-aware keyword arm, typed-value arm, weighted fusion, exact semantic scan, stable ordering, coverage report. All off by default except stable ordering. Switched on in the author's environment, the full run moved source-hit from 122 to 137 of 169 (dev), 39 to 43 of 53 (holdout) and 15 to 16 of 20 (anchors); an earlier offline estimate of the top-20 count went from 92 to 139 (dev) and 27 to 41 (holdout). A second retrieval round (alias mining, query rewriting, embedding-model check, sufficiency and cross-layer signals) ships off and is unmeasured.
- **Preference governance.** Scored review, three write guards, scope/tier/dimension fields, assistant-compensation isolation, backfill tool. Mostly default off; whether the scored review actually raises the pass rate is untested until a model review has run.
- **Knowledge-base governance.** Four-branch routing with an undoable merge ledger, duplicate-proposal rejection, dependency/drift/zero-result reports, review cadence. Read-only reports on; routing and rejection off.
- **Episode summaries and handoff.** Six-column summaries, entry-level increments, deterministic time parsing, structured handoff cards; forward intents and proactive actions are shadow-only. All off.
- **Process memory.** `agent_recall` ~2.5× faster with byte-identical output (on). Distillation gate, load policy, layering and conflict order are implemented but off and not wired in. The author's stored candidates contain none that meets the gate (a data-collection gap).
- **Flywheel and mechanism registry.** 50 registered mechanisms with the model shortcoming each compensates for, switch, review date and sunset; rule cards; frozen-snapshot replay; mechanical veto. Registration is not validation: no on/off comparison has been run yet.
- **Utility loop.** Nightly paired replay, blind judging, root-cause triage, five-level credits, a dashboard. Rank sampling, policy routing and the local arbiter are off. So far there are zero replay pairs, and the passive comparison (corrected-after-injection 5.7% vs 3.5%) has an interval that spans zero: it shows no effect either way.
- **Tool convergence: code merged, not switched on.** Four entry points (`ep_find`, `ep_read`, `ep_status`, `ep_write`), an internal router, a `ep` command line and a three-state exposure setting (`legacy` default, `both`, `facade`) ship here; the exposed tool list stays the original 30 tools unless a deployment changes it, and old names keep working in every mode. In `facade` mode the tool list plus instructions shrink from 14,466 to 1,757 tokens on a managed host. On the author's bank, `ep_find` returned exactly the same hits as the old tools (137/169 dev, 43/53 holdout, no flips) with 15–18% more payload and a longer worst-case latency. Host cut-over and the global instruction files that still name the old tools are not done.
- **Hosts and release tooling.** Machine-readable host capability matrix, host/model attribution (request-header call sites not wired), a post-compaction signal from the Claude bridge, per-host probes, a config contract with a migration script; `release-check`, a rollback-plan generator, an injection-chain probe, backup coverage for the new state, a retention policy and a reproducible public-benchmark runner. **No public benchmark score is included**; the runner has not been executed (about 8.9M tokens for three switch combinations, an estimate).
- **Operations.** One model-call entry (`call_model`) with budget check, backoff and foreground priority, guarded by a test; unified Asia/Shanghai day boundaries; host attribution fixes; resumable preference publication review; knowledge-base git bundles in the backup.
- **Migration notes.** New config files and a `delivery` section in `recall-policy.json`; new environment variables; migration `a7c1d2e3f4b5` (idempotent, recommended); two optional DDL files only when the matching feature is enabled. Everything new sits behind a switch.
- **Evidence boundary.** All numbers come from one user's machine and a self-built question bank; no third-party reproduction. Hit rate measures "the expected source appears in the returned candidates", not "the model answered correctly".
