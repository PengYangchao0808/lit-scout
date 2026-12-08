# LitScout V0.2 · Paper Card 规范（深读产物）

> 本文件是 Phase 2「深读」的人读规范，实现以 `schemas/digest.schema.json` +
> `scripts/digest.py` 为准。规范只冻结**方法与字段语义**，不冻结具体化学结论。
>
> 方法来源：本节 Paper Card 的「证据等级 + 逐字引文 + 结构化数据清单 + 后续线索」组织方式，
> 吸收了 **Researchzy** 与 **Research Superpowers** 两个工作中 Paper Card / evidence ledger
> 的落地思路（来源标注见文末「方法来源」）。这里只吸收其**证据纪律**与**卡片组织方法**，
> 不复制其原文、不绑定其字段命名；LitScout 的 7 字段与 JSON Schema 为本项目自定。

---

## 0. 一句话原则

**Paper Card 是“可复核的证据摘要”，不是“读后感的摘要”。**
卡片里每一个化学事实（底物、催化剂、条件、产率、结构、谱图）都必须能指回原文的一个位置；
指不回去的，就写 `null`，绝不补全。卡片只负责**判断相关性 + 标注数据在哪**，
真正的反应数据抽取（SMILES / 产率 / 条件字段）由 ChemEx 负责，两者边界见 §6。

---

## 1. 七个顶层字段

Schema：`schemas/digest.schema.json`（JSON Schema draft-07）。
顶层**只允许这 7 个字段**，`additionalProperties: false`，少一个、多一个都校验失败：

| # | 字段 | 作用 | 必填子字段 |
|---|------|------|-----------|
| 1 | `metadata` | 书目身份（题名/DOI/年份/期刊/作者） | `title` |
| 2 | `relevance` | 相关性判定（label / evidence_level / 理由 / 逐字引文） | `label` `evidence_level` `reason` |
| 3 | `core_theme` | 论文主题（摘要式总结、反应族、底物、催化剂、关键词） | `summary` |
| 4 | `research_profile` | 研究画像（论文类型、方法、表征技术、创新点、局限） | `paper_type` |
| 5 | `key_findings` | 核心结论（每条带可定位的引文/页码锚点） | `findings[]`（≥1，每条含 `finding`） |
| 6 | `data_inventory` | 数据清单（哪里有什么数据 + 是否报告） | `items[]`（≥1，每条含 `data_type` `reported`） |
| 7 | `new_leads` | 深读中发现的后续线索（每条**必须**带 `source_paper_id`） | 每条的 `lead` `source_paper_id` |

校验入口：

```bash
python3 -c "import sys; sys.path.insert(0,'scripts'); import digest, json; \
print(digest.validate_digest(json.load(open('card.json'))))"   # [] 表示通过
```

保存入口（会二次校验并强制 E2+ 的全文/引文红线）：

```bash
python3 scripts/litscout.py --workspace ./phobol save-digest \
    --paper W123 --input card.json [--upgrade]
```

### 1.1 `metadata`

- `title` 用**论文原题**（可与 DB 题名不同，以归档 PDF 为准），必填。
- `doi` 必须是规范化形式（小写、无 `https://doi.org/` 前缀），没有就 `null`。
- `year` 为整数；`journal` 用期刊规范缩写；`authors` 按原文顺序，**没有作者列表就 `null`**，
  不允许只写了第一作者却装作完整列表。
- `paper_id` 由 `save_digest` 用命令行 `--paper` 注入；若卡片里手写了别的 ID，保存会被拒绝。

### 1.2 `relevance`

- `label` ∈ `DIRECT / REVIEW / SUPPORTING / EXCLUDE / UNCERTAIN`（与 screening 同一套词表）。
- `evidence_level` ∈ `E0..E4`，语义见 §2。
- `reason` 一句话说明“为什么是这个 label”（3–400 字），不要复述标题。
- `quote`：**逐字引文**，见 §3；`source` ∈ `title/abstract/fulltext/fulltext_si/manual`。
- `confidence` 可空，0–1，只表达主观把握，不参与任何自动升级。

### 1.3 `core_theme`

`summary` 必须是对论文本身工作的概括（不是方法学教科书式背景）。
`reaction_family / substrates / catalysts` 用**论文自己的命名**；
论文没有明确给出（例如纯理论文章），对应字段 `null` 或空数组，
**不允许**从主题词、期刊或常识推测填入。

### 1.4 `research_profile`

- `paper_type` ∈ `experimental / computational / review / methods / perspective / dataset / other`。
- `techniques` 只写论文**实际列出**的表征/计算手段（NMR、XRD、DFT…），不按领域惯例推断。
- `novelty / limitations` 原文没有明确表述时写 `null`，不要替作者总结“创新点”。

### 1.5 `key_findings`

每条 finding 独立携带 `evidence_quote` 与 `page`（页码以 read-bundle 的 `[Page N]` 为准）。
`evidence_quote` 必须是原文逐字片段；找不到可引用句子时写 `null` 并保留 finding 文字，
**严禁**编造一句“看起来像原文”的句子来凑锚点。

### 1.6 `data_inventory`

`reported=true`：论文确实报告了该类数据，`locator` 写清楚位置（`Table 2, p.7`、`SI p.12`）——
**locator 只是指针**，不写反应 SMILES、不抄产率数字（那是 ChemEx 的活）。
`reported=false`：已核对、论文确实没有该类数据，此时 `description/locator/page` 必须为 `null`
（Schema 用 `if/then` 强制）。
`data_type` ∈ `reaction_table / characterization / spectra / procedure / compound_list / other`。

### 1.7 `new_leads`

每条 lead **必须**带来源论文的 `source_paper_id`（OpenAlex `W…`），这是可追溯性的硬要求；
`kind` ∈ `citation / author / method / reaction / dataset / other`，
`locator` 写来源页码/章节。没有来源的“灵感”不是 lead，不要写进卡片。

---

## 2. 证据等级（E0–E4）与使用边界

| 等级 | 含义 | 允许的引用来源 | 何时使用 |
|------|------|----------------|----------|
| E0 | 只有元数据（题名/期刊/年份） | — | 仅登记，不进深读 |
| E1 | 题名 + 摘要级判断 | 题名/摘要 | 初筛后复查、摘要足以定性的 REVIEW |
| E2 | 机器通读全文 | 全文（`text.txt`） | 默认深读等级 |
| E3 | 全文 + SI/图表已核对 | 全文 / SI | 需要看 SI 才能取数或判断 |
| E4 | 人工核验 | 全文 / SI / 人工 | 人工复核后的终态 |

**红线（`scripts/digest.py` 强制，不是建议）：**

1. 声明 `E2/E3/E4` 时，归档目录**必须有非空的 `text.txt`**，否则保存被拒绝
   （扫描件抽不出文本层时 fetch 会写空 `text.txt`，此时只能停在 E0/E1，或先渲染 OCR）。
2. 声明 `E2+` 时，`relevance.quote` 必须非空，且能在 `text.txt` 中**定位**
   （定位前做 NFKC + 大小写/标点/空白归一化，与 `scripts/screening.py` 的 quote 定位规则一致；
   不做同义改写、词序调整或模糊相似度匹配）——找不到即拒绝。
3. 任何等级都不允许把摘要级判断写成 `E2+`；不允许以“我读过类似论文”为证据。
4. 事件留痕：label / evidence_level 的变更只允许在 `--upgrade` 时写入 DB，
   并逐条 append 到 `<workspace>/events.jsonl`（`label_change` / `evidence_upgrade` /
   `digest_saved`），含 `old`、`new`、`reason`、`source`。

> 降级同样走 `--upgrade` 通道：`evidence_upgrade` 事件记录 `old/new`，降级不会被静默吞掉。

---

## 3. quote 规则（最容易被违反的一条）

1. **逐字**：从 read-bundle 的切片里复制，不改写、不拼接、不翻译。
2. **可定位**：E2+ 的 quote 必须能在归档 `text.txt` 中命中——匹配前做
   NFKC + 大小写/标点/空白归一化（`1,3-dipolar` 与 `1,3 dipolar` 视为同一 token 流，
   全角/连字会被折叠），这层归一化只吸收排版差异；**词序、词形、数值不同（如 92%→≈90%）
   一律拒绝**。允许跨行（换行并入空格），不允许跨页拼接、不允许用省略号省略中间内容。
   该归一化与 `scripts/screening.py` 的 `normalize_quote_text/locate_quote` 保持一致。
3. **最小充分**：一句到三句，能独立支撑 label/结论；不要整段粘贴（上限 800 字符）。
4. **有页码**：`key_findings[].page` 使用 `[Page N]` 锚点；SI 引文标注 `[SI Page N]`。
5. 摘要级（E1）引文可以只来自摘要，此时 `source="abstract"`；但 E1 卡片不得声称 E2+。

示例（正确）：

```json
"relevance": {
  "label": "DIRECT",
  "evidence_level": "E2",
  "reason": "该文为铜催化 1,3-偶极环加成制吡咯烷的原始报道，含底物范围与产率。",
  "quote": "Under optimized conditions the reaction gave the product in 92% yield.",
  "source": "fulltext",
  "confidence": 0.9
}
```

---

## 4. read-bundle：R1 / R2 / R3 怎么用

深读前先 `read-bundle`，不要一上来把整篇 PDF 塞进上下文：

```bash
python3 scripts/litscout.py --workspace ./phobol read-bundle --paper W123
# 产物：reads/W123/{R1.md,R2.md,R3.md,bundle.json,pages.json}
```

| 切片 | 内容 | 读它的目的 | 典型 token |
|------|------|-----------|-----------|
| **R1** | 首页 + 末页（`[Page 1]` / `[Page N]`） | 题名/摘要/作者/结论，先定 label 与证据等级 | 最低 |
| **R2** | 正文中段连续页（从 References 之前的正文中取，默认 ≤24000 字符） | 方法、底物范围、产率表、机理论述 | 中 |
| **R3** | SI：优先归档 `si/` 下 PDF（`[SI Page N]`）；否则从正文 “Supporting Information” 起；都没有则显式 `not_found` | 实验步骤、表征数据、补充表格 | 按需 |

使用纪律：

1. **先 R1 后 R2/R3**：R1 足以判 `EXCLUDE` 的论文不要浪费 R2/R3 的 token。
2. 引用 quote 时从切片复制，锚点用切片里的 `[Page N]`，不要自己重排页码。
3. `bundle.json.per_page` 给出每页字符数与非字母比例；`needs_multimodal` 列出**文本不可用页**
   （`text_too_thin`：<80 字符；`scanned_or_image_only`：页面含扫描/图片特征）。
4. 多模态页面处理：遇到 `needs_multimodal` 的页面，**不要凭空白猜内容**，用
   `chemdata_document render-page` 渲染该页为图片后再读（`render_hint` 字段即该提示）；
   渲染后仍读不出关键信息，就把相关字段置 `null` 并在 `data_inventory.notes` 记录“未检查”。
5. `bundle.json.full_text_available=false` 时，**无法**把该论文升到 E2+；
   只能保存 E0/E1 卡片，并在 `relevance.reason` 说明证据范围。
6. 归档缺失（`archive/` 不存在、`paper.pdf` 缺失、SI 为空）都是**正常状态**：
   read-bundle 会写 `not_found` 状态而不是报错；此时按“无全文”处理。

切片文件本身是**过程产物**，不是交付物；Paper Card digest 才是交付物。

---

## 5. 禁止编造的化学数据（三态语义）

| 语义 | 在 JSON 里怎么写 | 在 `digest.md` 里显示 | 含义 |
|------|------------------|----------------------|------|
| **未知/没有** | `null` | `not_reported` | 原文没有给出，或无法确定；不是“0”，不是“暂无数据”的占位字符串 |
| **已核对且不存在** | `reported: false` 且 `description/locator/page` 全为 `null` | `false` | 只用于 data_inventory：论文确实没有该类数据 |
| **未检查** | 不写该条，或写进 `data_inventory.notes`（文字） | 文字说明 | SI/图表没看、工具没跑；不要写成 `reported:false`，更不要编造 locator |

禁止事项（任一出现都视为卡片不合格）：

- 把“大约/可能/常见于该领域”写成具体产率、ee、温度、当量、SMILES、分子式；
- 把综述里转述的他人数据当成该综述自身数据（应记 `new_leads` 或 `reported:false`）；
- 用 `0`、`N/A`、`unknown`、`TBD` 等字符串代替 `null`（Schema 会直接拒绝非 null 类型）；
- 为了让 schema 通过而补一个假的 `quote` / `locator` / 页码。

---

## 6. 与 ChemEx 的边界（export 只定位，不替代抽取）

`python3 scripts/litscout.py --workspace ./phobol export` 产出三份文件：

| 文件 | 内容 | 定位 |
|------|------|------|
| `reports/coverage.csv` | label × evidence_level × full_text × has_digest × year 分组计数 | 过程覆盖度 |
| `exports/library.bib` | DIRECT/REVIEW/SUPPORTING 的 BibTeX（key=OpenAlex W id，缺字段省略） | 引文管理 |
| `exports/chemex_manifest.jsonl` | 每篇一行：身份 + label/evidence + `archive_path`/`digest_path` + `data_inventory` + `core_theme` | **给 ChemEx 的指针清单** |

边界规则：

1. manifest 的 `data_inventory` 只搬运卡片里的 `data_type/description/locator/reported`，
   **不包含**反应 SMILES、产率、条件字段——这些必须由 ChemEx 重新从原文（按 locator）抽取。
2. 没有 digest 的论文：`data_inventory` 与 `core_theme` 显式为 `null`，不允许空对象占位。
3. 论文缺 DOI / 年份 / archive 时对应字段显式 `null`，不编造。
4. export 幂等：同一 DB 状态重复运行，三份文件字节级一致（确定性排序 + 无时间戳）。
5. 若 digest.json 被手改坏（schema 校验失败），export 会在 `warnings` 里报出并把
   manifest 对应字段降为 `null`，不会带病输出。

---

## 7. 升降级与审计（events.jsonl）

- `save-digest` 默认**只写卡片，不改 DB 判定**；label/evidence_level 与 DB 不一致时，
  返回 `warnings` 说明“未应用”。
- 只有显式 `--upgrade` 才会调用 `db.set_screening` 写入新判定；同时：
  - `label_change`：`{ts, type, paper_id, old, new, reason, source}`
  - `evidence_upgrade`：`{ts, type, paper_id, old, new, reason, source}`
  - `digest_saved`：`{ts, type, paper_id, digest_path, md_path, label, evidence_level,
    old_label, old_evidence_level, changed, upgrade, source}`
- 升级到 E2+ 前的全文/引文校验失败 → 保存直接拒绝，DB 与 events 都不会有半截记录。
- 人工复核（E4）不改事件格式，只把 `source="manual"`。

---

## 8. 深读工作流（推荐顺序）

```
next-batch → (screening) DIRECT/REVIEW
   ↓ fetch（归档 PDF/text.txt/si）
   ↓ read-bundle（R1 → 需要时 R2/R3；needs_multimodal 页才 render-page）
   ↓ 人工/agent 写 Paper Card（7 字段，quote 从切片逐字复制）
   ↓ save-digest（默认不升级；证据充分才 --upgrade）
   ↓ export（coverage / library.bib / chemex_manifest.jsonl）
   ↓ ChemEx 按 manifest 的 locator 做真正的反应数据抽取
```

---

## 9. 交付前检查清单（ChECK）

- [ ] 7 个顶层字段齐全，无多余字段，`validate_digest` 返回 `[]`。
- [ ] `label` 与 `reason` 一致；`reason` 不复述标题。
- [ ] E2+：归档 `text.txt` 存在，`quote` 逐字可定位（工具已强制）。
- [ ] 每条 `key_findings` 的引文/页码可在 `reads/<paper>/pages.json` 中找到。
- [ ] `data_inventory` 至少覆盖：反应表、表征、谱图、实验步骤、化合物列表（有/无都要表态）。
- [ ] 无数据处为 `null` / `reported:false`，无任何推测性化学数值。
- [ ] `new_leads` 每条都有 `source_paper_id` 与 locator。
- [ ] 升级已 `--upgrade` 且 events.jsonl 有对应记录。
- [ ] 如需交付给 ChemEx：export 三文件已生成，manifest 中 `null` 显式。

---

## 方法来源

- **Researchzy**：Paper Card / evidence ledger 式“结构化阅读卡片 + 逐字证据”的方法思路。
- **Research Superpowers**：证据等级、引用定位、避免臆造的数据纪律（evidence-first）思路。

以上仅吸收**方法与纪律**：LitScout 的 7 字段划分、字段名、JSON Schema、事件格式、
read-bundle 切片规则与 ChemEx 边界均为本项目自定，与上述来源无代码/文本复用关系。
相关规范落盘位置：`schemas/digest.schema.json`、`scripts/digest.py`、`scripts/read_bundle.py`、
`scripts/export.py`、`tests/test_phase2.py`。
