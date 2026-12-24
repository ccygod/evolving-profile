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
| `MENTAL_MODEL_ENTRIES` | 关 | 心智模型条目化与分页（单页 ≤ 1 万字符），刷新只给模型相关章节全文。前提：先跑一次 `api/tools/mental_model_paginate.py`（先 dry-run；`--apply --backup 文件 --expect-db …` 重写结构，`--restore 文件` 撤销） | 心智模型整篇刷新，文档字节与 6.2 相同；超长文档仍会刷新失败 |
| `RECALL_CJK_BM25` | 关 | 关键词臂改查中文二元组列（英文仍按词），排序用长度归一化 `ts_rank` | 关键词臂对中文整句几乎不命中（6.2 行为） |
| `NATIVE_CJK_BANKS` | 空（= 全部库） | 启用中文列的库名单，逗号分隔；这是 6.2 时配置过、此前没有代码读取的变量，7.0 起生效 | 名单外的库不走中文列 |
| `RECALL_CJK_BM25_COLUMN` | `search_vector_cjk_v1` | 中文列名（只允许小写字母、数字、下划线）；列不存在时告警并回落到 `search_vector` | — |
| `RECALL_VALUE_CHANNEL` | 关 | 数值通道：金额、日期、版本、百分比、编号精确匹配，作为第五路进融合 | 没有数值臂 |
| `RECALL_VALUE_CHANNEL_LIMIT` | 200 | 数值臂每类事实的候选上限 | — |
| `RECALL_SEMANTIC_EXACT` | 关 | 语义臂用精确扫描代替近似索引 | 用近似索引，最差情况有漏召；规模大时更省时间 |
| `RECALL_STABLE_ORDERING` | **开** | 分数相等时按 id 打破并列（SQL、Python 排序、融合、图臂预算截断） | 并列项次序可能随运行变化，同一查询两次结果可能不同 |
| `RECALL_FUSION_WEIGHTS` | 空（= 原 RRF） | 按臂加权的融合，如 `graph:0.5,value:1`；臂名限 `semantic,bm25,graph,temporal,value`（第二、三路语义另有 `semantic_v2`、`semantic_v3`）；写错的项被忽略并告警，权重 0 表示丢弃该臂的票。开了 `RECALL_DENSE_V2` 时建议从 `graph:0.5` 改成 `graph:0.5,semantic:0.6,semantic_v2:0.6`：两路语义高度相关，不降权的话两路都认可的记录拿到两张整票，会把只靠关键词命中的记录挤出最终截断 | 恢复等权 RRF |
| `RECALL_COVERAGE_REPORT` | 关 | 召回响应里附 `coverage`：范围总数、各臂候选数、饱和臂、各截断点、是否穷尽 | 响应不带覆盖信息 |
| `RECALL_ALIAS_EXPANSION` | 关 | 查询时别名展开：查询里提到的实体名或别名，把它的其他名称并入关键词臂与数值臂（`RECALL_ALIAS_MAX_TERMS`，默认 12，限制并入的词数）。作者本机题库离线对比净效果为负，没有测过就不要开 | 不做别名展开 |
| `RECALL_QUERY_REWRITE` | 关 | 首轮检索偏弱时（语义臂最高分低于 `RECALL_QUERY_REWRITE_MIN_TOP_SCORE` 0.89，或语义臂与关键词臂的共同候选少于 `RECALL_QUERY_REWRITE_MIN_AGREEMENT` 1 条，或候选总数少于 `RECALL_QUERY_REWRITE_MIN_CANDIDATES` 5 条）让模型给 `RECALL_QUERY_REWRITE_VARIANTS`（3）个改写并合并；`RECALL_QUERY_REWRITE_TIMEOUT` 8 秒，`RECALL_QUERY_REWRITE_DAILY_CALLS` 每进程每天 300 次；任何失败都只是没有变体 | 不改写，不调模型 |
| `RECALL_POOL_FOLLOWS_BUDGET` | 关 | 重排器为透传型时，候选池跟随调用方的 token 预算，不用固定的配置值 | 候选池大小固定 |
| `RECALL_QUERY_REWRITE_EXPECTED_SECONDS`、`RECALL_QUERY_REWRITE_TIME_BUDGET` | 5、20 | 改写的时限保护。请求可带 `time_budget_seconds`（0–600）；没带就用 `RECALL_QUERY_REWRITE_TIME_BUDGET` 秒（`0` 不设上限）。已用时间加 `RECALL_QUERY_REWRITE_EXPECTED_SECONDS`（一次触发改写实测多出的耗时）超出预算就不改写，回包标 `skipped_reason: over_time_budget` | 没有时限保护 |
| 请求字段 `allow_query_rewrite` | `false` | **全局开关 `RECALL_QUERY_REWRITE` 开、请求带 `allow_query_rewrite=true`、时限允许，三者同时满足才改写。** 主动检索（`user_recall`、`user_research`、`ep_find`，经 `host-adapter/evidence_workspace.py`）选入并带 `time_budget_seconds=30`；钩子侧注入召回不带这个字段，全局开关开着也零触发、延迟不变。回包 `signals.query_rewrite` 标 `triggered`，没触发时有 `skipped_reason`（`not_opted_in`、`not_low_confidence`、`over_daily_cap`、`timeout`、`over_time_budget`、`empty`、`error`、`retrieval_error`、`not_applicable`）；全局开关关着时没有这个键。客户端环境变量 `EP_RECALL_ALLOW_QUERY_REWRITE=0` 让宿主适配器不再选入（评测运行器 `memory-eval.py` 用 `--query-rewrite on|off` 做成对对比） | 没有人选入 |
| `RECALL_DENSE_V2` | 关 | 第二路语义检索（EP 7.1.1）：EmbeddingGemma-300M 向量，用 llama.cpp 在本机计算（完全离线），与 E5 臂并排检索。E5 仍是 `semantic` 臂，所有相似度阈值（去重、图种子、改写触发、时间入口）不变；新路分数写进 `similarity_v2`，只以 `semantic_v2` 的名字在 RRF 融合里按名次投票。两个向量模型前 10 名几乎不重合（共有不到 2 条）时，查询改写也会触发（原因记为 `dense_disagree`）。开启后 API 进程内有一个后台循环，把热层记忆补编码进副表 `memory_unit_dense_v2`（由迁移 `c9e3f5a7b2d4` 建立；`f5b8c1d3e6a7` 起向量改为半精度、存在行内、每次精确扫描，不再建向量索引），文本变了的记录会重新编码。需要 API 环境装有 `llama-cpp-python`，并备好下面的模型文件。黄金集影子对比：dev 组 180 道题目标进语义前 300 的，E5 165 道、Gemma 175 道；anchor+holdout 组 MRR 0.515→0.620；按线上融合重放，加这一路后融合前 10 命中从 134 升到 144 | 这一路不运行，副表被忽略 |
| `RECALL_DENSE_V2_MODEL_PATH` | `~/.evolving-profile/models/embeddinggemma-300M-Q8_0.gguf` | 第二路语义的 GGUF 模型文件（每个进程加载一次，约 330 MB）。每条向量都记下模型文件名，换成别的模型后同步循环会把所有行重新编码 | — |
| `RECALL_DENSE_V2_SYNC_SECONDS` | 300 | 副表同步的间隔秒数；某一轮失败只会推迟到下一轮 | — |
| `RECALL_DENSE_V3` | 关 | 第三路语义检索（EP 7.1.1）：Qwen3-Embedding-0.6B 向量（1024 维、取最后一个 token、本机 llama.cpp），副表 `memory_unit_dense_v3`，分数写入 `similarity_v3`。规则同第二路，由同一个同步循环按同一间隔（`RECALL_DENSE_V2_SYNC_SECONDS`）补编码。打开时在 `RECALL_FUSION_WEIGHTS` 里加 `semantic_v3:0.6` | — |
| `RECALL_DENSE_V3_MODEL_PATH` | `~/.evolving-profile/models/Qwen3-Embedding-0.6B-Q8_0.gguf` | 第三路语义的 GGUF 模型文件（约 640 MB，每个进程加载一次） | — |
| `RECALL_DENSE_EXTRA_LIMIT` | 300 | 第二、三路语义每类最多取多少条，不随召回预算变；取得太多会让 PostgreSQL 把全部向量读一遍 | `0`：跟随召回预算 |
| `RECALL_DENSE_IDLE_UNLOAD_MINUTES` | `0` | 第二、三路的模型闲置多少分钟后释放；下次查询重新加载（每个 0.2–0.5 秒） | `0`：一直留在内存 |
| `RECALL_DENSE_SLIM` | `true` | 创建 llama.cpp 上下文时不预留只有生成文本才用的缓冲（少占几百 MB，向量逐位相同） | `false`：用普通的 `llama_cpp.Llama` |
| `ENCODER_URL` | — | 只给 worker 用：API 的地址。设置后本进程的向量全部请 API 代算（`POST /internal/encode`），worker 不加载任何模型。API 停着时 worker 先等，等不到就推迟任务。API 自己不能设 | 不设：本进程加载模型 |
| `ENCODER_WAIT_SECONDS` | `120` | worker 等 API 多久后推迟任务 | — |
| `EMBEDDINGS_ONNX_SENTENCEPIECE` | `true` | 模型目录里有 `sentencepiece.bpe.model` 时，E5 用 sentencepiece 分词（比 `tokenizers` 少占约 250 MB） | `false`：用 `tokenizers` |
| `RECALL_HEAD_RERANK` | `false` | 面向用户的检索里，用本地交叉编码器只重排融合结果的前几名（默认参数下 M4 每个请求约 0.4 秒）。只在 `RERANKER_PROVIDER=rrf` 时生效；出错时保留融合顺序。耗时按每个检索请求计，多个请求在同一个模型上排队：宿主把一个问题拆成 4 个子查询时约多 1.5 秒。dev 组实测：重排前 10 条答对数持平 279/301，MRR 0.465 → 0.481；重排前 30 条时延迟中位数 3.3 秒 → 8.6 秒并出现 40 秒超时 | — |
| `RECALL_HEAD_RERANK_MODEL_PATH` | `~/.evolving-profile/models/bge-reranker-v2-m3` | 头部重排用的本地模型目录（sentence-transformers CrossEncoder，约 2.1 GB） | — |
| `RECALL_HEAD_RERANK_GGUF` | — | 同一个重排模型的 GGUF 文件；设置后由 llama.cpp 运行，不再加载 torch。模型目录仍要保留，用里面的 `sentencepiece.bpe.model` | 不设：用 torch |
| `RECALL_HEAD_RERANK_TOP_N` | `10` | 重排融合结果的前多少条，其余保持原顺序 | — |
| `RECALL_HEAD_RERANK_MAX_LENGTH` | `256` | 每对“问题 + 记忆”的 token 上限 | — |
| `RECALL_HEAD_RERANK_MODE` | `fuse` | `fuse` 把重排名次与融合名次再融合一次（变差的题更少）；`replace` 只用重排器的顺序 | — |
| `RECALL_HEAD_RERANK_TIMEOUT_MS` | `1500` | 头部重排整步的时间上限；超时，或模型被别的检索占用这么久，就保持融合后的原顺序（12-21 机器繁忙时单次重排曾到 26 秒） | — |
| `RECALL_HEAD_RERANK_FP16` | `true` | 在 GPU 上以半精度加载头部重排模型（CPU 上不生效）。12-21 实测排序与全精度一致，快约 20%，内存更小。 |。首次使用时在 `~/.evolving-profile/cache/reranker-fp16`（`..._FP16_DIR` 可改）存一份半精度副本，加载后占用从约 2.6 GB 降到 1.5 GB，分数不变
| `RECALL_DENSE_V2`、`RECALL_DENSE_V3`、`RECALL_HEAD_RERANK`、`..._IDLE_UNLOAD_MINUTES` 的控制台入口 | — | 控制台「记忆库配置 → 检索与判断模型 → 本地模型与内存」。保存时写入 `~/.evolving-profile/config/local-models.env` 并重启 API 与 worker；启动脚本要在主 env 之后读取这个文件。worker 始终不加载重排模型 | — |
| `RECALL_HEAD_RERANK_IDLE_UNLOAD_MINUTES` | `0` | 头部重排模型空闲多少分钟后卸载、下次使用再加载（`0` 表示一直常驻；内存紧张的机器建议 15）。加载期间到来的检索保持融合后的原顺序。 |
| `RECALL_EMBEDDING_GUARD` | 关 | 检索前比较 bank 戳记的嵌入模型标识与运行中的模型；不一致时跳过稠密类检索臂（语义、图、时间）并在响应里写明（`signals.embedding_model`）；未戳记的 bank 行为不变。前提：先用 `api/tools/stamp_embedding_model.py` 盖戳（默认 dry-run，`--apply --expect-db` 才写，戳记可从 bank 配置里移除） | 不校验 |
| `RECALL_SUFFICIENCY_SIGNAL` | 关 | 响应里附 `signals.sufficiency`（`sufficient`/`partial`/`insufficient`/`not_applicable`）：数值、时间、版本问点与多对象问句里每个对象是否出现在返回候选里。只标注。**仓库里的 host-adapter 还没有任何地方读这个字段**，打开只改响应、不改模型看到的内容 | 没有该信号 |
| `RECALL_CROSS_LAYER_CHECK` | 关 | 对前 10 条结果附 `signals.cross_layer`：事实、观察、原文三层一致（`consistent`）、冲突（`conflict`）或只有一层（`single_layer`）。只标注，每次请求多一些 SQL；和充分性信号一样**host-adapter 尚未读取** | 没有该信号 |
| `EMBEDDING_MODEL_TAG` | 空 | 手动设置、混进嵌入模型标识的标签，用于同名模型权重被替换的情况 | — |
| `RETAIN_EMBEDDING_GUARD` | 关 | `RECALL_EMBEDDING_GUARD` 的写入侧版本：bank 戳记的嵌入模型与运行中的不一致时，新记忆**不带向量**入库（打 `ep_embedding_skipped=model_mismatch`，重建时能找到），向量对向量的语义链接也跳过；关键词臂、实体链接、原文回读照常。前提：先给 bank 盖戳（`api/tools/stamp_embedding_model.py --bank-id … --apply --expect-db …`）；未盖戳的 bank 行为不变 | 一律写向量，不看戳记 |
| `RETAIN_KEEP_UNVERIFIED` | **开** | 出处对不上原对话的事实不再丢弃，而是保留：正文用模型自己的表述，前面加 `Unverified extraction (source not matched): `，类型记为 `experience`，元数据标 `statement_kind=unverified_extraction`、`ep_source_authority=system_inferred`（最低一级，永远不能取代有出处的记录），并记下拒绝原因和模型声称的角色与原话。在保留之前会先自动修复：缺消息编号但原话只在一条消息里逐字出现时，补上编号；角色说错但原话确实在所指消息里时，改成真实的说话人。一段里超过 20% 的事实没有出处时，仍会先带着引用目录重试一次 | 回到严格模式：出处对不上就丢弃，整段一条不剩时写入失败 |
| `DERIVED_LIFECYCLE_FILTER` | 关 | 记忆列表、图、节点计数与文档观察数默认隐藏已退役的观察（被取代或被撤回）；请求带 `include_superseded=true` 才返回。原始事实与按 id 查询从不过滤。**取代链开关打开时它自动生效**（取代链开着时归并保留被撤回的观察、只打标记，读取方必须把它们藏起来，否则列表与作用域计数对不上）；单独设它则只管过滤，不改写路径；凡需要看历史的调用方都要带 `include_superseded=true`（控制器的观察时间线与锚点回读已带；7.0 之前构建的控制台没有） | 退役观察重新当作现行显示 |
| `MENTAL_MODEL_REFRESH_POLICY` | `always` | `on_demand`：心智模型只在（引用的记录被取代、撤下、合并、删除、改写，或相关新证据达到所引条数的 25% 且不少于 10 条）并且（7 天内被读过、送出过，或距上次刷新满 7 天）时自动刷新；`is_stale` 只表示来源变了，接口另给 `freshness` 与提示语。读取记录来自审计日志，须开着且保留 7 天以上 | 范围内有任何新记忆就算过期并刷新 |
| `OUTDATED_OBSERVATION_REBUILD` | 关 | 归纳引用的记录被取代后，下一次整理记忆时把取代它的事实交回去，让模型改写该归纳；每组取代只交回一次。需取代链开启才有内容可做 | 只打“待复核”标记，不改写 |
| `REFLECT_MM_PAGED` | 关 | 心智模型超过一页时，反思工具 `search_mental_models` 返回目录（每页一行摘要）加最匹配的页，模型再按页请求；`full=true` 仍可取整篇。无前提；与 `MENTAL_MODEL_ENTRIES` 一起用最有意义 | 返回整篇 |
| `WARM_KEEP_COLD` | **开** | 暖层缺陷修复：归并更新一个暖层观察时，不再把新向量写回主表（那会让它变回热层而暖层记录还留着），新向量写进暖层副本。对非暖层单元没有影响。与迁移 `b8d2e4f6a1c3` 配合，后者的外键清除孤儿暖层记录 | 旧行为（残留向量） |
| `LLM_SAMPLING_TABLE`、`LLM_NO_TEMPERATURE_MODELS` | 开；`*claude-haiku-5*` | 按模型的采样参数表：模型 id 匹配逗号分隔的 glob 之一时调用**不带** `temperature`（曾有一个模型家族拒绝该参数，导致整轮归并失败）。模式列表为空即关闭该表；`LLM_SAMPLING_TABLE=0` 关闭整个机制 | 参数发给所有模型 |
| `CONSOLIDATION_PROMPT_LAYOUT` | `compact` | 整理记忆的请求怎么写数据。`compact`：短代号代替 UUID，一条观察一行，只给最相关的观察附来源事实；召回到的每条观察正文仍全部给出。多条事实的批次超时后直接对半拆，不再原样重发。填其他值会在启动时报错 | `full`：UUID、JSON 对象、每条观察都附来源事实，输入约为两倍 |
| `CONSOLIDATION_SOURCE_DETAIL_TOP_N` | 5 | 仅 `compact` 有效：每条新事实排名最前的几条观察附来源事实；`-1` 为全部，`0` 为不附 | — |
| `CONSOLIDATION_DETAIL_GUARD` | **开** | 整理记忆时，若一次更新会丢掉旧观察的大部分内容，写入前先用一次小调用裁定：旧内容已过时就照改；仍成立就并回去；是另一件事就另存一条、旧的不动。12-21 前 14 天的 1026 次更新里约三分之一会触发，其中 182 次一次丢掉 3 个以上具体信息。调用失败时按原更新写入 | 直接覆盖 |
| `EMBEDDINGS_ONNX_MAPPED`、`EMBEDDINGS_ONNX_MAPPED_DIR` | **开**；`~/.evolving-profile/cache/onnx-mapped` | 首次启动把 ONNX 嵌入模型另存一份权重外置的副本，之后按需从磁盘映射，API 与 worker 共享。E5 每个进程约 2.2 GB → 0.5 GB，向量不变 | 权重整个读进内存 |
| `SUPERSESSION_CHAIN` | 开 | 仅在取代链开启时有意义。新值要取代的记录本身已被取代时，沿链走到当前末端，而不是另挂一支 | 旧的单步行为 |
| `SUPERSESSION_HONEST_ACTION` | 开 | 仅在取代链开启时有意义。模型判"取代"但实际没写入（被某道保护拒绝）时，裁决记录写实际发生的事，而不是重复意图 | 记录里写意图裁决 |
| `HOST_ATTRIBUTION` | 开 | 读请求头 `X-EP-Host`、`X-EP-Host-Model`（只留字母数字与 `._:/@+-`，最长 120），写入 `llm_requests.metadata` 的 `host_id` / `host_model_id`；异步任务带着触发它的请求的来源（没有请求来源的标 `background:<任务类型>`）；新增只读接口 `GET …/llm-requests/by-host`。前提：调用方要发这两个头（仓库里的 host-adapter 与控制器会发） | 不写归因元数据 |
| `AUDIT_SYNTHETIC_MARK` | 开 | 请求头 `X-EP-Synthetic: eval` 或 `hook_probe` 给审计行与 LLM 追踪行加 `synthetic`（请求本身照常执行）；审计列表接口接受 `synthetic=exclude\|only`；其他取值忽略 | 审计里分不出测试流量 |
| `EXACT_DEDUP_INCLUDE_SUPERSEDED` | **开** | 仅在取代链开启时有意义。重复导入守卫把已被取代的行也算作"已存在"（同库、同文、同事实类型、同来源），同一会话的重叠批次不会让已被取代的旧值以新的现行行复活 | `0`：只查现行行（旧行为，旧值可能复活） |
| `SUPERSESSION_PARTIAL_COVER_CONFLICT` | **开** | 仅在取代链开启时有意义。模型判"取代"时再做覆盖检查：旧文还写了新文没写的属性，或旧文正文至少是新文的 1.6 倍且多 12 字以上，就降为"冲突"，两条都保留并互相标注，避免把仍有效的内容连旧行一起隐藏 | `0`：模型判取代就取代 |
| `SOURCE_AUTHORITY_TEXT_SIGNALS` | **开** | 没有角色字段的记忆用文本与来源信号定来源权威：助手前缀与复述前缀不分大小写、中英文方括号都认；"【转述】【引用】【网页】"类标记记为外部文本转述；"助手 / Assistant"开头的叙述与没有角色的 `*-ledger-bridge` 来源记为助手陈述·用户未确认；衍生观察的来源都没有角色时记为系统归纳；只有确实没有任何信号的才是"旧数据·来源未标注"。读时计算、不落库 | `0`：只认前缀 |
| `TRANSFER_LIFECYCLE` | 开 | bank 导出 / 导入带上取代链、暖层、已撤下记忆归档与取代墓碑（归档格式 v2），见[导出与导入](DEPLOYMENT-中文.md#导出导入与备份) | 导出写 v1 布局，导入忽略生命周期字段 |

调用方参数（不是开关，是每次调用可传）：`include_superseded`（布尔，默认 false）与 `as_of`（ISO 时间，只写日期时按当天 23:59:59+08:00）。

## 2. 读路径交付与注入（`config/recall-policy.json` 的 `delivery` 段，host-adapter 读取）

| 名字 | 默认 | 作用 | 关掉的后果 |
| --- | --- | --- | --- |
| `delivery.mode` | 随附配置 `annotate`；你的配置**没有 `delivery` 段时为 `legacy`** | `annotate`：标注不拒绝；`legacy`：相关度闸门拒绝低相关候选、首页 6 条，与 6.2 逐字节相同 | 改回 `legacy` 即回 6.2 行为 |
| `delivery.annotate.max_results` | 60 | annotate 档首页条数 | 更少条数，体积更小，命中率下降（60→40 估计约降三分之一体积、命中率明显下降，估算值，没有实跑） |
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
| `delivery.<strong/medium/weak>.annotate.*` | 强 80 条 / 36000 字 / 预览 1800；中 60 / 24000 / 1200；弱 30 / 12000 / 800 | 每档的投递参数，键与 `delivery.annotate` 同名。**7.0 起读路径可以按档取参，但只有打开 `EVOLVING_PROFILE_MODEL_TIER_DELIVERY` 才生效（默认关，见第 15 节）；关着时所有模型取中档（= 当前 `annotate`）的值** | 所有模型走同一档投递 |
| `delivery.<档>.injection.usage_note` | 强 `brief` / 中 `standard` / 弱 `stepwise` | 使用说明长短 | 同上：只有打开分档开关才按档 |
| `delivery.<档>.injection.route_enforcement` | 强 `advisory` / 中、弱 `required` | 路由建议是提示还是必须 | 同上 |
| `delivery.<档>.injection.expand_low_confidence`、`preference_expand_limit`、`preference_pick` | 见文件 | 是否展开低置信候选、偏好展开条数与挑选方式 | 同上。弱档的检索参数已设成与中档相同（缩小弱模型的检索在作者的题库上会丢命中），只有呈现方式不同 |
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
| `mechanisms[*]` | 本版 81 项（每项另可带 `wiring`：`wired` / `partial` / `unwired`，写明翻开关会不会有效果，见[已知限制](KNOWN-LIMITATIONS-中文.md#登记表里标未接线--部分接线的开关)） | 逐个登记：补的短板、类别、开关位置、默认开的档、复验日、到期日 | — |

## 5. 偏好治理（`guidance/preference_governance.json` 的 `switches`；环境变量 `EP_PREF_<开关名大写>` 覆盖；`EP_PREF_GOVERNANCE_CONFIG` 指定另一份配置）

| 开关 | 默认 | 作用 | 关掉的后果 |
| --- | --- | --- | --- |
| `review_provider_error_as_unreviewed` | 开 | 评审网关失败记为"未评审"、可重试，不再记成"不支持" | 网关失败的候选被当作不通过 |
| `review_mode_scored` | 关 | 分项打分评审（证据硬条件 + 三项 0–1 分，≥ 0.7 过）；打开后评审签名变化，缓存候选会重评一次（估算约 95 万 token） | 沿用旧的"六项全真才过"评审 |
| `review_recheck_queue` | 开 | 不通过的候选写入可复审队列并注明缺什么 | 不写队列 |
| `write_guards` | 开 | 写入三道防线：一次性不升格、"暂时"不记永久、推断型需独立信号 | 新发布不做这三项检查 |
| `evidence_gate` | 开 | 发布前守门：引文是本人原话（规则）、引文支持条文（模型）、撤下的内容没有新原话不得再发；模型不可用时待定并自动重试 | 新发布不做这项检查 |
| `conflict_auto_supersede` | 关 | 执行冲突配对（见下）给出的"取代"裁决：旧条目审计状态改为 `superseded`（正文不动，可回退）。只有 `conflict_pairing` 开着才有作用；关着时"取代"裁决降为"待定"并记日志 | 取代裁决按待定处理 |
| `governance_view_fields` | 关 | 读取结果每条附 `governance` 字段（短句、适用条件、例外、作用域、层级、维度、证据强度等） | 读取结果没有该字段 |
| `hard_predicates_always` | 关 | 读取结果顶层附 `hard_predicates`（"忘掉某事"类与用户明确禁令），不经相关度筛选 | 没有该字段 |
| `assistant_compensation_filter` | 关 | 助手补偿规则只给目标助手家族的宿主；生活类偏好不进编码宿主 | 补偿规则对所有宿主可见 |
| `conflict_pairing` | 关 | 新候选发布时，先与现行偏好做确定性预筛（同维度、作用域有交集、正文加适用条件至少共 `conflicts.min_shared_terms`（3）个内容词、方向相反）；只有通过预筛的配对才送模型（每个候选最多 `max_pairs_per_candidate`（5）对），裁决四选一：`no_conflict` / `coexist` / `supersede` / `pending`。并存会给两条各补上缺的条件，待定会两条都标记并写进复审队列。前提：能走统一调用入口的模型与后台预算；预算触线时该候选延后，不会带着没判完的冲突发布。每次落地写进 `guidance-v1/preference-conflicts/decisions.jsonl`，供回退 | 不配对，候选照旧发布 |
| `signal_evidence_merge` | **开** | 发布时到结果信号表（只读）里找来源会话的信号（纠正、重问、反复修改等），把类型、计数与权重写进 `confidence_inputs.outcome_signals`（`effect_on_verdict: none`：不改通过与否）。信号表缺失、被锁或对不上时一切照旧 | 新发布不带信号证据 |
| `signal_affects_promotion` | 关 | 让这些结果信号计入"情境层升稳定层"的打分（见下面的 `--step promote`）。需要先开 `signal_evidence_merge` | 升级只看用户自己的原话 |

同文件里的其他偏好设置：`review.min_user_authored`（默认 **0.5**：分项评审里 `user_authored` 低于它就不通过，哪怕加权总分够；`0` 取消这道地板）、`review.pass_line` 0.7、`review.min_publish_sources` 2，以及 `statement_patterns`（写入防线的词表：临时、持久、一次性三类说法，加 `negation_prefixes` / `negation_window_chars`，让"不是以后都这样，只是这次"不被读成持久；清空 `negation_prefixes` 即关闭否定判断）。

`guidance/preference_backfill.py` 的批处理步骤（都默认 dry-run，`--apply` 才写；每批的日志逐条追加并落盘，可用 `--rollback <批号>` 回退；用 `--step` 选择）：`scope`（补作用域字段，规则判不了的部分加 `--with-model`）、`adjudicate`（待复核条目）、`classify`（重新归类维度，共 8 类）、`promote`（把已有足够独立证据的情境层条目升为稳定层）、`rereview`（对历史候选抽样重评；加 `--with-model` 才真正发送，否则只打印结构与词元估算）。只读工具：`preference_effectiveness.py`（每条偏好被注入后多久被纠正一次，几乎每轮都注入的标为没有对照轮）、`preference_signals.py`。

## 6. 知识库治理（知识平面 `config.json` 的 `governance` 段；缺省全取默认）

| 名字 | 默认 | 作用 | 关掉的后果 |
| --- | --- | --- | --- |
| `route_enabled` | 关 | 四分支路由（取代、并列、融合、新建）、合并账本、别名、取代标记 | 提案按原流程写入 |
| `dedupe_enabled` | 关 | 新文档提案被现有文档覆盖 ≥ `dedupe_containment`（0.9）且长度 ≥ `dedupe_min_chars`（40）时自动驳回。**融合**提案按"新增句"判：修订稿里目标原文没有的句子逐行比对（一句话的 4 字片段至少 `dedupe_sentence_containment`（0.8）出现在同一行里就算已知）：有删除或改写的修订放行；没有新增句算空修订；新增句全部能在库内其他现行文档里找到算纯重复；只要有一句真新内容就放行。驳回时会写明重复于哪篇、哪一节 | 不做重复驳回 |
| `signals_enabled` | 开 | 使用信号（被读、被纠正、被撤销）进复盘与台账，只读 | 复盘不带使用信号 |
| `reports_enabled` | 开 | 零结果分流等只读报告随复盘返回 | 复盘不带这些字段 |
| `cadence_enabled` | 关 | **没有读取方，翻了无效**：复核节奏影子清单（按易变性 high/medium/low/timeless → 30/90/180/365 天）总是照出；配置里写了这个键时启动会提示一次。登记表标为未接线 | 清单仍然照出 |
| `contradiction_enabled` | 关 | 生效后的增量矛盾检查；还需配置 `contradiction_model`，否则只 dry-run；每次最多 `contradiction_max_calls`（20）次模型调用 | 不检查 |

## 7. 飞轮（知识平面 `config.json` 的 `flywheel` 段；缺省全取默认）

| 名字 | 默认 | 作用 | 关掉的后果 |
| --- | --- | --- | --- |
| `card_enabled`、`reports_enabled`、`sunset_list_enabled`、`resident_list_enabled` | 开 | 规则卡字段读取校验与只读报告、到期休眠清单、缺对照清单 | 对应报告不产出 |
| `replay_snapshot_enabled` | 开 | 回放结果附冻结快照、三态判读（只加字段，不改判定） | 回放结果没有这些字段 |
| `replay_runs` | 3 | 补丁对照每例运行次数 | — |
| `gate_enabled` | 关 | 规则修订合入前的机械检查一票否决；关着时照跑、结果挂在证据里但不拦 | 不拦截 |
| `gate_rule_budget` / `gate_run_tests` / `gate_separation_enabled` | 40 / 关 / 关 | 每份文档现行条目上限；是否跑相关测试；"诊断、起草、审计分开"（已决定不做，没有调用方，只留开关；打开时提示一次） | — |
| `batch_enabled`、`batch_min_signals`、`batch_max_signals`、`cooldown_days` | 关、5、10、7 | 攒批再改：不够批量不出修订建议 | 来一条改一条 |
| `structural_review_patches`、`structural_review_window_days` | 3、30 | 同一领域窗口内补丁次数达到即提醒结构复审 | — |
| `auto_dormant_enabled`、`sunset_days` | 关、90 | 到期自动休眠（只产出应写回台账的新状态，不自己写文件） | 只出清单 |
| `discover_enabled`、`discover_reask_hours` | 关、48 | 夜间自发现（影子）；只在手动运行 `flywheel-report.py` 时读取，没有定时调用方（打开时提示一次） | 不产出 |
| `inject_audit_enabled` | 关 | 缺陷注入体检（影子）；只在手动调用 `inject_audit` 时读取，没有定时调用方 | 不产出 |
| `judge_deterministic_first`、`judge_exclude_executor_family`、`judge_rotation_days`、`judge_candidates` | 开、开、7、`["codex-default"]` | 裁判纪律：确定性检查优先，裁判与执行模型不同家族，按周期轮换 | — |
| `niche_profile_enabled`、`coalition_prune_enabled` | 关 | 只留开关，打开无效果（登记表 `flywheel_j11_switches`，未接线；打开时提示一次） | — |

### 7.1 自动复盘（知识平面 `config.json` 的 `auto_reflect` 段；缺省全取默认，代码在 `host-adapter/lib/kb_auto_reflect.py`）

未处理的摩擦信号达到控制台"该复盘"的同一门槛（5 条）时，系统自动复盘：一家模型起草元认知文档的按条修订，另一家模型互审，
过证据闸门、条目预算、机械检查（这里按一票否决执行）、密钥检测、提交前体检后直接生效，再跑黄金题集，下降就自动撤销。
互审驳回或被闸门拦下的补丁不生效、不转人工，对应信号留到下次。人只在控制台「飞轮与元认知 → 自动复盘记录」看结果，可一键撤销。
触发复用已有入口，不装新的定时任务：`inbox_autoapply` 在检索前的新鲜度检查、控制台角标轮询（`host=auto`）和每晚刷新（`host=schedule`）时顺带检查，到点在后台起 `host-adapter/kb-auto-reflect.py run`。
模型经统一入口 `call_model` 调用（调用方 `kb_auto_reflect.draft` / `kb_auto_reflect.review`），从运行设置的供应商链里选：互审优先不同家族，其次同家族不同供应商；只有一个家族可用时记录里标"同家族互审"。

| 名字 | 默认 | 作用 | 关掉的后果 |
| --- | --- | --- | --- |
| `enabled` | **开** | 总开关 | 不检查门槛、不起进程、不调模型；人主动复盘照常 |
| `daily_max_runs` / `min_interval_hours` | 2 / 6 | 每天最多正式运行几次（失败也算）、两次之间至少隔多久 | — |
| `daily_token_cap` | 150000 | 本机制每天的 token 上限（起草 + 互审），与全局预算护栏叠加 | — |
| `backoff_base_hours` / `backoff_max_hours` | 1 / 48 | 失败后按 1、2、4……小时退避 | — |
| `retry_unchanged_days` | 7 | 信号与上次相同且上次没有修订生效时，等新信号或这么多天再试 | — |
| `max_batches_per_run` | 2 | 每次最多改几份文档（每份一批，每批 ≤3 条） | — |
| `undo_window_hours` | 168 | 自动复盘生效的修订可撤销多久（普通提案仍是 `write.undo_window_hours` 的 24 小时）。放长的理由：人不会每天看控制台；风险是之后同一文档又被改过时 `git revert` 可能冲突，此时撤销会失败并原样提示，不会改坏文件 | — |
| `golden_guard` | 开 | 生效后黄金题集（前 3 命中数或 MRR）比生效前下降就自动撤销 | 不做这一步回归（其余闸门照旧） |
| `drafter` / `reviewer` | 空 | 可选覆写 `{base_url, model, api_key_env}`；不写就从运行设置的供应商链里选 | — |
| `window_days` / `check_interval_minutes` / `lock_stale_minutes` | 30 / 10 / 90 | 信号窗口、检查节流、残留锁判定 | — |
| `content_docs` | 开 | 信号指向主库 `wiki/` 下未编号的内容文档（客户交流、方法论等）时，也起草融合修订：模型给出按处改写（`find`/`replace` 或 `after`/`insert`，每处在原文中必须恰好出现一次），系统拼成完整正文走与人主动沉淀相同的融合提案；依据信号须合计 ≥2 分且至少一条带外部锚点（说明书 g-39：一条用户纠正即可，只有 AI 自检只作候选）。编号文档仍只能按条 ops；其他库的文档按 `kb_status.ownership` 由各库流程写回，自动复盘不代写 | 只修订元认知文档 |
| `max_content_docs` / `content_max_edits` / `search_per_note` | 3 / 6 / 2 | 每次最多送几份内容文档、每份一批最多改几处、没点名文档的信号检索取前几篇 | — |
| `defer_days` | 14 | “证据不足暂缓”的信号多久后重新计入门槛；期间出现指向同一文档或条目的新信号会提前重开 | — |
| `disposition_review_max_tokens` | 2000 | 终局互审的输出上限 | — |

**每条信号都有终局**：一次复盘考察的信号逐条落到 revised（据此修订，补丁生效后经 `note:` 引用关闭）、closed（`diagnosis` 沿用信号的现有取值；`not_rule` 之外的关闭必须给出现行文档的逐字摘句，机器核对确在原文中）、deferred（证据不足，不计入门槛）之一；关闭与暂缓同样交另一家模型互审，不同意的保持未处理（open），下次再议。补丁被闸门或互审拦下的信号草拟为暂缓，同样过互审。关闭与暂缓写进主库 `meta/提案档案/自动复盘结案-<运行编号>.json` 并以 `kb(review):` 提交，撤销这次提交（7 天内）即全部恢复打开；撤销某批修订，它关闭的信号也随之重开。

命令：`kb-auto-reflect.py run --dry-run`（走完起草与互审，打印补丁，不写入）、`kb-auto-reflect.py run [--force]`（正式运行）、`due`、`status`、`models`。

### 7.2 元认知文档角色（知识平面 `config.json` 的 `roles` 段；缺省按 frontmatter 与约定解析，代码在 `host-adapter/lib/kb_roles.py`）

| 名字 | 默认 | 作用 |
| --- | --- | --- |
| `guide` | 无（解析 `kb_role: guide` 或约定） | `{mount, kb_id 或 path}`：沉淀与提炼说明书 |
| `anti_regression` | 无（解析 `kb_role: anti_regression` 或约定） | 防退化通则 |
| `extra_meta_docs` | `[]` | 其他要登记的元认知文档 `{mount, kb_id 或 path, role}`；不在主库的按该库自己的流程修订 |
| `evidence_docs` | `[]`（解析 `kb_role: evidence`，再退到元认知文档里引用的文档） | 修订时要读的调研依据 `{kb_id, topic}` |

`ep kb-roles` 查看解析结果与缺什么；从零开始见 [KB-GETTING-STARTED-中文.md](KB-GETTING-STARTED-中文.md)。

### 7.3 冷启动挖摩擦（知识平面 `config.json` 的 `friction` 段，只给 `mine-friction.py` 用）

| 名字 | 默认 | 作用 |
| --- | --- | --- |
| `rule_hints` | `[]`（用通用说法匹配说明书条目正文自动派生） | `[{rules: [条目编号], pattern: 正则}]`：请求里出现这些说法时可能涉及的条目 |
| `strong_terms` | `[]` | 额外的“这轮在用知识库”强词（挂载库名与配套 skill 名自动加入） |

## 8. 效用闭环（`config/utility.json`）

| 名字 | 默认 | 作用 | 关掉的后果 |
| --- | --- | --- | --- |
| `replay.nightly_max_turns` / `replay.nightly_max_tokens` | 12 / 40 万 | 每晚重放的轮数与 token 上限（按期望值累计，运行时再按实际用量卡一次） | — |
| `replay.high_leverage_fraction` / `replay.control_fraction` | 0.12 / 0.05 | 高杠杆轮次与随机对照的比例 | — |
| `replay.first_delivery_leverage` | 关 | 把"新记忆首次送达"算作高杠杆轮次；现有回执太短，区分度不够 | — |
| `judge.require_different_family` / `judge.swap_positions` | 开 / 开 | 裁判须与执行模型不同家族；A/B 位置互换各判一次 | — |
| `demotion.suggest_enabled` / `demotion.apply_enabled` | 开 / 关 | 降级建议清单（关掉则清单为空）/ 是否真的降级（门槛：≥ 5 次样本、累计 ≤ -4） | 不出清单 / 不应用降级 |
| `correction_ranking.enabled` / `penalty` / `half_life_days` / `max_penalty` | 关（只记录） / 0.08 / 30 / 0.15 | 用户在真实对话里点名说某条记忆错了或过时了，且能归到单条记忆时，那条记忆在主动检索里小幅后移；按半衰期恢复，不删不藏。`ep signals root-cause <信号ID> not_rule` 撤回单条 | 不调整顺序（`EP_UTILITY_ANNOTATE=0` 同样关闭） |
| `thompson_ranking.enabled`（K5） | 关 | **未接线，翻了无效**（读路径与注入路径不调用，打开时提示一次）：后验采样排序，每轮至多 1 个探索位；还需 `gate_open` 且每条记忆 ≥ 3 次样本 | 排序不变 |
| `policy_router.enabled`（K7） | 关 | **未接线，翻了无效**：策略路由，只影子记录"如果用会选哪个"；需 ≥ 200 条影子决策且优于固定策略 | 不路由 |
| `arbiter.enabled`（K8） | 关 | **未接线，翻了无效**（没有训练实现）：本地树模型仲裁器；标签 ≥ 500 才允许训练 | 不使用 |
| 环境变量 `EP_UTILITY_REPLAY_BASE_URL` / `_API_KEY` / `_MODEL`，`EP_UTILITY_JUDGE_BASE_URL` / `_API_KEY` / `_MODEL` | 未设 | 重放与裁判所用模型接口，只从环境变量读，不进仓库 | 无法执行 `run --execute` |

## 9. 记忆侧评测与门禁

| 名字 | 默认 | 作用 | 关掉的后果 |
| --- | --- | --- | --- |
| `config/eval-gate.json` 的 `protected_paths` | 见文件 | 触及这些路径的提交必须过门禁 | 不设则不拦 |
| `eval-gate.json` 的 `insufficient_evidence` | `warn` | 证据不足时只警告；改 `block` 则拒绝 | — |
| `eval-gate.json` 的 `known_failing_anchors`、`known_failing_anchors_max` | 见文件；5 | 长期不过的锚点题登记；每项要有 `id`、`registered` 日期与 `reason`，超过上限算配置错误。名单内的锚点未过且上一次基线里也是失败：只警告（本次通过则提示"可移出名单"）；名单**外**的锚点未过、名单内的题基线里是通过的而现在失败、或根本没有基线：照样拦 | 名单为空：任何未过的锚点都拦 |
| 环境变量 `EP_EVAL_AS_OF` | `native` | `native`：把题目的 `as_of` 直接交给读路径；`post_filter`：旧做法，取回后按时间过滤 | — |
| 环境变量 `EP_SYNTHETIC_TYPE` | 评测进程自动设为 `eval` | 标记这是测试或评测产生的合成流量，下游据此不把它当真实用户流量 | — |
| 环境变量 `EP_EVAL_GATE_PYTHON`、`EP_EVAL_GATE_ARGS` | `python3`、空 | 提交钩子样例用的解释器与追加参数 | — |
| 环境变量 `EVOLVING_PROFILE_TURN_TRACE` | 开（`1`） | 写回执轨迹；设 `0` 关闭 | 不写轨迹，效用与被动统计没有数据 |
| 环境变量 `EVOLVING_PROFILE_TURN_TRACE_ROOT` | `<状态根>/audit/turn-traces` | 轨迹目录 | — |

## 10. 情景纪要与主动记忆（`events/`，环境变量）

| 名字 | 默认 | 作用 | 关掉的后果 |
| --- | --- | --- | --- |
| `EP_EPISODE_SIX_COLUMN` | 0 | session 层纪要走六栏生成与增量更新 | 沿用旧纪要生成路径，一字不改 |
| `EP_FORWARD_INTENTS` | 0 | 会话纪要写完后抽取前瞻意图（确定性：只取用户原话里带时间用语的计划）并支持到期取出 `intents.due_for`。默认存成只追加文件；只有 `EP_FORWARD_INTENTS_STORE=db` 时才需要建库表（`events/ddl/002_forward_intents.sql`）。读路径已接线（`host-adapter/lib/forward_entry.py` 在注入前调 `due_for`，到期的意图作为 `<evolving_profile_due_intents>` 小块注入），但**这个变量要设在宿主钩子进程的环境里**才对注入生效；只设在纪要调度器里，意图只会被收集 | 不抽取，`due_for` 返回空 |
| `EP_FORWARD_INTENTS_LLM` | 0 | 纪要后再走一次模型调用，抽取没有时间用语的计划（事件触发的，如"测试通过后"）；词元计入同一次运行预算。需要先开 `EP_FORWARD_INTENTS` | 只做确定性抽取 |
| `EP_FORWARD_INTENTS_STORE`、`EP_FORWARD_INTENTS_FILE` | `file`、`<状态根>/intents/forward-intents.jsonl` | `file`：只追加 jsonl，不建表；`db`：用 DDL 对应的库表 | — |
| `EP_EPISODE_ROLLUP`、`EP_EPISODE_ROLLUP_LLM` | 0、0 | 会话层纪要写完后，按六栏字段确定性地重算受影响的日、周、项目汇总（输入哈希相同则跳过；旧格式纪要只能降级汇总）。`_LLM` 另加一步可选的模型合并（把跨会话同一件事的不同说法并起来） | 不汇总 |
| `EP_HANDOFF_RAW_FALLBACK` | **1** | 会话没有纪要时，用原始事件确定性拼一张最小交接卡（不调模型，标注为降级，整体约 1.5 秒上限）；`0` 恢复成"找不到" | 没有纪要就没有卡 |
| `EP_SCHEDULE_STATE_DIR` | `<状态根>/state/summarize-schedule/` | 纪要调度器的状态（`seen.json`、`runs.jsonl`、锁）；dry-run 不创建任何文件 | — |
| `EP_PROACTIVE_MODE` | `off` | `off` 不判断不写盘；`shadow` 只记决策日志、不改注入；`live` 才可能交付。已接线，同样要设在宿主钩子进程的环境里 | 不判断 |
| `EP_PROACTIVE_INTERRUPT` | 0 | 强打断（还需 mode=`live`），否则降为轻简报 | 不打断 |
| `EP_PROACTIVE_COOLDOWN_H` / `EP_PROACTIVE_LOG` | 6 / `<状态根>/proactive/decisions.jsonl` | 同键冷却小时数 / 决策日志路径 | — |
| `EP_HANDOFF_MAX_CHARS` | 1200 | 交接卡长度上限；禁令不会被截断 | — |
| `EP_SUMMARY_ROOT` | `<状态根>/summaries` | 交接卡查找纪要的根目录 | — |

## 11. 过程记忆（host-adapter，环境变量）

| 名字 | 默认 | 作用 | 关掉的后果 |
| --- | --- | --- | --- |
| `EVOLVING_PROFILE_PROCESS_RELEVANCE_MEMO` | **开**（`1`） | `agent_recall` 相关度分类缓存，输出逐字节不变 | 设 `0`/`false`/`off`/`no` 退回原行为，单次约慢 2.5 倍 |
| `EVOLVING_PROFILE_PROCESS_DISTILL_GATE` | 0 | `promote_skill` 上的提炼门槛：至少两次独立实例（不同会话）、有失败到成功对照、有意外度。没通过的候选**不**提升（调用返回 `held_by_distill_gate` 与原因），来源原样留着，每次裁决追加一行到 `<库>.distill-gate.jsonl`。前提：没有意外度判定者时门槛会把一切留在整理层，所以要先设 `EVOLVING_PROFILE_PROCESS_DISTILL_SURPRISE=off`（默认 `required`）只用实例与对照两项；并且对照要靠写入侧"失败回执后紧跟独立验证通过"的配对，多数存量记录没有，所以在这类数据出现之前预期几乎没有提升 | 照旧提升 |
| `EVOLVING_PROFILE_PROCESS_DISTILL_PAIR_TIERS` | `strict` | 哪些"失败到成功"配对算对照证据：`strict`（同会话、失败后有独立验证的成功）、`tool`（同一工具一小时内成功）、`tool_weak`（通用执行工具、两条记录不能证明是同一件事）；逗号分隔 | 只认 `strict` |
| `EVOLVING_PROFILE_PROCESS_LOAD_POLICY` | 0 | 在 `agent_recall` / `agent_research` 的结果里：任务开始只给成功经验；处于排障/恢复阶段时按故障特征挑排障经验，并报告挑掉了几条 | 结果不变，逐字节相同 |
| `EVOLVING_PROFILE_PROCESS_LAYER_FIELDS` | 0 | 新技能与模式写入 `layer`、`skill_lineage`、`skill_version`、`supersedes`；上一版本原样保留，`rollback_to_version` 把更晚的版本标为 `rolled_back`（不删除，幂等）。回滚目前没有工具层入口 | 没有版本字段 |
| `EVOLVING_PROFILE_PROCESS_CONFLICT_ORDER` | 0 | 给过程经验提示包附上冲突裁决顺序（当前指令 > 安全与遗忘 > 环境真相 > 技能与偏好 > 背景）与每条的 `source_class`。真正裁决一组主张的函数已经有，但没有调用方（部分接线：只有标签与说明）；登记表标 `partial` | 没有顺序说明 |
| `EVOLVING_PROFILE_PROCESS_AUTO_PROMOTE_MIN_INTERVAL` | 60 | `auto_promote_if_due` 在同一个适配器进程里的最短间隔（秒）；间隔内直接返回、不读库，被跳过的记录仍在下一次的"最近 100 条"窗口里；`0` 或 `off` 不限。MCP 适配器已改调这个入口（只有缺这个方法的旧构建才退回不限频的方法），适配器跑上 7.0 代码后限频就生效；批量回灌仍用不限频的 `auto_promote_verified_process` | 每次工具调用都扫一遍 |
| `EVOLVING_PROFILE_PROCESS_JOURNAL` | 1 | 新的过程记录追加到 `records.journal.jsonl`，不再每次工具调用都整份重写 `records.json`（大库上一次写入从数秒降到远低于一毫秒）。读取时合并日志与基线；日志超过 8 MiB（`EVOLVING_PROFILE_PROCESS_JOURNAL_COMPACT_BYTES`）、执行 `host-adapter/process-journal.py compact`、或任何整库写入时并回 `records.json`。前提：每晚安排一次 `process-journal.py compact`；任何直接读 `records.json` 的脚本运行前先压实；备份要把日志和基线一起带上；不认识日志的旧代码只看得到基线 | 照旧写 `records.json`；已有日志仍会被读取，并在下一次整库写时并回 |
| `EVOLVING_PROFILE_PROCESS_TMP_SWEEP`（`…_AGE_S`，3600） | **开** | 崩溃会留下写到一半的 `process-memory-*.tmp`；超过一小时且没有进程持有的临时文件被**移到** `quarantine-tmp/`（不删除），该目录最多留 5 个文件、最多 7 天 | 残留临时文件原地不动 |
| `EVOLVING_PROFILE_PROCESS_SEARCH_VIEW` | 1 | 在 `records.json` 旁生成派生 sqlite 视图，把原始工具回执挡在检索面之外（原件仍在 `records.json`，凭指针可读），供 `agent_recall` 使用；与 `EVOLVING_PROFILE_PROCESS_PRERANK`（默认 1）一起还会在同一档位内按词面稀有度重排。视图是派生物：恢复备份后用 `process-search-view.py build` 重建 | 检索读整个库 |
| `EVOLVING_PROFILE_PROCESS_TRUST_ROUTING` | 0 | `record_trajectory` / `record_process_observation` 把来源不可信的记录（网页文本、第三方消息、助手自述、未验证的工具输出）写进 `records.untrusted.json`；默认检索只看可信库；`confirm_untrusted` 只有带独立验证证据才转正。**读侧没有入口**（适配器没有 `include_untrusted` 与转正工具），打开后不可信记录写进去却看不到，登记表标 `partial`，先不要开 | 全部写进可信库 |
| `EVOLVING_PROFILE_PROCESS_STAGED_WRITES` | 0 | 一个暂存日志（`process_staging`），其提交走合并读与整库写；**没有接进默认写路径、没有读取方**，翻了无效，打开时写路径提示一次；登记表标 `unwired` | — |
| `EVOLVING_PROFILE_CONTEXT_INDEX_CACHE` | **开** | `read_context_index_cached` 在内存里留最多 8 份解析好的情景索引，键为纪要库的变更计数（仍用 JSON 文件时为 mtime、大小、inode），空闲 5 分钟释放；超过 512 MB 的 JSON 文件不缓存。情景导航只读自己那几行，不需要它；控制器的场景追问本版没有调用它。缓存期间大索引约占一个 GB 量级的常驻内存 | 每次读都重新解析 |
| `EVOLVING_PROFILE_PROCESS_CAPTURE_MODE` | 作为 MCP 服务运行时 `async`；被导入时（测试、进程内评测）`after_reply` | 过程记忆轨迹捕获在哪里写。旧代码在回复前同步写（大库每次调用整文件重写加自动提炼，宿主在等待中回收进程还会留下半截临时文件）。`async`：先 flush 回复，后台线程按顺序写；`after_reply`：回复后在主线程写；`before_reply`：旧行为。进程正常退出、热重载（re-exec）、父进程消失或收到 SIGTERM 时，先等手头这一条写完（有上限，见下一行） | `before_reply` 回到旧的同步写 |
| `EVOLVING_PROFILE_PROCESS_CAPTURE_DRAIN_S` | 10 | 适配器退出或 re-exec 前等后台捕获队列写完的秒数。等满仍没写完的，队列里剩下的不会补写（也不留记录），磁盘慢或库很大的机器要调大 | `0` 不等 |
| `EVOLVING_PROFILE_MCP_CONTEXT_INDEX_CACHE` | 关 | 让 MCP 适配器的场景追问用缓存版情景索引（`read_context_index_cached`），而不是每次重新解析。缓存期间解析后的大索引约占一个 GB 量级的常驻内存、空闲五分钟才释放，而每个会话各有一个适配器进程（短命子智能体也各占一份），所以默认关。与上一行之上的 `EVOLVING_PROFILE_CONTEXT_INDEX_CACHE`（管共用的读取函数）是两个独立的开关 | 每次调用都重新解析 |
| `EP_MIDTASK_INCLUDE_SUBAGENT_EVENTS` | 关 | Claude Code 子智能体的工具调用带着父会话的 session_id（钩子输入另有 `agent_id` / `agent_type`）。检查点默认只展开主会话自己的操作，子智能体的只计数；设 `1` 恢复旧行为（全部展开） | `0` 即默认 |

## 12. 运维与可靠性

| 名字 | 默认 | 作用 | 关掉的后果 |
| --- | --- | --- | --- |
| `EVOLVING_PROFILE_TZ` | `Asia/Shanghai` | EP 计日时区（今天/本周、预算日切、注入时间） | 设别的时区则"今天"的边界改变；launchd 定时仍按系统时区 |
| `EVOLVING_PROFILE_OFFLEDGER_PAUSE_TIERS` | `downgrade,hard_cap` | 后台模型调用在哪些预算档被拒绝（`BudgetPaused`，退出码 75） | 去掉某档则该档不再拒绝后台调用 |
| `EVOLVING_PROFILE_OFFLEDGER_LLM_USAGE` | `<状态根>/state/offledger-llm-usage.jsonl` | 进程外模型调用用量日志，API 会计入同一日用量 | — |
| `EVOLVING_PROFILE_LLM_PRIORITY_DIR` | `<状态根>/state/llm-priority` | 前台调用的在飞标记目录，后台调用据此让路 | — |
| 预算日用量档（API 设置里的 `warn_tokens`、`downgrade_tokens`、`hard_cap_tokens`） | 代码默认 800 万、1500 万、2500 万 token | 每日后台 token 护栏 | — |
| 预算 `bypass_date`（API 设置 `daily_token_budget` 里） | 空 | 本地日期 `YYYY-MM-DD`：恰好那一天护栏不暂停也不降档后台任务，过了午夜自动失效。线上档位与上面的默认值不同时请检查它（`GET /v1/default/daily-token-budget` 显示生效的档位与 `bypass_active`） | 留空（或改成别的日期）即保持护栏开启 |
| `EVOLVING_PROFILE_GUIDANCE_RUN_SECONDS` | 500 | guidance worker 单次运行时间预算 | — |
| `EVOLVING_PROFILE_PUBLISH_RUN_SECONDS` | 240 | 偏好发布评审的时间预算；超时退出码 79，预算拒绝退出码 75，已付费评审都保留 | — |
| `EVOLVING_PROFILE_GUIDANCE_KEEP_RUN_FILES` | 未设 | 设 `1` 保留 worker 运行产生的大文件（默认运行结束后清理） | — |
| `EVOLVING_PROFILE_SOURCE_MAP_CACHE`、`EVOLVING_PROFILE_SOURCE_MAP_CACHE_SECONDS` | 未设、3600 | 观察重建时复用来源记忆缓存的路径与有效期 | 每次运行重新取全部来源 |
| `EVOLVING_PROFILE_OBSERVATION_RESULT_CACHE` | `<状态根>/guidance-v1/observation-result-cache.json` | 观察重建结果缓存 | — |
| `EVOLVING_PROFILE_HOST_ID`、`EVOLVING_PROFILE_MODEL_ID` | 未设 | 显式指定宿主与模型标识；识别不出时记 `unidentified:<入口名>` | — |
| `EVOLVING_PROFILE_RETAIN_FAILED_QUEUE` | **开** | `retention_worker.py` 或 `retain.py` 提交写入失败时，把可重放的负载副本排进 `<状态根>/retain-failed/pending/`（目录权限 700、文件 600；一条对应 库 + 文档号 + 去重键，重复失败只累加次数）。用 `scripts/retain_failed_queue.py list \| replay [--apply] \| abandon \| status` 处理；重放前先问 API 该操作是否已完成，只在 404 时重发。前提：该模块已装进状态目录的 `bin`（没装则静默跳过） | 不入队；失败的提交只靠原有的保留队列重试 |
| `EVOLVING_PROFILE_SPOT_CHECK` | 关 | 启用 `scripts/ep-spot-check.py`（对最近轮次分层随机抽样，由你自己判"好 / 无关 / 有害 / 漏了"）。不设该变量时工具以退出码 3 退出、什么都不读 | 工具拒绝运行 |
| `EVOLVING_PROFILE_RANDOM_AUDIT` | 关 | 允许 `scripts/ep-random-audit.py plan --apply` 把按哈希选出的 5% 高置信候选（分数 ≥ 0.8）追加进抽审清单（只记编号与置信依据，不记候选正文）；不带 `--apply` 只出报告。不碰读路径 | 只出报告 |
| `EP_STATUS_PROJECTION_TEXT`、`EP_STATUS_PROJECTION_MAX_BYTES` | `on`、98304 | 状态服务的 7.0 投影每项只给截断的一句话；`off` 只剩编号。每个投影有体积上限（最长的列表逐步折半并带 `truncated: true`） | 只剩编号 |
| `EVOLVING_PROFILE_API_LLM_ESTIMATE_MISSING_USAGE` | **开** | 成功的模型调用应答里没有 token 用量时，按字符数估算（约 3 字符 1 token，与脚本侧统一入口同一口径）并在账上标 `usage_estimated`；失败的调用从不估算 | 设为 `0`/`false`/`off`/`no`：这类调用照旧记空，每日预算和主备用量都不计入。需重启 API |

### 12.1 主模型与备用模型的 token 用量（`GET /api/ep7/budget` 的 `member_usage`，控制台"主供应商与备用供应商"页）

每次模型调用的账本行都写明它由供应商链里的哪一个成员应答。账本沿用现有两处：API 内部的调用写 `llm_requests`（新键放在 `metadata` 里：`member_slot`、`member_role`、`via_fallback`、`usage_estimated`，不需要迁移），其余调用写 `state/offledger-llm-usage.jsonl`（新键：`provider`、`slot`、`role`、`via_fallback`；失败的调用现在也会从请求体里补上 `model`，不再出现无名模型）。槽位 0 是主供应商，1 起是备用，顺序与设置里 `providers` 的列表一致。`role` 取 `primary`、`fallback` 或 `other`（调用的是链外的东西，如场景覆盖模型、评审接口）。`via_fallback` 为真表示这次调用是前面成员失败后才轮到的，或故障转移模式下由后面的成员应答。走脚本侧统一入口的调用，按"接口地址 + 模型名"对上供应商链。

`member_usage` 有三个窗口（`today`、`d7`、`d14`，按 `EVOLVING_PROFILE_TZ` 的自然日，默认 Asia/Shanghai）。每个窗口给供应商链上每个成员一组（输入、输出、合计 token，调用数、失败数、由回退产生的调用数、token 为估算值的调用数），外加三个特殊组：`fallback_unspecified`（旧记录只能判到"几个同名备用之一"）、`other`（链外模型）、`legacy_unclassified`（"未归类（旧记录）"：旧记录的模型名对不上任何已配置的供应商，或同时对上主和备用；绝不并进主模型），以及用量最大的 12 个模型。备用地址填成文档页面的，标为 `disabled` 并给出原因。API 库或脚本日志读不到时，`complete` 为 false，`sources` 写明哪一处读不到。旧记录没有槽位，按模型名对照当前设置归类。脚本日志只保留约两天，更早的窗口里只有 API 库里的那部分。

## 13. 数据库迁移

| 文件 | 是否必须 | 说明 |
| --- | --- | --- |
| `api/evolving_profile_api/alembic/versions/a7c1d2e3f4b5_supersession_columns_in_alembic.py` | 建议；对已有取代列的库是空操作 | 把 6.2.3 用独立 SQL 加的取代列纳入 alembic 链；幂等；降级是空操作 |
| `api/evolving_profile_api/alembic/versions/b8d2e4f6a1c3_memory_unit_warm_in_alembic.py` | 建议执行；幂等 | 把暖层表纳入迁移链（只在缺表时创建），并加外键 `memory_unit_warm.unit_id → memory_units.id ON DELETE CASCADE`（`NOT VALID`）：之后的删除会级联，已经孤立的行在 `api/tools/clean_warm_tier.py --apply` 标记之前不受检查。降级只删约束、不删表。需要先有 `a7c1d2e3f4b5` |
| `events/ddl/002_forward_intents.sql` | 仅 `EP_FORWARD_INTENTS` **且** `EP_FORWARD_INTENTS_STORE=db` 时 | 前瞻意图表；不幂等（第二次执行报 "already exists" 并整体回滚）；回退：对三张表 `DROP TABLE` |
| `events/ddl/003_proactive_decisions.sql` | 仅把主动决策日志写进库时（可选） | 默认写追加文件 |

## 14. 工具暴露、宿主身份与发版工具

| 名称 | 默认 | 作用 | 关掉的后果 |
| --- | --- | --- | --- |
| `EVOLVING_PROFILE_TOOL_SURFACE_MODE` | 未设（= `legacy`） | 宿主看到哪份 MCP 工具清单：`legacy`（原有工具）、`both`（新旧都列，旧工具描述指向新入口）、`facade`（四个入口 `ep_find`、`ep_read`、`ep_status`、`ep_write`；第二轮起全部写类工具并入 `ep_write`）。旧名在任何模式下都能调用。优先级：本变量 > `tool-surface.json` 里该宿主的值 > 其 `default` > `legacy`；非法值回落 `legacy` | `legacy`：原有工具清单 |
| `EVOLVING_PROFILE_TOOL_SURFACE_CONFIG` | 状态根目录下的 `tool-surface.json` | 按宿主选暴露方式的文件路径，如 `{"default": "legacy", "hosts": {"codex": "both"}}` | — |
| `EVOLVING_PROFILE_TOOL_ROUTER_MODE` | `auto` | `auto`：内部路由器决定 `ep_find` 查哪几类记忆；`all`：不判别，五类主来源全查 | — |
| `EVOLVING_PROFILE_POST_COMPACT`、`EVOLVING_PROFILE_COMPACT_SEQ` | 由 Claude 桥接设置 | 压缩后第一次提问时设为 `1` 与递增序号；读路径可据此拼交接卡 | 不设：没有压缩后信号 |
| `EVOLVING_PROFILE_API_LLM_FALLBACK_BREAKER_FAILURES` | `3` | 备用模型成员（第 1 位起）连续失败多少次后跳过一段冷却时间、到期只放一次探测；地址明显是网页的备用成员永远不调用。主模型不受限 | `0` 关闭熔断，备用成员每次轮到都会被尝试 |
| `EVOLVING_PROFILE_API_LLM_FALLBACK_BREAKER_COOLDOWN_SECONDS` | `600` | 熔断打开后的第一段暂停时长；探测失败每次翻倍，最长 6 小时 | 熔断开启时才读 |
| `EVOLVING_PROFILE_BACKUP_CATCHUP_WINDOW_MINUTES` | `1200` | 备份脚本 `catchup` 模式：已有比这更新的完整备份集时直接跳过（不写回执） | 用 `daily` 模式则总是备份 |
| `EVOLVING_PROFILE_AGENT_NAME` | 未设 | 只用于归因的调用方名称（不触发宿主命名空间绑定） | 归因回落到 `unidentified:<入口名>` |
| `config/trace-retention.json`（状态根目录，可选） | 内置默认 | 覆盖 `scripts/ep-trace-lifecycle.py` 的保留策略：回执轨迹 180 天后压缩（不删）；评测结果保留；worker 运行归档超过 90 天只列删除候选，加 `--enable-delete` 才放行 | 用默认 |
| `benchmarks/run_7_0.py` | dry-run | 打印命令、API 开关组合与预估词元；只有同时给 `--execute --budget-tokens N --api-started-with 组合` 才会运行，一次一个组合，对独立的 API 实例 | 不运行 |

## 15. 读路径接线：宿主上限、分档、压缩后交接卡（钩子 / MCP 进程的环境变量）

这些在 7.0 前几条线里实现，后来才接进读路径。钩子每次现起进程，改了下一轮就生效；MCP 适配器要等宿主重连才加载。

| 名称 | 默认 | 作用 | 关掉后 |
| --- | --- | --- | --- |
| `EVOLVING_PROFILE_HOST_FIT_DEGRADE` | **开** | 一轮注入超出宿主上限时，按固定顺序缩小，而不是让宿主盲目截断：已送达的固定块先换成一行标记，再走原先的四步压缩，再缩任务状态值、低置信预览（只留关键句）、偏好改成只列编号、按置信度从低到高减候选，最后才是按行边界的硬截断。绑定头、交接卡、路由尾部永不丢，末尾一行说明有几条候选没展开、可用工具读取。上限取自 `config/host-capabilities.v1.json` 的 `limits.inline_context_chars`（或内置表），结果保证不超过它 | 只剩原先的四步（不保证不超限） |
| `EVOLVING_PROFILE_HOST_FIT_UNKNOWN_LIMIT` | 未设（= 不限） | 宿主能力矩阵、设置与内置表里都没有上限的宿主，**默认不设上限、不降级**（早先的默认是 9000 字符）；想给未知宿主一个保守值就设成字符数，如 `9000`；`0` 与未设相同 | 未设：未知宿主不限长，超出的部分由宿主自己截断 |
| `EVOLVING_PROFILE_MODEL_TIER_DELIVERY` | 关 | 投递参数（条数、字符预算、预览长度、使用说明长短、路由措辞、偏好展开条数、低置信是否展开）按模型能力分档（`config/model-tiers.json`）取；模型 id 先做归一化，认不出的模型落中档（等于当前 `annotate` 的值）。前提：宿主要传模型 id（不传的宿主钩子只会落中档）。回执轨迹会记 `delivery_tier`、`tier_layer`、`tier_basis`、`tier_model`。**默认关的原因**：只在检索命中上量过（强档开发集不降、留出集略升，单次、在噪声范围内，体积约增一成），没有按模型的回答质量对照；强档把路由改成"建议"措辞，与强路由收紧叠加后几乎没有"必须"级路由；桥接层补丁（模型来源）没装时多数模型识别不出、落中档，等于没开 | 所有模型取 `annotate` 的值 |
| `EVOLVING_PROFILE_MODEL_TIER_FORCE` | 空 | `strong`、`medium`、`weak` 强制某一档，且视为分档开关已开；评测时用 | — |
| `EVOLVING_PROFILE_RECALL_POLICY_PATH` | 仓库里的策略文件 | 读另一份 `recall-policy.json`（例如 `model-tiers.py calibrate` 写出的副本），不碰真正的那份 | 用仓库里的文件 |
| `EVOLVING_PROFILE_POST_COMPACT_HANDOFF` | **开** | 上下文压缩后的第一条提问（Claude 桥接设 `EVOLVING_PROFILE_POST_COMPACT`；Codex 报 `source=compact`），在固定前缀之后注入 `events/handoff.py` 的交接卡：目标、禁令（永不截断）、决定、进展、下一步、已否决的路。没有会话纪要时由原始事件拼出并标注降级（`EP_HANDOFF_RAW_FALLBACK`）。找不到模块或失败则什么都不注入、不影响其他 | 不注入交接卡（已送达块的账本照常清零） |
| `EVOLVING_PROFILE_HANDOFF_RECEIPT` | **开** | 每张交接卡之后往 `audit/handoff-card-receipts.jsonl` 追加一行只含元数据的回执（时间、会话 id 哈希、宿主、来源、各栏条数与字符数、正文哈希），`GET /api/ep7/handoff` 读它 | `0` 不写回执 |
| `EVOLVING_PROFILE_HANDOFF_RECEIPT_BODY` | 关 | `1` 才把卡片正文也写进回执（正文可能含个人内容，所以默认关） | 只有元数据 |
| `EVOLVING_PROFILE_HOOK_ROUTE_ALIGN` | **开** | 钩子的路由提示判为"召回"或"研究"，但内部工具路由器看出偏好或过程经验意图时，提示改点 `user_preference` 或 `agent_recall`；回包里保留原判断 `probe_route` | 用原提示 |
| `EVOLVING_PROFILE_PREFIX_TURN_SPLIT` | **开** | 把每轮都会变的行（知识平面的"本轮…"提示行、导航地图里随入库变化的实体/主题/待整理计数）从逐字节稳定的固定前缀里移到中段，让前缀跨轮保持相同 | 不拆 |
| `EP_UTILITY_ANNOTATE` | **开** | 效用信用库存在时，给每条候选加紧凑的 `utility_hint`（只标注：不过滤、不改顺序）。库不存在就不建连接 | 不加提示 |
| `EVOLVING_PROFILE_MCP_CLIENTINFO_HOST` | 关 | MCP `initialize.clientInfo` 的名字是否可用来推宿主。关：只记进 `mcp_initialize_prepared` 回执（名字与宿主的映射还没有日志佐证） | 只记录 |
| 请求头 `X-EP-Host`、`X-EP-Host-Model`、`X-EP-Synthetic` | 发送 | 共用客户端与控制器对每个 API 请求都带；`X-EP-Synthetic` 只在评测或探针流量上带。API 侧是 `HOST_ATTRIBUTION` / `AUDIT_SYNTHETIC_MARK`（第 1 节）；MCP 宿主兜底记 `unidentified:mcp_controller`，不再是 `unknown` | 关掉相应 API 开关则忽略这些头 |
| `EVOLVING_PROFILE_TOOL_SURFACE_MODE`（第 14 节） | `legacy` | 设 `both` 或 `facade` 时，钩子的使用说明换成简短的四入口契约，路由提示改用新名字（`both` 另附旧名）；`legacy` 与之前逐字节相同。**默认不切换：第二轮之后命中与直调持平，但观察期与说明文件同步没做，步骤与回退见[部署文档](DEPLOYMENT-中文.md#工具入口切换)，原因见 [KNOWN-LIMITATIONS-中文.md](KNOWN-LIMITATIONS-中文.md)** | `legacy` |
| `EP_STRIP_REMINDER_REQUIRES_DELIVERY` | 关 | 共享的宿主块剥离模块（`host-adapter/lib/host_block_strip.py`，Codex 与 WorkBuddy 的读取器、Claude 桌面端转换器共用）对开头的 EP 或 `system-reminder` 块一律剥；对消息中段、结尾的 EP 块，只在能对上本会话的送达记录（已送达的 `check_id`，或整块哈希）时才剥。宿主追加的 `system-reminder` 块没有送达记录，所以默认仍按旧规则（只要出现在行首就剥，代码围栏里的除外）。设 `1` 让它们也走送达规则：你有意贴的样例就会保留，代价是消息中段由宿主追加的提醒也不再从记录里去掉 | 对 `system-reminder` 用旧规则 |

本版还有几项没有开关的改动：Claude 桥接的"压缩后第一条提问"信号；未闭合的开头块不再让整条用户消息被丢；是否算压缩续接摘要以宿主的 `isCompactSummary` 标志为准（开头那句话只在紧跟压缩边界时才算），算的话就不当作用户原话记录。

## 16. 评审修复之后新增与补登的开关

下面的开关在前几节的整理之后才合入，或登记表里有而前几节没写。钩子进程每次现起、改了下一轮生效；MCP 适配器靠代码指纹热重载或等宿主重连。

| 名称 | 默认 | 作用 | 关掉后 |
| --- | --- | --- | --- |
| `EVOLVING_PROFILE_INSTRUCTION_DEDUPE` | `auto` | 使用说明书进送达账本去重：压缩后重送一次，之后只剩一行带版本与哈希的标记，说明书改版或每 12 轮重送。`auto` 只对 Claude 系宿主；`1` 对所有宿主；`0` 每轮整段到场 | `0`：每轮整段重发 |
| `EVOLVING_PROFILE_STATE_ROOT` | 未设（= 家目录下的状态目录） | 钩子与适配器的审计、回执、任务状态根目录，调用时读取；配置里写成 `~/.evolving-profile/...` 的路径视为默认并随它改走，显式绝对路径以配置为准 | 未设：用默认状态目录 |
| `EVOLVING_PROFILE_LOW_CONF_TOP_RANK` | 0（关） | 设 N：低置信候选里检索名次前 N 的按正常预览给，其余仍给 `low_confidence_preview_chars` 的短预览；也可用 annotate 设置里的 `low_confidence_top_rank`。**对照评测里命中没有变化、体积多约百分之四，没有收益证据，建议保持关闭** | 全部低置信候选用短预览 |
| `EVOLVING_PROFILE_FACADE_LIFECYCLE` | **开** | 四入口各通道默认隐藏已被取代的记录；盘点通道按 id 只读补查取代链（查不到标 `lifecycle_unchecked`）；问历史值或带 `include_superseded` 时旧值放进 `history`；带 `as_of` 而通道不能原生按时点检索时按记录时间后过滤；纪要与原文片段标来源类别 | `0`：回到第一轮的行为 |
| `EVOLVING_PROFILE_FACADE_COMPACT` | **开** | 跨通道按 id 去重（`also_via`）、逐字相同预览合并、公共字段提到包头、文档 id 换别名、非主通道长预览取关键句；评测体积按宿主投影计 | `0`：不去重、回完整 JSON |
| `EVOLVING_PROFILE_FACADE_CHANNEL_TIMEOUTS` | `primary=0,aux=4` | 每个通道的独立时限（秒，0 不限）：主通道不限时，辅助通道 4 秒；也接受 JSON，可按类覆盖如 `process=3`；超时的通道记入 `coverage.timed_out`，整体 `partial`，`next` 给补查建议。只在暴露方式 `both` 或 `facade` 下经 `ep_find` 生效 | `primary=0,aux=0`：全部不限时 |
| `EVOLVING_PROFILE_FACADE_CHANNEL_LOG` | **开** | 每次入口调用除主记录外，按通道追加一行 `record_type=facade_channel` 的子记录（耗时、返回条数、是否超时与失败；参数只记名字、类型、长度） | `0`：只写主记录 |
| `EVOLVING_PROFILE_COVERAGE_STRICT` | **开** | 钩子路由的强提示（"必须穷举检索"）门槛：只有"枚举词加过往活动词"、"时间段加盘点动词加对象"、"一共多少个会话或项目"、会话定位等问法才给强路由，其余降为一行弱提示（登记名 `coverage_route_strict`） | `0`：回到旧门槛（盘点词加历史词即强路由，误触发多） |
| `EVOLVING_PROFILE_HOOK_RELEVANCE` | `demote` | 钩子注入候选与主动检索共用相关度分类：`demote`（默认）标注并把"分类器判无关且词面零重合"的候选预览压到 48 字、加"弱关联"编号、排后，不丢弃；`demote_all` 把分类器判无关的都降级（更激进，会误降相关候选，默认不用）；`annotate` 只标注不降级；`off` 关（登记名 `hook_relevance_annotate`） | `off` |
| `EVOLVING_PROFILE_SPEECH_ACT_RANK` | `on` | 自动（钩子）召回把只问过一次的提问、催促排到其他候选之后，并为前 3 条各带出同一轮里助手的回报（标明未经用户确认），不丢弃；用户问“我当时怎么说的”时不调整。`order` 只调顺序不查库；`off` 关（登记名 `hook_speech_act_rank`） | `off` |
| `EVOLVING_PROFILE_MEMORY_BACKGROUND` | `on` | 用户的短句记忆（80 字以内）送达时附上提炼时写的一句说明，标明是 AI 概括、非原话；只用空余篇幅，30 字以内的碎句例外（登记名 `memory_remark_background`） | `off` |
| `EVOLVING_PROFILE_BARE_COMMAND` | `on` | 没有自带对象的短指令（“按顺序修并上线”）只送同会话、同项目或同主题的记忆，其余带编号记为暂缓；提问、点名了对象的话和删除类指令不收窄（登记名 `hook_bare_command`） | `off` |
| `EVOLVING_PROFILE_SEARCH_SKIP` | `certain` | 哪些提问不查事实记忆：问候、算术、翻译或改写现成文字、明说只用当前材料、没有自带对象的短指令、问当前进度。旧规则按字词猜“已经够用”的其余提问照常检索，送不送由重排模型裁定；用户禁用记忆始终有效；重排裁定关掉时退回旧规则（登记名 `search_skip`） | `guess` |
| `EVOLVING_PROFILE_RELEVANCE_JUDGE` | `on` | 自动（钩子）召回由本机重排模型最后裁定相关性：取 0.1 分以上最高的 8 条（盘点类 14 条），只因“不相关”或按字词猜主题被规则拒掉的也能入选；短于 25 字的提问点名了对象才打分；因猜测提问类型（找原话、采购规则、改文档）被拒的需 0.3 分以上；范围、来源、冲突类拒绝不变；拿不到分数时按规则（登记名 `hook_relevance_judge`） | `off` |
| `EVOLVING_PROFILE_TOOL_JUDGE` | `on` | 主动检索工具：本机重排模型给前 60 条候选排序并标置信度，无关的只留编号、日期和短预览。拿不到分数时保持检索名次（登记名 `tool_judge`） | `off` |
| `EVOLVING_PROFILE_DELIVERY_VALUE` | `on` | 自动召回：话题相关但没有信息的记忆不送，按文字特征（用户自己的旧提问、是否附答复、与本轮重合、新内容多少、是否重复）加重排分估计；每轮至少留最好的一条，规则、长期要求和“找我原话”不受影响，导入归档的旧副本需 0.7 分；别的工作目录里的要求或状态加一行提醒（登记名 `delivery_value`） | `off` |
| `EVOLVING_PROFILE_ASK_OUTCOME` | `on` | 自动召回：在用户以前提的要求下面附一行当时那轮最终答复的开头（最多 150 字、每轮最多 4 条），取自工作账本，标明是 AI 自述、未核实，只给裁判打到 0.3 分以上的旧要求附，只用剩余篇幅；记忆达到 8 条时最靠前的两条保证附上，末尾一两条让位（登记名 `ask_outcome`） | `off` |
| `EVOLVING_PROFILE_RELEVANCE_SUBTOKENS` | **开** | 相关度比对时把带下划线、连字符的复合词拆成子词，提问里只写其中一段也能对上 | `0`：按整词比对 |
| `EVOLVING_PROFILE_FOLD_SAME_TEXT` | **开** | 规范化空白后正文相同的候选只留一条（置信最高、名次最靠前），其余记 `same_text_count` 与最多 5 个 `same_text_ids`；只在返回集合内部折叠 | `0`：回到只留第一条 |
| `EP_DESKTOP_SESSIONS_DIR` | 未设（= 桌面端会话记录的系统默认目录） | Claude 桌面端桥接取模型标识的第三个来源：桌面端自己的会话记录（每会话一个 `local_*.json`，只读）；目录或格式不对静默跳过 | 目录不存在即不用 |
| `EP_LEDGER_BRIDGE_ROLE_ATTRIBUTION` | **开** | 账本桥接（Antigravity、豆包）提交时每个消息块头带序号与时间、条目带 `source_attribution_required=role_quote_v1`，`is_automated` 的行不再提交；API 据此保存说话人角色 | `0`/`false`/`off`：回到旧格式（记忆没有角色，读时归为旧数据） |
| `EP_RETAIN_SKIP_INHERITED` | **开** | 分叉会话从原会话复制来的历史，只要原会话的转录与入库进度能证明已经送过，就不再重复提交；拿不准的和分叉之后的消息照常提交 | `0`/`false`/`off`：复制来的历史重新提交 |
| `EP_RESEARCH_INVENTORY_RECONCILE` | 模块默认开（`1`） | 盘点类提问在语义检索之外并行跑全量枚举与实体清单通道，合并去重，回包带 `coverage`。**登记表标未接线：线上 `user_research` 还没有调用它**，目前只有评测运行器（`memory-eval.py --inventory-reconcile on|off`）生效 | `0`：盘点题只走语义检索 |
| `EP_RESEARCH_INVENTORY_UNITS_BACKEND` | `fast` | 枚举通道的后端：`fast` 只跑记忆单元分区（约 1 秒）；`exhaustive` 走与 `ep_exhaustive_search` 完全相同的实现（更慢，同一集合） | — |
| `EP_EVENTS_DIR` | 未设 | 前瞻意图与主动判断模块（`events/`）的查找目录；不设时依次找仓库、运行侧 | 取不到就静默跳过 |
| `EP_EVENTS_DSN` | 未设（用 API 的环境文件） | `events/backfill_is_automated.py` 连事件库的 DSN | — |
| `EP_EVAL_GATE_SKIP`、`EP_EVAL_GATE_TIMEOUT` | 未设、180 | 评测门禁 pre-push 钩子：设 `1` 跳过；门禁最长等待秒数，超时放行 | — |
| `EVOLVING_PROFILE_GUIDANCE_SEMANTIC_MODE` | `centered` | 偏好嵌入先做均值中心化再比相似度；`raw` 不中心化（登记表 `guidance_semantic_centering`） | `raw` |
| `EVOLVING_PROFILE_ACCESS_MODE` | 由宿主接入脚本写成 `read-only` | 宿主侧只能读取记忆；安全类，不提供关闭 | — |
| `admissionContractMode`（`recall.py` 读的配置键） | `shadow` | 候选准入契约：`legacy`、`shadow`（只记录不生效）、`enforce` | `legacy` |
| `max_candidates`（`guidance_entry.py`） | 6 | 注入给出的偏好候选上限（上限 20） | 调大 |
| `defaults.recall_policy.advanced.adaptive_enabled`（`config/recall-policy.json`） | true | 结果为空或太窄时，给出允许的放宽检索路径提示 | `false` |
| `EVOLVING_PROFILE_BANK_ID` | 未设 | host-adapter、控制器与盘点通道使用的主库编号。解析顺序：本变量，其次 `EVOLVING_PROFILE_GUIDANCE_CONFIG` 指向文件里的 `bank_id`，再其次状态目录下 `guidance-v1/guidance-v1.json` 的 `bank_id`。都没有时，需要主库的工具调用报明确错误，不再使用默认值（知识库引用核查沿用的旧 `DEFAULT_BANK` 语义不变） | 显式设置，或提供 guidance 配置 |
| `EVOLVING_PROFILE_GUIDANCE_CONFIG` | 未设（= 状态目录下 `guidance-v1/guidance-v1.json`） | 没设 `EVOLVING_PROFILE_BANK_ID` 时，从这个 guidance 配置文件里读 `bank_id` | — |
| `EP_SCAN_PERSONAL_BANK`（`scripts/scan-release-secrets.py`） | 未设（= 按适配器的方式去读） | 发版扫描在仓库里查找的主库编号；没设时扫描自己从状态目录读，并另外标出"名字-memory-…-日期"形的通用库编号。读不到编号时打印"未检查个人库编号"，`release-check.py` 记警告 | — |
| `EVOLVING_PROFILE_API_RECALL_QUERY_REWRITE`、`..._DAILY_CALLS`、`..._EXPECTED_SECONDS` | 关、300、5 | 让查询改写在线上生效的三行 API 环境文件配置（语义见上面第 3 节）：全局开关、按进程计的每日调用上限、时限保护预留的额外秒数。只有主动检索选入，钩子侧注入永远不改写。预计秒数建议设成你在被触发的题上实测的额外耗时（默认值在机器忙时略乐观）。要重启 API 才读到 | 删掉这几行或把开关设为 false，再重启 API |
| `EVOLVING_PROFILE_API_RECALL_DENSE_V2`、`..._MODEL_PATH`、`..._SYNC_SECONDS`，以及 `EVOLVING_PROFILE_API_RECALL_FUSION_WEIGHTS` | 关、`~/.evolving-profile/models/embeddinggemma-300M-Q8_0.gguf`、300、空 | 让第二路语义检索在线上生效的 API 环境文件配置（语义见上面第 1 节）；同时把融合权重设成 `graph:0.5,semantic:0.6,semantic_v2:0.6`。API 若设了 `EVOLVING_PROFILE_API_RUN_MIGRATIONS_ON_STARTUP=false`，要手动跑一次迁移才会建副表。要重启 API 才读到 | 把开关设为 false 并重启 API；副表可以留着，也可以用 `alembic downgrade` 删掉 |

## 17. EP 自有开关文件（`<状态根>/config/switches.env`；代码在 `host-adapter/lib/ep_switch_file.py`）

钩子进程、MCP 适配器和调度脚本的开关都从进程环境读，而进程环境来自宿主（Claude Code 的 `settings.json`、Codex 的 `config.toml`）或 LaunchAgent。这个文件是 EP 自己管的一层：不改宿主配置也能打开开关。它只提供“能设”，不改任何开关的默认值。

- 位置：`<状态根>/config/switches.env`（状态根取 `EVOLVING_PROFILE_STATE_ROOT`，缺省 `~/.evolving-profile`）。带说明的示例：`config/switches.env.example`（全部注释掉）。
- 格式：`KEY=VALUE` 行、`#` 注释、空行；可带 `export` 前缀和成对引号。
- 收哪些键：只收 `EP_` 或 `EVOLVING_PROFILE_` 开头的名字。像密钥、连接串、地址、路径的键（含 `KEY`、`TOKEN`、`SECRET`、`PASSWORD`、`DSN`、`DATABASE`、`BASE_URL`，或词 `URL`、`PORT`、`ROOT`、`DIR`、`PATH`、`FILE` 等）、进程标识（`EP_SYNTHETIC_TYPE`、`EVOLVING_PROFILE_BANK_ID` 等）以及像网址或路径的取值一律跳过。密钥仍放在各自的环境文件里。
- 优先级：按 `setdefault` 生效——进程环境里已有的（宿主、LaunchAgent、启动脚本设的）永远优先。状态服务的开关投影里这一层叫 `ep_switch_file`（“EP 开关文件”），排在 LaunchAgent 之下、启动脚本 `${X:-默认}` 与登记表默认值之上；生效值来自这一层时如实标出。
- 谁读：六个钩子入口（`session_start.py`、`recall.py`、`pre_tool_use.py`、`post_tool_use.py`、`pre_compact.py`、`retain.py`）、`evolving_profile_controller_mcp.py`、`ep` 命令，以及 `events/` 的调度入口（`replay.py`、`ledger.py`、`entity_state.py`、`summarize.py`、`summarize_pending.py`、`proactive_replay.py`）。v6 调度守护进程不改自己的环境，每次派生任务时重读文件补给子进程，所以改了不用重启守护进程。API 进程不读（它有自己的环境文件）。
- 何时生效：钩子下一轮；MCP 适配器新会话（或重启后）；调度任务下一次运行。
- 出错时：文件不存在等于这一层未设置；读不了或有坏行都不会让钩子失败，坏行跳过并在 `ep switch list` 里列出。
- `EVOLVING_PROFILE_SWITCH_FILE`（只能在进程环境里设）：`off`/`0` 关掉这一层，设成路径则改读那个文件。

```bash
ep switch list            # 文件里的值、是否被进程环境覆盖、跳过的行
ep switch get EP_FORWARD_INTENTS
ep switch set EP_FORWARD_INTENTS 1     # 校验键名与取值，原子写入，旧文件备份为 switches.env.bak-<时间戳>（留 10 份）
ep switch unset EP_FORWARD_INTENTS
```

回执轨迹、登记表条目统计的口径：登记表条目数按 `host-adapter/mechanism-registry.py list --json` 的条数算；"带下线条件"指有到期日（`model_workaround` 类的 90 天复验），不等于有关闭开关。

## 18. 7.1 新增的开关

| 开关 | 位置 | 默认 | 作用 |
|---|---|---|---|
| `EP_HUMAN_CHECKUP` | 环境变量 / 开关文件 | 开 | 人工体检队列总开关；队列不拦任何自动流程 |
| 分诊规则、每周上限、过期天数、`prompt.live_questions` 等 | `config/human-checkup.json` | 见文件 | 每条规则可单独关；现场补测默认关 |
| `flywheel.judge_checkup_schedule` | 知识平面配置 | 关 | 每周裁判体检 |
| `flywheel.judge_checkup_gate` | 知识平面配置 | 关 | 体检不过或过期时暂停新的自动修订并重测 |
| `EVOLVING_PROFILE_MECHANISM_FIRE_LOG` | 环境变量 | 开 | 机制触发日志，只记录 |
| `EVOLVING_PROFILE_CONTEXT_INDEX_STORE` | 环境变量 | 跟随库内记录 | 会话纪要目录存在哪里：`sqlite` 或 `json`。不设则跟随库里记录的状态，首次写入自动迁移；回退用 `host-adapter/context-index-store.py rollback` |
| `EP_MECHANISM_ABLATION` | 环境变量 | 开 | 每晚逐个关掉机制做对比（看结果：`ep mechanisms report`；预算在 `config/utility.json` 的 `mechanism_ablation`）。`0` 停测 |
| `EP_MECHANISM_AUTO_RETIRE` | 环境变量 | 开 | 证据表明某机制对强档已无帮助时自动对强档关掉。`0` 只给建议 |
| `EP_MECHANISM_RETIRE` | 环境变量 | 开 | 已退役的机制是否生效。`0` 立即全部恢复；恢复单个用 `ep mechanisms restore <id>` |
| `EP_ENTRY_PREF_RELEVANCE` | 环境变量 | 开 | 只展开与本轮相关的候选偏好。`0` 全部展开 |
| `revisions.revision_lineage_cleanup` | 知识平面配置 | 关 | 撤销修订时清理依赖它的后代 |
| `revisions.revision_watch` | 知识平面配置 | `off` | 修订生效后盯梢；`shadow` 只记录 |
| `EP_EVAL_EQUIVALENTS` | 环境变量 | `auto` | 评测等价出处旁挂文件；`off` 关闭 |
| `EP_EVAL_SEALED_LIMIT` | 环境变量 | `12` | 封印题一批最多使用次数 |
| `prohibition_tiers` | `guidance/preference_governance.json` | 关 | 禁令分档 |
| `promotion_independent_evidence` / `promotion_same_slot_check` / `one_off_marker_scan` | 同上 | 关 | 偏好升级三条硬规则 |
| `EVOLVING_PROFILE_PACK_NEAR_DUP_FOLD_ENABLED` | 环境变量 / 开关文件 | 关 | 打包时折叠近似重复 |
| `EVOLVING_PROFILE_PACK_ITEM_QUOTA_ENABLED` | 环境变量 / 开关文件 | 关 | 打包时单条限长 |
| `EVOLVING_PROFILE_HEDGED_FORMAT` | 环境变量 / 开关文件 | `off` | 把不确定写进句子的注入格式；可填宿主列表 |
| `judge_scale_v2.enabled` / `sampling_split.enabled` | `config/utility.json` | 关 | 夜间对照的多维量表裁判与两队列选样 |

说明见 [CHANGELOG-7.1.md](../CHANGELOG-7.1.md)。
