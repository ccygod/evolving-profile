# kb-starter：知识库起步模板“飞轮与元认知”

新用户全新安装 EP 后知识库是空的。本目录是 `ep kb-init` 用来生成第一个主库的模板：一个最小的目录骨架，加两份“元认知文档”，让 AI 从第一天起就知道怎么判断、怎么写、怎么记摩擦信号、怎么修订规则而不越改越差。

## 目录对照

| 中文版 `zh/` | 英文版 `en/` | 作用 |
|---|---|---|
| `AGENTS.md` | `AGENTS.md` | 给 AI 的本库入口 |
| `meta/00_总索引.md` | `meta/00_index.md` | 总索引，`id: kb-meta-000` |
| `meta/沉淀与提炼说明书.md` | `meta/curation-guide.md` | 说明书，`id: kb-meta-001`，`kb_role: guide` |
| `meta/防退化通则.md` | `meta/anti-regression-rules.md` | 防退化通则，`id: kb-meta-002`，`kb_role: anti_regression` |
| `wiki/` `raw/` `inbox/` | 同左 | 空目录（`.gitkeep` 占位） |
| `.gitignore` | 同左 | 忽略编辑器工作区文件与 `.DS_Store` |

`golden-starter.json` 是起步回归题样例（中英各 3 题），`expect` 写库内相对路径，初始化时由代码拼上挂载 ID。

## `kb_role` 字段

frontmatter 里的 `kb_role` 告诉知识平面这份文档在飞轮里扮演什么角色：

- `guide`：说明书。沉淀、读取、记信号、复盘时都以它为准；`kb_reflect` 的修订建议主要指向它。
- `anti_regression`：防退化通则。修订任何元认知文档时都要遵守的底线。
- `evidence`：被元认知文档引用、作为修订依据的调研文档可以标这个值，复盘时会作为依据返回。

不标 `kb_role` 的就是普通知识文档。

## 条目编号约定

- 元认知文档的条目行严格写成 `- [g-01] 正文…`：说明书用 `g-`，通则用 `r-`，两位数从 01 连续编号；续行缩进两个空格。
- 可以用二级标题分组，标题单独成行，不要打断同一条目。
- 最基础的几条用 `<!-- core:begin -->` / `<!-- core:end -->`（各自单独一行）包成核心区。
- 修订只接受按条补丁（ADD / NARROW / MERGE / DEPRECATE），停用或收窄前的原文由系统追加到文末“历史”区，模板里不预先写这一区。
- 中英文版条目编号一一对应、内容等价，改一边时同步改另一边。

## 生成主库

```
ep kb-init <目录>            # 中文模板
ep kb-init <目录> --lang en  # 英文模板
```

生成时**不覆盖已有文件，只补缺**：目录里已经有同名文件的保持原样，只把缺的文件和目录补上，所以可以对已有的库重复运行。

---

## English summary

`kb-starter` is the template `ep kb-init <dir> [--lang en]` uses to create a user's first primary knowledge base: an empty `wiki/` `raw/` `inbox/` skeleton, an `AGENTS.md` entry point for AI, an index (`kb-meta-000`), a curation guide (`kb-meta-001`, `kb_role: guide`), and anti-regression rules (`kb-meta-002`, `kb_role: anti_regression`). `kb_role: evidence` marks research documents cited as grounds for revising metacognition. Rule lines are `- [g-NN] ...` (guide) and `- [r-NN] ...` (rules), numbered consecutively from 01; Chinese and English versions are numbered one-to-one. Generation never overwrites existing files; it only fills in what is missing. `golden-starter.json` holds starter regression questions with in-base relative paths.
