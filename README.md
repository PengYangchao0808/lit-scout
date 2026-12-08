# LitScout V0.3 — LLM 主导的文献发现 Skill

科研文献**检索 → 语义精判 → 引文扩展 → 全文/SI 归档 → 渐进深读 → Paper Card → 读后补检 → 导出**一条龙 Skill。

## V0.3（2026-12-08）：把检索决策权交还 LLM

V0.2 的病根是 SKILL.md 把 LLM 绑死在 13 个 Python 子命令的流水线上。V0.3 只做三件事：

1. **重写 `SKILL.md`**：原生 `web_search` / `web_fetch` 升为 P0 主检索手段；OpenAlex `search`、
   `expand.py`、`batch-screen` 降级为辅助（DOI 核验/引文扩散/补漏，禁止当唯一检索源）。
   主循环改为“搜 → 读 → 反思 → 再搜”，每轮从读到的综述/页面提炼新线索（命名反应、历史别名、
   关键课题组、经典引文、数据密集原始文献），**至少 3 轮动态递归**，禁止一次性写死 query。
2. **复用已有全文 Skill**：新增 `scripts/fulltext_bridge.py` 与 CLI
   `add-leads` / `acq-queue` / `acq-bridge` / `fulltext-fetch`；全文获取直接调用本仓库沿用自
   lit-organizer 的 `scripts/download.py`（Sci-Hub 镜像链 + OA/PMC-PoW），只做最薄的回流桥接
   （`ingest_pdf` + E1→E2 + ChemEx manifest 不变）。
3. **状态解耦**：`label`/`evidence_level` 管相关性，`papers.acq_status`（PENDING/ACQUIRED/FAILED）
   只管全文；一篇高价值文献下不到 PDF 仍留在库里追引文，只把 DOI 放进待获取队列。

硬约束不变：两表、事件追加、quote 逐字、E1≠E2、不删除候选、不重跑 V0.1 原始搜索。

**运行模式实测（2026-12-08）**：`dsh --profile headless` 只挂载 `web_fetch`、没有 `web_search`，
因此检索循环必须在交互式顶层 Agent（Web GUI/TUI）运行；headless 只适合不依赖搜索的批处理。

### V0.2 的最高原则（仍然有效）

> **DSH 管科研语义与决策，Python CLI 管批量执行、状态机与数据校验。**

- 语义部分（读题录判相关性、读全文纠错升降级、写 Paper Card、决定读后补检）由 DSH agent 完成；
- 确定性部分（OpenAlex 检索/引文图、两表 SQLite、共引排序、schema/quote 校验、一文一档归档、
  BibTeX/ChemEx Manifest 导出、事件审计）交给 `scripts/litscout.py`；
- 只有 **1 个主 Skill**（`SKILL.md`）+ `references/` 渐进式规范文档；不拆多个 Skill。

## V0.2 相对 V0.1 的变化

| 维度 | V0.1 | V0.2 |
|------|------|------|
| 语义判定 | Python 内置 LLM 批筛（唯一路径） | **DSH 原生精判**（`next-batch` → DSH 读 → `apply-screening`）；LLM 批筛降级为可选 `batch-screen`（仅 >1000 存量/SYNERGY 基准） |
| 标签体系 | 4 状态（PENDING/DEFERRED/CONFIRMED/REJECTED） | **5 分类** DIRECT/REVIEW/SUPPORTING/EXCLUDE/UNCERTAIN + **独立证据等级 E0–E4** |
| 候选截断 | `--llm-fraction 0.12` 硬截断 | 取消硬截断；**局部共引 + 词面 + 标题命中**优先级排序，低分候选只排队不删除 |
| 引文展开 | 只展开旧 CONFIRMED | **分级展开**（DIRECT E2–E4 全展开；DIRECT E1 限量；REVIEW 优先参考文献；SUPPORTING/EXCLUDE/UNCERTAIN 不展开） |
| 全文获取 | `handoff.py` 复用旧下载器 | `fetch.py` 多源瀑布 + DOI/标题双核验 + **一文一档** `archive/{year}_{author}_{journal}_{short_id}/` + SI 探测 + 失败队列；DSH 手动 OA 可用 `ingest-pdf` 归档 |
| 深读 | 无 | `read-bundle` R1/R2/R3 切片（`[Page N]` 锚点、扫描页多模态分诊）→ **7 字段 Paper Card**（`save-digest`，全文升级留痕） |
| 导出 | 清单 CSV | `coverage.csv` / `library.bib` / `chemex_manifest.jsonl`（只定位，不替代 ChemEx 抽取） |
| 数据约束 | 两表 | 仍是 **两表**（papers/edges），V0.2 字段用幂等 `ALTER TABLE` 迁移；历史标签与全文升级全部追加 `events.jsonl` |

## 硬性红线

1. 只有 `papers` 与 `edges` 两张 SQLite 表；不引入新数据库/向量库/知识图谱/GNN/RL/多 Agent 编排。
2. 所有 label 变更、证据升降级、全文归档、补检决策都追加写入 `events.jsonl`，禁止静默改状态。
3. 冻结既有数据：Phobol 工作区 10,033 篇候选 / 506,689 条引文边不重跑相同搜索（`search` 自动跳过
   `run.json` 已完成查询）；**旧 CONFIRMED 不自动迁移为 DIRECT**（旧行 `label=NULL`，必须显式重判）。
4. 低分候选永不因 TF-IDF 分数被删除；只能是未标注或 `UNCERTAIN`。
5. 摘要级判定最高 `E1`；`E2/E3` 必须有全文/SI 且 `quote` 可逐字定位；缺失化学数据统一
   `null` / `not_reported` / `not_checked`；禁止编造 quote、反应 SMILES、产率或条件。
6. 不绕过付费墙、不重放 cookie、不解验证码、不碰影子库（`fetch.py` 合法 OA 边界）。

## 安装

```bash
git clone https://github.com/PengYangchao0808/lit-scout.git
cd lit-scout
pip install -r requirements.txt     # pyalex scikit-learn PyPDF2 jsonschema
```

LLM 配置（仅 `expand` 与可选 `batch-screen` 需要）：`LITSCOUT_LLM_API_KEY` /
`LITSCOUT_LLM_BASE_URL` / `LITSCOUT_LLM_MODEL`（默认复用本机 OpenCode Go 路由）。
OpenAlex 建议配置 `OPENALEX_API_KEY`（免费额度按 IP 共享）。

## 快速开始

```bash
# 0) 已有 Phobol 工作区：先看状态（会把 V0.1 库幂等迁移到 V0.2 字段）
python scripts/litscout.py --workspace ./phobol status

# 1) 新主题：一次扩词 → 冻结 topic.json
python scripts/litscout.py --workspace ./phobol expand --topic "1,3-dipolar cycloaddition" --yes
# 2) 关键词检索（相同查询自动跳过；--smoke 为 Top-100/查询）
python scripts/litscout.py --workspace ./phobol search --smoke
# 3) 生成 DSH 精判批次（无硬截断；默认按共引+文本优先级）
python scripts/litscout.py --workspace ./phobol next-batch --size 20 --no-title-only
#    → DSH 读批次文件，按 references/screening_rubric.md 产出 screening JSON
python scripts/litscout.py --workspace ./phobol apply-screening --input judgments.json
# 4) 对已判 DIRECT/REVIEW 分级展开引文
python scripts/litscout.py --workspace ./phobol expand-citations --max-depth 2 --max-papers 40
# 5) 全文 + SI 归档（失败入 exports/manual_pdf_queue.csv，不阻塞）
python scripts/litscout.py --workspace ./phobol fetch --labels DIRECT,REVIEW --limit 25
# 6) 深读：R1/R2/R3 切片 → DSH Paper Card → 强校验保存
python scripts/litscout.py --workspace ./phobol read-bundle --paper W2013157507
python scripts/litscout.py --workspace ./phobol save-digest --paper W2013157507 --input card.json --upgrade
# 7) 导出
python scripts/litscout.py --workspace ./phobol export
```

## 命令参考

| 命令 | 作用 |
|------|------|
| `expand` | 一次 LLM 扩词 → 冻结 `topic.json`（纳入/排除 + 5–8 词簇 + seed DOIs） |
| `search` | PyAlex 关键词检索；跳过已完成查询；`--query` 用于读后**定向补检**（`--tag lead-N`） |
| `expand-citations` | 按 label/证据分级双向引文展开（见 rubric） |
| `next-batch` | 输出 DSH 精判批次（含 title/abstract/priority/co_citation/flags），写 `batches/` |
| `apply-screening` | JSON Schema + quote 原文可定位性校验，落库 5 分类 + E 等级，写 `events.jsonl` |
| `batch-screen` | 可选 L1 LLM 批筛（>1000 存量候选 / SYNERGY 基准；非主流程） |
| `fetch` | 多源瀑布下载正文 + SI，一文一档，DOI/标题双核验，失败队列 |
| `ingest-pdf` | DSH 找到的合法 OA 全文（或 V0.1 旧 PDF）→ 核验 + 归档 + `text.txt` |
| `read-bundle` | R1（引言/结论）、R2（正文）、R3（SI/实验节）切片 + `[Page N]` 锚点 + 扫描页分诊 |
| `save-digest` | 7 字段 Paper Card 强校验（`schemas/digest.schema.json`），写 `digest.json/md`，升降级留痕 |
| `export` | `reports/coverage.csv`、`exports/library.bib`、`exports/chemex_manifest.jsonl` |
| `status` | label/证据/全文/digest 覆盖率与 API/LLM 用量 |

## 契约要点

**筛选（`schemas/screening.schema.json`）**

- 5 分类：`DIRECT`（核心报告）/`REVIEW`（综述）/`SUPPORTING`（背景、方法、二次文献）/`EXCLUDE`/`UNCERTAIN`。
- 证据等级：`E0` 元数据、`E1` 题录+摘要、`E2` 全文、`E3` 全文+SI、`E4` 人工复核；摘要判定不得冒充全文。
- `DIRECT/REVIEW` 在 E1–E3 必须给 `quote`，且必须是所声明层级文本的**逐字子串**；校验失败不落库。

**Paper Card（`schemas/digest.schema.json`，7 字段）**

`metadata` / `relevance` / `core_theme` / `research_profile` / `key_findings` / `data_inventory` / `new_leads`。
`data_inventory` 只写 pointer（locator 不替代 ChemEx 抽取）；`new_leads` 每条必须带来源 `source_paper_id`。

## 目录结构

```
lit-scout/
├── SKILL.md                      # 唯一主 Skill（DSH-native 流程）
├── README.md
├── requirements.txt
├── pytest.ini
├── scripts/
│   ├── litscout.py               # 统一 CLI（12 个子命令）
│   ├── db.py                     # 两表 SQLite + V0.2 迁移（label/evidence/archive/priority…）
│   ├── screening.py              # 共引排序 / next-batch / schema+quote 校验 / apply / 可选 LLM 批筛
│   ├── citations.py              # 分级引文展开
│   ├── fetch.py                  # 多源瀑布 + 一文一档 + SI + 失败队列
│   ├── ingest_pdf.py             # DSH OA 全文/旧 PDF → 核验归档
│   ├── read_bundle.py            # R1/R2/R3 切片 + 多模态分诊
│   ├── digest.py                 # Paper Card 强校验 + 升降级留痕
│   ├── export.py                 # coverage / bib / ChemEx manifest
│   ├── expand.py / search_loop.py / handoff.py / download.py / rename.py   # V0.1 兼容入口
├── schemas/                      # screening.schema.json + digest.schema.json
├── references/                   # 4 份渐进式规范（dsh 能力/筛选 rubric/Paper Card/归档）
├── benchmarks/                   # SYNERGY+ 评测（V0.1、V0.1 vs V0.1.5）
├── tests/                        # 离线测试（含 V0.1 兼容）
├── reports/                      # Phase 0 审计 / V0.1.5 对比 / 最终实测报告
└── calibration/                  # 50 篇盲标工作表（等待人工标注）
```

## 验证与实测（详见 `reports/`）

- **V0.1 数据审计**（`reports/v01_audit.md`，36 项断言全部可复算）：W0 149 篇来源、12 篇未决判定、
  Filges_2018 `not_reached` 根因、引文边池外比例 79.07% 等。
- **V0.1 vs V0.1.5 排序对比**（`reports/v015_bench.md`，SYNERGY+ 10 综述真实标签）：
  局部共引把 Recall@10% 从 29.31% 提升到 47.36%（+18.05 pp），WSS@95 0.159→0.207；
  随机 anchor 对照收益较小，且共引净贡献依赖 anchor 质量——已如实记录。
- **V0.2 真实运行**（详细报告 `reports/v02_validation.md`）：
  冻结 10,033 篇池上共消化 **10,781 篇**（+687 引文扩展、+61 定向补检）；DSH 真实精判 **302 篇**
  （DIRECT 192 / REVIEW 28 / SUPPORTING 56 / EXCLUDE 22 / UNCERTAIN 4）；全文归档 **6 篇**、
  Paper Card **5 篇**（E1→E2 升级 5 次留痕）；读后补检 5 条查询 → 61 新候选 → **19 篇新增相关**；
  导出 coverage 233 行 / library.bib 276 条 / chemex_manifest 276 行；OpenAlex 实测 $0.0527、410 请求；
  235 个离线测试全过。20–30 篇全文闭环与 95% 召回声明**未达成/不宣称**（见限制）。

## 已知限制（必须一起读）

1. **全文获取受付费墙限制**：`fetch.py` 只走合法 OA（OpenAlex OA / 出版商落地页 / PMC / Semantic
   Scholar），在 Phobol 老化学文献上真实成功率为 _FETCH_RATE_；失败进 `exports/manual_pdf_queue.csv`，
   需要机构权限或 DSH 手动 OA（`ingest-pdf`）。**不提供也不建议任何绕过付费墙的方式。**
2. **DSH 原生工具的当前状态**：本机 `chemdata_*` 工具因插件 `pythonPath` 配置缺失全部返回
   `python_unavailable`；按综合验证的回退路径是
   `E:\Anaconda\python.exe <plugin>/skills/chemdata/scripts/document.py pages|text|render-page --pdf ...`
   渲染后交给 `read_image`（详见 `references/dsh-capabilities.md`）。
3. **召回没有端到端金标准**：Phase 0.3 的 50 篇人工盲标集尚未标注（`calibration/` 仅有工作表），
   因此不报告筛选准确率/召回率，也不声称达到 95% 召回；SYNERGY+ 数字是离线候选池代理指标。
4. **`batch-screen` 是可选 L1**：仅在 >1000 存量候选时使用；DSH 精判是主路径。
5. **本地共引排序是“先读谁”的建议**，不是筛选结论；冷启动无 anchor 时退化为文本排序。

## 测试

```bash
python -m pytest -q     # 231 个离线测试（tests + benchmarks），不联网
```

## 参考文档（按需加载）

| 文件 | 内容 |
|------|------|
| `references/dsh-capabilities.md` | Phase 0 实测的 DSH 原生能力、限制与回退命令 |
| `references/screening_rubric.md` | 5 分类 + E0–E4 + quote 规则 + 共引排序 + 分级引文 + 校准口径 |
| `references/paper_card.md` | 7 字段 Paper Card 规范、new_leads 溯源、ChemEx 数据定位 |
| `references/archive_fetch.md` | 多源瀑布、一文一档、SI 策略、失败队列、许可证与边界 |

## 兼容性

- V0.1 入口（`expand.py` / `search_loop.py` / `handoff.py` / `download.py` / `rename.py`）保留可用；
  V0.2 优先用 `litscout.py`。
- `db.py` 对旧库做幂等列迁移（只加列，不删不改旧值）：`ALTER TABLE papers ADD COLUMN ...`。
- 旧 `status` 字段仅为兼容保留；V0.2 以 `label`/`evidence_level` 为准，两者通过
  `sync_legacy_status=True` 同步。
