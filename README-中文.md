# Evolving Profile（演进画像）

<div align="center">

[![Version](https://img.shields.io/badge/version-7.1.0-0ea5e9?style=flat-square)](VERSION)
[![License: MIT](https://img.shields.io/badge/license-MIT-22c55e?style=flat-square)](LICENSE)
[![PersonaMem-32K](https://img.shields.io/badge/PersonaMem--32K-94.6%25-10b981?style=flat-square)](benchmarks/README.md)
[![LongMemEval-S](https://img.shields.io/badge/LongMemEval--S-91.7%25-06b6d4?style=flat-square)](benchmarks/README.md)
[![100% 本地优先](https://img.shields.io/badge/100%25-本地优先-6366f1?style=flat-square)](#architecture)
[![MCP 热重载](https://img.shields.io/badge/MCP-零停机热重载-f59e0b?style=flat-square)](host-adapter)

### **告别只会存摘要的玩具记忆 — 给你的所有 AI，装上真正能打硬仗的本地大脑**

**94.6% PersonaMem-32K · 164ms 极速召回 · 7.5 万条生产压测 · 上传云端 0 字节**<br/>
*把 Agent 放进高强度工作流，普通摘要、向量库和越写越长的 `MEMORY.md` 立刻撞上四堵墙：**查不全、写不准、爆 Token、不长记性**。Evolving Profile 6.2 用**七套硬核组合拳**全面击穿，一次部署，打通 Claude Code、Claude Desktop、OpenAI Codex、Antigravity、Trae、WorkBuddy 与豆包协作。*

> **为什么重度 AI 开发者用一次就回不去：** PersonaMem-32K 严格盲测 **94.6% (35/37)**（4 项核心能力 **100% 满分**）· LongMemEval-S **91.7% (11/12)** · 中位召回仅 **164.5 ms** · **100% 原文溯源防幻觉（`read_source`）** · 经 **75,000+ 真实生产记忆**压测，HNSW 索引砍半（**-52.7%**），低价值噪音从 **18.3% 降至 0%**。([全部可复现脚本与原始战报 →](benchmarks/README.md))

[🌐 官方双语站](https://ccygod.github.io/evolving-profile/) · [📺 B站高清版](https://www.bilibili.com/video/BV1ya15z2EYG) · [▶ YouTube (EN)](https://youtu.be/f6iqlIRkDe0) · [English](README.md) · [快速开始](#ep-quick-start) · [七套组合拳](#five-dimensional-preferences) · [7.5 万条实测](#production-proven-at-75k-units)

<br/>

![Evolving Profile — 本地优先 AI 记忆、五维偏好与 Agent 经验控制面](docs/assets/ep-social-preview.png)

</div>

### 🎬 5 分钟官方发布片 — 中文版（点击直接在线播放，无需下载）

https://github.com/user-attachments/assets/57920547-6132-49bd-9d5d-4fc6e2414db6

<details>
<summary><b>🇺🇸 Official Launch Film — English Version (5 min · Plays Inline)</b> · 1080p 高清原片可在 <a href="https://github.com/ccygod/evolving-profile/releases/tag/v6.2.2">v6.2.2 Release</a> 下载</summary>

https://github.com/user-attachments/assets/4cf22d95-1d7a-4c70-b912-2e69eb123347

</details>

---

## 为什么需要 Evolving Profile？

市面上的跨 Agent 个人记忆系统大多只做三件事：把对话压缩成摘要、把关键词向量化丢进数据库，或者攒一个越写越长的 `MEMORY.md`。简单问答够用，但一进高强度工作流，立刻撞上**整个行业的四堵死墙**：

1. **查不全** — 问它“前三个月我给哪些客户开发过哪些项目，全给我梳理出来”，向量 Top-K 东漏一个、西拼一个。
2. **写不准、AI 味重** — 靠一句干巴巴的“用户喜欢简洁”，根本融合不了你的长期写作习惯，以及个人、公司、客户、本次项目之间的复杂关系。
3. **爆 Token** — 传统记忆只有“干瘪摘要”和“上万字原文”两档，跨几十轮历史对话要么漏细节、要么直接把上下文 Token 炸穿。
4. **不长记性** — Agent 折腾两小时才填平的坑，下次换个任务、换个工具又重蹈覆辙。

**Evolving Profile（EP 7.0）** 用**七套组合拳**全面击穿，100% 跑在你自己电脑上，上传云端 **0 字节**：

| EP 七套组合拳（6.2 起，7.0 全部沿用） | 取代传统做法 | 真实工作流收益 |
| :--- | :--- | :--- |
| **01. 总路由 + 多层轻量导航地图** | 把海量记忆盲塞上下文 | 先扫主题地图、偏好地图与任务状态 — **用最少的 Token，拿到最完整、最干净的记忆** |
| **02. 五维度条件偏好** | 扁平“用户喜欢简洁”标签 | 实时提炼**沟通/学习/分析/协作/交付**五大维度，每条带条件、**硬护栏**与**例外条款** |
| **03. 三层情景摘要** | 干瘪摘要 vs 上万字原文 | **紧凑 → 标准 → 完整**按需展开，关键一句才调 `read_source` 回读原文，彻底告别爆 Token |
| **04. 实体关系图谱 + 双时态事实** | 互相打架的扁平向量块 | 编织个人/公司/客户/项目关系网，叠加 `valid_from` / `superseded_by`，旧结论自动盖章作废 |
| **05. 分级检索引擎（`Recall` + `Research`）** | 单一向量 Top-K | 单点问题 **164 ms `Recall`** 秒回；跨时间多对象盘点自动升级 **`Research` + 全量分页查全** |
| **06. 独立 Agent 过程记忆平面** | 踩坑日志混进用户事实 | 独立沉淀失败特征、修复路径与**验证证据**；口头“修好了”没证据一律盖章待验证 |
| **07. 全链路可视化追踪图** | 记忆注入黑盒玄学 | 0.5 秒实时 **Prompt Journey** 链路图：走哪条路由、命中什么、滤掉什么、花多少 Token 一清二楚 |

---

<a id="whats-new-7-0"></a>

## 7.0 有什么新东西

6.2 解决了"存得全、取得出"；7.0 要回答三个以前答不了的问题：送出去的记忆有没有让结果变好？一次改动是真改进还是评测噪声？库里的东西什么时候该退出？
这一版没有再加新功能的数量，而是先建尺子，再用尺子改读写路径。

- **自建评测与统计准入**：一条命令对你自己的题库跑真实读路径，带朴素基线，按开发集、留出集、库外题、锚点、陷阱题分开报分；一次全量 0 模型 token。
  "真改进"要满足配对统计条件（至少 6 题修好 0 题改坏，或 8 题修好至多 1 题改坏），不以平均分高几个点为标准。见[评测说明](docs/EVALUATION-中文.md)。
- **读路径"标注不拒绝"**：低相关候选不再被整批拒绝，保留并逐条标注置信度、来源等级、时间与降级原因，取舍交给模型。
  作者本机单用户、自建题库上的实测（不可外推，不公布绝对分数）：开发集、留出集、锚点三组的出处命中率都从四成上下提高到约四分之三；"检索发现候选却一条不返回"降为 0；
  代价是返回体积中位数约为原来的 6 倍；第二轮（紧凑行、低置信候选缩短预览）把它压到首版的约六成，仍高于 12000 字符的目标。
- **写路径有生命周期**：取代链（`include_superseded`、`as_of`）、来源权威、重导入保护、归并只追加、心智模型分页。
  本机的完全重复记忆被打上取代标记，无物理删除，可按批回退；首版批次后来整批回退，按新规则（成组键含标签、记录最近一次重申时间）重做。
- **检索**：中文全文、数值通道、融合修正、精确扫描、稳定排序，均带开关（仓库默认关，作者本机环境已打开）。打开后同一题库的出处命中在开发集、留出集、锚点上都有所上升。第二轮检索（别名挖掘、查询改写、嵌入模型校验、充分性与跨层信号）**默认关**，效果没有测过。
- **偏好、知识库、纪要、过程记忆、效用与飞轮**：治理层与影子功能，多数默认关；所有"替模型做判断"的机制登记在
  [机制登记表](config/mechanism-registry.json)里，写明补的是哪个模型短板、怎么关、何时复验。
- **工具收敛**：四个入口（`ep_find`、`ep_read`、`ep_status`、`ep_write`）、决定查哪几类记忆的内部路由器、本机命令行 `ep` 与兼容层随本版带上，**默认关闭**：对外工具清单默认仍是 `legacy`（原有工具名与参数不变），要显式把暴露方式设为 `both` 或 `facade` 才会改变。`facade` 模式下，受管宿主的工具清单加说明书由 14,466 降到 1,804 token（分词器实测；第二轮把全部写类工具并入 `ep_write`）。作者本机题库上，经 `ep_find` 的命中与旧工具直调逐题一致，返回体积约为直调的四分之三，P90 延迟略高（在直调的 1.5 倍以内）。宿主切换、以及仍写着旧工具名的全局说明文件，本版没有做。
- **宿主与发版工具**：机器可读的宿主能力矩阵、宿主与模型归因请求头、Claude 桥接的压缩后信号、逐宿主探针、配置契约与迁移脚本；`release-check`、回滚计划生成、注入链路探针、7.0 新状态的备份覆盖、保留策略、可复现的公开基准跑法（目前没有公开基准分数）。

**证据边界**：以上数字全部来自作者本机单用户环境和自建题库，没有第三方复现；命中率衡量的是"期望出处是否出现在返回里"，不是"模型答对"；
留出集与锚点样本量小，区间很宽。效用闭环目前没有足够样本，不能证明记忆让结果变好或变坏。完整说明、迁移注意与各开关默认值见
**[CHANGELOG-7.1.md](CHANGELOG-7.1.md)**（最新）、[CHANGELOG-7.0.md](CHANGELOG-7.0.md)、[7.0 架构](docs/ARCHITECTURE-v7-中文.md)与[配置参考](docs/CONFIG-REFERENCE-中文.md)。

> 关于上文的"164 ms 极速召回"：那是 PersonaMem-32K 评测环境里的检索调用耗时。在作者本机的真实读路径（含 MCP 适配与结果整理）上，
> 7.0 开启标注后端到端延迟 p50 比之前高约三分之一，两个数字口径不同，不要互相替代。

---

<a id="five-dimensional-preferences"></a>

## 6 大核心硬核亮点

### 1. 五维条件偏好引擎（不是扁平的“用户喜欢什么”清单）
人的偏好从来不是一刀切的——你听科普原理、改代码、写正式汇报时要的风格完全不同。EP 从跨会话纠错与验收反馈中自动提炼 **5 大结构化维度**：

1. **沟通与呈现** — 表达结构、详略节奏、格式与证据呈现习惯
2. **学习与理解** — 概念解释粒度、因果拆解方式、类比与纠偏方式
3. **分析与决策** — 结论先行、推荐度排序、现实边界与反例摊平
4. **执行与协作** — 任务前锁边界、工具与技能路由、复盘闭环纪律
5. **质量与交付** — 排版规范、测试验收门槛、文档复核标准

每条偏好都带有明确的 **`适用条件`**、**`例外条款`**、**`作用域`**（`global` / `project_scoped` / `task_local`）和 **`强制级别`**（`hard_guardrail` 硬护栏 / `default_policy` 默认策略 / `soft_style` 柔性风格），并由 SQLite 触发器保证**生效版本不可篡改**。

### 2. 三大独立记忆平面 + 双时态实体状态
EP 严格区分不同责任的数据，绝不把助手瞎猜的结论混成既定事实：
- **用户事实与双时态实体状态（User Memory + `entity_state`）**：区分不可变历史事实与可变状态（带 `valid_from` / `valid_to` / `superseded_by`），项目状态更新不再和旧事实打架。
- **五维个人偏好平面（5D Preferences）**：每轮按场景动态投影，只注入命中的护栏与候选，不塞满上下文。
- **可复用 Agent 经验平面（Agent Experience）**：独立沉淀 Agent 试过什么、为什么失败、怎么修好、有没有验证通过，避免下次踩同一个坑。

检索采用 **「先导航、按需回读」** 策略：轻量目录先行定位，关键结论才调 `read_source` 回读原文，既大幅省 Token，又杜绝“无中生有”。

### 3. 一套本地大脑，打通 6+ 主流 AI 宿主
同一个本地 Bank 可同时被 **Codex**、**Claude Code CLI**、**Claude Desktop（Cowork/本地会话）**、**Antigravity**、**Trae**、**WorkBuddy**、**豆包** 和 **豆包协作（Doubao Work）** 读写（同时兼容 **Hermes** 及任意标准 MCP 客户端）。6.2.7 起，这些宿主的会话都能生成逐轮情景纪要，不再只限 Codex 和 Claude。自适应桥接器自动标记 `origin_agent`，自动过滤工具大段输出与思维链噪音，只沉淀真正有价值的人机信号。

### 4. 7.5 万条真实生产库压测数据（`v6.2` 存储与检索治理）
<a id="production-proven-at-75k-units"></a>
在一台 macOS 生产环境、**约 75,000 条记忆单元** 的真实个人 Bank 上，使用内置可复现基准工具（`v6/storage_bench.py`，同一批冻结问题与已知项升级前后对比）实测结果：

| 实测指标 | `6.2` 之前 | `6.2` 之后 | 实际收益 |
| :--- | :---: | :---: | :--- |
| **`memory_units` 主表体积** | 885 MB | **525 MB** | **缩减 40.7%**（`halfvec` + 热温分级） |
| **HNSW 向量索引体积** | 146 MB | **69 MB** | **缩减 52.7%**（pgvector 0.8 `halfvec_cosine_ops`） |
| **Top-10 重复记忆占比** | 9.7% | **0.3%** | **降噪 96.9%**（含数字+时间防误合并保护） |
| **Top-10 低价值噪音占比** | 18.3% | **0%** | **向量召回彻底清零未证实杂讯** |
| **召回延迟（p50 / p95）** | 0.221s / 0.354s | **0.168s / 0.286s** | **更小索引，更快响应** |
| **已知项命中率 Hit@10** | 84 / 100 | **87 / 100** | **索引减半，精度反升** |
| **`ep_events.events` 日志** | 440 MB | **204 MB** | **237 MB 旧工具日志 zstd 归档为 16.5 MB（100% 可逆）** |
| **单次召回 Trace 写入** | 4.89 MB | **0.91 MB** | **磁盘 I/O 降低 81.4%** |

> *你可以在自己的 Bank 上直接运行 `python -m v6.storage_bench` 复现前后对比。完整细节见 [CHANGELOG-6.2.md](CHANGELOG-6.2.md)。仓库内置可复现的 **PersonaMem-32K** 与 **LongMemEval-S** 隔离评测套件（`ep_sota` 便宜模型后台入库 + 多面召回 + 时间序 `read_source` 原文回读 + 旗舰宿主前台推理）：**PersonaMem-32K 37 题严格盲测达 `94.6% (35/37)`**（偏好演化 9/9、新点子防重复 6/6、偏好推荐 5/5、新场景泛化 4/4 四项全 **100%**，p50 仅 **164.5 ms**）；**LongMemEval-S 达 `91.7% (11/12)`**（5/6 题型全 **100%**，p50 仅 **102.5 ms**，原文溯源 **100%**），完整脚本与原始 JSON 见 [benchmarks/](benchmarks/README.md)。*

![Evolving Profile 6.2.2 — 75K 生产存储治理与 PersonaMem-32K 实测战报](docs/assets/ep-benchmarks-summary-zh.png)

### 5. 全新双主题 Web 控制台：记忆/偏好星座图 + 0.5 秒 Prompt Journey 全链路透视
- **独立双主题工作台**：暖白亚光（Warm Alabaster）亮色与深曜石（Deep Obsidian）暗色双主题，三平面分组可折叠侧边栏（`记忆平面` · `检索与来源` · `可观测与治理`）、药丸分段子标签与点阵记忆星座图画布。
- **数据驱动的“Prompt Journey”链路图**：基于真实运行回执绘制每一轮提问在主脊线与用户记忆/Agent 记忆/外部 RAG 并行泳道上的完整路径与节点计数（热加载仅 **0.5–0.7 秒**）。
- **统一视觉语言的星座图**：直观查看事实、经历、实体、`hard_guardrail` 强护栏偏好以及自动降权/温层节点，点击即可一路溯源到原始来源。

| 亮色模式（Warm Alabaster） | 暗色模式（Deep Obsidian） |
| :---: | :---: |
| ![Evolving Profile 6.2 Web 控制台 — 亮色模式](docs/assets/ep-console-light.png) | ![Evolving Profile 6.2 Web 控制台 — 暗色模式](docs/assets/ep-console-dark.png) |

### 6. 零停机本地内核与跨平台体验
- **MCP 零停机热重载**：stdio MCP 服务端在源码更新后原地 `exec` 自重载，不断开 Claude/Codex 长连接（`EP_MCP_LIVE_RELOAD=0` 可关闭），自带 Schema 漂移审计（`mcp-schema-drift.jsonl`）与失败审计。
- **统一本地模型路由网关（`:12095`）**：OpenAI 兼容本地网关，按 `default / context / retain / consolidation / reflect / guidance` 6 类场景独立配置主备切换与熔断器。
- **纯 Python 零 Shell 调度器（`:12096`）**：13 个后台任务 + 文件变化即时唤醒，原生支持 macOS / Windows / Linux。
- **Postgres 18 / pgvector 0.8 硬件自适应调优器**（`v6/pg_autotune.py`）：按本机内存与 CPU 自动计算安全参数，并自动开启 `hnsw.iterative_scan = 'relaxed_order'`。

---

<a id="architecture"></a>

## 系统架构

```mermaid
flowchart LR
    subgraph Hosts["多 AI 宿主（共享同一本地大脑）"]
        H1["Claude Code / Desktop"]
        H2["OpenAI Codex"]
        H3["Antigravity / Trae / MCP"]
    end

    subgraph ControlPlane["Evolving Profile 7.0 控制面 (127.0.0.1)"]
        MCP["热重载 MCP 与 Hook 桥接<br/>Prompt 绑定 · Schema/失败审计"]
        CTRL["QueryController (:12079)<br/>先导航后回读 · 预算控制 · 原文溯源"]
        PREF["五维偏好引擎 (SQLite)<br/>条件/例外 · 硬护栏 · 不可变修订"]
        ROUTER["本地模型路由 (:12095)<br/>6 场景独立路由 · 熔断与主备切换"]
        DAEMON["纯 Python 调度器 (:12096)<br/>13 后台任务 · 热温分级 · 日志归档"]
    end

    subgraph Storage["EP 存储引擎 (PostgreSQL 18 + pgvector 0.8 halfvec)"]
        API["Memory API (:8888)<br/>Retain · Recall · Reflect"]
        DB["PostgreSQL + halfvec HNSW<br/>用户事实 · 双时态状态 · Agent 经验 · 温层归档"]
    end

    UI["Web 控制台 (:9999)<br/>记忆/偏好星座图 · Prompt Journey · 配置管理"]

    Hosts <--> MCP
    MCP <--> CTRL
    CTRL <--> PREF
    CTRL <--> API
    DAEMON --> API
    DAEMON --> DB
    API <--> ROUTER
    API <--> DB
    UI <--> API
    UI <--> CTRL
```

---

<a id="ep-quick-start"></a>

## 快速开始

### 环境要求
- **Python 3.11+**、[`uv`](https://docs.astral.sh/uv/)、**Node.js 20.9+**、`npm`、`git`
- **PostgreSQL + pgvector**（推荐 pgvector 0.8+ 以启用 `halfvec` 与迭代 HNSW 扫描）
- 你自己的对话模型与向量（Embedding）模型 API 配置（无云端绑定）

### 1. 克隆并一键安装（macOS / Linux / Windows PowerShell）

```bash
git clone https://github.com/ccygod/evolving-profile.git
cd evolving-profile
uv run --python 3.11 scripts/install.py --mode local
```

**Windows PowerShell**（无需 WSL，自动注册静默开机自启）：
```powershell
.\scripts\install.ps1
```

> 传入 `--no-autostart` / `-NoAutostart` 可仅构建不注册开机自启；`--dry-run` 可零写入预览安装步骤。

### 2. 配置 `.env`
参考 [api/README.md](api/README.md) 填写生成的 `.env` 中的数据库和模型配置。确保 API、Controller 与宿主配置使用同一个 Bank ID。

### 3. 启动 API 与 Web 控制台

```bash
# 终端 1 — Memory API
uv run --project api --env-file .env evolving-profile-api --host 127.0.0.1 --port 8888 --workers 1

# 终端 2 — Web 控制台
node --env-file=.env console/bin/cli.js --hostname 127.0.0.1 --port 9999 --api-url http://127.0.0.1:8888
```

打开 **`http://127.0.0.1:9999`** 创建你的 Bank 并体验控制台。完整的 Controller、Hook、后台调度与宿主接入步骤，请看 **[完整部署指南](docs/DEPLOYMENT-中文.md)** 与 **[宿主配置指南](docs/HOST-SETUP-中文.md)**。

<a id="ep-agent-setup"></a>

<details>
<summary><strong>让你的 AI 助手帮你自动配好（按宿主复制一句话指令）</strong></summary>

| AI 宿主 | 一句话安装指令 |
| :--- | :--- |
| **Codex 桌面端 / CLI** | 使用我提供的 EP 仓库，先读 `docs/DEPLOYMENT-中文.md` 和 `docs/AGENT-USAGE-中文.md`，启动后端与控制台，为我注册一次 EP 并验收真实读取与自动捕获。 |
| **Claude Code CLI** | 按 `docs/DEPLOYMENT-中文.md` 和 `docs/host-integrations/CLAUDE-DESKTOP-CLI-中文.md` 启动本地后端和控制台，用 `claude mcp add` 注册 stdio MCP 并验收真实读取。 |
| **Claude Desktop** | 按 `docs/HOST-SETUP-中文.md` 将当前会话接入我本机已运行的 EP 服务并验证读取工具。 |
| **Antigravity / Hermes / 其他 MCP** | 阅读 `docs/AGENT-SETUP-中文.md` 和 `docs/AGENT-USAGE-中文.md`，注册受控 stdio MCP 服务并执行一次 `user_recall` / `user_preference` 真实读取验收。 |

完整宿主指令清单：**[docs/AGENT-SETUP-中文.md](docs/AGENT-SETUP-中文.md)** · 日常使用规范：**[docs/AGENT-USAGE-中文.md](docs/AGENT-USAGE-中文.md)**。

</details>

---

## 适用边界与隐私说明（坦诚说明）

- **单用户、本地优先设计**：所有服务默认仅监听 `127.0.0.1`，面向个人在自有设备上使用，不建议未经鉴权直接暴露到公网或多人共享机器。
- **证据分层原则**：记忆候选、情景摘要与过程模式均属于“待核实线索”，不自动等同于外部事实；涉及精确名称、金额或契约时以 `read_source` 原文回读为准。
- **完整演练与工程细节**：原版详尽说明已完整保留在 **[中文技术详版](docs/DEEP-DIVE-中文.md)**、[发布台账](docs/RELEASE-LEDGER.md)、[更新日志 (6.2 / 6.1 / 6.0)](CHANGELOG-6.2.md) 与 [v6 架构说明](docs/ARCHITECTURE-v6.md)。

---

## 文档导航

- **安装与接入**：[完整部署指南](docs/DEPLOYMENT-中文.md) · [宿主配置指南](docs/HOST-SETUP-中文.md) · [Claude Desktop & CLI 专项](docs/host-integrations/CLAUDE-DESKTOP-CLI-中文.md) · [本地安装与回滚](docs/LOCAL-SETUP.md)
- **智能体协同**：[Agent 一键配置指令](docs/AGENT-SETUP-中文.md) · [Agent 日常操作规范](docs/AGENT-USAGE-中文.md) · [记忆能力说明](docs/MEMORY-CAPABILITIES-中文.md)
- **工程与演进**：[CHANGELOG 7.1](CHANGELOG-7.1.md) · [CHANGELOG 7.0](CHANGELOG-7.0.md) · [v7 架构文档](docs/ARCHITECTURE-v7-中文.md) · [配置参考](docs/CONFIG-REFERENCE-中文.md) · [评测说明](docs/EVALUATION-中文.md) · [v6 架构文档](docs/ARCHITECTURE-v6.md) · [CHANGELOG 6.2](CHANGELOG-6.2.md) · [CHANGELOG 6.1](CHANGELOG-6.1.md) · [CHANGELOG 6.0](CHANGELOG-6.0.md) · [中文技术详版](docs/DEEP-DIVE-中文.md)
- **开源治理**：[贡献指南](CONTRIBUTING.md) · [安全策略](SECURITY.md) · [归属与致谢](NOTICE.md) · [MIT 协议](LICENSE)

---

## 开源协议与致谢

本项目基于 [MIT 协议](LICENSE) 开源。早期存储原型参考了 MIT 协议上游开源实现，完整版权声明与第三方致谢见 [NOTICE.md](NOTICE.md)。

<div align="center">
如果 Evolving Profile 帮你彻底告别了向 AI 反复重复背景的痛苦，欢迎点一颗 ⭐ Star 支持！
</div>
