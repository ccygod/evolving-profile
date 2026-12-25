# 安装与维护

[English](DEPLOYMENT.md) · [接入各个软件](HOST-SETUP-中文.md) · [让 AI 助手替你装](AGENT-SETUP-中文.md)

## 安装：一条命令

macOS、Linux：

```bash
git clone https://github.com/ccygod/evolving-profile.git && cd evolving-profile && ./scripts/install.sh
```

Windows（PowerShell）：

```powershell
git clone https://github.com/ccygod/evolving-profile.git; cd evolving-profile; powershell -ExecutionPolicy Bypass -File .\scripts\install.ps1
```

在中国大陆网络慢，就在末尾加 `--mirror cn`。不需要管理员权限，也不需要预先准备 Python、Node.js、数据库或向量服务。
要求：约 6 GB 空闲磁盘；macOS 14+、较新的 Linux（glibc）或 Windows 10/11。首次约 5 到 15 分钟，主要花在下载上。

它依次做这些事，最后自己体检，没通过会写明是哪一项、为什么：

1. 问一次大模型接口（任何 OpenAI 兼容接口）。没有就回车跳过，以后在网页里补。
2. 装一份只给 EP 用的 Python 和依赖；电脑上没有合适的 Node.js 时也装一份只给 EP 用的。
3. 下载本机向量模型（约 490 MB，逐个文件核对校验值）。你的内容不会为了算向量而离开电脑。
4. 建内置的 PostgreSQL 数据库，写好全部设置。
5. 编译网页控制台。
6. 启动，设置随电脑启动，接入电脑上已有的 Claude Code 和 Codex 等软件，然后真写一条记忆、查出来、删掉，并真跑一遍钩子和工具。

**中途断网或关掉都没关系，再运行同一条命令会接着装。**装完后，下载的源码文件夹可以删除。

## 装完后用什么

命令都在 `~/.evolving-profile/bin/ep`（Windows 是 `%USERPROFILE%\.evolving-profile\bin\ep.cmd`）：

| 命令 | 作用 |
| --- | --- |
| `ep status` | 各部分是否在运行、网页地址 |
| `ep doctor` | 完整体检。出任何问题先运行它 |
| `ep start` / `ep stop` / `ep restart` | 启动、停止、重启全部服务 |
| `ep connect` / `ep disconnect` | 接入或断开 Claude Code、Codex 等，见[接入说明](HOST-SETUP-中文.md) |
| `ep backup` | 立即备份一次；平时每天自动备份，保留最近 7 份 |

网页默认是 `http://127.0.0.1:9999/zh-CN`；端口被占用时会自动换，以 `ep status` 显示的为准。

## 没有大模型时能做什么

对话照常记录，原文能按意思查到；不会提炼成结论、偏好和情景摘要。之后在网页“记忆库配置”里填上模型并保存，相关服务会自动重启，不用动命令行。

提炼用的是你自己的额度。每日上限和降档线也在同一页。

## 安装参数

| 参数 | 用途 |
| --- | --- |
| `--llm-base-url 地址 --llm-model 名称` | 不提问，直接配置模型；密钥放环境变量 `EP_LLM_API_KEY` |
| `--hosts claude,codex` 或 `--hosts none` | 只接入指定的软件，或都不接 |
| `--database-url postgresql://…` | 用你自己的 PostgreSQL（要有 pgvector 扩展），不装内置的 |
| `--mirror cn` | Python 和 npm 的包从中国大陆镜像下载 |
| `--no-autostart`、`--no-console` | 不随电脑启动；不装网页（省约 1 GB） |
| `--yes` | 什么都不问 |
| `--dry-run` | 只检查这台电脑能不能装，不改任何东西 |

## 更新、备份、卸载

- **更新**：下载新版本源码，再运行同一条安装命令。记忆、密码、端口和你改过的设置都保留。
- **备份**：在 `~/.evolving-profile/backups/daily/`，每份里有数据库、设置和恢复步骤。里面有你的密钥和记忆，不要发给别人。
- **卸载**：安装命令后加 `--uninstall`。它停止服务、取消开机启动、从各个软件里断开，**不删除记忆**；确定不要了，自己删除 `~/.evolving-profile`。

## 出问题时

先运行 `ep doctor`，再看 `~/.evolving-profile/logs/` 里对应服务的日志。

| 现象 | 原因和办法 |
| --- | --- |
| 下载反复失败 | 网络到不了对应网站。加 `--mirror cn`，或给终端设置 `https_proxy` 后重新运行 |
| Codex 里没有自动记忆，但工具能用 | Codex 要求你亲自信任钩子：输入 `/hooks`，把 EP 的 5 项设为信任 |
| 软件里看不到 EP 工具 | 新开一个会话；桌面软件要完全退出再打开 |
| 刚说完的话查不到 | 正常。一段对话安静 10 分钟后才入库 |
| 装过很早的版本 | 直接运行安装命令，会沿用原来的记忆库名称和数据库地址 |
| 在 WSL 里装，想给 Windows 软件用 | WSL 里的 EP 只服务 WSL 里的软件。Windows 软件请在 Windows 里装 |

## 装在哪、怎么连在一起

所有东西都在 `~/.evolving-profile`（内置数据库的程序在 `~/.pg0`）。端口、记忆库名称和数据库密码只在 `state/setup.json` 里定，其余都由它生成。
一个总管进程负责按顺序启动并看护其余部分，某一个崩溃会自动拉起：

| 部分 | 默认端口 | 作用 |
| --- | --- | --- |
| database | 15432 | PostgreSQL + pgvector |
| api / worker | 12088 / 12089 | 存取记忆 / 后台提炼 |
| controller | 12079 | 各软件的钩子和工具都连它 |
| status / scheduler | 12098 / 12096 | 状态数据 / 定时任务 |
| model-router | 12095 | 只在配置了大模型后运行 |
| console | 9999 | 网页 |

全部只监听 `127.0.0.1`，没有登录验证，不要直接开放到局域网或公网。

---

下面是维护者和从源码手工部署的人用的参考，普通安装不需要看。

## 升级到 7.0

7.0 的所有新行为都挂开关，**只更新代码不会改变你现有的运行行为**。建议按下面的顺序，一次只开一类，每开一类就跑一次[自建评测](EVALUATION-中文.md)。

1. **先备份**：先 `ep backup`，或自行备份状态目录与数据库。7.0 新增的状态都在状态目录下（评测结果、回执轨迹、信号表、效用信用库、知识库 bundle 等），不改现有表结构。
2. **同步代码**：把新代码放到你的安装目录。如果你的运行目录与源码目录分开，先用 `python3 scripts/release-parity.py` 核对差异，再同步；
   运行中的 MCP 与 API 进程要重启才会加载新代码。
3. **数据库迁移**：有两个迁移文件，按顺序执行。`a7c1d2e3f4b5` 把 6.2.3 用独立 SQL 加的取代列纳入迁移链，**幂等**（`IF NOT EXISTS`），已有这些列的库执行它不改变任何东西，降级是空操作。`b8d2e4f6a1c3` 把暖层表 `memory_unit_warm` 纳入迁移链（缺表才创建），并给它加指向 `memory_units` 的外键（`NOT VALID`）：之后的删除会级联，已经孤立的暖层行在你用 `api/tools/clean_warm_tier.py --apply` 标记之前不受检查；降级只删约束、不删表。
   已有生产库记录的迁移版本号可能本来就落后于代码，执行前先核对当前版本；如果你确认库里已经有 `superseded_by_id` 与 `supersession_scope` 两列，也可以暂不执行。
   新装的库会自动带上这些列。前瞻意图与主动决策的两份 DDL（`events/ddl/002_*.sql`、`003_*.sql`）只在启用对应功能时才需要。
4. **配置**：新装直接用随附的 `config/recall-policy.json`（`delivery.mode` 为 `annotate`，召回返回更多带标注的候选，体积约为 6.2 的 6 倍）。
   **已有安装的配置如果没有 `delivery` 段，仍是旧行为**；想用新读路径就把随附配置里的 `delivery` 段并进你的配置，想回到旧行为就删掉这一段。
5. **逐项启用写路径与检索开关**（API 环境文件，改后重启 API 与 worker）：先 `EVOLVING_PROFILE_API_MEMORY_SUPERSESSION_ENABLED=true`，
   再按需 `EVOLVING_PROFILE_API_RECALL_CJK_BM25`、`..._RECALL_VALUE_CHANNEL`、`..._RECALL_SEMANTIC_EXACT`、`..._RECALL_FUSION_WEIGHTS`、`..._MENTAL_MODEL_ENTRIES`。
   每个开关的作用与关掉的后果见 [CONFIG-REFERENCE-中文.md](CONFIG-REFERENCE-中文.md)。检索类开关的收益是**离线估算**，上线后请用你自己的题库复测。
   有几个开关需要先做准备才有意义：嵌入模型校验（先给 bank 盖戳）、`MENTAL_MODEL_ENTRIES`（先做一次分页）、`DERIVED_LIFECYCLE_FILTER`（取代链开关打开时它自动生效；先让你自己的控制台或脚本在需要看历史的地方带上 `include_superseded=true`）、过程记忆日志写（安排每晚压实）。见[运维 7.0 新增的部分](#运维-70-新增的部分)。
6. **存量回填是单独的、手动的步骤**：重复记忆的取代标记、冲突对的模型裁决、偏好存量清理、失败旧账清理都有命令行工具，**默认 dry-run，不加 `--apply` 不写库**，
   分批、可断点续跑、可按批回退。先看 dry-run 报告和预估 token，再决定要不要执行；它们会消耗后台模型预算（见统一入口与预算护栏）。
7. **后台模型调用**：进程外的脚本现在一律走统一入口，预算触线时后台调用会被拒绝（退出码 75，重跑即续）。
   自己写的、直连模型接口的脚本会被守门测试发现；请改用 `guidance/llm_budget_guard.py` 的 `call_model`。
8. **备份知识库**：`scripts/backup-kb-bundles.py` 把知识平面挂载的各个 git 仓库打成 bundle 放进日常备份；`ep-health-watch.py` 会检查它的状态文件。
9. **回退**：关掉对应开关并重启；批量写入用各工具的 `--rollback <批号>`；`delivery` 段删掉即回 `legacy`。数据库迁移不需要回退（降级都不会删数据）。如果用过日志写或取代链，**退回 7.0 之前的代码**前还要在数据层做两步：用 `host-adapter/process-journal.py compact` 把过程记忆日志并回基线；把被撤回或被合并的观察（`supersession_scope IN ('retracted','merged')`）移走，因为旧代码没有生命周期过滤，会把它们当现行返回。`scripts/release-rollback-plan.py` 打印的回滚计划除文件部分外，还有一段数据层预处理，默认只打印（设 `ROLLBACK_DATA_PREP=1` 才会执行日志压实；导出并删除被撤回观察的 SQL 只打印给你自己执行，删除语句脚本从不执行）；它会先检查目标目录，并要求把上线记录的根目录作为明确输入给出（`EP_DEPLOY_MANIFESTS_ROOT` 或 `--manifests`）。
10. 记忆侧评测的门禁钩子**不会自动安装**。需要时用 `python3 scripts/install-eval-gate-hook.py`：默认 dry-run，只显示目标路径与动作；`--apply` 才安装 `pre-push`，`--uninstall --apply` 移除，`--print-hook` 打印钩子内容。钩子只在门禁明确输出 `REJECT` 时拦住推送；超时（`EP_EVAL_GATE_TIMEOUT`，默认 180 秒）、评测服务连不上、输出读不懂、证据不足一律放行并打印提示；`EP_EVAL_GATE_SKIP=1` 跳过，`EP_EVAL_GATE_PYTHON` 指定解释器。钩子目录各工作树共享，已有别人装的 `pre-push` 不会被覆盖。详见 [EVALUATION-中文.md](EVALUATION-中文.md) 第 7 节。

## 计日时区

EP 统一按 Asia/Shanghai 计日（"今天/本周"、预算日切、注入模型的当前时间）；存储仍用带时区时间戳。可用环境变量 `EVOLVING_PROFILE_TZ` 覆盖。不依赖系统时区；launchd 的 `StartCalendarInterval` 仍按系统时区触发，需按系统时区换算。

## 运维 7.0 新增的部分

本节的内容除特别说明外都是可选的，默认关或默认 dry-run。路径相对仓库根；状态目录默认是 `~/.evolving-profile`，搬过的以你的为准。

### 定时任务

- **纪要调度器**（`events/summarize_pending.py`，LaunchAgent 样例 `events/summarize-pending.plist.example`）。选取最后事件距今超过 `--quiet-hours`（2）、至少 `--min-events`（6）个事件且有非自动回合、没有纪要或纪要已过期的会话；登记在 `audit/synthetic-sessions.jsonl` 的合成会话与此前被拒的会话跳过。每次运行的限额：`--budget-tokens`（15 万）、`--max-sessions`（40）、`--max-session-tokens`（4 万；更长的会话推迟，需要手动用 `summarize.py --level session --key …` 单独跑）。模型调用走统一入口、后台优先级：每日预算暂停时以退出码 **75** 退出（重跑即续，断点就是纪要表与 `seen.json`）；持续的不可重试错误（例如网关因客户端被拒而返回 HTTP 403；纪要生成器会带 `User-Agent`）以 **3** 退出；同一时间只跑一个（`run.lock`）。先用 `--dry-run --backlog-table`：它读库、不建任何文件，并打印各种每晚规模下清完积压要几个晚上。样例 plist 在**系统**时区每晚 00:25 运行，用 `__HOME__` 占位（`sed "s#__HOME__#$HOME#g"`），三个功能变量（`EP_EPISODE_SIX_COLUMN`、`EP_EPISODE_ROLLUP`、`EP_FORWARD_INTENTS`）都写成 0：`launchctl bootstrap` 之前按需改。卸载用 `launchctl bootout` 并删掉 plist；已生成的纪要在纪要仓库里 `git revert`，并删掉本次新增的对应行。默认的夜间预算只够不继续积压，清旧积压要临时调大。
- **注入断链探针**（`scripts/ep-injection-probe.py`，样例 `scripts/com.evolving-profile.injection-probe.plist.example`）。以子进程方式对你的运行副本跑真实的钩子入口（钩子运行、契约、回执、合成标记、一次 MCP 读取），链路任何一环断了就报失败（15 种断链有单元测试）；装好后健康巡检 `ep-health-watch.py` 会读它的状态文件。它不往记忆库写，但每次探测会在审计目录留下回执（按回执轨迹生命周期的 TTL 过期），所以周期请选 900 到 1800 秒而不是样例的 300 秒，并同时改 plist 的 `StartInterval` 与 `--interval-seconds`；样例里有要替换的占位路径。另外：本版多数钩子入口把审计文件写在真实状态目录下，即使 `EVOLVING_PROFILE_STATE_ROOT` 指向别处，所以"在隔离状态目录里干跑"并不完全隔离。
- **回执轨迹生命周期**（`scripts/ep-trace-lifecycle.py`）：回执轨迹 180 天后压缩（不删除）；评测结果保留；超过 90 天的 worker 运行归档只列出候选，除非加 `--enable-delete`。
- **过程记忆的日常维护**（`host-adapter/process-journal.py status | sweep | compact`；开了日志写就每晚执行 `compact`；恢复备份后执行 `process-search-view.py build`；`process-dedupe.py` 默认 dry-run，并记批号供回退；`process-pairs.py` 是只读的"失败到成功配对"报告）。
- **健康与抽查**：`scripts/ep-spot-check.py`（需 `EVOLVING_PROFILE_SPOT_CHECK=1`）与 `scripts/ep-random-audit.py`（要写入需 `EVOLVING_PROFILE_RANDOM_AUDIT=1`）是手动工具；`scripts/dead-config-scan.py` 只读，列出契约文件里没有任何代码读取的键。结果要谨慎看：整块转发读取的键会显示成无人读取。

### 批处理工具

下列工具**不加 `--apply` 一律 dry-run**，分批、可断点续跑，并记下改了什么，所以整批能撤回。只有表里标明的才花后台模型预算。会写库的请始终带 `--expect-db <库名>`（`supersession_backfill`、`failure_ledger`、`mental_model_paginate` 的写入模式不带会在连库之前直接退出）。

| 工具 | 做什么 | 要模型 | 回退 |
| --- | --- | --- | --- |
| `api/tools/supersession_backfill.py` | 给重复记忆标取代（`--apply duplicates`）；让模型裁决数值互斥的配对（`--apply adjudicate`，有调用次数上限，并先筛掉不是同一属性的配对；非版本类的数值只标冲突不隐藏，对同一主体不合理的版本跨度也保留为冲突）；写入外部裁决文件（`--apply decisions`，同样过这些保护）。先看 dry-run 的配对数与词元估算。写库的模式（`--apply` 非 dry-run、`--rollback`）必须带 `--expect-db`，否则在连库前退出。详细用法见[存量修正工具](#存量修正工具) | 仅 `adjudicate` | `--rollback <批号>` |
| `api/tools/supersession_dup_audit.py` | 只读：量出已应用的去重批次里有多少组会被判反、多少组跨标签合并、哪些批次该重做（只输出编号与计数，不输出正文） | 否 | 只读，无需回退 |
| `api/tools/failure_ledger.py` | 把旧的失败异步操作分类并标为已取消；加 `--deployed --api-url` 时还会让 API 把归并失败的单条记忆重新排队。`--apply` 与 `--undo` 必须带 `--expect-db` | 否 | `--undo` |
| `api/tools/mental_model_paginate.py` | 把心智模型重写成条目与分页（见 `MENTAL_MODEL_ENTRIES`）。`--apply` 与 `--restore` 必须带 `--expect-db` | 否 | `--restore <备份文件>` |
| `api/tools/stamp_embedding_model.py` | 给 bank 盖嵌入模型戳记（嵌入模型校验需要）；不加 `--apply` 只报告 `match` / `mismatch` / `unstamped` | 否 | 从 bank 配置里移除 `ep_embedding_model` |
| `api/tools/clean_warm_tier.py`、`api/tools/mine_entity_aliases.py` | 标记孤立的暖层行；挖掘实体别名（只作为资产写入，查询时的别名展开仍然关着） | 否 | 别名用 `--rollback <批号>` |
| `api/tools/mark_host_generated_sources.py` | 找出不是用户说的话却被当用户陈述入库的记忆并打标：从宿主**压缩摘要**抽出来的（`--kind compact_summary`，默认）与账本桥接里助手的叙述（`--selection bridge_role`，默认 `--kind bridge_assistant`）。打标写入 `ep_host_generated_source=true`、`ep_host_generated_kind`、批号，以及在原等级排位更高时写入 `assistant_unconfirmed`；工具本身不删除、不取代任何东西。候选来自清单文件和/或对原始会话的重新转换（`--selection list\|trace\|union`；`--drop-contradicted` 去掉证据在真实对话里逐字找得到的清单项）。"是不是摘要"的判定与桌面转换器一致，并在运行时与转换器自己的计数对账。写入要 `--apply --expect-db … --manifest <文件>`，清单先落盘，所以整批可撤回。详细用法见[存量修正工具](#存量修正工具) | 否 | `--rollback <清单> --apply`，只还原仍带本批号的行；`--only-units <文件>` 只撤回其中列的单元 |
| `events/backfill_is_automated.py` | 把已存的宿主生成的用户角色事件回填为 `is_automated=true`（只把 false 改成 true，只改这一列）。用法见[存量修正工具](#存量修正工具) | 否 | `--rollback <清单> --apply` |
| `scripts/install-eval-gate-hook.py` | 安装或卸载评测门禁的 `pre-push` 钩子（见升级步骤第 10 条） | 否 | `--uninstall --apply` |
| `guidance/preference_backfill.py` | 偏好的 `scope`、`adjudicate`、`classify`、`promote`、`rereview` 各步（见配置参考） | `--with-model` | `--rollback <批号>` |
| `scripts/backfill-missing-user-turns.py` | 补录旧版桌面端转换器丢掉的用户消息：找到原始会话，用清单核对长度与哈希，每个会话一份文档（消息加同一轮最多 3 条助手回复），文档号是确定的，重跑只覆盖同一份 | 走常规 retain 抽取 | `--revert <回执文件> --apply` 删除这些文档 |
| `scripts/retain_failed_queue.py` | 写入失败的可重放队列（见 `EVOLVING_PROFILE_RETAIN_FAILED_QUEUE`） | 否 | `abandon` 把条目移开 |
| `host-adapter/kb-governance.py undo <编号>` | 按合并账本用 `git revert` 撤销一次知识库合并 | 否 | — |
| `host-adapter/utility-replay.py plan \| run \| ingest \| demote` | 效用闭环；`plan` 是 dry-run，打印选中的轮次与预计词元 | `run --execute`、裁判 | 撤销一批信用 |

### 备份与恢复

- **一份状态清单。** `scripts/ep7_state_paths.py` 是 7.0 状态文件的唯一清单（评测题库与结果、信号库、回执轨迹、效用库、模型分档状态、机制状态、知识平面账本、偏好队列与回填前像、契约配置）。`scripts/backup-data-sidecars.py` 与覆盖检查都读它；备份里的 `DATA_MANIFEST.json` 带恢复顺序。它也列入了过程记忆日志、非可信分区、提炼留痕、前瞻意图文件、偏好冲突回执、合成会话登记与主动提醒日志，覆盖检查会扫这些目录；放在状态目录之外的内容由你自己备份（见 [KNOWN-LIMITATIONS-中文.md](KNOWN-LIMITATIONS-中文.md)）。
- **数据库备份里有什么。** 日常备份用整库 `pg_dump`，里面带取代列、暖层与取代墓碑。命令行的逻辑备份（`admin backup` / `restore`）从 7.0 起也把暖层与墓碑列入清单；7.0 **之前**做的命令行备份恢复后没有这两张表，而且因为恢复会先清空清单里的每张表，所以这两张表会被清空。
- **恢复演练。** `api/tools/backup_drill.py` 在**测试**库里建一个临时 schema，经与管理命令同一份代码备份、恢复，再逐字段比对。它要求 `--expect-db` 等于所连的库，并拒绝看起来像生产库的名字。改了表清单之后用 `--tables covered` 跑一次。
- **恢复之后重建派生物**：过程记忆检索视图（`process-search-view.py build`）与知识库索引；它们不在备份里。

## 上线后检查

装好文件不等于运行中的进程用上了它：进程在启动时一次性读入代码、环境变量与工具清单。每次上线后跑下面几项（全部只读，不重启任何东西）：

1. `python3 scripts/release-parity.py` 比较源码目录与运行目录的**文件**。
2. `python3 scripts/process-freshness.py`（或状态服务 `GET /api/ep7/freshness`；总览里带"有 N 个进程未加载最新代码或配置"的计数）比较**进程**：对每个常驻服务（从 LaunchAgents 的 plist 与启动脚本读，不另写清单）和每个存活的 MCP 适配器，拿进程启动时间去比它加载目录里最新的源文件，以及它的启动脚本、source 进来的环境文件和 plist。进程比其中任何一个老，就列为"未生效"，写明哪个文件、新多久、怎么让它生效：服务用 `launchctl kickstart -k "gui/$(id -u)/<标签>"`，适配器用"宿主重连 MCP"。判断是保守的目录级：标"可能"的是依赖目录有变化但该进程不一定导入。`--strict` 在有未生效进程时退出码为 1；`release-check.py` 把它作为 `freshness` 一步（只给 warn，不判失败）。
   直接从 git 源码仓（而不是运行副本）运行的服务（v6 守护进程与模型路由）会单独列出，并带当前检出的分支与提交，`process-freshness.py`、`/api/ep7/freshness` 与 `release-parity.py` 都报这一项。**约束：**在那份检出里切分支、合并或改文件，下次重启它们就加载新代码，所以在主工作区切分支前先停这两个服务，或改成从运行副本运行：先 `deploy-runtime.py --apply`，再 `scripts/switch-v6-runtime.py --apply`（这些检查不改 LaunchAgent）。
   MCP 适配器按代码指纹热重载（进程启动时间不变，重载记在 `audit/mcp-adapter-reloads.jsonl`），所以分开判断：指纹范围内的代码是"待热重载"，不用操作；指纹范围外的代码、启动脚本与环境文件（原地重载保留环境）、工具清单相关文件（宿主只在连接时取一次工具清单）要等宿主重连才会生效。
3. `GET /api/ep7/handoff` 显示最近几张交接卡，数据来自 `audit/handoff-card-receipts.jsonl`：每张卡一行元数据（时间、会话 id 哈希、宿主、来源、各栏条数与字符数、正文哈希）。`EVOLVING_PROFILE_HANDOFF_RECEIPT=0` 停止落盘；`EVOLVING_PROFILE_HANDOFF_RECEIPT_BODY=1` 才额外存卡片正文（默认关）。压缩过之后列表仍为空，说明宿主适配器跑的还是没有回执功能的旧代码。
4. `GET /api/ep7/overview` 里的 `budget_alert`：出错占今日用量超过两成（按词元；出错调用不记词元时按调用数）时为 warn；最近一小时日志出现供应商欠费类错误（`insufficient_user_quota`、`Arrearage`）或连续 3 次以上 403 时为 critical（403 为 warn）。对象里给出原因、最早出现时间与受影响的调用方；日志只读尾部。
5. 部署后哪些进程还要重启：常驻服务用 `launchctl kickstart -k` 加载新代码；MCP 适配器按指纹热重载指纹内的代码，启动脚本、环境文件与工具清单的改动才需要宿主重连。账本桥接（`v6.ledger_bank_bridge`）由守护进程每个周期另起一个新子进程运行，所以它的修复在下一个周期自动生效，不用重启守护进程；只有守护进程自己的代码才需要重启守护进程。

6. `python3 scripts/ops-config-check.py`（同时是 `release-check.py` 的 `ops-config` 步和每 20 分钟健康巡检的 `ops_config` 项）只读，列出：EP 的 LaunchAgent 里程序、脚本、工作目录或环境路径缺失、或经过带日期目录（清理旧日期目录会弄坏它们）的任务；API 环境文件里同一个键写了两次且值不同；模型地址（`EVOLVING_PROFILE_API_LLM_<n>_BASE_URL`、运行时设置里的 `providers.*.base_url`）填成了文档网页而不是接口地址；仓库配置与已安装副本不一致；文档里写了但代码不读的键；仓库里未跟踪的文件；git 提交作者邮箱带主机名。每条都带处理办法，检查本身不改任何东西。
7. 备用模型成员：API 启动时把地址明显是网页的备用成员停用并写一条错误日志；连续失败三次的备用成员跳过 10 分钟（每次翻倍，最长 6 小时，到期只放一次探测）。`EVOLVING_PROFILE_API_LLM_FALLBACK_BREAKER_FAILURES`（默认 3，`0` 关闭熔断）与 `EVOLVING_PROFILE_API_LLM_FALLBACK_BREAKER_COOLDOWN_SECONDS`（默认 600）可调。主模型永远不被熔断。

### 打开查询改写

要在 API 环境文件里加三行才会生效：`EVOLVING_PROFILE_API_RECALL_QUERY_REWRITE=true`、`EVOLVING_PROFILE_API_RECALL_QUERY_REWRITE_DAILY_CALLS=<上限>`、`EVOLVING_PROFILE_API_RECALL_QUERY_REWRITE_EXPECTED_SECONDS=<秒数>`，然后重启 API。它是"全局开关加请求选入"：主动检索（`user_recall`、`user_research`、`ep_find`）经 MCP 适配器带上 `allow_query_rewrite=true` 与 30 秒预算，所以更新前启动的适配器进程不带这个字段，等于不改写；钩子侧注入永远不带。验证：经 `user_recall` 问一个含糊的问题，看 API 回包里的 `signals.query_rewrite.triggered`；钩子注入的召回只会出现 `not_opted_in`。回退：删掉这三行（或把开关设为 false）并重启 API；客户端设 `EP_RECALL_ALLOW_QUERY_REWRITE=0` 可以不选入。

### 打开第二路语义检索

第二路语义检索（EP 7.1.1）默认关，要在 API 环境文件里加 `EVOLVING_PROFILE_API_RECALL_DENSE_V2=true` 才会生效。前提是 API 的 Python 环境装有 `llama-cpp-python`（即可选依赖 `local-llm`：`pip install "evolving-profile-api-slim[local-llm]"`），模型文件放在 `~/.evolving-profile/models/embeddinggemma-300M-Q8_0.gguf`（或用 `EVOLVING_PROFILE_API_RECALL_DENSE_V2_MODEL_PATH` 指定）；推理在本机完成，完全离线。融合权重同时改成 `EVOLVING_PROFILE_API_RECALL_FUSION_WEIGHTS=graph:0.5,semantic:0.6,semantic_v2:0.6`（原来是 `graph:0.5`）：两路语义高度相关，不降权的话两路都认可的记录拿双票，会把只靠关键词命中的记录挤出最终截断。副表 `memory_unit_dense_v2` 由迁移建立；API 若设了 `EVOLVING_PROFILE_API_RUN_MIGRATIONS_ON_STARTUP=false`，要手动跑一次：`python -c "from evolving_profile_api.migrations import run_migrations; run_migrations('<数据库URL>')"`。然后重启 API。API 进程内的后台循环每隔 `EVOLVING_PROFILE_API_RECALL_DENSE_V2_SYNC_SECONDS`（默认 300）秒把热层记忆补编码进副表；E5 仍是 `semantic` 臂，所有相似度阈值不变。验证：API 日志出现 `dense_v2 sync loop started`，之后有带编码条数的 `[dense_v2] sync:` 行，召回 trace 里出现 `semantic_v2` 臂。黄金集影子对比里，加这一路后融合前 10 命中从 134 升到 144（这一路单独的 anchor+holdout MRR 为 0.620，E5 为 0.515）。回退：把开关设为 false（融合权重改回 `graph:0.5`）并重启 API；副表可以留着，也可以用 `alembic downgrade` 删掉。

### 打开第三路语义检索

第三路（Qwen3-Embedding-0.6B）的前提与第二路相同，另需模型文件 `~/.evolving-profile/models/Qwen3-Embedding-0.6B-Q8_0.gguf`（或用 `EVOLVING_PROFILE_API_RECALL_DENSE_V3_MODEL_PATH` 指定）。在 API 环境文件加 `EVOLVING_PROFILE_API_RECALL_DENSE_V3=true`，融合权重末尾加 `semantic_v3:0.6`，跑一次迁移（建副表 `memory_unit_dense_v3`）后重启 API。首次补编码在 Apple 芯片上每条约 45 毫秒，期间这一路的查询要在批次之间等模型。这个模型单独用并不比 EmbeddingGemma 强，但找到的记录不一样：黄金集离线重放里，加上它后 180 道题的融合前 5 命中从 124 升到 132、前 60 从 161 升到 166，没有一道掉出；用它替换 EmbeddingGemma 反而丢了两道。验证：启动日志那一行列出 `semantic_v3=...`，召回 trace 里有 `semantic_v3` 臂。回退：开关设为 false、去掉 `semantic_v3:0.6`，重启 API。

### 知识库自动复盘

文件装好后默认就开（知识平面配置里的 `auto_reflect.enabled`），不用重启、也不新增定时任务：控制台角标轮询、检索前的新鲜度检查与每晚刷新都会检查门槛，到点在后台起一个脱离父进程的进程。运行设置的供应商链里至少要有两个可用模型。常用命令（在 `host-adapter/` 下）：`kb-auto-reflect.py models`（看会用哪个起草、哪个互审）、`kb-auto-reflect.py run --dry-run`（起草加互审并打印补丁，不写入；会花词元）、`kb-auto-reflect.py run --force --trigger manual`（立刻真跑一次）、`kb-auto-reflect.py status`。结果在控制台「飞轮与元认知 → 自动复盘记录」，每批和每次结案各有撤销按钮（7 天）。关掉它：知识平面配置写 `"auto_reflect": {"enabled": false}`。要看到新页面需要重新构建并替换控制台；Python 侧改动在下次起进程时加载。

### 替换控制台构建

控制台构建按编号并排放在运行目录下的发布目录里。切换：把控制台 LaunchAgent 的 `WorkingDirectory` 改成新目录里的 `standalone` 文件夹（启动参数是相对的 `server.js`），再把这个 agent 卸载并重新加载，用 `/api/version` 确认；回退就改回上一个目录再来一遍。

## 工具入口切换

四个入口（`ep_find`、`ep_read`、`ep_status`、`ep_write`）与旧工具并存，由"暴露方式"决定宿主看到哪份工具清单：`legacy`（只列旧工具，**仓库默认**）、`both`（新旧都列，旧工具描述前加一行改用提示）、`facade`（只列四个入口）。旧名在任何模式下都照常可调，所以切换期间旧名调用零报错。取值优先级：环境变量 `EVOLVING_PROFILE_TOOL_SURFACE_MODE` > 状态目录里 `tool-surface.json`（路径可用 `EVOLVING_PROFILE_TOOL_SURFACE_CONFIG` 改）里该宿主的值 > 其 `default` > `legacy`；写错的值回落 `legacy`。配置文件形如 `{"default": "legacy", "hosts": {"某宿主": "both"}}`；改配置文件后宿主要开新会话或重连 MCP，环境变量要重启宿主。

原则：**先 `both` 后 `facade`，一次只切一个宿主，每步验证，不对就退回。**

1. **上线代码**：同步 host-adapter 的 `lib/tool_facade*.py` 与 `evolving_profile_controller_mcp.py`（适配器靠代码指纹热重载）、`config/mechanism-registry.json`；先跑 `python3 scripts/release-parity.py`。要看新的"工具用量"数据，还要同步并重启状态服务，并另行构建、替换控制台。
2. **第一步（某宿主 → `both`）**：把该宿主设为 `both`，新开一个会话。验证：`python3 host-adapter/ep-cli.py tools --mode both` 列出新旧合计的工具；在会话里各调一次 `ep_find`、`ep_read` 和一个旧名；活动日志里出现主记录加 `facade_channel` 子记录，旧名调用行带 `via_alias`；控制台"工具用量"页合并与通道两栏有数。
3. **观察一到两天**：看状态服务 `/api/ep7/tool-usage`（或控制台"工具用量"页）里的选错分析（先空后换）、各通道的超时比例（辅助通道超时率高于 5% 就把 `EVOLVING_PROFILE_FACADE_CHANNEL_TIMEOUTS` 的 `aux` 调到 6）、空返回。并发压力大时主通道偶发空返回而入口没有标 `partial`，观察时留意。
4. **第二步（该宿主 → `facade`）**：验证同上，工具清单只剩四个入口（`ep_write` 已并入全部写类工具）；跑一次开发集 `memory-eval.py run --via ep_find` 抽查。
5. **第三步起**：按宿主逐个重复 2–4。受治理宿主的写权限仍以旧工具授权为准：没有授权的写类工具经 `ep_write` 调用会返回 `tool_not_authorized`，不放宽。
6. **同步说明文件**：某个宿主进入 `facade` 之后，再把它读的全局说明文件（`CLAUDE.md`、`AGENTS.md`）里写着旧工具名的 EP 段落改成四入口的写法（每次调用带本轮 Hook 给的 `check_id`；返回 `outcome=partial` 时按 `next` 补查一次或如实说明覆盖不足）；钩子注入的使用说明在 `both`/`facade` 下会自动换成简短的四入口契约。
7. **回退**：把该宿主改回 `legacy`（或删掉配置/环境变量），新开会话；`facade` 想退到过渡态就改 `both`。说明文件改过的要恢复原文。回退不涉及数据。

## 存量修正工具

下面的工具都是**手动运行、默认 dry-run、写入前先落清单、整批可回退**，路径相对仓库根。写库的一律带 `--expect-db <库名>`（库名要等于所连库的 `current_database()`，防止派生的连接串指到别的库）。数据库连接串用 `--dsn` 或环境变量 `EVOLVING_PROFILE_API_DATABASE_URL`。先备份、先 dry-run、先抽样看，再 `--apply`。

### 1. 来源打标（`api/tools/mark_host_generated_sources.py`）

做什么：给"不是用户说的话却被当作用户陈述入库"的记忆打标。`--selection bridge_role` 针对账本桥接（来源名以 `-ledger-bridge` 结尾）：

- a 档：文档里完全没有用户块（必为助手来源）；
- b 档：文档里有用户块，但单元正文以"助手 / 智能体 / Assistant"口吻起头，加 `--include-voice-prefix` 才选；
- c 档：混合文档里其余的，**不动**（已存数据判定不了说话人，见[已知限制](KNOWN-LIMITATIONS-中文.md)）。

写入的键：`ep_host_generated_source=true`、`ep_host_generated_kind=bridge_assistant`、`…_basis`（a 档 `no_user_block`，b 档 `text_prefix`）、`ep_source_authority=assistant_unconfirmed`、`ep_source_authority_basis`、`ep_host_generated_prior`。写入时若单元已有角色或已存等级则跳过。

```bash
cd api
python3 tools/mark_host_generated_sources.py --selection bridge_role --bank-id <bank>                      # dry-run：各档计数与抽样单元号
python3 tools/mark_host_generated_sources.py --selection bridge_role --bank-id <bank> \
    --apply --expect-db <库名> --manifest <清单文件>                                                        # 先只做 a 档
python3 tools/mark_host_generated_sources.py --selection bridge_role --include-voice-prefix --bank-id <bank> \
    --apply --expect-db <库名> --manifest <另一份清单>                                                      # 再做 b 档（跳过已打标的）
python3 tools/mark_host_generated_sources.py --rollback <清单> --expect-db <库名> --apply                  # 回退（不加 --apply 只数）
```

- **dry-run**：不加 `--apply`，会话强制只读，输出每档单元数、读时分类迁移、抽样单元号（只有编号，没有正文）。
- **清单**：`--manifest` 指定的 JSONL，每行是单元号与打标前的各键值，先落盘再提交。
- **回退**：`--rollback <清单> --apply` 只还原仍带本批号的行；`--only-units <文件>` 只撤回文件里列的单元（把原值写进 `<清单>.rolledback.jsonl`，位置可用 `--rollback-log` 改）；部分撤回后再整批回退，已撤的不重复动。
- **复核旧批次**：`--compare-manifest <清单> [--revoke-out 文件]` 只读，用今天的规则重选一遍，报告有多少单元已不再被选中（`no_longer_selected`）；非零时用 `--revoke-out` 的文件配 `--rollback … --only-units` 撤标。用 `--kind` 可以换"这个标记表示什么"（`compact_summary`、`host_envelope`、`bridge_assistant`），清单每条记录带 `kind`。

### 2. 事件自动条目回填（`events/backfill_is_automated.py`）

做什么：适配器现在把宿主生成却以用户角色出现的条目标成 `is_automated=true`，但事件重放用 `ON CONFLICT DO NOTHING`，旧行不会更新。本工具用与适配器**同一批函数**重新判定每条存量 `user_message` 事件，只把 `false` 改成 `true`，只改这一列，不动正文。

```bash
cd events
python3 backfill_is_automated.py                       # dry-run：按宿主、来源、类别计数，只列事件号
python3 backfill_is_automated.py --host <宿主> ...     # 限定宿主分步做
python3 backfill_is_automated.py --apply --expect-db <库名> [--manifest <清单文件>]   # 默认清单：<状态目录>/corrections/events-flag-<UTC 时间>.jsonl
python3 backfill_is_automated.py --rollback <清单> --expect-db <库名> --apply
```

- **dry-run**：只读会话；写完后再跑一次，`would_flag_total` 应为 0。
- **清单**：每个事件键、宿主、类别、原值，先落盘再提交；分批事务（`--batch-size` 默认 500），可续跑，写入前对加锁后的行重判，不再命中就跳过。
- **回退**：`--rollback <清单> --apply` 把原值还回去，但只还原清单里记录为由该批从 false 改成 true 的行；清单头里的库名与 schema 必须和当前连接一致，否则工具拒绝执行。清单请放在默认的 `<状态目录>/corrections/`：状态服务读这个目录，`/api/ep7/corrections` 会把这一批列出来；注意这个目录还不在备份清单里，请和其他状态文件一并另行备份。
- **要重算的下游**：交接卡实时查 `NOT is_automated`，回填后立即生效；`ledger-rollout-sync` 对 WorkBuddy 等宿主按 `NOT is_automated` 重写会话文件，字节变了就覆盖，之后若被留存管线当作新版本读取，留意是否重复入库；工作账本与纪要自己按前缀规则判，无需重算。
- **做不到的**：Antigravity 的"来源不是 USER_EXPLICIT"规则（来源没存）、Claude Code 的"续接摘要前缀必须紧邻压缩边界"（存量事件没有边界信息，按通用规则标）不可由存量重算。

### 3. 去重回退与重做（`api/tools/supersession_backfill.py` 加 `supersession_dup_audit.py`）

做什么：修复之前用旧逻辑应用的去重批次，代表条没有"最后确认时间"、也没按标签分组。新代码保留代表条的首次提到时间，同权威、另一会话、时间更晚的副本记为"再次确认"，成组键加入标签集合，回退能清掉再次确认记录。

```bash
cd api
# 1) 只读排查：受影响的批次
python3 tools/supersession_dup_audit.py --bank-id <bank> --expect-db <库名> --out <报告.json>
# 输出 reversal_risk_groups、cross_scope_groups、batches_to_redo、reversal_risk_by_batch；量出 0 组就不用重做
# 2) 对 batches_to_redo 里的每个批次：先回退，再用新代码重做
python3 tools/supersession_backfill.py --bank-id <bank> --expect-db <库名> --rollback <批号> --journal <回退日志>
python3 tools/supersession_backfill.py --bank-id <bank> --expect-db <库名> --apply duplicates \
    --checkpoint <新检查点> --journal <日志>
```

- **dry-run**：`supersession_dup_audit.py` 本身只读；`supersession_backfill.py` 不加 `--apply` 输出只读报告（`--dry-run --samples 30 --out 报告.json`）。
- **清单**：`--journal` 逐条追加写入记录，`--checkpoint` 记续跑进度。
- **回退**：`--rollback <批号>`（任何批次：duplicates、decisions、adjudicate），默认在一个事务里完成；被后续批次改过指针的行回退时跳过并在报告里列出。回退现在还会还原冲突理由、取代时间、检查标记与写入前的有效期。
- **顺序**：先上线新代码，再回退重做，最后才跑存量裁决（`--apply adjudicate`）。
- **复活的旧值**：修复之前被重叠批次重新写入的旧值（同会话、同文、已取代行之后又写入的现行行）不会自动消失；可以用只读 SQL 数一数（已取代行、同一会话的元数据、取代记录时间之后创建的现行行），决定是否处理。

### 4. 裁决重放（`supersession_backfill.py --apply adjudicate` 与 `--apply decisions`）

做什么：存量里互相矛盾的值，由模型（`adjudicate`，后台优先级、受每日预算管控，花词元）或外部裁决文件（`decisions`，每行 `{"old": ID, "new": ID, "verdict": "supersede|conflict|coexist", "reason": "..."}`）裁决。**三道存量保护两条路径都走**：同日顺序不可靠、版本跨度不合理、非版本值只标冲突；"同一天"按 Asia/Shanghai 判断；`decisions` 用完整正文判断。

```bash
cd api
python3 tools/supersession_backfill.py --bank-id <bank> --apply adjudicate --dry-run \
    --checkpoint adj.json --verdicts-out verdicts.jsonl --attribute price           # 只列要裁决的配对与词元估算，不调模型
python3 tools/supersession_backfill.py --bank-id <bank> --expect-db <库名> --apply adjudicate --max-calls 40 \
    --attribute price --checkpoint adj.json --journal adj-journal.jsonl --verdicts-out verdicts.jsonl   # 小批试跑
python3 tools/supersession_backfill.py --bank-id <bank> --expect-db <库名> --apply decisions --decisions verdicts.jsonl
python3 tools/supersession_backfill.py --bank-id <bank> --expect-db <库名> --rollback <批号>
```

- **dry-run**：`--dry-run` 与 `--apply adjudicate` 一起用只列配对与词元估算，不调模型、不写库。
- **清单**：`--verdicts-out` 逐对追加（裁决、过完保护后的动作、原因）；`--journal` 记写入；`--checkpoint` 续跑，已有裁决的配对重跑时跳过。
- **预算**：每日预算触线时（`--pause-at downgrade|hard_cap`，默认降档线）写下已有的、记入检查点、退出码 0，重置后同一条命令继续。
- **回退**：`--rollback <批号>`；先看 `verdicts.jsonl`，不对就回退整批，再放大。
- **重放同一份裁决日志**结果不变，因为日志里存的已经是过完保护后的裁决。

## 导出、导入与备份

`export-bank` / `import-bank`（以及共用代码的文档子集导出 / 导入接口）从归档格式 **v2** 起带上 7.0 的生命周期状态：

- 每条事实与观察带源 id、后继（`superseded_by_id`；指向自己表示被撤回）、作用域，暖层单元还带暖层记录（原因、合并去向、时间；向量不导出，导入时用目标环境的嵌入模型重算）。观察另带完整 metadata（权威等级、重导入防护、回填批号等）。整库归档另有 `lifecycle/invalidated_memory_units.json` 与 `lifecycle/superseded_claim_tombstones.json`，`manifest.json` 记 `lifecycle_format`、各项计数与源嵌入戳记。
- 导入时在所有事实与观察落库之后，才把指针从源 id 改写成新 id，所以 A→B→C 的链每一环都保持；metadata 里的 id（`ep_superseded_by`、`ep_supersedes`、`ep_supersedes_log`、`ep_conflict_with`、`supporting_source_authority`）也一并改写；不认识的 id 原样保留。后继**不在**导入集合里的记忆（文档子集导出、没有文档的事实、插入时被丢弃的后继）不会变回现行：它指向自己（凡按"只看现行"过滤的地方都看不到它），保留原作用域，并打 `ep_supersession_successor_missing`。计数在结果的 `lifecycle` 块里。
- 嵌入戳记随 bank 行一起走。导入后报告 `match`、`mismatch` 或 `unstamped`；`mismatch` 时该 bank 的稠密检索保持关闭（校验开着的话），直到你确认所有向量都来自新模型，并用 `stamp_embedding_model.py` 重新盖戳。
- 兼容性：**v1 归档仍能导入**（一律现行，与以前相同）；**v2 归档旧代码会拒绝导入**，这是有意的，因为旧代码会悄悄丢掉链。`EVOLVING_PROFILE_API_TRANSFER_LIFECYCLE=0` 让导出写回 v1 布局、导入忽略生命周期字段。记忆存在 SQL 之外的 bank 只带存储对象上读得到的字段，导入跳过只适用于 SQL 的改写并写明原因。
- 不带的：没有文档的事实（本来就不导出）；对应单元不在归档里的暖层记录。两者在导出日志里记数。
- 导入被打断后用 `skip` 方式重跑：被跳过的文档按同文档、去首尾空格后的原文和事实类型把源 id 对回已有单元（只认唯一匹配），补回仍为空的取代指针，报告里记为 `lifecycle.units_recovered_from_skipped`。目标 bank 本身要求不存在，所以整库导入中断后仍是删库重来。

OpenAPI 规范由 `evolving-client/scripts/export-openapi.py` 导出，守门测试会在已提交的规范落后于代码时失败；TypeScript 客户端（`evolving-client`）由它重新生成（`getLlmRequestsByHost`、`listMemories({ includeSuperseded })`、心智模型分页读取、`as_of`、`coverage`）。拉取更新后请重建客户端的 `dist`（`npm run build -w @evolving-profile/client`）与控制台。
