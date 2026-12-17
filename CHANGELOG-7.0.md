# EP 7.0 更新日志

版本：`[[待发版补：版本号]]`　发布日期：`[[待发版补：发布日期]]`　基线：EP 6.2.11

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
- 变更门禁在作者本机尚未启用：锚点题当前线上基线 15/20 没有全过，启用即会拒绝所有受保护路径的变更。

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

**默认与开关**

- 仓库附带的 `config/recall-policy.json` 里 `delivery.mode` 与 `delivery.injection.mode` 为 `annotate`。
  **如果你自己的运行配置里没有 `delivery` 段，行为仍是旧的 `legacy` 档**，所以只更新代码不会改变你现有的运行行为。
- 环境变量 `EVOLVING_PROFILE_RECALL_DELIVERY_MODE`、`EVOLVING_PROFILE_INJECTION_MODE` 可临时覆盖（评测 A/B 用）。
- 按能力分档的"配置与裁决"已落地（`host-adapter/model-tiers.py`），但**读路径尚未按档取参**：分档投递需要把
  `config/model-tiers.json` 的 `delivery` 段接到 `recall_delivery.py` 与注入路径，本版未接线，所以当前所有模型走同一档投递。
  `[[待发版补：分档投递接线是否在本版完成]]`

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

- 命中率的口径是"期望出处是否出现在返回的候选里"，不等于"模型答对"。留出集 53 题、锚点 20 题的置信区间很宽
  （留出集 95% 区间约 0.60–0.84）。
- **代价要如实写**：返回体积约为原来的 6 倍（约 1 万 token）。后续的"分层预览"目标是把体积压到 1.2 万字符以内，
  方案在做，本版**未包含**。如果你的上下文很紧，可以在 `delivery.annotate` 里调小 `max_results` 与 `char_budget`；
  按开发集曲线估算，60 条改 40 条体积约降 1/3，命中率估计从约 75% 降到约 59%（是估算值，没有实跑）。
- **库外题与陷阱题的口径变了**：旧口径把"返回为空"算作正确弃答；annotate 档总会给出低置信候选，所以旧口径下这两组的弃答率
  从 69% 和 33% 降到 0%。我们新增了"没有高置信候选且包头标明低置信"的新口径，在这个口径下两组仍是 100%，
  但新口径偏宽，只能当作"不得下降"的护栏，不能用来衡量改进。
- 有 2 道带 `as_of` 的开发集时间线题出现真回归（返回了当时仍有效、之后才被取代的记录，判分规则与"按时点看历史"的语义冲突），
  原因尚未裁定是判分规则还是题目标注问题。
- 偏好相关度判断是词面的，可能漏判语义相关的偏好；被判为无关的偏好仍以编号和适用条件出现，可按编号读取，但模型不一定会去读。
  该机制已登记为 `entry_preference_relevance`，可单独关。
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

**默认**：中文全文臂、数值通道、加权融合、精确扫描、覆盖报告**默认关**；稳定排序**默认开**（它只打破并列，属于缺陷修复）。
7.0 没有为它新增迁移：中文列与索引在作者本机的库里已存在（此前的中文索引上线时建立），代码按 `information_schema` 探测，库里没有该列时自动回落到原关键词列，所以在没有该列的库上打开开关也不会报错，但也得不到中文全文的效果。

**怎么开 / 回退**：在 API 环境文件里设 `EVOLVING_PROFILE_API_RECALL_CJK_BM25=true` 等（完整清单见
[docs/CONFIG-REFERENCE-中文.md](docs/CONFIG-REFERENCE-中文.md)），重启 API。删掉变量或设 `false` 即回到原行为。

**实测（离线估算，未经线上全量核实）**

在 240 题（开发集 167、留出集 53、锚点 20，仅含有出处标注的题）上，离线复算各臂名次，看"正确出处是否进融合后前 20 名"：

| 组 | 现状（四臂 RRF） | 全部打开后 |
| --- | --- | --- |
| 开发集（167 题） | 92 | 139 |
| 留出集（53 题） | 27 | 41 |
| 锚点（20 题） | 11 | 17 |

- 这是基于线上 API 的 trace 在离线重放得到的估算，不是把开关在线上打开后重跑全量评测的结果；调参只看开发集，留出集与锚点单独列出。
- 数值通道只在 10/240 题里抽到数值，单独命中 7 题，增益很小，但不伤其他题。
- 精确扫描 vs 近似索引：约 9 万行规模下，每类取 1000 条时近似索引并不更快（p50 0.58 秒对 0.59 秒，p95 1.08 秒对 1.19 秒），
  精确扫描消除最差情况的漏召（top100 重合最差 0.903 → 1.0）。规模涨到几十万行时需要重测。
- 中文臂的代价：每题 p50 约 0.13 秒、p95 约 0.62 秒。
- 仍有 18 道题在所有检索臂里都排在 100 名外或不可见，多数是"问法与记忆措辞差太远"，需要查询改写或实体别名扩展，本版未做。
- 时间衰减用调用时刻的 `now`，跨天重放分数会漂移，未处理。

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

## 十一、工具收敛（工作流 T）— 进行中

`[[待发版补：工具收敛最终状态]]`

- 已完成：对近 30 天 MCP 工具调用做了盘点与"旧工具到新入口"的映射。结论是现有 30 个对外工具可归为 4 个入口（找、读原文、看现状、写）
  加少量命令行与内部路由；统计里 69 次失败（2.3%）约四分之三来自调用方参数、类型或选错工具，其中 22 次是适配器把"task 传成字符串"
  当内部错误而崩溃（缺陷，新入口要在入口层做类型校验）。
- **未完成**：内部路由器、四个新入口、本机命令行 `ep`、兼容别名与宿主切换在本版**没有代码**。对外工具仍是原有的 30 个，名字与参数不变，
  本版只给 `user_recall`、`user_research` 加了 `include_superseded` 与 `as_of`。
- 切换前必须过对照评测（工具选对率、漏调率、最终答对率、每会话占用都不差于现状）；过不了就保留旧工具并记录原因。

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
- **未包含**：`worker-runs` 保留策略与存量清理、写入失败持久化重试与重放在本仓库没有对应代码。
  `[[待发版补：如在发版前补入，请更新本条]]`

## 破坏性变更与迁移注意

**新增配置项与文件**

- 新配置文件：`config/eval-gate.json`、`config/mechanism-registry.json`、`config/model-tiers.json`、`config/utility.json`、
  `guidance/preference_governance.json`。
- `config/recall-policy.json` 新增 `delivery` 段（`mode`、`annotate`、`injection`、`model_tiers`、`mechanisms` 等）。
  **你自己的运行配置如果没有这一段，行为不变（legacy）。要用新读路径，请把这一段并入你的配置**。
- 知识平面 `config.json` 新增可选的 `governance` 与 `flywheel` 段，缺省全取默认。

**环境变量**（新增，完整列表见 CONFIG-REFERENCE）：`EVOLVING_PROFILE_API_MEMORY_SUPERSESSION_ENABLED`、`EVOLVING_PROFILE_API_MENTAL_MODEL_ENTRIES`、
`EVOLVING_PROFILE_API_RECALL_*`（8 个）、`EVOLVING_PROFILE_RECALL_DELIVERY_MODE`、`EVOLVING_PROFILE_INJECTION_MODE`、`EVOLVING_PROFILE_TZ`、
`EP_PREF_*`、`EP_EPISODE_SIX_COLUMN`、`EP_FORWARD_INTENTS`、`EP_PROACTIVE_*`、`EVOLVING_PROFILE_PROCESS_*`、`EP_UTILITY_*`。

**数据库迁移**

| 文件 | 是否必须执行 | 说明 |
| --- | --- | --- |
| `api/evolving_profile_api/alembic/versions/a7c1d2e3f4b5_supersession_columns_in_alembic.py` | 升级到 7.0 时建议执行；对已有取代列的库是空操作 | 把 6.2.3 用独立 SQL 加的取代列纳入 alembic 链；幂等；降级是空操作。已有生产库的迁移版本号可能本来就落后代码，执行前请先核对 |
| `events/ddl/002_forward_intents.sql` | 仅启用前瞻意图时需要 | 本版默认不启用 |
| `events/ddl/003_proactive_decisions.sql` | 仅把主动决策日志写进库时需要（可选） | 默认写追加文件，不需要 |

7.0 没有其他表结构变更。心智模型条目化的内容都放在已有的 `structured_content` JSON 里。

**行为默认值变化**

- 默认开、会改变行为的只有三项：稳定排序（`EVOLVING_PROFILE_API_RECALL_STABLE_ORDERING`，只打破并列）、`agent_recall` 相关度缓存
  （输出逐字节不变）、`user_recall` 的 `max_results` 上限放宽（只在调用方传大值时有影响）。
- 随附的 `config/recall-policy.json` 默认 `annotate`：直接用随附配置的新装，召回返回的是**更多、带标注的候选**，体积约为 6.2 的 6 倍。
- 后台模型调用在预算触线时会被**拒绝**而不是排队重试到耗尽（`BudgetPaused`，退出码 75，重跑即续）；自己写的脚本要走统一入口。
- 计日时区改为 Asia/Shanghai；如果你的系统在别的时区，"今天"的边界会变。

**回退**：所有新行为都挂开关，关掉即回到 6.2 行为；批量写入类工具都有 `--rollback`；数据库迁移是幂等的，降级为空操作。

## 证据边界

**这是什么证据**：全部实测数字来自作者本机的**单用户**环境和作者**自建的**题库，没有第三方复现，也没有跨用户样本。
题库 289 题取自同一个人的真实历史，其中开发集 169、留出集 53、库外题 26、锚点 20、陷阱题 21；题目含个人信息，不进仓库。

**可以相对放心的**：

- 读路径"标注不拒绝"改造前后的出处命中率与"发现候选却不返回"的变化。两次评测用同一个库、同一份题库，旧档重跑结果与基线逐组一致，
  新档数字在上线后的全量评测里被再次核对（开发集 122/169、留出集 39/53、锚点 15/20）。
  但留出集与锚点样本量小，区间很宽；开发集上定的参数（首页 60 条）只在开发集上调过，留出集没参与调参但也不是盲测。
- 评测一次全量不调用模型（0 模型 token），约 25 分钟。
- 7300 条重复记忆打取代标记的操作可回退，记忆总行数不变。

**需要打折看的**：

- 检索侧的"前 20 名题数"是**离线估算**，没有在线上打开开关后重跑全量评测核实。
- 命中率衡量的是"出处是否在返回里"，不是"模型答对"。评测运行器会输出"相对朴素基线的净值"，但本日志没有可引用的稳定结果，不据此下结论。
- 库外与陷阱题的旧口径"弃答率"在 annotate 档下降为 0，新口径偏宽，只能当护栏。
- 效用闭环没有任何有效的因果数据：重放累计 0 对；被动版区间跨 0。
- 过程记忆、偏好治理、知识库治理里的百分比多来自规则或回放的"确定性部分"，模型环节没有验证。

**带开关交付、默认关、数据不足以证明有效的机制**：中文全文臂、数值通道、加权融合、精确扫描（检索）；取代链与归并只追加、心智模型条目化（写路径，
本机已按需开启但代码默认关）；分项评审、治理视图字段、硬谓词、补偿规则隔离（偏好）；路由、去重、复核节奏、矛盾扫描（知识库）；
六栏纪要、前瞻意图、主动动作（纪要）；提炼门槛、按时机加载、三层溯源、冲突裁决顺序（过程记忆）；
机械检查一票否决、攒批、自动休眠、夜间自发现、缺陷注入体检（飞轮）；后验采样、策略路由、本地仲裁器、降级应用（效用）；按能力分档的投递。

## English summary

**EP 7.0** `[[TBD-AT-RELEASE: version]]`, `[[TBD-AT-RELEASE: date]]`, baseline EP 6.2.11. Theme: build the ruler first, then use it to change the read and write paths, then register every mechanism that "makes decisions for the model" so it can be switched off, compared and retired. Full detail is in the Chinese text above; this is the faithful short form.

- **Evaluation foundation.** A memory-side eval runner (`host-adapter/memory-eval.py`) runs a question bank through the real read path plus a naive raw-text baseline, reports per group (dev, holdout, out-of-bank, anchor, trap), uses deterministic scoring only (zero model tokens per full run), re-runs only discordant questions up to 3 times, and adds a statistics library (Wilson, McNemar, sequential e-value, three-state verdict). Per-turn retrieval receipts, an outcome-signal table and an opt-in commit gate are included. Only a synthetic fixture ships; the author's 289-question bank (169 dev, 53 holdout, 26 out-of-bank, 20 anchor, 21 trap) is private. Holdout is reported separately but is not blind.
- **Write path and lifecycle.** Supersession chain (`include_superseded`, `as_of`), source-authority levels with taint inheritance, re-import guard, dependency review, append-only consolidation, paged mental models (≤ 10,000 characters per page), failure-ledger cleanup. One switch (`EVOLVING_PROFILE_API_MEMORY_SUPERSESSION_ENABLED`) covers most of it; **off by default in code**. On the author's machine 7,300 exact-duplicate memories were marked superseded (no physical deletion, reversible by batch). A migration `a7c1d2e3f4b5` brings the supersession columns into the alembic chain; it is idempotent.
- **Read path.** "Annotate, don't reject": low-relevance candidates are kept, ranked after high-confidence ones, and carry confidence, source level, time, downgrade reason and supersession/conflict notes. Only superseded values, verbatim duplicates and permission/scope denials are filtered. Shipped config defaults to `annotate`; a config without a `delivery` section stays on `legacy`. Author's machine (single user): source-hit rate dev 42% → 72% (122/169), holdout 49% → 74% (39/53), anchors 35% → 75% (15/20); "candidates found but none returned" 26 → 0 questions; median payload ~4,100 → ~26,000 characters (a real cost; layered previews are being worked on and are **not** in this release); p50 latency up by ~0.4 s. The old "empty reply = correct abstention" metric no longer applies in annotate mode.
- **Retrieval.** CJK-aware keyword arm, typed-value arm, weighted fusion, exact semantic scan, stable ordering, coverage report. All off by default except stable ordering. Offline estimate (not verified by a full live re-run): questions whose correct source lands in the top 20 went from 92 to 139 (dev, 167 questions) and from 27 to 41 (holdout, 53).
- **Preference governance.** Scored review, three write guards, scope/tier/dimension fields, assistant-compensation isolation, backfill tool. Mostly default off; whether the scored review actually raises the pass rate is untested until a model review has run.
- **Knowledge-base governance.** Four-branch routing with an undoable merge ledger, duplicate-proposal rejection, dependency/drift/zero-result reports, review cadence. Read-only reports on; routing and rejection off.
- **Episode summaries and handoff.** Six-column summaries, entry-level increments, deterministic time parsing, structured handoff cards; forward intents and proactive actions are shadow-only. All off.
- **Process memory.** `agent_recall` ~2.5× faster with byte-identical output (on). Distillation gate, load policy, layering and conflict order are implemented but off and not wired in. The author's stored candidates contain none that meets the gate (a data-collection gap).
- **Flywheel and mechanism registry.** 50 registered mechanisms with the model shortcoming each compensates for, switch, review date and sunset; rule cards; frozen-snapshot replay; mechanical veto. Registration is not validation: no on/off comparison has been run yet.
- **Utility loop.** Nightly paired replay, blind judging, root-cause triage, five-level credits, a dashboard. Rank sampling, policy routing and the local arbiter are off. So far there are zero replay pairs, and the passive comparison (corrected-after-injection 5.7% vs 3.5%) has an interval that spans zero: it shows no effect either way.
- **Tool convergence: in progress.** Inventory and old-to-new mapping are done; no code for the new entry points ships here. `[[TBD-AT-RELEASE: tool convergence final state]]`
- **Operations.** One model-call entry (`call_model`) with budget check, backoff and foreground priority, guarded by a test; unified Asia/Shanghai day boundaries; host attribution fixes; resumable preference publication review; knowledge-base git bundles in the backup.
- **Migration notes.** New config files and a `delivery` section in `recall-policy.json`; new environment variables; migration `a7c1d2e3f4b5` (idempotent, recommended); two optional DDL files only when the matching feature is enabled. Everything new sits behind a switch.
- **Evidence boundary.** All numbers come from one user's machine and a self-built question bank; no third-party reproduction. Hit rate measures "the expected source appears in the returned candidates", not "the model answered correctly".
