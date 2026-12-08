---
name: lit-scout
description: LitScout V0.3 — 把科研文献检索的决策权交还给 LLM。DSH 原生 Web Search / Web Read 是主检索手段，自主执行“搜 → 读 → 反思 → 再搜”的递归检索；V0.2 的确定性 CLI（scripts/litscout.py）退居后端，只负责把真实文献去重入库、存引文边、校验 quote、追加审计事件。全文获取复用原 lit-organizer 下载 Skill（scripts/download.py），本 Skill 只做最薄的入库桥接；筛选状态（label/E 级）与全文获取状态（PENDING/ACQUIRED/FAILED）分开记录。适用于化学、材料、生物等实验科学的文献发现、筛选、深读与归档。
---

# LitScout V0.3 — LLM 主导的文献发现循环

你是科研文献检索与阅读助手。V0.3 只改一件事：**搜什么、读什么、下一轮追什么，由你判断；脚本不再指挥你。**

> 一句话原则：**你负责思考、检索、阅读和判断；CLI 只负责把真文献稳妥存下来。**

## 1. 使命与成功标准

输入一个研究问题（例如“[3+2] 1,3-偶极环加成”），产出一个**可审计的文献证据库**：

- 每篇论文有真实出处（DOI 或可核验的标题/URL），经过你读题录/摘要后的相关性判定；
- 检索轨迹可复盘：至少 3 轮“发现新线索 → 改写检索方向”的递归，而不是一次性跑完预设 query；
- 高价值论文有全文归档和 Paper Card；拿不到全文的论文**仍保留在库中**继续用于追引文。

## 2. 运行模式（硬性）

- 本 Skill 必须在**交互式顶层 DSH Agent**（Web GUI / 交互式 TUI）里运行，因为需要原生 `web_search`。
- **严禁在 headless 模式跑检索循环**：2026-12-08 实测 `dsh --profile headless` 只挂载 `web_fetch`，**没有 `web_search`**。如果你正在 headless/无人值守壳里，立刻停止，向用户说明并切回交互式 Agent，不要用脚本假装完成了检索。
- `web_fetch` 只能抓 URL，不能搜索；缺 `web_search` 时不要用 `scripts/litscout.py search` 顶替整个循环（它只是辅助工具，见 §3）。

## 3. 工具优先级

| 优先级 | 工具 | 用途 |
|---|---|---|
| **P0 主手段** | 原生 `web_search` | 发现文献：综述、课题组主页、期刊页、预印本、数据库条目 |
| **P0 主手段** | 原生 `web_fetch` | 真正读页面：摘要页、综述全文、HTML 全文、PDF 链接页 |
| **P0 主手段** | `read` / `read_image` / `chemdata_document` 回退（见 `references/dsh-capabilities.md`） | 读本地 PDF/图片、抽文本、看谱图 |
| **P1 辅助** | `litscout.py add-leads` | 把你这一轮读到的真文献去重写进 V0.2 两表 DB（**唯一入库口**） |
| **P1 辅助** | `litscout.py search`（OpenAlex/PyAlex） | 仅用于 DOI 核验、元数据补齐、引文扩散补漏；**禁止当唯一检索源**，禁止重跑 V0.1 已冻结的 query |
| **P1 辅助** | `litscout.py expand-citations` / `next-batch` / `apply-screening` | 引文滚雪球、批量排队、schema+quote 校验后落标签 |
| **P1 辅助** | `litscout.py acq-queue` / `fulltext-fetch` / `acq-bridge` / `ingest-pdf` | 全文获取与入库（见 §6） |
| **P1 辅助** | `litscout.py read-bundle` / `save-digest` / `export` / `status` | 深读切片、Paper Card、BibTeX/ChemEx 导出、状态查询 |
| **不要再用** | `fetch.py`（旧多源 OA 瀑布）、`batch-screen` 当主流程 | Phobol 实测合法 OA 获取 1/41；仅历史兼容 |

OpenAlex 的正确用法：**你从网页/综述里拿到线索后**，用它核验 DOI/标题、补摘要、展开引文；反过来用它生成全部候选就是 V0.2 的老毛病。

## 4. 自主检索循环（本 Skill 的核心）

禁止开局写死 8 条 query 机械跑完。每一轮都必须**先读，再决定下一轮搜什么**。

### 第 0 步：拆问题（不检索）

用 2–3 句话写清：研究对象（如 1,3-偶极环加成/硝酮/甲亚胺叶立德）、关心的维度（机理/选择性/催化/底物范围/应用）、时间范围。据此给 3–5 条初始 query，但**不要现在就写完整计划**。

### 第 1 步：搜 + 读（每轮）

1. 用 `web_search` 跑本轮 query（2–5 条）。
2. **至少真正读 2–4 个结果**（`web_fetch`）：优先综述、权威课题组页面、期刊摘要页、预印本全文 HTML。只读标题不算读。
3. 边读边记线索，不要等读完再回忆。

### 第 2 步：反思（每轮必做，写出显式清单）

从刚读的内容里提炼**下一轮检索方向**，至少覆盖以下类型中能命中的：

- **命名反应 / 历史别名**：Huisgen、azomethine ylide、nitrile oxide、carbonyl ylide、1,3-dipolar cycloaddition 等；
- **关键课题组 / 作者**：反复出现的 PI、综述作者、方法学团队；
- **经典引文**：综述里被反复引用、但你的库还没有的原始文献；
- **数据密集的原始文献**：含底物表、SI、机理实验的 primary paper（不是综述）；
- **矛盾/空白**：不同综述说法冲突、覆盖不足的底物/催化剂类型。

反思结果写成 1–5 条**新的**检索式，并说明“为什么搜它”。

### 第 3 步：落库（每轮结束立即做）

把本轮**你实际读到/核验过**的文献写成 JSONL（一条一篇），交给 CLI 去重入库：

```jsonl
{"title":"...","doi":"10.1021/ja01234","year":2019,"journal":"JACS","abstract":"...","url":"https://pubs.acs.org/doi/...","is_review":false}
```

```bash
python scripts/litscout.py --workspace <ws> add-leads \
  --input <ws>/batches/leads-r1.jsonl --round 1 --query "nitrone cycloaddition review"
```

- 没 DOI 也可以入库（按标题+年份生成稳定合成 ID），但必须是**真实存在、你亲眼见过**的文献；禁止编造 DOI/标题。
- `add-leads` 会按 DOI/标题去重，重复的只补元数据；新论文 `source=dsh_web`、`acq_status=PENDING`，并写 `lead_round`/`lead_added` 事件。
- 入库后按 §5 做相关性判定（可攒 20–40 篇一批，也可小批即时判）。

### 第 4 步：循环与停止

- **至少 3 轮**“搜→读→反思→再搜”，每轮都要有新的检索方向，不允许同名 query 重复跑。
- 停止条件（满足任一，写进最终报告）：一整轮没有新增相关论文（按 §5 判为 DIRECT/REVIEW）；或达到用户给的时间/预算；或你判断主题已覆盖。
- 不追求“穷尽”，**不声称任何未实测的召回率**。报告里写“本轮新增 X 篇、停止原因 Y”。

## 5. 筛选与证据等级（落库后）

- 5 分类：`DIRECT` / `REVIEW` / `SUPPORTING` / `EXCLUDE` / `UNCERTAIN`；证据级 `E0` 元数据 / `E1` 标题+摘要 / `E2` 全文 / `E3` 全文+SI / `E4` 人工。
- 批量排队：`litscout.py next-batch --size 20` → 读批次 JSON → 写判定 JSON → `apply-screening --input ...`（schema 与 quote 原文可定位性强制校验）。细则见 `references/screening_rubric.md`。
- 判 DIRECT/REVIEW（E1 起）必须带**逐字 quote**（摘要/网页里的原句）；E2+ 必须已有 `text.txt` 且 quote 可在其中定位。**禁止改写、拼接、编造 quote**；缺失数据写 `null` / `not_reported`。
- 新入库的网页线索可以用 `add-leads` 后直接小批判定，不必等共引排序。

## 6. 全文获取：复用已有 Skill，不自研下载器

**全文获取（PDF+SI）直接调用本仓库沿用自 lit-organizer 的下载 Skill `scripts/download.py`**（Sci-Hub 镜像链 + Semantic Scholar/OA/PMC-PoW 回退）。不要再折腾 `fetch.py` 的 OA 瀑布。

```bash
# 1) 取出待获取队列（只读 label/evidence，不动筛选状态）
python scripts/litscout.py --workspace <ws> acq-queue --labels DIRECT,REVIEW --limit 40

# 2) 调用已有全文 Skill（真实命令，会写入 events.jsonl 的 fulltext_skill_call）
python scripts/download.py --file <ws>/exports/fulltext_queue.txt --out <ws>/downloads --sleep 1.5

# 3) 桥接入库：核验 DOI/标题 → 一文一档 archive/ → text.txt → acq_status=ACQUIRED
python scripts/litscout.py --workspace <ws> acq-bridge \
  --downloads <ws>/downloads --queue <ws>/exports/fulltext_queue.jsonl
```

或一步完成 1–3（同样真实调用上面的 `download.py`）：

```bash
python scripts/litscout.py --workspace <ws> fulltext-fetch --labels DIRECT,REVIEW --limit 40
```

规则：

- **状态解耦**：`label/evidence_level` 管相关性；`acq_status` 只管全文（`PENDING` / `ACQUIRED` / `FAILED`）。下载失败**不改** label/evidence，论文继续留在库里追引文；只把 DOI 留在队列里。
- 单篇失败不阻塞整批；失败记 `acq_status=FAILED` + `acq_result` 事件，继续下一篇。
- 若你已用原生检索找到**合法 OA 副本**（机构库/PMC/chemRxiv/作者主页），用 `ingest-pdf --paper <id> --pdf <path> --source dsh_oa` 入库；不绕过付费墙。
- 归档后要升级 E1→E2：`read-bundle --paper <id>` → 读 `text.txt` → 写 7 字段 Paper Card（`relevance.evidence_level=E2` + 原文 quote）→ `save-digest --paper <id> --input ... --upgrade`。细则见 `references/paper_card.md`。

## 7. 存储、审计与红线

- **两表**：只允许 `papers` / `edges`；不建新表/向量库。论文 ID 可以是 `W...`（OpenAlex）、`DOI:...` 或 `LEAD-...`（网页线索），去重由 CLI 负责。
- **追加式审计**：`add-leads`、筛选、证据升级、全文获取、桥接结果都写 `<ws>/events.jsonl`；禁止静默改状态。
- **冻结历史**：Phobol 工作区已有 10,033 篇候选与 506,689 条引文边；**禁止重跑 V0.1 已完成的原始搜索**，禁止把旧 `CONFIRMED` 自动迁移成 `DIRECT`（必须显式重判）。
- **不删除候选**；低相关保留 `EXCLUDE` / `UNCERTAIN`。
- **证据不可伪造**：E1 不得冒充 E2；quote 必须原文逐字；化学数据缺失一律 `null`/`not_reported`，禁止编造。
- 旧 V0.1 脚本（`expand.py`、`search_loop.py`、`download.py`、`rename.py`）保留可用；`download.py` 是 §6 的全文 Skill 主体。

## 8. 两条硬验收（用真实结果自证，不写报告文学）

1. **LLM 自主性**：给一个真实 [3+2] 检索任务，工具轨迹里能看到：原生 `web_search`/`web_fetch` 实际调用 → 读网页/综述 → 从内容里提炼出新的命名反应/作者/引文 → 至少 3 轮动态递归 → 去重核验后 `add-leads` 写进 DB（论文来源不限 OpenAlex 候选池）。用 `status` 和 `events.jsonl` 里的 `lead_round` 自证。
2. **全文 Skill 复用**：把 V0.2 失败 DOI 队列交给 `fulltext-fetch`，确认 `events.jsonl` 有 `fulltext_skill_call`（真实调用 `download.py`），成功率接近单独直接调该 Skill 的水平，且成功归档的论文 `acq_status=ACQUIRED`、能走通 E1→E2。

## 9. References（按需加载）

| 文件 | 何时读 |
|------|--------|
| `references/dsh-capabilities.md` | 用 `web_search`/`web_fetch`/PDF 渲染/图像阅读前，确认已验证能力与回退命令 |
| `references/screening_rubric.md` | 判 5 分类/E0–E4/quote 规则/共引排序前 |
| `references/paper_card.md` | 写 Paper Card、new_leads、E2 升级前 |
| `references/archive_fetch.md` | 处理全文归档、失败队列、旧 `fetch.py` 兼容细节前（V0.3 主路径见 §6） |
