# Evolving Profile Release Ledger

### 2026-12-25：7.1.2 给 AI 助手的安装与排查手册

- 产品版本：`7.1.2`（[VERSION](../VERSION) 与 [release-manifest.json](../config/release-manifest.json) 的 `product_version`，`build_id` 为 `ep712`）。基线：`0536a78`（`v7.1.1`）。
- 内容：`docs/AGENT-SETUP` 中英文重写为安装、检测、排查、修复手册；修复端口被占或总管被强杀后重装不成功；`--mirror cn` 覆盖 uv 与 Python 下载。详见 [CHANGELOG-7.1.md](../CHANGELOG-7.1.md) 的 7.1.2 一节。
- 范围：无数据库迁移；不改检索、入库和注入。
- 验证：发布前在 GitHub 的全新机器上完成安装、检测、卸载；本机隔离环境里制造端口被占、总管被强杀、重复启动安装，照手册修复成功；一个不了解项目的 AI 助手只看手册答 10 道故障题，处理方向都对。
- 没有覆盖：Windows 10/11 家用电脑；没有让 AI 助手在真实故障电脑上从头到尾独立操作过。

### 2026-12-25：7.1.1 一条命令装好

- 产品版本：`7.1.1`（[VERSION](../VERSION) 与 [release-manifest.json](../config/release-manifest.json) 的 `product_version`，`build_id` 为 `ep711`）。基线：`93cde45`。
- 内容：安装器重做，一条命令装好全部组件并自检；总管进程启动和看护所有服务；写死的端口和记忆库名改为读设置；Windows 上接口服务第一次能运行。同时发布 7.1.0 之后的检索、知识库、巡检改动。详见 [CHANGELOG-7.1.md](../CHANGELOG-7.1.md) 的 7.1.1 一节。
- 范围：数据库迁移沿用已有链，安装时自动执行；手工搭建的旧安装不会被安装器改动。
- 验证：在 GitHub 提供的全新机器上完成安装、存取记忆、钩子记录对话、打开网页、后台任务、卸载：macOS 15、Ubuntu 24.04 与 22.04、Windows Server 2025 与 2022（各有一台没有 Node.js）。本机另测覆盖安装、端口被占、服务被杀后自愈、网页改模型后自动重启、备份后恢复。单元测试、去敏扫描、34 条真实提问前后对比通过。
- 没有覆盖：没有在 Windows 10/11 家用电脑上由真人装过；Claude Code 与 Codex 是按它们的配置格式和钩子命令测的，没有在真实客户端里登录使用；大模型用的是假接口，只验证设置会生效；Linux ARM 与 Intel Mac 未测。

### 2026-12-19：7.1.0 人工体检队列、裁判体检、封印题与机制三分类

- 产品版本：`7.1.0`（[VERSION](../VERSION) 与 [release-manifest.json](../config/release-manifest.json) 的 `product_version`，`build_id` 为 `ep710`）。
- 内容：人工体检队列（控制台页面、MCP 工具、命令行，默认开，不拦任何自动流程）；裁判体检与门禁（默认关）；机制登记表三分类与触发日志；评测的等价出处、要点计分与封印组；禁令分档、打包折叠与限长、注入新格式、偏好升级硬规则、夜间对照新裁判、修订血缘清理与盯梢（均默认关）。详见 [CHANGELOG-7.1.md](../CHANGELOG-7.1.md)。
- 范围：无数据库迁移；新增两个配置文件，登记表每项新增 `class` 字段。
- 验证：host-adapter、guidance、status、scripts、v6 与控制台测试全部通过；控制台构建通过；去敏扫描通过。
- 没有覆盖：人工体检的完整流程在发布时尚无足够的真实作答数据；默认关的各项只有回放或小样本对照；封印题与等价出处文件属于本机数据，不随仓库发布。

### 2026-12-19：7.0.1 控制台每页“引导”按钮

- 产品版本：`7.0.1`（[VERSION](../VERSION) 与 [release-manifest.json](../config/release-manifest.json) 的 `product_version`，`build_id` 为 `ep701`）。基线：`main`（`5bde131`，`v7.0.0`）；发版前已 `fetch` 双仓，两仓都在 `5bde131`。
- 内容：控制台顶栏与登录页新增“引导”按钮，分四步讲解当前页面并高亮对应区域；覆盖记忆库内 11 个页面及欢迎页、登录页；十种界面语言全部提供文案。详见 [CHANGELOG-7.0.md](../CHANGELOG-7.0.md) 的 7.0.1 一节。
- 范围：只改 `console/`，不涉及数据库迁移、读写路径、后台任务和开关默认值。
- 验证：控制台测试全部通过（含语言包键一致性、每种语言每页四步齐全、引导指向的页面元素存在）；控制台构建通过；在本机部署的构建上逐页打开引导，中文、日语、德语与窄屏各走一遍。发版预检、密钥与个人信息扫描、一致性检查通过。
- 没有覆盖：除简体中文和英文外，其余八种语言的文案由模型翻译，未经母语者校对；引导高亮到“页面主体”这一层，没有细到页面内的每个按钮。

### 2026-12-19：7.0.0 评测地基、取代链、读路径标注与四入口

- 产品版本：`7.0.0`（[VERSION](../VERSION) 与 [release-manifest.json](../config/release-manifest.json) 的 `product_version`，`build_id` 为 `ep700`，`release_channel` 为 `stable`）。基线：`main`（`37750a4`，`v6.2.11`）之上的 7.0 集成分支。
- 各阶段状态（按 [RELEASING.md](RELEASING.md) 的口径分开写）：本地准备 2026-12-18（文档、版本、发布清单已就位）；2026-12-19 集成分支快进合入 `main`（未走 PR），打 Tag `v7.0.0` 与分支 `release/7.0.0`，推送个人仓与团队仓，并在两仓创建 GitHub Release（`releases/tag/v7.0.0`）；提交号以 Tag `v7.0.0` 指向的提交为准。
- 内容：完整清单见 [CHANGELOG-7.0.md](../CHANGELOG-7.0.md)。要点：记忆侧评测地基与硬门禁；写路径取代链（新值取代旧值、来源权威、重复导入保护、依赖复核、归并只追加）及其存量修正工具；读路径"标注不拒绝"、注入排布、按模型能力分档、宿主上限内的分步降级；检索第一、二批（默认关）；偏好治理两轮；知识库治理层；六栏纪要、交接卡、前瞻意图与主动记忆；过程记忆各模块；效用闭环与飞轮；统一模型调用入口与预算护栏；四个入口与旧工具并存（默认 `legacy`，未切换）；宿主适配与归因；控制台 7.0 页面；发版工具。新行为都挂开关，机制登记表逐项登记了接线状态（未接线的开关翻了无效，见[已知限制](KNOWN-LIMITATIONS-中文.md)）。
- 数据库迁移：`a7c1d2e3f4b5`（取代列纳入迁移链）与 `b8d2e4f6a1c3`（暖层表纳入迁移链并加外键），都幂等，降级不删数据；前瞻意图与主动决策的两份 DDL 仅在启用对应功能时需要。
- 验证：脚本目录单元测试、发布仓密钥与个人信息扫描、发版预检（`release-preflight.py`）、文档内部链接与锚点检查在收口时通过；发版总检查（`release-check.py`）里一致性、机制登记、模型调用单入口守门、占位、版本、迁移、备份覆盖各步通过；评测门禁一步需要运行中的服务与私有题库，只能在本机用 `--with-eval` 跑，结果以发版当天的输出为准。**没有任何公开基准分数**，所有命中率来自作者本机的私有题库（见变更日志"证据边界"）。
- 没有覆盖：四入口尚未在任何宿主上切换为默认；前瞻意图与主动记忆可用 EP 自有开关文件打开（仓库默认仍关，主动记忆建议先 shadow）；夜间配对重放已接进调度但需要若干周才攒够配对；盘点对账尚未接进线上 `user_research`；一批开关在登记表里标为未接线或部分接线。完整清单见[已知限制](KNOWN-LIMITATIONS-中文.md)。
- 发布仓清理：回滚计划与发版清单不再引用仓库外的目录与工具；密钥扫描新增私有项目目录名规则；文档与脚本头里没有本机路径、真实库名或真实用户名。

### 2026-12-12：6.2.11 控制台地图过期阈值

- 产品版本：`6.2.11`。基线：`main`（`ddc280a`，`v6.2.10`）；发版前已 `fetch` 双仓，都在 `ddc280a`。
- 内容：控制台"地图过期"默认阈值由 180 秒改为 420 秒，与 topic-catalog 每 300 秒一轮对齐，避免两轮之间误报"记忆地图更新未确认"；情景摘要"待处理"一栏同时统计排队与等待来源的项目。该改动在 6.2.10 时已部署到本机，但因一致性配置里的控制台源码快照过旧没有随版发布；现已按用户放行把这两个文件登记为接受差异（理由写在 `release-parity.json` 的 `accepted` 里）。
- 验证：控制台 lib 376 项通过；本机已部署构建通过 `console_assets` 检查（16/16）；一致性、预检、去敏扫描通过。

### 2026-12-12：6.2.10 进程外模型调用并入每日护栏、重建可续跑、请求形状自适应

- 产品版本：`6.2.10`（[VERSION](../VERSION) 与 [release-manifest.json](../config/release-manifest.json)）。基线：`main`（`a919409`，`v6.2.9`）；发版前已 `fetch` 双仓，`fork/main` 与 `gtkj/main` 都在 `a919409`，没有领先或落后。
- 缘起：千问充值后复查发现，v6 daemon 里的 `guidance-worker` 连续超时失败。根因是每轮在新目录里从零开始，约 2800 条处理完就被 600 秒超时杀掉，下一轮重做同一批（自 11 月 14 日起 761 轮，约每天 1.5 万次请求）；这些调用由脚本直接发往模型接口，不经过 `llm_requests`，所以 6.2.9 的每日护栏看不到也停不了。
- 本次更新：
  - 进程外直连调用接入每日护栏：新增 `guidance/llm_budget_guard.py`，9 个脚本 11 个调用点；超过降档线暂停（退出码 75），用量写入本地日志并并入 API 的每日总量（`engine/offledger_usage.py`）。
  - 重建可续跑：已审结果按内容键跨轮缓存，失败过的排队尾最多重试 3 轮；`guidance_worker` 不再丢已见指纹。
  - 请求形状自适应：按端点的 400 报错去掉被拒的采样参数、并入 system 消息、强制工具选择降为 auto，重试成功才记住；不写模型名清单。
  - 健康检查新增 `protected_paths`；补进线上早已运行的跨 Agent 谱系记录与转写保真审计。
- 本机配置（不在仓库）：第三成员 haiku 改为原生 Anthropic 提供方；`ep-v6` 迁到 `~/Projects/ep-v6`。
- 验证：provider/预算相关 509 项通过，guidance 190、scripts 76；compat 116 通过、6 项与线上副本相同的既有失败。线上实测新版 worker 两轮 388 次请求后在降档线自行暂停，缓存保留。
- 没有覆盖：`recall.py` 与 `controller.py` 的交互式模型调用未计量。
- 未随本版发布：控制台地图过期阈值（180→420 秒）两个文件已在本机部署，但一致性配置里的控制台源码快照过旧，登记接受差异需用户放行。

### 2026-12-12：6.2.9 备用模型止损、主模型优先与全局熔断

- 产品版本：`6.2.9`（[VERSION](../VERSION) 与 [release-manifest.json](../config/release-manifest.json)）。基线：`main`（`ffe159f`，`v6.2.8`）；发版前已 `fetch` 双仓，`fork/main` 与 `gtkj/main` 都在 `ffe159f`，无领先或落后。
- 缘起：备用模型（千问）额度耗尽。查下来是两部分叠加：心智模型刷新本就配给千问（占约 62%）；主模型 `gpt-6.1-terra` 大批量整合超时后，原样转给备用模型，输出装不下或校验不过，整批白花（占备用用量约 29%）。排查中又发现线上 API 源码目录被清理（见下"线上目录与 git"）。
- 本次更新：
  - 整合超时不转备用：整合（`consolidation`）遇到 408/504/524 或 `TimeoutError` 直接抛给调用方，由已有的"失败后对半拆批"处理，不再把同一个超大请求发给更弱的模型；其他场景照旧转备用。范围可用 `LLM_NO_FAILOVER_ON_TIMEOUT_SCOPES` 改。
  - 备用模型每日上限：备用成员当日累计用量达到上限后不再被当作备用；上限取全局护栏降档线的三分之一（降档线 15M 时为 5M），随护栏设置变化，环境变量 `LLM_FALLBACK_DAILY_TOKENS` 可覆盖；用量记在 API 与 worker 共用的账本文件里，各进程只加自己的增量并加文件锁；作为某操作主模型的成员不受限。
  - 主模型优先、耐心等待：队列里的心智模型刷新与其他任务共用同一条链路（主模型、辅模型、Fallback），去掉了把辅模型排在最前的 `REFLECT_LLM_*` 覆盖。主模型出现服务不可用类失败（超时、5xx、限流、401/402/403/429、连接断开）时，任务推迟 30 分钟、不算失败，期间不再调用主模型；主模型连续不可用满 3 小时才由辅模型、再 Fallback 接手，接手期间每 30 分钟探测主模型，恢复即切回。请求类错误（400/404/422、工具 schema 无效）仍立即降级，召回与手动刷新不受影响。reflect 代理、增量改写、删除旧事实三处原本会吞掉模型异常，现在让"到某时刻再试"的信号原样通过。
  - 运行中熔断：每日 Token 护栏原先只在后台任务开始时检查一次；现在队列里后台任务的每次模型调用都会先看同一个护栏（30 秒缓存）：到熔断线全部暂停，到降档线耐心模式的任务也暂停，任务推迟 30 分钟、不算失败。前台调用、护栏关闭或读不到用量时不拦截。
  - 健康检查 `console_assets`：像浏览器一样取控制台首页，请求页面引用的每个 `/_next/static/...` 文件，任何一个不是 200 就报 `critical`。进程和接口都正常、但 `.next/static` 缺失的控制台是个空壳，端口和接口检查看不出来。
- 线上目录与 git（本次发现并已在本机修复，不属于发布内容）：12-11 豆包执行"ABCD 都执行"的磁盘清理，硬删了 `Documents/Codex` 6–10 月的日期目录，包括线上 API 与 worker 的源码目录和 `ep-v6` 所属的主仓库；另外清空了 huggingface 等缓存和全部 Time Machine 本地快照。API 源码已重建到 `~/.evolving-profile/runtime/api`（来自本机发布仓，与 GitHub 最新一致），启动脚本和 worker 配置已改指向此处；`ep-v6` 已重新克隆接回 GitHub；控制台缺失的 `static` 已从同构建补回。事件账本中六个宿主在 12-05 以后都没有写入过那份线上代码，一致性检查各目录"只在线上有"的文件为 0。
- 本地验证：在只含本次文件的干净工作区中，API 的备用链、耐心模式、熔断相关测试 81 项通过；脚本目录 70 项通过；LLM、整合、reflect、retain 相关的 846 项不依赖数据库的测试与改动前完全一致，其余失败和报错需要数据库夹具或真实密钥，改动前后相同。host-adapter 整套 2263 项通过、16 项跳过、1 项失败（与 6.2.8 相同的 `test_mcp_tool_catalog` 端到端超时：该测试用本机真实数据，其中一步约 12 秒、上限 20 秒，6.2.8 代码上同样失败）。一致性检查、发版预检、密钥与个人信息扫描均通过。线上实测：提交一次心智模型刷新时主模型恰被限流（429），任务被推迟到 30 分钟后，没有调用备用模型。
  - 时间窗口识别（`host-adapter/lib/coverage_intent.py`，12-11 起已在线上运行，本次补进发布仓）："11月1号到现在""至今""以来""从…开始"按开放区间算到今天（原来只算起始那一天），"1号到5号"这种带"号"的写法识别为区间；盘点类调用一开始就要求每页 200 条，因为服务端默认每页 10 条，查一个月要调用几百次。11 项测试通过，与线上副本一致。
- 未纳入本次发版（与线上运行的副本不一致，或从未构建部署，逐个核对前留在工作区）：`claude-code/` 的桌面端记录转换及其测试（`desktop_rollout.py` 与线上不同，这一组测试互相依赖，单拿一部分会失败）、`guidance/topic_catalog_worker.py`、`console/` 的两个文件、一个基准结果文件。
- 已知限制：主模型做心智模型刷新所需的"工具调用"在历史上从未成功过（一直是千问做），本次被限流未能实测，需限流解除后的第一次真实刷新确认；千问账号目前欠费，需要充值；haiku 经 sudocode 报"工具 schema 无效"，作为最后的 Fallback 对刷新暂时无用；真正越过熔断线的线上场景只有单元测试覆盖。

### 2026-12-11：6.2.8 运维加固与召回评测

- 产品版本：`6.2.8`（[VERSION](../VERSION) 与 [release-manifest.json](../config/release-manifest.json)）。基线：`main`（`fcdf4b7`，`v6.2.7`）。
- 本次更新：
  - 备份：快照连接在自己的事务内关闭空闲超时，避免 pg_dump 运行期间快照被服务器断开（此前连续两晚因此失败）；失败时记录 pg_dump 的报错并清掉写了一半的文件；健康检查在备份失败或过期时告警。备份辅助脚本和健康检查脚本纳入 `scripts/`，并改为可移植路径。
  - 事件采集适配器（`events/`）纳入发布仓：WorkBuddy 的压缩摘要和任务通知不再记成用户消息；Claude Code 不含 message 的元数据行不再算"未识别"，同步不再一直显示部分成功。
  - 解压缓存默认上限 4 GiB，并始终为所在磁盘保留 20 GiB 空间；健康检查按 macOS 的口径判断剩余空间（含可清除空间），子区域单独计预算，不再重复计入父区域。
  - 摘要判定：已完整读取、但没有任何对话的会话判为"不适用"，不再一直等待。
  - 使用说明：问来龙去脉先读情景纪要，问具体数值、日期或原话时回读原文。目录分层读取温层向量，修复 2.2 万条记忆未归入目录的问题。
  - 守护进程：没有旧运行副本时，从自身代码目录找 `events/`、`host-adapter/`、`guidance/`。
  - JEV 在 shadow 模式下改为后台运行，召回不再等它（此前每次约 1.4 秒）。
  - 新增召回质量评测脚本 `scripts/recall-quality-eval.py`（盲评；题库不进仓库）。用它测试了按来源角色重排、bge-reranker 神经重排两项改动，均未上线：前者分数下降；后者整体提升在正常波动范围内，耗时却翻倍。代码保留，默认关闭。
  - 一致性检查支持单文件对照（`file_pairs`）。
- 本地验证：在只含本次文件的干净工作区中，host-adapter 2259 项通过、16 项跳过、1 项失败。失败的是 `test_mcp_tool_catalog` 的端到端测试，它用本机真实数据调用 `search_scenario_summary`，耗时约 12 秒（6.2.7 代码实测相同），整体卡在 20 秒上限，与本次改动无关。v6 29 项、events 139 项、scripts 65 项、guidance 163 项通过；一致性检查、发版预检、密钥与个人信息扫描均通过。
- 未纳入本次发版：`console/`、`claude-code/`、`guidance/topic_catalog_worker.py` 的未提交改动与 benchmark 结果文件，属于其他任务。
- 已知限制：已打开的客户端需重启 EP MCP，才会用上 JEV 后台化和读取侧的修改；`search_scenario_summary` 在大数据量下偏慢，待优化。

### 2026-12-10：6.2.7 全部宿主接入情景纪要与读写根因修复

- 产品版本：`6.2.7`（[VERSION](../VERSION) 与 [release-manifest.json](../config/release-manifest.json)）。基线：`main`（`94e60ad`，`v6.2.6` 之后）。
- 本次更新：
  - Antigravity、WorkBuddy、Trae、豆包与豆包工作的会话都转换为统一格式并生成情景纪要；豆包消息同时写入 Bank。
  - 读取侧：MCP 按与后台相同的 6 个来源目录查找原文，修复非 Codex 会话分段下钻读不出正文的问题。
  - 写入侧：可读 Codex 压缩记录、压缩或归档视为搬迁、超长会话分片续跑与多线程调用、按内容大小分段、审查修补收敛、写入与复用共用同一清单规则、精简层预留待核行、搜索收录分段。
  - 守护进程：长任务独立通道，状态库连接用完即关。
- 本地验证：在只含本次文件的干净工作区中，host-adapter 全量 2253 项通过、16 项跳过（`test_governed_mcp_http.py` 需要 fastmcp，未安装）；v6 测试 28 项通过；一致性检查、发版预检、密钥与个人信息扫描均通过。对照测试（24 题、盲评）：纪要优先 0.68，仅召回 0.41；来龙去脉题 0.73 对 0.35，单个事实 0.58 对 0.53。
- 未纳入本次发版：`console/`、`guidance/topic_catalog_worker.py`、`claude-code/` 下的未提交改动与基准结果文件，属于其他任务；事件采集适配器位于本机运行目录，不在发布仓内。
- 已知限制：用户已打开的客户端需重启 EP MCP 才会加载读取修复；对照测试样本只取自已有纪要的会话。

### 2026-12-08：6.2.6 纪要改为逐轮记录（轮卡片）

- 产品版本：`6.2.6`（[VERSION](../VERSION) 与 [release-manifest.json](../config/release-manifest.json)）。基线：`main`（`5c30265`，`v6.2.5`）。
- 本次更新：
  - 情景纪要从"会话每变一次就整份重写、整份重审"改为逐轮记录：每轮对话写一张卡片、审一张卡片，按指纹存储，没变的轮次不再重做；阶段、未决事项和覆盖由程序判断；用户原话只按编号选取、由程序逐字还原；助手部分为 1～2 条标注"自述"的报告。拼好的纪要仍经过原有的草稿校验、分段校验与原文逐字节核对才发布。
  - 同一条工作线上的前序修复：审查意见传给重写、发布门槛分项命名、连续标点整句保留、宿主报错不算答复、最新报告完整渲染、状态规则版本化。覆盖补抽试点未达标，默认关闭。
- 本地验证：host-adapter 全量 2193 项通过（新增卡片测试 17 项）；在只含本次文件的干净工作区中，一致性检查、发版预检、密钥与个人信息扫描均通过。实测：30 个曾审查失败的会话中 28 个发布；旧流程已发布的 5 个会话用卡片重做，审查均通过（其中 1 个在报告改为 1～2 条后通过）。
- 已知限制：2 个会话仍未通过（1 个段标题审查偏严，1 个单轮信息量超出两条报告），暂不为个别会话调整规则，先观察。
- 一致性检查放行（经用户同意）：`host-adapter/test_scenario_state_v3.py` 仅地名去敏差异；`guidance/topic_catalog_worker.py` 为运行态中其他任务的未提交改动，不属于本次发版。

### 2026-12-06：6.2.5 摘要流水线恢复（桌面记录、任务租约、审稿反馈）

- 产品版本：`6.2.5`（[VERSION](../VERSION) 与 [release-manifest.json](../config/release-manifest.json)）。基线：`main`（`8e4441d`，`v6.2.4`）。
- 本次更新：
  - 桌面记录转换跳过携带 `tool_result` 的 `api-request-blob` 重放，不再把宿主文字（如 "Tool loaded."）当成用户发言；已核对本机 94 份桌面记录，真实用户原话都有独立记录，不丢内容。
  - 后台任务不再被租约搞丢：worker 增加 `--time-budget`（默认 240 秒），守护进程超时调为 840 秒，低于 900 秒租约。
  - 审稿被否时记录其点名的用户消息，允许一次有来源约束的重写且必须重新独立审稿通过；审稿方写错 episode 引用列表时按常规纠错轮次处理；未点名的否决仍然终止。边界不确定时按同一 episode 处理；显式 User-Agent；新增一次性重试授权工具 `context-retry-grant.py`；备份状态同时识别 `.cas-set.enc`；`release-parity.py` 增加语法检查；MCP 适配器默认路径可移植。
- 本地验证：host-adapter 全量 2131 项通过（另有 1 项依赖在线服务的目录测试在本机超时，改动前同样超时；`test_governed_mcp_http.py` 需要 fastmcp，系统 Python 未装）；转换器新增 3 项测试通过，另有 6 项旧测试在本次改动之前就已失败，与本次无关。重跑结果：积压的失败任务由 9 个降到 6 个，其余为长对话漏写，质量门槛未放宽。
- 已知限制：6 个长对话仍未通过独立审稿，保持失败，不降低门槛。
- GitHub 状态：已推送 `main`、`release/6.2.5`、Tag `v6.2.5`（提交 `2fd1b85`）至 `ccygod/evolving-profile` 与 `gtkj/evolving-profile`，并在双仓创建 `v6.2.5` Release；一致性检查通过（控制台 13 处与旧快照的差异已逐项登记并附证据）。

### 2026-12-03：6.2.4 Token 异常治理、三段式每日预算护栏与双模式降档

- 产品版本：`6.2.4`（[VERSION](../VERSION) 与 [release-manifest.json](../config/release-manifest.json)）。基线：`main`（`24240ac`，`v6.2.3`）。
- 本次更新：
  - 根治 4 类 Token 异常消耗：`consolidator.py` 将单条 `context-only` / 超批 `update` 自动降级为 `create` 不再整批 4 万～6 万 tokens 重试；`fact_extraction.py` 按真实对话正文长度打包 `source_message` 分块消除微块膨胀；`hook_bridge_desktop.py` 过滤 `<task-notification>` 噪音；`retention_queue.py` 增加 24 小时跨修订纯内容去重。
  - 新增三段式每日 Token 预算护栏（`daily_token_budget.py`、`GET /v1/default/daily-token-budget`、Worker `DeferOperation` 非失败延后、本地队列 `budget_paused` 及 Web Console 实时仪表盘与按日临时放行）。
  - 新增双模式降档策略（默认 `eco_same_model` 同模型省流模式，与 `local_4b` 本地 4B 零云端消耗兜底），并将 `consolidation_dedup` 常态下放本地 4B。
- 本地验证：API 归因测试 28 项通过；双降档模式与状态评估单元测试通过；Console 生产/standalone 构建与 4 端口健康检查（`12079`、`12088`、`12089`、`9999`）通过；提交 diff 去敏感扫描无硬编码本机路径或密钥。
- GitHub 状态：推送 `main`、`release/6.2.4`、Tag `v6.2.4` 至 `ccygod/evolving-profile` 与 `gtkj/evolving-profile`，并在双仓创建 `v6.2.4` Release。

### 2026-12-01：6.2.3 供应商工作台、跨会话隔离与冲突防回流

- 产品版本：`6.2.3`（[VERSION](../VERSION) 与 [release-manifest.json](../config/release-manifest.json)）。基线：`main`（`6.2.2` 之后至 `df33f4e`）。
- 本次更新：
  - Web Console「主供应商与备用供应商」中文化、卡片拖拽与一键优先级调整（设为主供应商 / 上移 / 下移）及换位防 Key 串号；连接测试升级为真实极简对话探测并透传上游错误；获取模型列表与测试支持跟随系统代理；保存配置自动同步 `.env` 并重启服务。
  - 新增作用域 `superseded_by` 与 tombstone 防回流（`supersession.py` + `scripts/migrate_6_2_3_supersession.sql`）、Controller 4 级冲突仲裁与回执压缩、`source_attribution.py` 确定性归因修复。
  - 修复 `ProjectStateStore.active_source` 跨会话污染（30 分钟 TTL）、MCP `read_source` 404 结构化降级与 `host_id` 采集、`v6/daemon.py` SQLite WAL + `busy_timeout` 及 `v6/ledger_bank_bridge.py` 的 `origin_agent` 字段。
- 本地验证：Console 生产与 standalone 构建通过；Controller 隔离与冲突仲裁测试通过；API 归因测试通过；提交 diff 去敏感扫描无硬编码本机路径或密钥。
- GitHub 状态：推送 `main`、`release/6.2.3`、Tag `v6.2.3` 至 `ccygod/evolving-profile` 与 `gtkj/evolving-profile`，并在双仓创建 `v6.2.3` Release。

### 2026-11-27：6.2.2 Prompt 列表提速与示例名

- 本次更新：链路页 Prompt 列表改为控制台本地列表优先（原先先等状态服务 3 秒超时再兜底），回执目录增量索引，状态服务 hook 回执投影按文件缓存；温请求 4.3 秒降到 0.5–0.7 秒。历史版本中的真实地名、机构名、人名全部替换为示例名，并重写 gtkj 与 ccygod 两个仓库的历史。
- GitHub 状态：在 gtkj 通过 PR 合并到 `main`，打 Tag `v6.2.2`，并同步到 ccygod；两个仓库的全部分支与 Tag 已改写。上游 94Hao94 仓库不在改写范围内。

### 2026-11-26：6.2.1 链路图同步

- 问题：历次发版只选择性同步部分文件。逐模块对比发现约 110 个文件代码不同、约 140 个文件只在本机，链路图只是其中被看到的一处。
- 本次更新：全部审查并同步（保留发行版脱敏写法与仓库独有修复）；修复迁移编号冲突（halfvec 改为 `f3a4b5c6d7e8`，并补 Worker 租约字段）、保留回执丢失恢复、宿主记录读取范围、Python 3.9 导入；新增 `scripts/release-parity.py` 发版对齐检查。
- 本地验证：见 CHANGELOG-6.2.md 6.2.1 节。
- GitHub 状态：推送 `main`、`release/6.2.0`、Tag `v6.2.1` 至 gtkj 与 ccygod；`v6.2.0` 不移动。

### 2026-11-24：6.2.0 存储治理与可靠性

- 产品版本：6.2.0（VERSION 与 config/release-manifest.json）。基线：`main` 上的 6.1.0 后续修复 `7be2093`。
- 本次更新：冷热分层、半精度向量迁移、时间关系上限、事件日志压缩归档、研究工作区过期修复、召回轨迹瘦身、存储基准；MCP 热更新与失败审计；偏好入口一致与 scope 约束；Console 星座图统一与加载更多。详见[6.2.0 说明](RELEASE-NOTES-6.2.0.md)。
- 本地验证：Host Adapter 1841、Guidance 141、v6 24、API 单元 68、Console 669 通过；TypeScript 与生产构建通过；API DB 集成测试 89 项未运行（无独立测试库）。
- GitHub 状态：推送 `main`、`release/6.2.0`、Tag `v6.2.0` 至 gtkj 与 ccygod；不创建 PR 与 GitHub Release。最终 SHA 以远端读回为准。

### 2026-10-31：5.1.4 AI 自动修复与队列闭环（本地准备）

- 产品版本：5.1.4，以根目录 VERSION 和 config/release-manifest.json 为准。
- 本地基线：release/5.1.3，朋友 fork 已有 5.1.3；个人 origin 尚未有 release/5.1.3。
- 本次更新：Repair API、心智模型 AI 修复、AI 报告态、来源信封扩容、情景 jobs 对账、无人工审核状态机。
- 本地验证：API repair/source attribution 22 项通过；Console operational overview 24 项通过；生产构建通过；本机 EP 回归检查通过。
- GitHub 状态：朋友 fork 已推送 release/5.1.4 与 v5.1.4，提交 f594aab；个人 origin 推送被 GitHub 403 拒绝，当前凭据 ccygod 没有 94Hao94 仓库写权限；已创建上游 PR [#8](https://github.com/94Hao94/evolving-profile/pull/8)，尚未合并或创建 GitHub Release。

# 发布记录

这里记录已核实的发布阶段，不代替各版本 CHANGELOG。状态变更时更新本页，保持 PR、Tag 和 GitHub Release 分开。

**本目录：5.1.4（在5.1.3基础上增加 AI 自动修复与队列闭环）。**以[VERSION](../VERSION)为产品版本权威，
新候选通道见发行清单；当前远端旧分支/下载包不代表它。新包验收见
[候选验收](CANDIDATE-ACCEPTANCE.md)，变化见[5.1.4说明](RELEASE-NOTES-5.1.4.md)和[5.1.3说明](RELEASE-NOTES-5.1.3.md)。
下文5.1.1及更早的PR/提交均为历史发布证据，不是本候选已发布的证明。

### 2026-10-24：5.1.3 Claude Desktop／Claude CLI 宿主接入

- 本地准备：完成；预检、包校验、秘密扫描、套件测试结果见[5.1.3说明](RELEASE-NOTES-5.1.3.md)的验证表。
- 分支：个人 fork `ccygod/evolving-profile-2.2` 的 `release/5.1.3`，基于 `release/5.1.2-rc.1`（后者的上游 PR #6 仍为 OPEN）。最终 head 以远端读回为准。
- 上游 PR：**未创建**。Tag：**未创建**。GitHub Release：**未发布**。旧 RC 标签不移动。
- 证据边界：一台 macOS 上的 Claude Desktop 3P 端到端运行；CLI 仅以模拟宿主标记经真实桥接脚本验证；Windows/Linux 未测；不含收益或召回率结论。

### 2026-10-18：5.1.2 RC1候选发布跟踪

- 本轮已获得个人预发布和上游贡献发布授权，发行分支为`release/5.1.2-rc.1`，
  标签定位`v5.1.2-rc.1`。具体已发生状态在后续核实记录中补记，不以计划当结果。
- 个人候选入口：[RC1发布页](https://github.com/ccygod/evolving-profile-2.2/releases/tag/v5.1.2-rc.1)。
- 上游使用新的候选贡献PR，不覆盖或合并旧PR5。候选包含PR5尚未合并的5.1.1修复，
  维护者可自行决定合入顺序；本轮不关闭旧PR或替上游合并主分支。
- 已有本地验收和本轮发行树复核分别记账；新宿主/Windows真实验收仍未完成。

候选构建前核实快照：源码提交`de3731b848ceff3c67bfc29f6c52f91b47bceaa8`已推送个人
`release/5.1.2-rc.1`；新的[上游PR #6](https://github.com/94Hao94/evolving-profile/pull/6)
已提交，OPEN、尚未合并。Tag与个人预发布会固定随后的发行文档提交；最终Tag对象、
资产及发布状态以[RC1发布页](https://github.com/ccygod/evolving-profile-2.2/releases/tag/v5.1.2-rc.1)
读回为准，不由本段构建快照推断上游已接受。旧PR5未关闭、未合并。

**上一条已记录补丁：5.1.1**。
维护分支沿用 `release/5.1.0`，不代表安装补丁仍为5.1.0。原 PR #4 已合并；
2026-10-18 的送达修复通过新的 [PR #5](https://github.com/94Hao94/evolving-profile/pull/5)
贡献，历史记录中的旧 PR 状态为当时快照，不覆盖当前核对结果。
旧 RC 标签/下载资产没有更新；要获取此补丁请使用当前发行分支或下方精确提交。

| 产品版本 | 已核实状态 | 证据 | 署名边界 |
| --- | --- | --- | --- |
| 3.0.0 | 发行包已在 fork 的 `release/3.0.0` 分支提交；向上游 `main` 的 PR #1 于 2026-09-24 合并。截至 2026-09-26，上游未列出 Tag 或 GitHub Release。 | [PR #1](https://github.com/94Hao94/evolving-profile/pull/1)，合并提交 `545c03c`；本地发行分支提交 `2186354` | NOTICE 署名 CCY；Git 历史另含 `apple` 和 `zouhao` 提交身份，不能仅凭邮箱确定公开贡献署名。 |
| 4.0.0 | 本地发行分支 `release/4.0.0` 已推送到 fork，已向上游提交 PR #2；尚未合并、打 Tag 或创建 GitHub Release。 | 本地提交 `9490f1b`；[PR #2](https://github.com/94Hao94/evolving-profile/pull/2)；预检通过；Host 295（含 2 个可选回滚测试跳过）、Controller 179、Guidance 73、Console 144、生产构建通过 | 继续沿用 NOTICE 的 CCY 发行署名；Git 提交身份仍不自动等于公开贡献署名。 |
| 5.0.0 | 发行分支已推送到 fork，并已向上游提交 PR #3；尚未合并、打 Tag 或创建 GitHub Release。 | 当前分支 `release/5.0.0`；发布提交 `461ce97`，最新文档/审计提交 `e7600f8`；[PR #3](https://github.com/94Hao94/evolving-profile/pull/3)；发布说明 [`RELEASE-NOTES-5.0.0.md`](RELEASE-NOTES-5.0.0.md)；链路配图 [`assets/flow-topology-5.0.jpg`](assets/flow-topology-5.0.jpg)及 README 视觉资产；门禁：636 Python passed、2 skipped、35 subtests，Console 146 passed，API 10 passed，构建和脱敏扫描通过 | 继续沿用 NOTICE 的 CCY 发行署名；Agent Process Memory、链路观测和 5.0 文档是本次 EP 贡献，不将 Hindsight 或其他上游项目写成 EP 代码贡献者。 |
| 5.1.0 | 2026-10-17 修复和产品文档已推送个人 `release/5.1.0`，现有上游 PR #4 已读回相同代码提交；PR 尚未合并。旧 `v5.1.0-rc.2` 仍是旧预发布产物，不包含本次分支更新；未创建新 Tag 或 Release。 | [个人发行分支](https://github.com/ccygod/evolving-profile-2.2/tree/release/5.1.0)；[代码提交 24f6be4](https://github.com/ccygod/evolving-profile-2.2/commit/24f6be4cabfee3b066893c427200c68eb0a33fd5)；[上游 PR #4](https://github.com/94Hao94/evolving-profile/pull/4)；[`CHANGELOG-5.1.md`](../CHANGELOG-5.1.md)；[`RELEASE-NOTES-5.1.0.md`](RELEASE-NOTES-5.1.0.md)；[`DEPENDENCY-RISKS.md`](DEPENDENCY-RISKS.md)。本次证据见下方日期记录。 | 沿用 NOTICE 的 CCY 发行署名；native review 区分非 HTTP 来源与未知模型身份。生产分类依赖审计 0；完整工作区 36 条，0 critical。不是全部依赖或全部历史语义的零风险认证。 |

### 2026-10-18：5.1.1 长会话送达回执修复

代码提交 [2b63ada](https://github.com/ccygod/evolving-profile-2.2/commit/2b63ada74867d49919b771a29a8d3ee3a0a0df3f)
及说明/构建标识提交 [9a175f7](https://github.com/ccygod/evolving-profile-2.2/commit/9a175f7)
已非强制推送个人 `release/5.1.0` 分支；新建
[上游 PR #5](https://github.com/94Hao94/evolving-profile/pull/5)，原 PR #4 已在
上游主分支合并提交 `218f45d` 中落地。PR #5 本次核对为 OPEN、尚未合并。
本页为后续发布证据补记，最终 head 以该分支及 PR 的实际读回为准。
产品仍为 **5.1.1**，构建标识为 `ep511-cross-date-host-delivery`；没有移动旧
RC 标签、创建 GitHub Release 或擅自合并主分支。

- 修复跨日期/归档长会话来源定位，核对授权范围与原生会话身份；使用有界
  尾部、流读取和选中轮次缓存，处理追加、部分来源与合法大行。缺失、歧义和
  超预算来源保持未知，不把候选数推断为接收数。
- Hook 已准备、真实返回和宿主接收分开统计；运行指导刷新偏好包进入对应节点。
  无证据的计划占位不冲掉已有接收小计；工具接收仍不证明最终回答采用。
- 本次发布前重新执行 Console：**94 文件 / 660 测试通过**、TypeScript、
  分发 Console 生产/standalone 构建、8 项发布预检测试，以及发行包结构与源码文本
  秘密/私人数据扫描。包内 **1741 个文件**在本地 Git 归档中逐项哈希一致。
  未变更 Python 后端逻辑，未冒用旧后端回归数字作为本次新测试。
- 前一修复验收已实际部署并点击旧 Prompt：中英文均确认一次指导调用返回5条、
  宿主收到5条；仅 Hook 准备的另一例保持未确认。原始截图和对话保留在私人审计目录，
  不上传公开。该观察不等于全部历史覆盖或回答收益基准。
- 保留手动校准的布局、记忆、配置、密钥、提炼队列和召回策略；Hindsight 来源声明
  与原许可保留。升级/回退及已知边界见 [补丁说明](RELEASE-NOTES-5.1.1.md)。

### 2026-10-17：5.1.1 部署与分宿主接入文档补丁

代码与文档提交 [5ee5043](https://github.com/ccygod/evolving-profile-2.2/commit/5ee50433070a482383fce1f86cbfcbe1ab400a40)
已推送个人发行分支；[上游 PR #4](https://github.com/94Hao94/evolving-profile/pull/4)
读回相同 SHA，OPEN、未合并。本页随后只追加核实记录，最终 head 以远端读回为准。
没有新 Tag/GitHub Release，没有移动旧 RC1/RC2，没有合并上游主分支。

中英文 README 入口、[完整部署](DEPLOYMENT-中文.md)、[分宿主配置](HOST-SETUP-中文.md)、
[Agent 安装提示词](AGENT-SETUP-中文.md)及[补丁说明](RELEASE-NOTES-5.1.1.md)已更新。
Codex、Claude Code CLI、桌面本地 Code、普通 Chat 分开；包含后台启动、配置归属、
网页建议、自动化边界、停止重启、备份与逐项验收。不把命令配方冒称已通过 Claude 原生全链路。

当次验证：Python **2146 passed、3 skipped、107 subtests**；Console **90文件/629项**；
TypeScript、干净 `npm ci` 和5.1.1生产/standalone构建通过。3项跳过为2个外部旧版回滚
集成和1个显式选择才执行的操作员本机状态审计；后者不能要求待发布源码擅自升级私人运行环境。
新隔离状态用例仍实际检查版本漂移，并证明不会改写旧状态。
文档34个Shell片段语法、6个JSON片段、102个本地链接检查通过；两个README各3个导航锚点、
30个本地目标经GitHub渲染检查无缺失。最小公开Controller配置在隔离状态实际启动并返回healthy，
stdio初始化列出34工具；0后台模型请求，不证明实际Provider连通或Claude宿主生命周期。
独立首次读者/代码审查的Important问题已修正，最终无Critical/Important未解决项。

这是公开发行包与文档补丁；未覆盖用户本机配置、密钥、Bank、Hook和运行服务。
安装器仍仅构建，Claude自动捕获、`.mcpb`包、云/SSH宿主及全部历史提炼没有因此新增认证。
此前[依赖风险](DEPENDENCY-RISKS.md)保持披露，不冒称全部风险清零。

下一次发布前先运行 `python3 scripts/release-preflight.py --json`，用当次 GitHub 读回修正仓库 URL、PR 状态和贡献者记录，不沿用旧快照。

### 2026-10-17：本地修复候选闭环，尚未外部发布

当前本地安装、回退与积压恢复记录见 [RELEASE-CLOSEOUT-5.1.md](RELEASE-CLOSEOUT-5.1.md)。
该记录与历史 RC 分开：本轮不推送、不移动 Tag、不创建新 Release、不合并上游。
只读回查时 [PR #4](https://github.com/94Hao94/evolving-profile/pull/4) 为 OPEN，
head `674c461641be0c019aae52088d3cddad77f90b6e`；不能据此声称当前本地工作已在远端。
此次代码/安装文档独立复核已通过；完整产品稳定性、全部历史语义质量与答案收益
不因候选测试通过而自动取得认证。下一次外部发布须再次读回实际提交与状态。

### 2026-10-17：随后授权的 RC 分支与贡献 PR 同步

这是上述“本地准备”之后单独获授权的外部同步，不改写此前的未发布记录。
代码提交 `24f6be4cabfee3b066893c427200c68eb0a33fd5` 已推送至个人发行分支，
GitHub PR #4 的 head 也已读回同一 SHA，状态 OPEN；后续本页的证据补记为文档提交。
旧 RC1/RC2 标签保持原提交，没有新建 Tag/Release，也没有合并上游 `main`。
需要本次更新的用户应选择发行分支或上述代码提交，而不是下载旧 RC2 资产。

本次独立审查覆盖新增变更及此前批准的冻结候选：一项旧版回滚测试的可选路径
检查缺陷经失败用例复现后修复，未实际执行历史回滚脚本。当前验证为：

- Python Host/Guidance/Controller/Status/发布脚本：**2142 passed、2 skipped、107 subtests**。
  两项跳过是未配置外部资产的历史 EP2.1 回滚集成，不算通过。
- Console：**90 文件、629 测试通过**；限定 API 回归 **56 通过**；TypeScript、
  SDK 与生产/standalone 构建通过。限定 API 测试不是全部外部集成认证。
- 正常 source-map、模板转义、选择器 AST 和真实 Typography 编译探针通过；
  生产分类审计 0、完整工作区 36 条（29 high、6 moderate、1 low、0 critical），
  四个残余 advisory 的范围与输入条件见风险文档，不隐去生成源码的已知问题。
- GitHub 实际下载的 **1719 个源码文件**与批准清单逐文件哈希一致，重新通过源码
  隐私扫描、结构预检和隔离的 stdio MCP `initialize` / `tools/list`：34 个工具，
  包含用户/智能体 Recall、Research、偏好、情景摘要和原文读取入口。
  该探针不调用模型，不证明宿主送达、回答采纳或全部历史提炼完成。
- 中英文 README 使用分别切换语言后的真实界面截图；去除私人 Prompt 侧栏，
  保留“送达未知”等实际状态。图像经过目视与原始像素一致性检查，非合成效果指标。

本地私人状态没有随发行包上传。分发默认路径、配置覆盖与合成测试数据已做可移植性
处理；私有服务磁盘代码核对不代表每个已运行 MCP 进程重新加载。当前记录是有边界
的 RC 贡献更新，不是所有宿主、平台、诊断语言或历史答案收益的稳定认证。

### 2026-10-18：5.1.1 指导工具参数防护与 Hindsight 来源声明

代码提交 `2b8149848cc090587abdb6b202de549f521257da` 已非强制推送个人
`release/5.1.0`，继续通过同一上游 PR #4 贡献；本页为后续证据补记，最终 head 以远端读回
为准。产品仍为 **5.1.1**，未移动旧 RC 标签、创建 Release 或合并上游主分支。

- 共享偏好入口在身份绑定前验证任务对象；刷新工具验证规范的单个失败事件和预算类型。
  错误结构返回 `-32602` 与可纠正的字段提示，不再抛出字符串 `.items` 异常。
  不猜测转换错误事件，不对无效参数递归补查，不把调用者任意字段名称反射进错误。
- 错误调用仍有独立失败 occurrence，但不伪造其 Prompt 绑定；同一 stdio 进程可接受
  后续正确重试。回归实际覆盖真假值的非对象参数、任务字段、事件结构、错误身份字段、
  未知字段不回显，以及拒绝前不触发身份查询。
- 本次 Guidance / Host Adapter / 核心 Recall Controller / 发布脚本回归
  **2068 passed、119 subtests passed、3 skipped**。跳过为两个未提供外部资产的历史
  EP2.1 回滚集成和一个需显式启用的操作员本机状态审计，不算通过。独立代码复核
  的 Important / Minor 问题均已闭合；生产检索阈值、记忆和密钥没有变动。
- 中英文 README 末尾明确“基于 Hindsight 开发”，并链接其原项目；NOTICE 同步
  说明上游基础与 EP 增量贡献。两份 README 经 GitHub Markdown 渲染，各 3 个锚点、
  32 个本地目标，无缺失。

运行文件更新与已有宿主连接重载是两个阶段：新启动的隔离 MCP 进程已实际通过
参数失败/重试验收，但不能因此声称所有正在运行的长连接均已重载。采用本补丁后
需重连已开启的 EP MCP，并核对实际入口构建回执；不需改 API Key 或重提炼历史。

### 2026-10-18：5.1.1 布局一致性与产品说明补丁

代码、文档与中英文真实截图提交为 `34404aed8fbe60c49f3e3301e9473fc172b32b31`，
已非强制推送至个人 `release/5.1.0` 分支；同一 head 随既有上游 PR #4 更新。
产品版本仍为 **5.1.1**，贡献分支名称不是产品版本号。本段证据补记为后续文档提交，
最终分支 head 应以 GitHub 实际读回为准。旧 RC 标签不移动，不新建 Release，不合并上游主分支。

- 将经实际 Chrome 校准的 39 个节点纳入统一画布坐标；布局保存为安装级共享配置，
  增加修订冲突检查与原子替换，保留上一个版本和浏览器旧草稿。不同语言的文字覆盖独立保存。
- 修复 SVG 字体重复缩放，以及本机地址规范化造成的真实保存 403。存储失败、损坏或
  并发冲突明确报错，不假装成功；遗留锁不按时间自动强删，需经确认的操作恢复。
- 当前补丁验证：Console **93 文件 / 642 测试通过**，TypeScript、公有分发与私人
  Console 的生产/standalone 构建通过；实际 Chrome 保存、全图/150%/200%、
  1280/768/390 像素宽度与中英文切换已检查。坐标采用独立数值比较，非只看缩略图。
  本次没有重新执行或冒用此前 Python/API 全量测试结果。
- README 用完整产品逻辑介绍而非版本更新列表；展开五维偏好、条件与例外、融合心智
  模型和用户/智能体记忆分类。新增中英文能力说明；分别切换语言后实拍链路截图，
  不含私人 Prompt 侧栏。截图来自同一历史回执，不是自然任务收益或召回率基准。
- 本地仅更新 Console 与布局设置；私人 API、Retain、Worker、模型密钥、记忆记录、
  历史提炼队列和云备份未随此补丁修改。布局一致性测试不构成所有未来故障零发生保证。

### 2026-10-13：5.1 后台写入热修复

本次仍为产品 5.1.0 的贡献分支热修复：结构化来源分块预算、持久失败隔离和后续
批次继续调度；迁移/回退与当次验证见 `RELEASE-NOTES-5.1.0.md`。个人发行分支及
上游 PR #4 使用同一修复提交。已有 `v5.1.0-rc.2` Tag/Release 不移动，不自动
合并朋友仓库的主分支；实际同步结果以当前 PR head 与远端分支 SHA 回读为准。

同日追加：精确原文选择器重试、完成回执绑定的隔离恢复、父子任务去重、当前 Bank
队列与主机调度状态分离，以及地图刷新显示修复。验证：1203 Python + 107 子测试、
229 项限定 API 测试、546 Console 测试、TypeScript/构建/脱敏检查，以及实际原操作
恢复和中英文/窄屏页面检查。该修复仍通过个人发行分支及 PR #4 同步；不改动 RC Tag，
不将 PR 更新冒称上游主分支已合并。
