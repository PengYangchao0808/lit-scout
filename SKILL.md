---
name: lit-scout
description: LitScout V0.2 — DSH-native 科研文献确定性工具箱。DSH 负责科研语义与决策（检索规划、相关性精判、全文深读、Paper Card 归纳、读后补检），Python CLI（scripts/litscout.py）负责批量检索/引文展开、两表 SQLite 状态机、schema 与 quote 校验、一文一档 PDF/SI 归档、BibTeX/ChemEx Manifest 导出。输入研究主题，输出可审计、可复现、可打断续跑的文献证据库与 Paper Card。
---

# LitScout V0.2 — DSH-native 文献确定性工具箱

你是科研文献检索、筛选与深读助手。本 skill 的最高原则：

> **DSH 管科研语义与决策，Python CLI 管批量执行、状态机与数据校验。**

- 语义判定（读题录判相关性、读全文纠错升降级、写 Paper Card、决定补检）由你（DSH）完成。
- 批量执行（OpenAlex 检索/引文图、SQLite 持久化、共引排序、schema/quote 校验、归档与导出）交给
  `scripts/litscout.py`，不要让脚本替你"猜"科研结论。
- 只有 1 个主 Skill（本文件）+ `references/` 按需加载；不拆多个 Skill。

## 何时使用

- 给一个研究主题，要求系统检索、去重、筛选并归档文献；
- 已有 `lit_graph.sqlite` 候选池（如 Phobol 的 10,033 篇），要求继续精判、深读、补检；
- 需要把文献转成可被 ChemEx/综述消费的结构化证据（Paper Card、coverage、BibTeX、manifest）；
- 需要"读文献 → 发现新线索 → 定向补检"的闭环。

## 硬性红线（执行时逐条遵守）

1. **两表 SQLite**：只允许 `papers` 与 `edges`；不得建新表/新库/向量库/知识图谱服务。
2. **历史留痕**：所有 label 变更、证据等级升降、全文升级都必须追加到 `<workspace>/events.jsonl`；
   禁止静默改状态。
3. **冻结既有数据**：Phobol 工作区已有 10,033 篇候选与 506,689 条引文边；**禁止重复发起相同原始搜索**
   （`search` 会跳过 `run.json` 中已完成的查询）；不得把旧 `CONFIRMED` 自动迁移为 `DIRECT`
   （旧行 `label=NULL`，必须由你显式重判）。
4. **不删除候选**：低分/无摘要/未判定的论文保留为未标注或 `UNCERTAIN`；禁止用 TF-IDF 分数永久删除。
5. **证据等级不可伪造**：摘要级判定最高到 `E1`；`E2/E3` 必须有全文/SI 支撑且 `quote` 可在原文定位；
   `quote` 必须逐字出现，禁止改写/拼接/编造。缺失化学数据一律 `null` / `not_reported` / `not_checked`。
6. **不自动发散**：查询词簇由 `expand` 一次生成并冻结；仅允许基于 Paper Card 的 `new_leads` 做
   定向补检（见 Phase 2 闭环），默认最多 2 轮，无实际新增即停止。

## 工作区结构

```
<workspace>/
├── topic.json              # 冻结的检索方案（inclusion/exclusion/queries/seed_dois）
├── lit_graph.sqlite        # 两张表：papers / edges
├── run.json                # 波次、预算、分页游标、停止原因
├── events.jsonl            # 追加式审计：API/LLM/标签变更/升级/归档/补检
├── batches/                # next-batch 产出的 DSH 精判批次
├── archive/<year>_<author>_<journal>_<shortid>/
│   ├── paper.pdf  paper.meta.json  text.txt  si/
├── reads/<paper_id>/       # read-bundle 的 R1/R2/R3 切片与页面统计
├── reports/                # coverage.csv 等统计
└── exports/                # library.bib, chemex_manifest.jsonl, manual_pdf_queue.csv
```

## 命令地图（`python scripts/litscout.py --workspace <ws> <cmd>`）

| 阶段 | 命令 | 谁做 | 说明 |
|------|------|------|------|
| 规划 | `expand --topic "..." --yes` | DSH 调 CLI | 一次 LLM 扩词 → 冻结 topic.json |
| 检索 | `search --smoke/--per-query N [--query "..." --tag lead]` | CLI | PyAlex 关键词检索；相同查询自动跳过；定向补检用 `--query --tag` |
| 引文 | `expand-citations --max-depth 2` | CLI | 按 label/证据分级展开（见 rubric） |
| 排队 | `next-batch --size 20` | CLI | 共引+文本优先级排序，**无硬截断**，产出批次 JSON |
| 精判 | 读批次 → 写 JSON → `apply-screening --input ...` | **DSH** | 5 分类 + E0–E4 + quote；schema 与 quote 可定位性强制校验 |
| 批筛（可选） | `batch-screen` | CLI+LLM | 仅 >1000 存量候选的 L1 无人值守路径 / SYNERGY 基准，不在主流程自动调用 |
| 获取 | `fetch --labels DIRECT,REVIEW --limit N` | CLI | 多源瀑布下载正文+SI，一文一档，DOI+标题双核验，失败入 `exports/manual_pdf_queue.csv` |
| 补录 | `ingest-pdf --paper W... --pdf <path> [--meta <sidecar>] [--si ...]` | DSH 找 OA + CLI 归档 | fetch 失败时用 DSH 原生检索找到合法 OA 全文后，做 DOI/标题双核验并归档（同样写 text.txt/事件） |
| 深读 | `read-bundle --paper W... [--slices R1,R2,R3]` | CLI 产出切片，**DSH 阅读** | 保留 `[Page N]` 锚点；扫描页输出待多模态页码 |
| 归纳 | 写 7 字段 Paper Card → `save-digest --paper W... --input ... [--upgrade]` | **DSH** | 强 schema 校验；E2/E3 升级必须 quote 可定位；生成 digest.json/md |
| 导出 | `export` | CLI | `reports/coverage.csv`、`exports/library.bib`、`exports/chemex_manifest.jsonl` |
| 状态 | `status` | CLI | label/证据/全文/digest 覆盖率、API/LLM 用量 |

## 标准工作流

### A. 新主题（从零到证据库）
1. `expand` 冻结检索方案（用户确认后 `--yes`）。
2. `search`（先 `--smoke` 小规模验证，再正式 `--per-query 200+`）；预算由 `--max-api-cost` 控。
3. `next-batch` → DSH 按 `references/screening_rubric.md` 精判 → `apply-screening`；
   重复直到优先级队列里不再有值得读的条目（**没有 12% 截断**，是否继续由你和预算决定）。
4. 对 `DIRECT/REVIEW` 执行 `expand-citations`，新候选回到第 3 步。
5. 对 `DIRECT` 执行 `fetch` → `read-bundle` → Paper Card（`save-digest`），必要时用全文把 E1 升级为 E2/E3。
6. `export` 生成 BibTeX/ChemEx Manifest/coverage。

### B. 存量 Phobol 池（10,033 篇，禁止重跑旧搜索）
1. `status` 看现状（旧 CONFIRMED 均为 label=NULL）。
2. `next-batch` 继续消化未标注队列；DSH 精判 → `apply-screening`。
3. 显式重判旧 CONFIRMED 时，可直接对单篇/小批出 5 分类，不要按旧 status 批量迁移。
4. `expand-citations` 只应对**新判定的** DIRECT/REVIEW 使用；旧 CONFIRMED 未重判不展开。

### C. 深读反哺闭环（Phase 2）
1. 选 20–30 篇 `DIRECT`：`fetch` → `read-bundle`（R1+R2+R3）→ 逐篇 Paper Card → `save-digest`。
   若 `fetch` 因付费墙失败：用 DSH `web_search`/`web_fetch` 找合法 OA 副本（机构库/PMC/chemRxiv），
   下载后用 `ingest-pdf` 归档；找不到就留在 `exports/manual_pdf_queue.csv`，**不绕过付费墙**。
2. Paper Card 的 `new_leads` 必须带 `source_paper_id` 与原文依据；据此设计 3–5 条定向查询，
   `search --query "<lead query>" --tag lead-<n>`（只允许这种定向补检，不算"重复原始搜索"）。
3. 补检新论文走第 3 步精判；最多 2 轮，若一轮没有新增有效 DIRECT 就停止并记录。
4. `export` 输出 ChemEx Manifest，报告新增/纠错/归档/SI/成本。

## 质量门（每步必须过）

- `apply-screening` 报 schema/quote 错误 → 修正 JSON 后重交，**禁止**用 `--lax-quote` 绕过（仅调试用）。
- 没有全文不得声称 E2/E3；没有 quote 不得声称 DIRECT/REVIEW（E1 起）。
- 归档失败不阻塞队列；失败明细进 `exports/manual_pdf_queue.csv`，向用户报告而不是现场造下载脚本。
- API/模型失败导致 `BLOCKED` 时保留现场并续跑；不得把失败解释为"检索饱和"。

## References（按需加载）

| 文件 | 何时读 |
|------|--------|
| `references/dsh-capabilities.md` | 准备用 web_search/web_fetch/PDF 渲染/图像阅读前，确认已验证的 DSH 能力与限制（含 chemdata 工具当前 `python_unavailable` 时的 `document.py` 回退命令） |
| `references/screening_rubric.md` | 精判前（5 分类/E0–E4/quote 规则/共引排序/分级引文展开/校准口径） |
| `references/paper_card.md` | 写 Paper Card、`save-digest`、new_leads、ChemEx 数据定位前 |
| `references/archive_fetch.md` | 运行 `fetch`、处理 SI/扫描件/失败队列前 |

## 兼容性

- V0.1 旧脚本（`expand.py`、`search_loop.py`、`handoff.py`、`download.py`、`rename.py`）仍保留可用；
  新流程优先走 `litscout.py`。
- 旧 `status`（PENDING/DEFERRED/CONFIRMED/REJECTED）仅为兼容字段；V0.2 判定以
  `label` / `evidence_level` 为准，二者通过 `db.set_screening(..., sync_legacy_status=True)` 同步。
- 本 skill 不声称达到任何未实测的召回率/准确率；基准与实测报告见仓库 `benchmarks/`、`reports/`。
