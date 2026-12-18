# EP 7.0 发版清单（上线顺序、验证命令、回滚入口）

放在 `scripts/` 里，等文档那条线之后再挪进 `docs/`。每一步给出"做什么、怎么验证、失败怎么办"。
所有"只读检查"类命令都可以随时重跑；带 **【写】** 的步骤会改运行目录、数据库或服务，由调度者执行，并先备份。

## 0. 一页总览

```
冻结 → 总检查(只读) → 备份 → 迁移演练 → 代码上线 → bin 脚本上线 → 开关 → 重启 → 验证 → 探针与保留 → 基准与评测 → 发布
```

任何一步失败：停下，按第 6 节回滚，不要在失败状态上叠加下一步。

## 1. 发版前：一条命令看全貌（只读）

```bash
python3 scripts/release-check.py                       # 全部步骤，人读一页汇总
python3 scripts/release-check.py --json --out /tmp/rc.json
python3 scripts/release-check.py --only parity,secrets,placeholders,version   # 只跑快的几项
python3 scripts/release-check.py --jobs 3              # 单元测试目录并行
```

十步各自的含义、通过条件和常见"现在会不通过"的原因：

| 步骤 | 通过条件 | 发版前应当满足 |
| --- | --- | --- |
| `parity` | 源码仓与运行副本无未接受差异、无语法错误 | 先把运行副本同步到位（第 4 节），再看 |
| `secrets` | 扫描无命中 | 测试里的密钥样例用字符串拼接，不写整串 |
| `mechanisms` | 登记表与代码里的开关一一对应、无到期未复验 | 新增的环境开关都要登记 |
| `llm-single-entry` | 守门测试通过（无直连模型接口） | — |
| `unit:*` | 各目录单元测试通过；已知既有失败（白名单，见输出）不算 | `unit:api` 用相对 `release/6.2.11` 有改动的测试，带 xdist 替身，连独立测试库 |
| `eval-gate` | 默认跳过；发版时 `--with-eval --eval-baseline <上一版结果.json>`，全量、与基线比不改坏 | 约 25 分钟、0 模型 token；证据不足按不通过处理（`--eval-insufficient-ok` 才降为注意） |
| `placeholders` | 文档里"待发版补"与"TBD-AT-RELEASE"两类占位清零 | 发版当天由文档那条线填版本号、日期、工具收敛最终状态 |
| `version` | `VERSION`、`CHANGELOG-7.0.md` 版本头、`config/release-manifest.json` 的 `product_version` 三处一致 | 同时改，改完再跑 |
| `migrations` | 库内 alembic 版本等于仓库 head；落后给"注意"并报告待执行数；库比仓库新或不在链上则不通过 | 只报告，不处理；迁移走第 3 节 |
| `services` | API、worker、controller、status、console 五个常驻服务响应正常 | 重启后重跑 |
| `freshness` | 常驻进程与 MCP 适配器已加载最新代码与配置（未生效只是 warn，按输出里的命令让它生效） | 重启服务或宿主重连 MCP 后重跑 |
| `backup-coverage` | 状态目录里的 7.0 文件都在备份清单，或登记为"有意不备份" | 新增状态先改 `ep7_state_paths.py` |

补充（沿用既有脚本，`release-check` 没有重复包含）：

```bash
python3 scripts/release-preflight.py --json
./scripts/verify-package.sh
```

## 2. 上线前备份（【写】）

```bash
~/.evolving-profile/bin/evolving-profile-backup.zsh daily --dry-run      # 先看范围
~/.evolving-profile/bin/evolving-profile-backup.zsh daily                 # 数据库 + 数据旁路（含 7.0 新状态）
```

验证：`logs/backup-run-receipts.jsonl` 最后一行 `completed`；`backups/managed/daily/` 里有 `SHA256SUMS-*`、`*.data-manifest.json`；
manifest 的 `ep7_state.included_tree_and_config_files` 大于 0，`config_skipped_for_secret_like_content` 为空或可解释。
7.0 新状态（题库、评测结果、效用账本、轮次轨迹、模型分档、机制状态、知识库治理账本、偏好评审队列与回填目录）都在加密的旁路档里：
tar 模式经 `openssl enc -aes-256-cbc -pbkdf2` 用钥匙串里的密钥加密后明文被删除；`sidecar_format=cas` 时是 AES-256-GCM。

## 3. 数据库迁移（【写】，【需继续】）

```bash
python3 scripts/release-check.py --only migrations      # 报告：库内版本、仓库 head、待执行数
```

只读副本先演练；单事务；前后计数对账；回滚语句随包交付（见 PRD 第 10 节）。本清单不规定迁移命令，迁移方案以迁移工作包为准。

## 4. 代码上线（【写】，调度者）

不依赖仓库外的任何工具：按下面的步骤手工或用自己的脚本做都行，关键是**每个文件上线前先留备份，并按固定格式写一份清单**，回滚计划（第 6 节）读的就是这份清单。

```bash
export DEPLOY_ROOT=<备份根目录，放在仓库之外>        # 回滚计划用 EP_DEPLOY_MANIFESTS_ROOT 或 --manifests 指向它
STAMP=deploy-$(date +%Y%m%d-%H%M%S); mkdir -p "$DEPLOY_ROOT/$STAMP"
git diff --name-status <BASE> <HEAD>                  # 要上线的文件清单（A 新增、M 修改）；按下面的映射决定每个文件装到哪
```

1. 映射：`api/`、`controller/`、`status/`、`guidance/`、`host-adapter/`、`config/` 等装到运行副本 `~/.evolving-profile/runtime/<同名目录>/`；`scripts/` 里列在 4.1 的文件装到 `~/.evolving-profile/bin/`；`events/` 装到 `~/.evolving-profile/events/`。
2. 备份：运行侧已有的文件，先 `cp -p` 到 `$DEPLOY_ROOT/$STAMP/<序号>-<文件名>`；运行侧原本没有的文件不用备份，清单里 `backup` 记 `null`、`kind` 记 `new`。
3. 安装：先确认运行侧文件与 `<BASE>` 版本一致（`git show <BASE>:<路径> | diff - <运行侧文件>`）。一致就整份换成 `<HEAD>` 版（`kind=whole_file`）；有本机差异就只打补丁（`git diff <BASE> <HEAD> -- <路径> | patch <运行侧文件>`，`kind=patched`，允许模糊匹配时记 `patched_fuzz`），补丁打不上就停下，不要整份覆盖。
4. 清单：写 `$DEPLOY_ROOT/$STAMP/manifest.json`，格式 `{"base": "<BASE>", "head": "<HEAD>", "files": [{"live": "<运行侧绝对路径>", "backup": "<备份文件绝对路径或 null>", "kind": "new|patched|patched_fuzz|whole_file"}]}`。
5. 装完立刻检查：`python3 -m py_compile` 编译每个装好的 Python 文件；`python3 scripts/release-check.py --only parity`。

上线时被删掉的文件不在这种清单里（没有"删除"这一类 kind），回滚不会替你恢复；真有删除，先把它们移到备份目录并在发布说明里单独记一笔。

### 4.1 要装到 `~/.evolving-profile/bin/` 的文件

| 文件 | 状态 | 说明 |
| --- | --- | --- |
| `ep7_state_paths.py` | 新增，必须先于或与下面三个同批 | 7.0 状态清单；备份、受保护路径、保留、覆盖检查共用 |
| `backup-data-sidecars.py` | 改 | 备份清单覆盖 7.0 新状态；缺 `ep7_state_paths.py` 会直接失败（有意：宁可备份报错告警，不可静默漏备） |
| `ep-health-watch.py` | 改 | 受保护路径加入 7.0 状态；新增 `injection_probe` 检查（没装探针时是 ok） |
| `ep-injection-probe.py` | 新增 | C7 探针；装好后不会自己运行，要装定时任务（第 7 节） |
| `ep-trace-lifecycle.py` | 新增进仓库（运行侧已有旧版） | 运行侧版本整份替换（`--whole`）；新增轨迹压缩、评测结果保留、`_archive` 过期清单 |
| `eval-gate.py` | 改（新增 `run --full`） | bin 里已有；运行侧改动要同步回仓库的，本版没有额外差异 |

不装进 bin：`release-check.py`、`release-rollback-plan.py`、`com.evolving-profile.injection-probe.plist.example`（只在仓库里用 / 样例）。
`evolving-profile-backup.zsh` 本版没有改动。以上均为"每次运行都是新进程"的脚本，**不需要重启任何服务**。

### 4.2 `release-parity` 的本地对照配置要补的行（`~/.evolving-profile/config/release-parity.json`，调度者改）

在 `file_pairs` 里增加（左：仓库路径，右：运行侧路径）：

```
scripts/ep7_state_paths.py       -> ~/.evolving-profile/bin/ep7_state_paths.py
scripts/ep-injection-probe.py    -> ~/.evolving-profile/bin/ep-injection-probe.py
scripts/ep-trace-lifecycle.py    -> ~/.evolving-profile/bin/ep-trace-lifecycle.py
scripts/eval-gate.py             -> ~/.evolving-profile/bin/eval-gate.py
```

## 5. 开关与重启（【写】）

开关清单见 `docs/CONFIG-REFERENCE-中文.md`；上线时默认值保持"不改变现有线上行为"。需要重启的进程按改动目录：
`runtime/api` → API 与 worker；`runtime/controller` → controller；`runtime/status` → status；`runtime/host-adapter` 无需重启（钩子每次新进程，MCP 适配器自动重载）。
重启后：

```bash
python3 scripts/release-check.py --only services,parity,migrations
```

## 6. 回滚入口

```bash
export EP_DEPLOY_MANIFESTS_ROOT=<第 4 节的备份根目录>                                # 或每条命令加 --manifests；没有默认值
python3 scripts/release-rollback-plan.py --list                                    # 所有上线记录
python3 scripts/release-rollback-plan.py --to deploy-<时间戳> --emit /tmp/rb       # 回到该次上线之前：只出计划，不执行
python3 scripts/release-rollback-plan.py --last 1 --emit /tmp/rb                   # 撤销最近一次
```

输出 `rollback.sh`、`plan.json`、`PLAN.md`：逐文件恢复（同一文件被多次上线改过，恢复到范围内最早一次之前的样子）、上线前不存在的文件**移到隔离目录而不是删除**、
恢复前先另存现状（回滚本身可撤销）、Python 文件恢复后做语法检查、重启命令被 `ROLLBACK_RESTART=1` 守着。计划里还列出需要回关的开关（文档里默认就开的 + 运行侧配置里现在为 true 的）。
`rollback.sh` 由调度者读完再运行；回滚后重跑 `release-check.py --only parity,services`。
`rollback.sh` 在恢复文件之前还有一段"数据层预处理"（默认只打印，`ROLLBACK_DATA_PREP=1` 才执行）：先压实过程记忆增量日志；把撤回或合并的观察先导出再手动移走（旧代码的召回没有生命周期过滤）。
数据库迁移是只增不改的（新列、墓碑表、温层表），回滚时不删列不删表；要回到迁移之前的库只能整库恢复上线前的备份，会丢掉上线后的全部写入。迁移工作包随附的回滚语句不在本脚本范围。

## 7. 探针、保留与受保护路径（【写】，调度者）

```bash
python3 ~/.evolving-profile/bin/ep-injection-probe.py --dry-run          # 只打印将执行的命令
python3 ~/.evolving-profile/bin/ep-injection-probe.py --print            # 跑一次（带 EP_SYNTHETIC_TYPE=hook_probe，不调模型）
cp scripts/com.evolving-profile.injection-probe.plist.example ~/Library/LaunchAgents/com.evolving-profile.injection-probe.plist   # 改掉 /ABS/PATH/TO 后
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.evolving-profile.injection-probe.plist
```

验证：`state/injection-probe.json` 的 `status` 为 `ok`；`python3 ~/.evolving-profile/bin/ep-health-watch.py --print` 里 `injection_probe` 为 ok。
断链演练：临时把某宿主的钩子入口改成会失败的桩，等一个周期（默认 5 分钟），`health-alerts.json` 出现 `injection_probe:failed:*`，通知弹出；恢复后自动解除。

保留策略（`ep-trace-lifecycle.py`，默认值与理由见报告；配置文件 `~/.evolving-profile/config/trace-retention.json` 可选）：

```bash
python3 ~/.evolving-profile/bin/ep-trace-lifecycle.py --dry-run          # 先看
python3 ~/.evolving-profile/bin/ep-trace-lifecycle.py                    # 轨迹 180 天后压缩归档（不删）；_archive 过期只出清单
python3 ~/.evolving-profile/bin/ep-trace-lifecycle.py --enable-delete    # 单次放行删除过期的 _archive 压缩包（默认关；受保护路径永不删）
```

## 8. 评测与基准（需要预算的批处理清单，占位）

| 批处理 | 命令 / 工具 | 预估 | 状态 |
| --- | --- | --- | --- |
| 记忆侧全量评测（发版门禁） | `release-check.py --with-eval --eval-baseline <基线>`；或 `host-adapter/memory-eval.py run` | 约 25 分钟，0 模型 token | 调度者执行 |
| 评测噪声底复测 | `host-adapter/memory-eval.py noise` | 同上 ×2 | 调度者执行 |
| 配对重放（效用闭环 K） | `host-adapter` 下 utility 命令的 dry-run 先估算 | （待调度者按 `config/utility.json` 的 `nightly_max_tokens` 填） | 占位 |
| 公开基准（L1） | `benchmarks/run_7_0.py`，默认 dry-run | 单个开关组合两个基准各 30 题约 3.0M；三组合约 8.9M（估算） | 占位，预算允许时执行 |
| 其他批处理（积压裁决、偏好回填、知识库治理的模型步骤） | 各工具自带 dry-run | （待调度者填） | 占位 |

## 9. 7.0 新状态怎么恢复

备份旁路档（`ep/` 命名空间，恢复时绑定到状态目录）里的 7.0 部分：

| 档内路径（`ep/…`） | 恢复到 | 注意 |
| --- | --- | --- |
| `eval/memory-golden/golden.jsonl`、`process-memory-candidates.jsonl`、`results/*` | `<状态目录>/eval/memory-golden/` | 含个人信息；只在加密旁路档与本机；恢复后跑 `memory-eval.py` 的题库校验 |
| `eval/outcome-signals/signals.sqlite`、`eval/utility/*` | 对应路径 | SQLite 是在线备份快照；恢复时不带旧的 `-wal/-shm`；先停评测与效用相关的计划任务 |
| `audit/turn-traces/*.jsonl[.gz]` | `<状态目录>/audit/turn-traces/` | 只追加；先于任何新轨迹写入前恢复，避免新旧同日文件互相覆盖 |
| `model-tiers/*`、`mechanisms/*` | 对应路径 | 校准结论与机制验证/休眠状态；丢了可重新校准，但会丢历史对照 |
| `knowledge-plane/merge-ledger.jsonl`、`proposal-checks.jsonl`、`doc-reviews.jsonl`、`contradictions.jsonl` | `<状态目录>/knowledge-plane/` | 合并/取代账本决定"一步撤销"能否继续，优先恢复；知识库本体走 git bundle |
| `guidance-v1/preference-review-queue.json`、`publication-review-cache.json`、`preference-backfill/*` | `<状态目录>/guidance-v1/` | 回填目录里有按批回退所需的前像；缓存里是已花过模型费用的评审结论 |
| `config-7/*.json` | **不要直接覆盖** | 发版配置的参考副本（评测门禁、机制登记、分档、效用、召回策略）；与已安装的配置对比后手动合并 |

恢复顺序沿用 `DATA_MANIFEST.json` 的 `restore.order`（先装兼容的 EP、停写入类 worker、还原 PostgreSQL 与捕获库、核验旁路档，再按上表复制 7.0 部分）。
演练：在临时目录里恢复一次并跑 `python3 scripts/release-check.py --only backup-coverage`，应无未覆盖文件。

## 10. 发布（按 `ep-github-skill`，【需继续】）

`release-check.py` 全部通过（或只剩已解释的注意项）后：更新 `docs/RELEASE-LEDGER.md`，运行副本与发布仓对齐，双仓发布。不要因为本地准备完成就 push、打标签或发 Release，需要用户对这次发版的明确指令。
