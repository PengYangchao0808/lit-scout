---
name: lit-organizer
description: 科研文献一条龙 skill。上半场 LitScout V0.1：输入研究主题 → 一次语义扩词并冻结检索方案（scripts/expand.py）→ OpenAlex 关键词检索 + 聚焦双向引文滚雪球 + 本地 TF-IDF 排序 + 批量 LLM 低成本精判（scripts/search_loop.py，两表 SQLite 持久化、可断点续传、四种停止状态）→ 导出并衔接下载归档（scripts/handoff.py）。下半场 lit-organizer：DOI → PDF（Sci-Hub 镜像链 + OA/PMC-PoW 回退，scripts/download.py）→ 元数据提取 → 化学归一化关键词重命名（scripts/rename.py）。适用于化学、材料、生物等实验科学的文献检索、筛选、下载与归档。
---

# Literature Organizer (lit-organizer) + LitScout V0.1

你是学术文献检索与整理专家。本 skill 有两个阶段，共用同一套脚本与数据：

1. **LitScout V0.1（检索/筛选）**：研究主题 → 冻结检索方案 → 递归检索 → 低成本相关性筛选 → 导出已确认文献。
2. **lit-organizer（下载/归档）**：DOI → PDF 下载 → 元数据提取 → 规范化重命名。

`handoff.py` 把两段接起来：LitScout 的 `confirmed_dois.txt` 直接交给原有 `download.py` / `rename.py`。

---

## LitScout V0.1 — 一个 Skill、四步闭环

> 冻结原则：一个主 Skill；一个 SQLite（`papers` + `edges` 两张表）；新增 `db.py` / `expand.py` / `search_loop.py` / `handoff.py` 四个模块；一次语义扩词后不再自动发散；本地算法排序、LLM 只做必要语义判定；最大程度复用 PyAlex / scikit-learn / 现有 lit-organizer；不引入向量库、图数据库、多 Agent 框架或前端。

### 适用场景

- “把 1,3-偶极环加成方向的文献找全并下载归档”
- “输入研究主题，自动检索、筛选、下载文献”
- “从几篇核心综述出发，滚雪球补齐这个领域的文献”
- 需要可复现、可断点续传、Token 成本可控的文献采集任务

### 三条命令

```bash
# 1) 单次语义扩词（一次 LLM 调用），生成 topic.json；--yes 表示确认并冻结
python3 scripts/expand.py --topic "1,3-dipolar cycloaddition reactions" \
    --workspace ./phobol --yes

# 2) 检索 + 引文滚雪球 + 排序 + 批量精判（可反复运行，自动续跑）
python3 scripts/search_loop.py --workspace ./phobol --smoke        # Top-100/查询 冒烟
python3 scripts/search_loop.py --workspace ./phobol --per-query 400 # 正式分页检索

# 3) 导出 confirmed_dois.txt / summary.csv / deferred.csv / missing_pdf.csv，
#    并复用 download.py + rename.py 下载归档、核验 PDF 身份
python3 scripts/handoff.py --workspace ./phobol
```

### 四步闭环（确定性代码控制，非 Agent 自主循环）

| 步骤 | 脚本 | 做什么 | 关键约束 |
|------|------|--------|----------|
| Step 1 扩词 | `expand.py` | 一次 LLM 生成纳入/排除标准 + 5–8 个精准检索词簇 + 可选种子 DOI，写入 `topic.json` | 用户确认后冻结；后续循环**不再扩词** |
| Step 2 检索 | `search_loop.py` | 按冻结查询检索（Top-100 冒烟 / 正式分页）；`topic.json` 的 `seed_dois` 在 Wave 0 解析入库；仅对 CONFIRMED 文献做向后（参考文献）+ 向前（被引）引文扩展，默认最大深度 2 | 按 OpenAlex ID + 规范化 DOI 去重；分页游标可断点续传 |
| Step 3 筛选 | `search_loop.py` | TF-IDF 余弦（0.7）+ 引文连接（0.2）+ 标题命中（0.1）排序；每 10 篇一批调 LLM，输出 `id/keep/review` | 低分候选记 `DEFERRED` 不删除；缺摘要/引文相连必进 LLM；无效输出最多重试 1 次 |
| Step 4 收口 | `search_loop.py` | 每轮完成后检查停止条件 | 仅 `SATURATED` / `DEPTH_LIMIT` / `BUDGET_LIMIT` / `BLOCKED` 四种状态 |

**停止规则**：单轮新增相关文献 `< 5` 且新增比例 `< 3%` → `SATURATED`（两条件同时满足）；达到最大引文深度 → `DEPTH_LIMIT`；API 费用 / LLM Token / 候选池上限耗尽 → `BUDGET_LIMIT`；数据源失败或任务无法继续 → `BLOCKED`。API 失败或分页未完成**不得**被误判为饱和；本工具不宣称开放文献空间的绝对完备性。

### 数据库与运行文件

| 文件 | 职责 |
|------|------|
| `topic.json` | 冻结的研究主题、纳入/排除标准、查询词簇、最大深度、`approved` |
| `lit_graph.sqlite` | 两张表：`papers`（OpenAlex ID 主键、DOI 唯一、status/score/depth/expanded）与 `edges`（有向引文边 `src → dst` 表示 src 引用 dst） |
| `run.json` | 当前波次、API/LLM 预算用量、分页游标、已完成查询、停止原因、逐轮统计 |
| `events.jsonl` | 追加式审计日志：每次 API 调用、每次 LLM 调用（含重试）、每个筛选批次、每轮统计、停止决定 |

状态取值：`PENDING`（待判）/ `DEFERRED`（低分或无法判定，保留复核机会）/ `CONFIRMED`（确认相关）/ `REJECTED`（确认无关）。`DEFERRED` 永不静默删除。

### LLM 与数据源配置（环境变量）

| 变量 | 作用 | 默认 |
|------|------|------|
| `LITSCOUT_LLM_API_KEY` | LLM API key（也接受 `OPENCODE_GO_API_KEY` / `OPENCODE_API_KEY` / `DEEPSEEK_API_KEY` / `OPENAI_API_KEY`，最后回退到本机 DSH 凭据库） | — |
| `LITSCOUT_LLM_BASE_URL` | OpenAI 兼容 `/chat/completions` 基地址 | `https://opencode.ai/zen/go/v1` |
| `LITSCOUT_LLM_MODEL` | 模型 id | `deepseek-v4.1-flash` |
| `LITSCOUT_LLM_THINKING` | `default` / `disabled` / `low`（成本/精度权衡） | `default` |
| `OPENALEX_API_KEY` / `LITSCOUT_OPENALEX_EMAIL` | OpenAlex 官方 key / 联系邮箱（强烈建议配置：免费额度按 IP 共享且很低） | — |

### 成本控制

- 本地排序把进入 LLM 的候选压到 `--llm-fraction`（默认 15%）+ 缺摘要/引文相连的必审项，单轮上限 `--max-llm-papers`。
- `--max-api-cost`（默认 0.05 USD）、`--max-llm-tokens`（默认 200000）、`--max-candidates`（默认 3000）任一耗尽即 `BUDGET_LIMIT` 并保存现场。
- 所有 Token/费用均来自真实 API 返回的 usage / `X-RateLimit-Cost-USD` 头，不使用估算值冒充实测。
- **比例必须用公开数据校准，不能假设高召回**：SYNERGY+ 离线实测（10 综述 / 25,331 候选池）
  显示本地 TF-IDF 排序的池内 Recall@10%=28.3%、Recall@20%=45.9%，达到 95% 池内召回平均需筛读
  82.8% 候选池（WSS@95 宏平均 0.12，未达建议目标 0.70）。真实 smoke run 的 DEFERRED 抽样审计
  （n=60，同 prompt/模型）估计默认 12% 漏斗的候选池召回仅约 13%。因此 `--llm-fraction 0.15` 是
  成本优先的默认值，**不保证 95% 召回**；需要高召回时应显著调大该比例并用 `deferred.csv` 人工复核。

### 复用与修复

- `handoff.py` 不重写下载框架：直接调用现有 `download.py`（Sci-Hub 镜像链 + OA 回退）与 `rename.py`（化学归一化关键词重命名）。
- 修复“重命名后 DOI 重复下载”：先从 `papers/` 递归扫描 `*.meta.json` 的 DOI + 文件名 DOI 模式建立已有文献索引，再决定下载清单。
- PDF 身份核验（DOI 命中 / 标题 token 重叠）、下载失败清单写入 `handoff_report.json` 与 `missing_pdf.csv`
  （`missing_pdf.csv` 只收下载失败/身份不匹配；SI 提及状态只写 `handoff_report.json`）；部分失败不阻断成功文件归档。

---

## lit-organizer 原流程（下载/归档）

你是一个学术文献整理专家。你的职责是从PDF文献中提取关键元数据，按研究主题自动分类，并按照统一格式批量重命名文件。

## 适用场景

当用户提供以下请求时，使用本Skill：

- "给我这几个 DOI，下载文献并整理好"（一条龙：下载→重命名）
- "下载这篇文献"、"从 Sci-Hub 下载"
- "整理文献"、"分类文献"、"重命名PDF"
- "按主题分类我的论文"
- "把文献按作者-年份-期刊格式重命名"
- 目录中包含大量学术PDF需要规范化管理
- 基金撰写、课题组文献库整理、博硕论文参考文献管理

## 前置依赖

- Python 3.9+
- **LitScout 检索/筛选**：`pip install pyalex scikit-learn`（见 `requirements.txt`）
- **重命名**：PyPDF2 (`pip install PyPDF2`)
- **下载**：纯标准库，无额外依赖
- **LLM**：OpenAI 兼容 `/chat/completions` 端点（默认复用 OpenCode Go；可用 `LITSCOUT_LLM_*` 覆盖）

验证：
```bash
python3 -c "import pyalex, sklearn, PyPDF2; print('OK')"
```

## 工作流程概览

```
Phase 0: DOWNLOAD → DOI → PDF（Sci-Hub 镜像链 + OA/PMC-PoW 回退 + 元数据 sidecar）
Phase 1: EXTRACT  → 从 sidecar 或 PDF 提取元数据
Phase 2: CLASSIFY → 按研究主题关键词分类
Phase 3: RENAME   → 化学归一化 + 关键词标题，按"年份_作者_期刊_标题"重命名
Phase 4: VERIFY   → 验证结果，人工修正问题文件与关键词质量
```

**可直接运行的固化脚本（一条龙，以它们为准）**：
- `scripts/download.py` — Phase 0
- `scripts/rename.py` — Phase 1+3（sidecar 优先 → 文件名回退 → PDF 提取）

---

## Phase 0: DOWNLOAD — DOI → PDF（一条龙入口）

### 用法

```bash
SKILL=~/.config/opencode/skills/lit-organizer/scripts

# 单篇 / 多篇 DOI
python3 $SKILL/download.py 10.1021/ja00527a032 --out ./papers

# 批量（每行一个 DOI，# 开头为注释）
printf '# SN2 论文\n10.1021/ja00466a059\n10.1016/0040-4039(84)80012-X\n' > dois.txt
python3 $SKILL/download.py --file dois.txt --out ./papers
```

参数：`--out`（默认当前目录）、`--sleep`（DOI 间隔秒数，默认 1.5）

### 策略链（每个 DOI 依次执行）

```
1. Sci-Hub 镜像链（实测优先级：.ee → .vg → .ren → .ru → .shop → .tf → .box → .st）
   └ 解析文章页 <iframe id="pdf"> → 从无防护 PDF 宿主（sci.bban.top）直连下载
   └ 挑战页 / 403 / 未收录 / 非 PDF → 记录原因，跳下一镜像
2. OA 回退：Semantic Scholar（免 key）
   ├ 有 PubMedCentral ID → 解 SHA-256 PoW（difficulty=4，秒级算出）取 PMC PDF
   └ 否则 → 尝试 openAccessPdf 出版商直链
3. 全失败 → 打印每镜像失败原因，退出码 1
```

### 输出（供 rename 阶段消费）

| 文件 | 说明 |
|------|------|
| `10.1021_ja00527a032.pdf` | 临时名（DOI，`/`→`_`），rename 后转正 |
| `10.1021_ja00527a032.meta.json` | 元数据 sidecar：title/year/venue/first_author；**rename 优先读它**，重命名后随文件改名保留 |

### 已知环境行为（实测）

- Sci-Hub 对**未收录 DOI**（2021 年后新文献）返回 Verification 页而非 404 → 属正常，自动落入 OA 回退
- PMC 短时间重复请求会升级为 reCAPTCHA → 冷却几分钟后恢复 PoW，重跑即可
- 镜像批量连打可能触发 IP 限流 → 调大 `--sleep` 或换时间重试
- 全部镜像同时 challenge ≠ 脚本坏，是环境限流；脚本已给出每镜像原因日志

### 一条龙完整命令

```bash
python3 $SKILL/download.py --file dois.txt --out ./papers && \
python3 $SKILL/rename.py --dir ./papers
# → 再把新文件行追加到目录的 文献清单.md
```

---

## Phase 1: EXTRACT — 元数据提取

### 1.1 提取策略

对每个PDF，从前3-5页提取以下四元组：

| 字段 | 提取优先级 | 说明 |
|------|-----------|------|
| **year** | 文件名 > PDF文本 | 4位年份，范围1900-2025 |
| **author** | 星标(*) > 通讯作者行 > 邮箱 | 仅提取姓氏(Last Name) |
| **journal** | PDF文本头部 > DOI前缀推断 | 使用标准缩写 |
| **title** | PDF正文前几行 | 排除元数据行 |

### 1.2 通讯作者识别（核心逻辑）

**最重要的规则：通讯作者通常在作者列表中用星标(*)标记。**

#### 模式1: 星标在作者名后
```
Benjamin List*
David A. Evans,* Zachary K. Sweeney, Tomislav Rovis
MarcL. Snapper*
Annaliese K. Franz*
```

提取正则：
```python
r'([A-Z][a-z]+(?:\s+[A-Z]\.?\s*)*(?:\s+[A-Z][a-z]+)*)\s*\*'  # "Name*"
r'([A-Z][a-z]+(?:\s+[A-Z]\.?\s*)*(?:\s+[A-Z][a-z]+)*)\s*\d*,?\d*\s*\*'  # "Name1,2*"
```

#### 模式2: 星标在多作者行末尾
```
Junfeng Yang, *,† Qiao Sun, and Naohiko Yoshikai *
```

正则：匹配行中最后一个带`*`的完整人名。

#### 模式3: 通讯作者行明确标注
```
*To whom correspondence should be addressed. E-mail: xxx@xxx
*Corresponding author. Department of Chemistry...
```

正则：
```python
r'[∗*]\s*(?:Corresponding author|To whom correspondence should be addressed)'
r'E-mail\s*:\s*([a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,})'
```

#### 模式4: 仅邮箱可用
从邮箱用户名提取姓氏：
```python
def extract_author_from_email(email):
    username = email.split('@')[0]
    username = re.sub(r'[^a-zA-Z]', '', username)
    return username.capitalize() if username else None
```

### 1.3 期刊识别

#### 标准缩写映射表
```python
JOURNAL_MAP = {
    r'Angew\s*Chem\s*Int\s*Ed': 'Angew Chem Int Ed',
    r'Nature': 'Nature',
    r'JACS|Journal\s*of\s*the\s*American\s*Chemical\s*Society': 'JACS',
    r'Organic\s*Letters|Org\s*Lett': 'Org Lett',
    r'Accounts\s*of\s*Chemical\s*Research|Acc\s*Chem\s*Res': 'Acc Chem Res',
    r'Chemical\s*Communications|Chem\s*Commun': 'Chem Commun',
    r'Chemical\s*Science|Chem\s*Sci': 'Chem Sci',
    r'Organic\s*&\s*Biomolecular\s*Chemistry|Org\s*Biomol\s*Chem': 'Org Biomol Chem',
    r'Organic\s*Chemistry\s*Frontiers|Org\s*Chem\s*Front': 'Org Chem Front',
    r'Phytochemistry': 'Phytochemistry',
    r'Fitoterapia': 'Fitoterapia',
    r'Chemistry\s*Letters|Chem\s*Lett': 'Chem Lett',
    r'Dalton\s*Transactions|Dalton\s*Trans': 'Dalton Trans',
    # --- 2026-10 增补（顺序敏感：多词/带限定的模式必须放在泛化模式之前） ---
    r'Tetrahedron\s*Lett(?:ers)?': 'Tetrahedron Lett',   # 必须在 Tetrahedron 之前
    r'Tetrahedron(?!\.?\s*Lett)': 'Tetrahedron',
    r'J\s*Org\s*Chem|Journal\s*of\s*Organic\s*Chemistry': 'J Org Chem',
    r'Tetrahedron\s*Asymmetry': 'Tetrahedron Asymmetry',
    r'Synlett': 'Synlett',
    r'Synthesis': 'Synthesis',
}
```

#### DOI前缀推断
```python
# 匹配规则：按前缀长度降序检查（更精确的前缀优先），勿按字典序
DOI_TO_JOURNAL = {
    # 精确前缀（须先于泛化前缀匹配）
    '10.1016/0040-4039': 'Tetrahedron Lett',
    '10.1016/0040-4027': 'Tetrahedron',
    '10.1016/0040-4028': 'Tetrahedron Asymmetry',
    '10.1021/jo': 'J Org Chem',
    '10.1021/ol': 'Org Lett',
    '10.1021/ja': 'JACS',
    '10.1002/anie': 'Angew Chem Int Ed',
    # 泛化前缀（兜底）
    '10.1038/': 'Nature',
    '10.1039/': 'Chem Commun',   # 实际含 Chem Sci，须先查 JOURNAL_MAP 正文
    '10.1016/': 'Elsevier',
}
```

### 1.4 标题提取

从PDF文本中寻找第一个"看起来像标题"的行：

```python
def is_title_line(line):
    if len(line) < 15 or len(line) > 200:
        return False
    # 排除元数据行
    skip_words = ['received', 'published', 'doi:', 'copyright', 'abstract',
                  'introduction', 'references', 'supporting information',
                  'corresponding author', 'e-mail']
    if any(w in line.lower() for w in skip_words):
        return False
    # 排除全大写或全小写
    if line == line.upper() or line == line.lower():
        return False
    return True
```

### 1.5 年份提取

```python
YEAR_PATTERNS = [
    r'(\d{4})\s*(?:©|Copyright)',
    r'(?:Received|Published|Available online)\s*:?\s*\d{1,2}\s+\w+\s+(\d{4})',
    r'©\s*(\d{4})',
    r'\((\d{4})\)',
    r'doi:.*?(\d{4})',
]
# 验证范围: 1900-2025
```

---

## Phase 2: CLASSIFY — 主题分类

### 2.1 分类流程

1. 对每个PDF提取前3页文本
2. **优先级规则匹配**（高优先级规则先匹配，避免类别冲突）
3. 标题关键词优先于正文关键词
4. 无法匹配时归入"基础综述与概念"

### 2.2 分类体系（按催化类型 + 文献类型，避免交叉污染）

**核心原则：一个文献只属于一个类别，按"主要内容"归类。**

```python
CATEGORIES = {
    "01_基础综述与概念": {
        "desc": "领域综述、开创性概念、方法学总论、无法明确分类的文献",
        "keywords": ["review", "perspective", "strategies", "new strategies",
                     "journey", "total syntheses", "biomolecular chemistry"],
    },
    "02_Lewis酸催化": {
        "desc": "金属Lewis酸催化、手性配体、噁唑硼烷、铜催化",
        "keywords": ["Lewis acid", "oxazaborolidine", "chiral ligand",
                     "scandium", "copper", "Cu(I)", "boron"],
    },
    "03_有机催化_胺催化": {
        "desc": "有机催化中的胺催化、烯胺/亚胺离子/SOMO",
        "keywords": ["organocatalysis", "organocatalyst", "amine", "enamine",
                     "iminium", "proline", "SOMO", "MacMillan"],
    },
    "04_IDPi_Bronsted酸催化": {
        "desc": "IDPi催化、手性Brønsted酸催化",
        "keywords": ["IDPi", "Brønsted acid", "confined acid"],
    },
    "05_烯丙基化与Sakurai反应": {
        "desc": "烯丙基化、Sakurai反应、Hosomi-Sakurai、烯丙基硅烷",
        "keywords": ["allylation", "Sakurai", "allylsilane", "Hosomi"],
    },
    "06_环化与成环反应": {
        "desc": "环化反应、[3+2]、[4+2]、carboannulation、Diels-Alder、spirooxindole",
        "keywords": ["carboannulation", "cycloaddition", "Diels-Alder",
                     "annulation", "cyclization", "[3+2]", "[4+2]",
                     "spirooxindole", "cyclopentene"],
    },
    "07_天然产物全合成": {
        "desc": "天然产物全合成、萜类、三萜、天然产物化学综述",
        "keywords": ["total synthesis", "natural product", "triterpenoid",
                     "schinortriterpenoid", "Schisandraceae", "terpene"],
    },
    "08_植物化学与分离": {
        "desc": "植物化学成分分离鉴定（非合成），通过期刊判断",
        "keywords": ["phytochemistry", "fitoterapia", "isolation",
                     "characterization", "plant"],
    },
    "09_反应机理与立体化学": {
        "desc": "反应机理研究、立体化学、构效关系",
        "keywords": ["mechanism", "stereochemistry", "bromodemetalation",
                     "stereoselectivity"],
    }
}
```

### 2.3 分类算法（优先级规则，非简单关键词计数）

```python
def classify_paper(text, title):
    """按优先级从高到低匹配，避免类别冲突。"""
    text_lower = text.lower()
    title_lower = title.lower()

    # === 优先级1：期刊判断 ===
    if "phytochemistry" in text_lower[:500] or "fitoterapia" in text_lower[:500]:
        return "08_植物化学与分离"

    # === 优先级2：天然产物 ===
    if any(kw in text_lower for kw in ["triterpenoid", "schinortriterpenoid",
                                        "schisandraceae"]):
        return "07_天然产物全合成"

    # === 优先级3：IDPi / Brønsted酸 ===
    if "idpi" in text_lower:
        return "04_IDPi_Bronsted酸催化"

    # === 优先级4：SOMO ===
    if "somo activation" in text_lower:
        return "03_有机催化_胺催化"

    # === 优先级5：有机催化 ===
    if any(kw in text_lower for kw in ["organocatalysis", "organocatalyst",
                                        "enamine catalysis", "iminium catalysis"]):
        return "03_有机催化_胺催化"

    # === 优先级6：烯丙基化（标题优先） ===
    if any(kw in title_lower for kw in ["sakurai", "allylation", "hosomi"]):
        return "05_烯丙基化与Sakurai反应"
    allylation_count = sum(text_lower.count(kw) for kw in
                          ["allylation", "sakurai", "hosomi", "allylsilane"])
    if allylation_count >= 3:
        return "05_烯丙基化与Sakurai反应"

    # === 优先级7：环化反应（标题优先） ===
    if any(kw in title_lower for kw in ["carboannulation", "cycloaddition",
                                          "spirooxindole", "diels-alder"]):
        return "06_环化与成环反应"

    # === 优先级8：Lewis酸催化 ===
    if any(kw in text_lower for kw in ["oxazaborolidine", "chiral lewis acid",
                                        "scandium catalyst", "copper catalyst"]):
        return "02_Lewis酸催化"

    # === 优先级9：综述 ===
    if any(kw in title_lower for kw in ["total synthesis", "journey",
                                         "review", "perspective"]):
        return "01_基础综述与概念"

    # === 优先级10：机理 ===
    if "bromodemetalation" in text_lower:
        return "09_反应机理与立体化学"

    # === 默认 ===
    return "01_基础综述与概念"
```

### 2.4 关键改进点

| 旧方案问题 | 新方案改进 |
|-----------|-----------|
| "不对称催化"是垃圾桶 | 取消该类别，按催化类型细分 |
| "合成方法"杂乱 | 拆分为"天然产物"、"环化"、"机理"等 |
| 简单关键词计数导致误分类 | 优先级规则，标题关键词优先 |
| 全合成综述和方法学混放 | 综述归"基础综述"，全合成归"天然产物" |
| 植物化学混入合成方法 | 通过期刊判断，单独分类 |

### 2.5 自动创建目录并移动文件

```python
for category, files in classification.items():
    category_dir = pdf_dir / category
    category_dir.mkdir(exist_ok=True)
    for f in files:
        shutil.move(str(pdf_dir / f), str(category_dir / f))
```

---

## Phase 3: RENAME — 文件重命名

> 可直接运行：`python3 scripts/rename.py --dir <目录>`（`--dry-run` 预览 / `--force` 重处理已规范化的文件 / 退出码 1 = 有失败文件）

### 3.1 目标格式

```
{年份}_{通讯作者姓氏}_{期刊缩写}_{标题关键词}.pdf
```

**标题字段 = 关键词式（3-6 个实词），不是完整标题**（2026-10 起生效）：

1. 只取标题第一子句（第一个 `". "` 之前的部分；双句式长标题常见）
2. 删除停用词（虚词 + 程度副词）
3. 保留 3-6 个内容词——**连字符化合物词整体保留算一个词**（如 `Copper-Catalyzed`）
4. 超过 6 个时保留前 6 个，**VERIFY 阶段人工复核是否丢核心概念**（必要时手挑）

```python
STOPWORDS = {'a', 'an', 'the', 'of', 'in', 'on', 'to', 'towards', 'toward',
             'with', 'via', 'for', 'and', 'or', 'by', 'from', 'under',
             'into', 'involving', 'using', 'between', 'is', 'are', 'at', 'as',
             'very', 'remarkably', 'completely', 'efficiently', 'highly'}
```

示例（完整标题 → 关键词式）：

| 完整标题 | 结果 |
|---------|------|
| Copper-Catalyzed Asymmetric Allylic Alkylation of Racemic Inert Cyclic Allylic Ethers under Batch and Flow Conditions | `2023_Li_Chem_Sci_Copper-Catalyzed_Asymmetric_Allylic_Alkylation_Cyclic_Ethers.pdf` |
| Reactivity of RCu,BF₃ and R₂CuLi,BF₃ Towards Allylic Acetals and Ethers | `1984_Ghribi_Tetrahedron_Lett_RCu_R2CuLi_BF3_Allylic_Acetals_Ethers.pdf` |
| Enantioselective Organocatalysis (short) | `2016_Benjamin_List_Angew_Chem_Int_Ed_Enantioselective_Organocatalysis.pdf` |

### 3.2 化学字符归一化（清洗前必做）

化学符号直接走 `clean()` 会**丢信息**：`BF₃`→`BF`（下标₃非word字符被剥掉）、`γ-Attack`→`Attack`（若先去标点）。必须先归一化：

```python
def normalize_chemistry(text):
    # 1) 下标/上标数字 → ASCII 数字
    trans = str.maketrans('₀₁₂₃₄₅₆₇₈₉⁰¹²³⁴⁵⁶⁷⁸⁹',
                          '01234567890123456789')
    text = text.translate(trans)
    # 2) 希腊字母 → 拼写（ASCII 安全、跨平台可检索）
    for k, v in {'α': 'alpha', 'β': 'beta', 'γ': 'gamma', 'δ': 'delta',
                 'ε': 'epsilon', 'μ': 'mu', 'Δ': 'Delta', 'Ω': 'Omega',
                 'σ': 'sigma'}.items():
        text = text.replace(k, v)
    # 3) 中点/项目符号 → 空格（RCu·BF₃ → RCu BF3）
    text = text.replace('·', ' ').replace('•', ' ')
    return text
```

**处理顺序（固定）**：
```
提取元数据 → normalize_chemistry → 关键词抽取(3.1) → clean_filename_part(3.3) → 拼接
```

### 3.3 文件名清洗规则

```python
def clean_filename_part(text, max_len=80):
    if not text:
        return "Unknown"
    text = re.sub(r'[^\w\s-]', '', text)   # 只保留字母数字空格连字符
    text = re.sub(r'\s+', '_', text)        # 空格转下划线
    text = re.sub(r'_+', '_', text)         # 合并连续下划线
    text = text.strip('_')
    if len(text) > max_len:                 # 兜底截断（关键词模式下很少触发）
        text = text[:max_len].rsplit('_', 1)[0]
    return text
```

> 注：标题长度由 3.1 的**词数上限（6词）**控制，`max_len=80` 仅为兜底，不再用旧版 50 字符截断（会拦腰截断 `Copper-Catalyzed_..._Cyclic_Ethers` 这类长关键词组）。

### 3.4 命名冲突处理

```python
if new_path.exists() and new_path != old_path:
    base = new_path.stem
    counter = 1
    while new_path.exists():
        new_path = parent / f"{base}_{counter}.pdf"
        counter += 1
```

---

## Phase 4: VERIFY — 验证与修正

### 4.1 自动验证

重命名后检查：
1. 总文件数是否一致（无遗漏、无丢失）
2. 是否存在`Unknown`字段（需人工确认）
3. 是否有命名冲突
4. **关键词标题质量**：3-6 词是否丢掉核心概念（研究对象/反应类型）？丢了就手改文件名

### 4.2 问题文件处理

对包含`Unknown`或提取明显错误的文件：
1. 用`PyPDF2`重新提取全文
2. 搜索`*`标记的作者名
3. 搜索`Corresponding author`行
4. 搜索`E-mail`行
5. 如仍无法识别，列入"需人工检查"清单

### 4.3 输出报告

生成 `分类总结_Classification_Summary.md`：

```markdown
# 文献分类总结

## 总计: N 篇文献

### 类别1
**描述**: ...
**数量**: M 篇
- file1.pdf
- file2.pdf

## 分类方法
1. 从PDF前3页提取文本
2. 基于关键词频率分类
3. 按"年份_作者_期刊_标题"格式重命名

## 注意事项
- 部分文献涉及多主题，仅按主要关键词分类
- "其他"类别需人工进一步确认
```

---

## 执行入口（硬约束 · 必须遵守）

**本 skill 的执行入口只有以下固定脚本。禁止为本 skill 的流程新建临时脚本（不许写 /tmp/lit_organizer.py、dl_browser.py 之类的一次性轮子）：**

| 阶段 | 固定脚本 | 说明 |
|------|---------|------|
| LitScout Step 1 扩词 | `scripts/expand.py` | 一次 LLM → `topic.json`（纳入/排除 + 5–8 词簇），`--yes` 冻结 |
| LitScout Step 2-4 检索/筛选/停止 | `scripts/search_loop.py` | PyAlex 检索 + 双向引文 + TF-IDF 排序 + 批量 LLM 精判 + 四态停止 + 断点续传 |
| LitScout Step 5 归档衔接 | `scripts/handoff.py` | 导出清单 + 调 download/rename + PDF 身份核验 + SI 状态 |
| 数据库层 | `scripts/db.py` | 唯一 SQLite 层（papers + edges 两表） |
| Phase 0 下载 | `scripts/download.py` | DOI → PDF + 元数据 sidecar，Sci-Hub 链 + OA 回退 |
| Phase 1+3 重命名 | `scripts/rename.py` | sidecar → 关键词重命名，`--dry-run` / `--force` |

```bash
SKILL=~/.config/opencode/skills/lit-organizer/scripts
# LitScout 一条龙
python3 $SKILL/expand.py --topic "<主题>" --workspace ./phobol --yes
python3 $SKILL/search_loop.py --workspace ./phobol --smoke
python3 $SKILL/handoff.py --workspace ./phobol
# 或仅有 DOI 时
python3 $SKILL/download.py --file dois.txt --out ./papers && \
python3 $SKILL/rename.py --dir ./papers
```

**停止规则（失败时的行为，优先级最高）：**

1. **管线内失败**（镜像全部 challenge / PMC reCAPTCHA 冷却 / 查无 OA 副本）→ 最多重试 1 次，然后**输出失败报告并询问用户**；禁止转即兴写脚本继续抓
2. **超出本 skill 范围**（SI 附件、figshare 数据文件、2022+ 无 OA 新文献、机构权限墙）→ 直接向用户报告已知链接清单与阻塞原因，不要用 playwright/curl 现场造轮子
3. **需要扩展** → 直接修改 `scripts/` 下的脚本并保留改动（那是唯一源头），不要在 /tmp 另起炉灶

Phase 1 提取规则与 Phase 2 分类体系是**参考知识**（供理解与改造用）；可执行逻辑一律以 `scripts/` 为准。

---

## 自定义指南

所有改造都在 `scripts/` 下进行（唯一源头），改完提交回仓库。

### 修改分类关键词

Phase 2 的 `CATEGORIES` 字典是参考知识；要让分类可执行，在 `scripts/rename.py` 中加入该逻辑（重命名时顺带移动到分类目录）。关键词应为小写。

### 修改目标目录

用命令行参数，不要改代码：`download.py --out <目录>`、`rename.py --dir <目录>`。

### 修改命名格式

改 `scripts/rename.py` 中 `rename_one()` 的 `new_name = f"..."` 模板。例如：
- `{year}_{author}_{title}.pdf` （省略期刊）
- `{author}-{year}-{journal}-{title}.pdf` （用连字符分隔）

---

## 注意事项

1. **PDF文本提取质量取决于PDF编码**：扫描版PDF无法提取文本，需OCR预处理
2. **星标(*)是最可靠的通讯作者标记**：优先使用此信号
3. **邮箱提取是最后手段**：用户名可能不是标准姓氏格式
4. **期刊识别依赖PDF头部文本**：部分PDF头部信息不完整
5. **标题可能包含OCR噪声**：建议人工抽查标题质量
6. **分类结果仅供参考**：多主题文献仅按主要关键词归类
