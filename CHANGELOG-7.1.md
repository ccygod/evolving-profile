# Evolving Profile 7.1.2

## 7.1.2（2026-12-25）

- **给 AI 助手的安装与排查手册**（[docs/AGENT-SETUP-中文.md](docs/AGENT-SETUP-中文.md)）：怎么看现状、安装、检测、按报错原文查处理办法、修复顺序、汇报格式。
  `AGENTS.md` 和 `CLAUDE.md` 直接指向它；装好后在 `~/.evolving-profile/AGENT-GUIDE.md` 也有一份。测试保证表里引用的报错原文真实存在。
- 修复：别的程序占了 EP 的端口时，重新运行安装命令会误报“停不下来”；总管被强杀后残留的进程清不干净。
- `ep doctor` 直接带出日志里的关键报错行，并能看出 Codex 的钩子还没被信任；`ep status` 显示网页地址和版本。
- `--mirror cn` 现在也管 uv 和 Python 本身的下载。重复启动安装会被拦下。
- `scripts/verify-install.py` 会写入假记忆，没加 `--throwaway` 一律不运行。

## 7.1.1（2026-12-25）

这一版解决一个问题：**别人下载 EP 之后装不起来，要让 AI 助手调半天。**

**原因**：以前的安装脚本只负责装依赖和编译。端口、记忆库名、数据库、钩子路径、后台服务怎么启动，都只存在作者自己的电脑上，
没有随仓库发布；二十多处代码还写死了作者本机的端口。所以别人照着文档做，每一步都可能对不上。

**安装（重做）**
- 一条命令装好全部：macOS、Linux 用 `./scripts/install.sh`，Windows 用 `scripts\install.ps1`。Python、数据库、向量模型、网页、后台服务、
  开机自启、Claude Code 和 Codex 的接入都包括在内；电脑上没有 Python 或 Node.js 也行，会装一份只给 EP 用的。
- 端口被占用会自动换一个，所有组件一起跟着换。官方源下载慢或不通时改用国内源。
- 装完自动存一条、查一条，再走一遍钩子和工具，全部通过才说装好；没通过会说明是哪一步、该怎么办。
- 不填大模型也能先用：照常记录和检索原话。以后在网页里填上，相关服务自动重启生效。
- 重复运行就是升级，记忆和设置保留。`--uninstall` 停止服务并断开接入，记忆留着不删。
- 新命令 `ep status`、`ep doctor`、`ep start / stop / restart`、`ep connect / disconnect`、`ep backup`。
- 所有服务由一个总管进程启动和看护，崩溃后自动拉起。每天自动备份，保留 7 份，附恢复步骤。
- 每次推送发布分支都会在全新的 macOS、Ubuntu、Windows 机器上真装一遍（`.github/workflows/install.yml`）。

**从旧版升级**：手工搭过服务的，先停掉自己登记的后台服务再运行安装命令；记忆库可以继续用原来的数据库
（见 [部署说明](docs/DEPLOYMENT-中文.md)）。

**文档**：部署、接入、给 AI 助手的安装说明按新流程重写，README 的“快速开始”改成一条命令。

**同时发布的其他改动（7.1.0 之后）**

**自动召回与检索**
- 相关性由本机重排模型最后裁定，看着无关的不送；短句附背景说明，旧提问附当时的答复。时间过滤只用于“怎么演变”类提问，不再把相关记忆清空。
- 应用代发的“请继续”之类句子不再混进检索词，也不算用户本人说的话。
- 记忆日期按本地时区显示和计算；盘点、检索、定期限共用一套时间说法。
- 自动召回改动上线前，用真实提问对比新旧代码，少送相关记忆就不放行。

**知识库**
- 入库前由程序核对原文、去重、保护考题；读规则文档默认不带历史条目。没动过的文件不再重读。

**巡检与网页**
- 能看出“运行正常但没有产出”的任务；通知改成中文并合并成一条。网页能看到每次送了哪些记忆和偏好依据的原话。

**注入与偏好**
- 注入按宿主的 UTF-8 字节上限压缩，硬约束与交接卡受保护；每个宿主有总时限，查不成时照发入口指引并说明“不代表没有记录”
  （`EVOLVING_PROFILE_HOOK_BUDGET_SECONDS`、`EVOLVING_PROFILE_INJECTION_SLIM`，默认开）。每 6 小时对照宿主转录核对是否送达。
- 修复发布时漏写审计记录导致偏好永远送不到；单任务偏好在明确匹配时可跨会话给出。

**检索**
- 可选的第二、第三稠密臂与头部重排（默认关）；重排有截止时间、熔断和跳过原因；可选空闲卸载
  （`EVOLVING_PROFILE_API_RECALL_HEAD_RERANK_IDLE_UNLOAD_MINUTES`，默认 0）。先算查询向量再占数据库连接。
- 过程记忆增加“报错 → 修法”配对，各宿主均可积累；工具再次失败时给出。

**入库**
- 来源核对不过的事实先修复或标注保留，不再直接丢弃，并计数。
- 事实已全部提交、只差收尾的任务不再被记成失败，会多给一次收尾机会。
- Codex 漏捕获会话可由账本补录（`EP_CODEX_CAPTURE_BACKFILL`，默认关）；Antigravity 优先读完整转录；
  WorkBuddy 可并入账本桥（`EP_LEDGER_BRIDGE_EXTRA_HOSTS`，默认空）。
- 实体写入时归并只差大小写、空格、连字符的同名项。来源标签不再被固定配置覆盖。

**反馈闭环**
- 检索审计、回答与纠正回执都带上本轮 `check_id`；`outcome-signals.py chain <编号>` 给一个 check_id 或 query_id 就能列出
  提问→检索→送达→工具→回答→纠正（只读）。
- 每小时提取结果信号时，顺带判断回答有没有用到送达的记忆（`memory_use` 表，不调模型）并填写纠正的根因；拿不准归 `undetermined`，
  人工标签优先。
- 明确属于某条记忆错误的纠正，会让它在主动检索里小幅后移，按半衰期恢复，可逐条撤回（`config/utility.json` 的 `correction_ranking`，默认关，先只记录）。

**存储、备份与巡检**
- 心智模型历史只存差异；备份补上纪要正文、个人记录、报错账本与知识库未提交文件；纪要文件缺失时会重写。
- 巡检新增后台任务、内存、重排、捕获断档、事件循环、备份覆盖、异地副本、偏好送达；增长类提示只记录不通知。
- 控制台质量事件接口不再为每条提问重读同一份日志。

**隐私**
- 控制器里写死的一个私人称呼移到本机别名表；发布扫描会读取本机私有名单 `<状态目录>/config/private-names.txt`。

## 7.1.0（2026-12-19）

**EP 7.1 更新日志**

版本：`7.1.0`　发布日期：`2026-12-19`　基线：EP 7.0.1

7.0 建了尺子。7.1 做三件事：把尺子校准（裁判体检、封印题、多个等价出处），让系统知道什么事该问人
（人工体检队列），以及把"替模型做判断"的机制分成墙、保险丝和拐杖，为以后拆拐杖做准备。

阅读约定与 [7.0 更新日志](CHANGELOG-7.0.md#怎么读这份日志)相同：**默认开 / 默认关**指仓库随附的配置与代码默认值；
实测结论来自作者本机的单用户环境和自建题库，本日志只写方向、方法与局限，不列本机的条数与分数。
开关清单见 [docs/CONFIG-REFERENCE-中文.md](docs/CONFIG-REFERENCE-中文.md) 第 18 节。英文摘要见文末。

## 一、人工体检队列（默认开）

系统自己拿不准、或只有用户本人知道答案的事，自动进入一个待判断队列。用户有空时把队列给出的提示词复制给任意 AI 助手，
助手按固定格式出题，用户作答，结果回写并触发改善。**队列只是提醒和记录，不拦任何自动流程，没有待审闸门。**

- **入口**：控制台新增“人工体检”页（侧栏带数字角标，绿 / 橙 / 红三色）；MCP 工具 `human_checkup`；命令行 `ep checkup`；
  状态服务 `/api/ep7/checkup`。总开关 `EP_HUMAN_CHECKUP`。
- **什么事进队列**：分诊规则在 `config/human-checkup.json`，每条可单独关、阈值可调。类别有四种：出过事
  （自动修订被退回或撤销、同一条规则被来回改）、系统拿不准（证据少却改动大、裁判换顺序后意见相反或接近平局）、
  影响面大（改全局性文档、换掉了近期仍在使用的记忆、修订生效一段时间后的延迟回看）、只有你知道（口味取舍、
  与已有偏好冲突或只有单次对话证据的长期习惯）。另有小比例的校准抽样：系统很有把握的事也随机抽一点，用来核对它的把握准不准。
- **控量**：每周入队按条数和题数双封顶；一次领题有题数上限，多出的留到下次；按类别设过期时间，过期后系统自行处理并留记录。
- **逐级降频，可回升**：某类事项与用户判断连续一致达到设定次数后入队比例减半，最低降到只走校准抽样；
  降频后近期不一致达到阈值、或执行 / 裁判模型换了，自动恢复全问。状态可用 `ep checkup freq` 查看。
  之所以逐级降而不是一次关掉：少量连续一致在统计上不足以证明高一致率。
- **题面**：长期习惯题先贴出带日期的用户原话再问“实际是不是这样做的”，拿不到原话就不出题；
  选项含“以前常这样，但以后想改”（记为历史习惯，不删除）。出题助手只能原样转述题面，
  不得补充自己的看法、不得在作答前透露系统或裁判的结论。现场补测默认关。
- **局限**：记忆库一侧的“取代 / 降冷”事件尚未接入（入队函数已提供）；“提示词大改后恢复全问”只有手动复位；
  自我一致性抽测默认关；规则阈值来自文献推演，没有单用户场景的直接实验。

## 二、裁判体检与机制三分类

- **裁判体检（任务与门禁默认关）**：`host-adapter/judge-checkup.py` 把人为掺错的答案（改数字、编路径、删步骤、
  删前提、结论反转、泄露密钥形态的字符串）、无缺陷对照和改写复测交给当前裁判，统计抓住率、极端错误是否全抓、
  打分有无区分度，并记录误报率与改写翻转率。开关 `flywheel.judge_checkup_schedule`（每周任务）与
  `flywheel.judge_checkup_gate`（体检不过或过期时暂停新的自动修订并自动重测；不产生待审队列）。
  已知较弱的一类是“删掉前提条件”。
- **机制三分类（默认开，只标注）**：登记表每项新增 `class`：墙（任何模型都需要，如授权与隐私边界）、
  保险丝（很少触发但出事后果严重）、拐杖（弥补当前模型短板，应随模型变强退场）。当前登记 114 项：
  墙 4、保险丝 10、拐杖 100。分类由 `lib/mechanism_class.py` 的确定性规则给出，有测试保证登记表与规则一致。
  其中一部分拐杖是按默认规则归类的，尚未逐项复核。
- **机制触发日志（默认开，只记录）**：`EVOLVING_PROFILE_MECHANISM_FIRE_LOG`；`mechanism-registry.py fires --days N`
  列出各机制的触发次数和从未触发的项，为退场评估提供数据。

## 三、评测

- **多个等价出处与按要点计分**：同一事实常有多条等价记忆。旁挂文件 `golden-equivalents.jsonl` 可为题目追加等价出处并拆分要点，
  不改原题库；`EP_EVAL_EQUIVALENTS`（默认 `auto`：文件存在即生效）。`memory-eval.py validate --equivalents` 校验。
- **封印题**：`memory-eval.py run --group sealed` 只输出聚合数字（答对数、区间、与上次的配对差、按题型小计），
  逐题对错另存并标明不得用于调试；暴露账本记录使用次数，用满上限（`EP_EVAL_SEALED_LIMIT`，默认 12）后提示换题并进入健康检查。
  用途是得到一个没有被反复对着调过的成绩。仓库不含任何题目。
- **统计**：新增 `stats`、`compare` 的配对检验与区间；`scripts/eval-gate.py`；盲答筛题 `eval-blind-screen.py`
  （不靠记忆就能答对的题不进题库）。
- **局限**：封印题由模型出题、模型筛选，可解性门禁偏宽；尚未覆盖过程记忆与知识库两类题。

## 四、读路径与打包

- **禁令分档（默认关）**：`prohibition_tiers`。全局红线每轮都给，其余禁令只在本轮动作相关时带出，
  减少无关请求里的常驻规则。配置 `guidance/prohibition_tiers.json`，预演工具 `prohibition_tiers_preview.py`。
- **近似重复折叠与单条限长（默认关）**：`EVOLVING_PROFILE_PACK_NEAR_DUP_FOLD_ENABLED`、
  `EVOLVING_PROFILE_PACK_ITEM_QUOTA_ENABLED`。本机对照显示无害、返回体积略减，但差异在考卷噪声之内，未证明有效。
- **把不确定写进句子的注入格式（默认关）**：`EVOLVING_PROFILE_HEDGED_FORMAT`（off / on / 宿主列表）。
  现有考卷测不出它的好坏，需要专门的误用测评，所以不默认开。

## 五、写路径与闭环

- **偏好升级三条硬规则（默认关）**：独立证据折算（同会话只算一次）、同槽位判定、一次性指示词扫描。
  关着的原因：现有证据缺“约束对象 / 方向 / 任务类别”字段，打开会让升级判定过严。
- **夜间对照**：多维量表裁判 `judge_scale_v2` 与两队列选样 `sampling_split`（均默认关）；`utility-replay.py rejudge` 可重判历史样本。
- **修订血缘清理与自动盯梢（默认关）**：`revisions.revision_lineage_cleanup` 在撤销一次修订时找出依赖它的后代；
  `revisions.revision_watch`（off / shadow / on）在修订生效后观察负面信号。回放显示：单篇文档相关对话很少，
  二级负面累积难以触发，多数修订以“证据不足到期”结束；建议先以 shadow 运行。未做：重建执行器、自动复核动作。

## 六、迁移与升级说明

- 无数据库迁移。
- 新增配置文件 `config/human-checkup.json`、`guidance/prohibition_tiers.json`；`config/utility.json` 新增两段；
  `config/mechanism-registry.json` 每项新增 `class` 与 `class_basis`。自有登记表条目需补这两个字段，否则登记表检查会报缺失。
- 人工体检队列与机制触发日志默认开，二者都只写本机状态目录，不调用模型（校准抽样与分诊均为确定性规则）。
- 升级后需重启状态服务与控制台，MCP 宿主需重开才能看到 `human_checkup` 工具；按四入口暴露工具的宿主列表里看不到它，
  提示词里附了命令行兜底。

## 证据边界

与 7.0 相同：所有结论来自单用户本机与自建题库，无第三方复现。人工体检的整条流程（领题、作答、回写、清零）
在发布时只经过自动测试与页面核对，尚无足够的真实作答数据来评价分诊规则的准确度。

## English summary

**EP 7.1.2**, `2026-12-25`. A guide AI agents can install, check and repair from ([docs/AGENT-SETUP.md](docs/AGENT-SETUP.md)), also placed on the installed computer. Running the installer again now repairs an installation whose port was taken or whose supervisor was killed. `ep doctor` shows the telling log lines.

**EP 7.1.1**, `2026-12-25`. One command installs everything (`./scripts/install.sh`, on Windows `scripts\install.ps1`): Python, the database, the embedding model, the console, background services, start at login, and the Claude Code and Codex connections. Earlier installers only built the code; ports, the bank name, the database, hook paths and start-up existed on the maintainer's computer alone. Busy ports are replaced everywhere at once, a chat model is optional, running the command again upgrades in place, and `ep doctor` checks the result. The installation is tested on clean macOS, Ubuntu and Windows machines.

**EP 7.1.0**, `2026-12-19`, baseline EP 7.0.1. No database migration.

- **Human checkup queue (on).** Things the system cannot judge well, or that only the user knows, are queued automatically. The user copies a generated prompt to any assistant, answers fixed-format questions, and the result is written back. The queue never blocks an automatic flow. Triage rules live in `config/human-checkup.json`; weekly caps by item and by question; per-category expiry; step-down frequency with automatic step-up; console page, MCP tool `human_checkup`, `ep checkup` CLI.
- **Judge checkup (off).** Seeded-defect, clean-control and paraphrase samples measure the current judge; an optional gate pauses new automatic revisions when the judge fails or the checkup is stale.
- **Mechanism classes (on, annotation only).** Every registered mechanism is a wall, a fuse or a crutch; a fire log records how often each one triggers.
- **Evaluation.** Equivalent sources and key-point scoring via a sidecar file; a sealed group that reports aggregates only and keeps an exposure ledger; paired statistics; blind-answer screening. The repository ships no questions.
- **Read path (off).** Prohibition tiers, near-duplicate folding, per-item quota, hedged injection format.
- **Write path and loop (off).** Three promotion rules for preferences, a multi-dimension judge scale and split sampling for the nightly replay, revision lineage cleanup and a post-revision watch.
- **Evidence boundary.** One user's machine and a self-built question bank; rule thresholds for the queue come from the literature, not from direct single-user experiments.
