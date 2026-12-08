# LitScout · 科研文献检索、筛选与归档 Skill

科研文献**检索 → 筛选 → 下载 → 归档**一条龙 skill。

本仓库原先只负责“DOI → PDF → 规范化重命名”。LitScout V0.1 在它之上增量实现了前半场：
**输入研究主题 → 一次语义扩词并冻结检索方案 → OpenAlex 关键词检索 + 聚焦双向引文滚雪球 →
本地 TF-IDF 粗排 + 批量 LLM 极低成本精判 → 导出已确认文献并交给原有下载/重命名流程。**

> **项目更名（2026-12）**：本仓库原为 `lit-organizer`，现项目与 GitHub 仓库统一更名为 **LitScout**（仓库 `PengYangchao0808/lit-scout`）。Git 历史、提交与 tag 全部保留，旧仓库 URL 由 GitHub 自动重定向；下载/重命名脚本是原 lit-organizer 流程的延续。

设计原则（V0.1 冻结）：

- **一个主 Skill**（本仓库的 `SKILL.md`），不是多 Agent 编排。
- **一个 SQLite、两张表**：`papers` + `edges`。
- **四个新模块**：`db.py` / `expand.py` / `search_loop.py` / `handoff.py`。
- **一次语义扩词**，之后不再自动发散查询。
- **本地算法负责排序，LLM 只做必要的语义判定**（每批 10 篇，输出 `id/keep/review`）。
- 最大限度复用 **PyAlex**、**scikit-learn** 和原 lit-organizer 的下载/重命名能力（已并入本仓库）。
- 不引入向量数据库、图数据库、GNN、强化学习、多 Agent 框架或前端。

---

## 架构：四步闭环

```
expand.py        search_loop.py（确定性循环，非 Agent 自主循环）              handoff.py
主题 ──► topic.json ──► Wave0 关键词检索 ──► 本地排序 ──► 批量 LLM 精判 ──► 导出
                         │                                   │              ├─ confirmed_dois.txt
                         ├── Wave1..N 聚焦引文滚雪球 ◄────────┘              ├─ summary.csv
                         │   （只扩展 CONFIRMED 文献）                        ├─ deferred.csv
                         └── 停止规则：SATURATED / DEPTH_LIMIT /             ├─ missing_pdf.csv
                                        BUDGET_LIMIT / BLOCKED               └─ papers/ ──► download.py ──► rename.py
```

| 步骤 | 脚本 | 说明 |
|------|------|------|
| Step 1 扩词 | `scripts/expand.py` | 一次 LLM 调用生成纳入/排除标准 + 5–8 个精准检索词簇 + 可选种子 DOI，写入 `topic.json`；`--yes` 冻结 |
| Step 2 检索 | `scripts/search_loop.py` | PyAlex 关键词检索（冒烟 Top-100/查询、正式分页）；仅对 CONFIRMED 文献做向后（参考文献）+ 向前（被引）引文扩展，默认最大深度 2 |
| Step 3 筛选 | `scripts/search_loop.py` | `0.7·TF-IDF 文本相似度 + 0.2·引文连接 + 0.1·标题命中` 排序；每批 10 篇调 LLM，输出极简 JSON |
| Step 4 收口 | `scripts/search_loop.py` | 四种停止状态；`handoff.py` 负责导出与归档衔接 |

### 数据库（严格两张表）

```sql
CREATE TABLE papers (
    id TEXT PRIMARY KEY,          -- OpenAlex Work ID (W...)
    doi TEXT UNIQUE,              -- 规范化 DOI，可空（无 DOI 的历史文献仍可入库）
    title TEXT NOT NULL,
    abstract TEXT,
    year INTEGER,
    cited_by_count INTEGER,
    status TEXT DEFAULT 'PENDING',-- PENDING / DEFERRED / CONFIRMED / REJECTED
    score REAL,
    is_review INTEGER DEFAULT 0,
    depth INTEGER DEFAULT 0,
    expanded INTEGER DEFAULT 0,
    reason TEXT
);
CREATE TABLE edges (              -- 有向引文边：src 引用 dst
    src TEXT NOT NULL,
    dst TEXT NOT NULL,
    PRIMARY KEY (src, dst)
);
```

运行状态不建表，使用文件：`topic.json`（冻结方案）、`run.json`（波次/预算/游标/停止原因）、
`events.jsonl`（API 与筛选审计日志）、`lit_graph.sqlite`（候选与引文图）。

---

## 安装

```bash
git clone https://github.com/PengYangchao0808/lit-scout.git
cd lit-scout
pip install -r requirements.txt        # pyalex + scikit-learn + PyPDF2
```

Python 3.9+。`scripts/download.py` 下载阶段仍是纯标准库。

### LLM 配置

脚本通过 **OpenAI 兼容的 `/chat/completions`** 调用模型，默认复用本机已有的 OpenCode Go 路由：

| 环境变量 | 作用 | 默认 |
|----------|------|------|
| `LITSCOUT_LLM_API_KEY` | API key（也接受 `OPENCODE_GO_API_KEY` / `OPENCODE_API_KEY` / `DEEPSEEK_API_KEY` / `OPENAI_API_KEY`） | 回退到本机 DSH 凭据库 |
| `LITSCOUT_LLM_BASE_URL` | 基地址 | `https://opencode.ai/zen/go/v1` |
| `LITSCOUT_LLM_MODEL` | 模型 id | `deepseek-v4.1-flash` |
| `LITSCOUT_LLM_THINKING` | `default` / `disabled` / `low` | `default` |

> OpenAlex 免费额度按出口 IP 共享（约 $0.10/天），建议配置 `OPENALEX_API_KEY`
> 或至少 `LITSCOUT_OPENALEX_EMAIL`。所有请求费用从响应头 `X-RateLimit-Cost-USD` 实测累计。

---

## 快速开始

```bash
# 1) 扩词：一次 LLM 调用，生成并冻结 topic.json
python3 scripts/expand.py --topic "1,3-dipolar cycloaddition reactions" \
    --workspace ./phobol --yes

# 2) 检索 + 引文滚雪球 + 排序 + 批量精判
python3 scripts/search_loop.py --workspace ./phobol --smoke          # 冒烟：Top-100/查询
python3 scripts/search_loop.py --workspace ./phobol --per-query 400  # 正式：分页检索

# 3) 导出 + 复用下载/重命名（含 PDF 身份核验、SI 状态、失败清单）
python3 scripts/handoff.py --workspace ./phobol
```

中断后重新执行同一条 `search_loop.py` 命令即可**断点续传**：查询游标、筛选队列、
已判定状态与预算累计都持久化在 `run.json` / SQLite 中；`BLOCKED` / `BUDGET_LIMIT`
状态在修复原因或提高预算后可直接续跑，`--reset` 才会清空重来。

### search_loop.py 常用参数

| 参数 | 默认 | 说明 |
|------|------|------|
| `--smoke` | off | 每个查询只取 Top-100 的冒烟模式 |
| `--per-query` | 200 | 正式模式每个查询取多少候选（自动分页） |
| `--max-depth` | 2 | 最大引文深度（topic 中的值取更小者） |
| `--max-candidates` | 3000 | 候选池上限，超过即 `BUDGET_LIMIT` |
| `--max-api-cost` | 0.05 | OpenAlex 费用预算（USD，实测累计） |
| `--max-llm-tokens` | 200000 | LLM Token 预算（实测 usage 累计） |
| `--llm-fraction` | 0.15 | 每轮送去 LLM 的 PENDING 比例（另加缺摘要/引文相连必审项） |
| `--max-llm-papers` | 400 | 每轮 LLM 审核上限 |
| `--batch-size` | 10 | 每批 LLM 论文数 |
| `--min-new` / `--ratio-threshold` | 5 / 0.03 | 饱和阈值：单轮新增 `<5` **且** 比例 `<3%` |
| `--forward-limit` | 20 | 每轮最多对多少篇文献发起“向前引文”查询（控费） |
| `--reset` | off | 删除 sqLite/run/events 后重跑 |

### handoff.py 输出

| 文件 | 内容 |
|------|------|
| `confirmed_dois.txt` | CONFIRMED 文献的规范化 DOI（去重排序） |
| `summary.csv` | 全部文献一览（id/doi/title/year/status/score/is_review/depth/reason） |
| `deferred.csv` | 低分或无法判定的文献（保留复核机会，不删除） |
| `missing_pdf.csv` | 下载/核验后仍无可用 PDF 的文献 + 原因 |
| `handoff_report.json` | 每 DOI：下载状态、PDF 身份核验（DOI 命中 / 标题重叠）、SI 状态 |

---

## 停止状态与语义

| 状态 | 含义 |
|------|------|
| `SATURATED` | 一轮完成后新增 CONFIRMED `< 5` **且** 新增比例 `< 3%`（两条件同时满足） |
| `DEPTH_LIMIT` | 达到最大引文深度 |
| `BUDGET_LIMIT` | API 费用 / LLM Token / 候选池上限耗尽（现场已保存，可提高预算后续跑） |
| `BLOCKED` | 数据源失败或任务无法继续（如 LLM 连续返回不可解析结果） |

注意：

- 饱和度只在**整轮完整结束**后判定；API 失败、分页未完成不会被误判为饱和。
- Wave 0 是关键词种子轮，不做饱和判定（否则初次检索不足 5 篇会被误停），从第 1 轮引文扩展开始判定；可用 `--saturation-from-wave` 调整。
- 停止状态是工程口径的“检索收敛”，**不代表**开放文献空间的数学完备性。

---

## 成本控制

1. 本地 TF-IDF 先排序，只有 `--llm-fraction` + 必审项进入 LLM；
2. LLM 每批 10 篇，输出只有 `id/keep/review`，无理由、无摘要复述；
3. 所有 Token / 费用来自真实 API 响应（`usage`、`X-RateLimit-Cost-USD`），不使用估算值冒充实测；
4. 预算耗尽即停并保存现场，续跑不重复消耗已完成任务。

---

## 测试

```bash
pip install pytest
python -m pytest tests -q
```

测试全部离线（fake OpenAlex / fake LLM），覆盖：DOI/ID 去重、两张表读写、扩词契约校验、
TF-IDF 排序、批量精判 JSON 契约与 ID 完整性、空回复/批次二分降级、停止规则、
断点续传（不重复检索/不重复判定）、handoff 导出与 PDF 核验、幂等重跑。

---

## 公开数据集评测

见 [`benchmarks/README.md`](benchmarks/README.md) 与 [`benchmarks/results/synergy_summary.md`](benchmarks/results/synergy_summary.md)。

在本机实测接入 **SYNERGY+ v4.0**（119 个系统综述 / 494,338 条专家标注记录 / 10,755 条 included），
选取 10 个综述（池 206–8,669 条，合计 25,331 条 / 1,233 included）做**离线候选池**评测。
协议：候选池 = 该综述已人工筛选记录；标签 = 专家 include/exclude；缺失标签的外部引文节点
排除且不当负例；查询只用综述公开标题（不使用 included 标签，防泄漏）。

实测结果（非模拟）：

| 指标 | 结果 |
|------|------|
| Recall@10%（宏/微） | **28.28% / 22.71%** |
| Recall@20%（宏/微） | **45.86% / 36.66%** |
| Recall@50%（宏/微） | **72.32% / 63.50%** |
| 达到池内 95% 召回平均需筛读 | **82.84%** 候选池 |
| WSS@95（9 个达到者宏平均） | **0.1216**（1 个综述 95% 不可达，标记 `not_reached` 不强行计算） |
| Token 比（f=0.10，**估算**） | **0.1061**（约省 89%） |

> ⚠️ **关键结论（必须如实对待）**：仅靠本地 TF-IDF 粗排，池内 95% 召回需要筛读约 83% 的候选池；
> 在 15% / 10% 的 LLM 漏斗比例下，管线召回天花板只有约 28%，**远未达到建议的 ≥95% 池内召回与
> WSS@95 ≥ 0.70 目标**。Token 节省与召回目标存在硬取舍：0.10 漏斗省 89% token 但召回天花板 28%；
> 要 95% 召回就得把大部分候选送 LLM，此时 token 节省大幅缩水。该结果也说明若要做高召回系统，
> 后续需要更强的排序/主动学习，而不是继续扩大架构。评测协议是离线候选池（不含检索召回率、
> 引文扩展与化学领域），真实在线流程的召回需另做端到端标注实验。

---

## 真实 Smoke Test 记录

> 以下为仓库开发期间在本机实际执行的结果，不是模拟数据。

**主题**：`1,3-Dipolar cycloaddition`（`expand.py` 一次 LLM 扩词 → 8 个冻结词簇，`max_depth=2`，Smoke 模式 Top-100/查询）

| 指标 | 实测值 |
|------|--------|
| 候选文献（OpenAlex ID 去重后） | **10,033** |
| 引文边 | **506,689** |
| CONFIRMED / DEFERRED / REJECTED | **585 / 9,445 / 3** |
| 重复命中（跨查询/扩展，已去重） | 570 |
| 逐轮新增 CONFIRMED | W0 +49 → 198；W1 +191 → 389；W2 +196 → 585 |
| 停止状态 | **DEPTH_LIMIT**（引文深度 2） |
| OpenAlex | **405 请求，$0.0477**（免费额度实测，剩余 $0.0291） |
| LLM | **71 次调用，145,325 tokens**（78,757 in / 66,568 out），列表价 $0.0798 |
| 本地筛选漏斗 | 9,445 篇记 `DEFERRED`（保留复核机会，未删除） |

过程中的真实故障与恢复（均按设计处理，未静默跳过）：

1. 筛选进行到第 16 批附近（前 150 篇已判定）时出现**空回复**（推理 token 撑满 `max_tokens`，输出为空）
   → 系统记 `BLOCKED` 而非误判饱和；修复为「截断/空回复 → 加大输出预算重试；仍失败 → 批次二分」；
   续跑从持久化的筛选队列继续，已判定的 150 篇未重复消耗 Token。
2. 第一阶段在 OpenAlex 预算 `$0.04` 处按设计停止 `BUDGET_LIMIT`；提高 `--max-api-cost` 后从断点续跑。
3. 第二阶段命中候选池上限 `9000` 再次 `BUDGET_LIMIT`；提高 `--max-candidates` 后完成第 2 跳并
   `DEPTH_LIMIT` 收口。
4. 期间发现并修复多段续跑的用量基线 bug（`baselines` 每段重基），修复后累计值不再被后续段覆盖。
   同时新增 `llm_call` 审计事件（每次 LLM 调用含重试都记录 usage）；**本次 smoke run 发生在该修复之前**，
   其逐次 Token 以 `run.json`（provider usage 累计）为准，`llm_batch` 事件缺少重试调用记录；
   修复后的新运行可由 `llm_call` 事件逐条对上（单测 `test_llm_call_events_cover_every_call` 覆盖）。

### ⚠️ 召回风险实测审计（重要，不可忽略）

上述运行把 9,445 篇候选记为 `DEFERRED`（**只延迟、未删除**）。为量化“漏斗是否漏掉真正相关的文献”，
运行结束后做了随机抽样审计：固定随机种子抽取 60 篇 `DEFERRED`，用**与主流程完全相同的
prompt/模型/批量设置**重新判定（审计不修改生产库状态）：

| 审计指标 | 实测值 |
|----------|--------|
| 抽样 | 60 篇（随机种子 20261208） |
| 判为相关（keep=1） | **25 / 60 = 41.7%** |
| 无法判定（keep=null） | 8 / 60 |
| 判为无关 | 27 / 60 |
| 按比例外推 DEFERRED 中相关文献 | **≈ 3,935 篇** |
| 据此估计本次运行的候选池召回 | **≈ 585 / (585 + 3,935) ≈ 12.9%** |
| 审计自身成本 | 73,671 tokens（34 次调用，含重试/二分） |

结论（如实披露）：

- **默认成本优先配置（`--llm-fraction 0.12`）在本主题上召回很低**（约 13%）。这与 SYNERGY+
  离线评测“Recall@10% ≈ 28%、要 95% 召回需筛读 ≈ 83% 候选池”的结论一致：**TF-IDF 粗排的区分度
  不足以支撑 15% 漏斗**，低成本与高召回在 V0.1 中确实是硬取舍。
- 但这**不是静默丢弃**：9,445 篇全部保留在 `deferred.csv` 与 SQLite 中，可提高 `--llm-fraction`
  重跑、或对 `deferred.csv` 做人工/二次筛选；也说明用户方案里“DEFERRED 而非 AUTO_DROP”的修正
  是必要的。
- 审计局限：n=60 单一随机种子、LLM 判定非人工金标准、`unknown` 未计入相关；该数字应看作
  量级估计而非精确召回率。**本仓库不声称达到 95% 召回。**

**归档验证**：从 585 篇 CONFIRMED 中筛出 OpenAlex 标记 OA 的 10 篇，执行
`handoff.py --only-dois` → `download.py`（PMC PoW / OA 回退）→ `rename.py`：

| 步骤 | 实测结果 |
|------|----------|
| 下载 | **5/10 成功**（5 篇失败：OA 链接 HTTPError / 落地页非 PDF，原因逐条写入 `handoff_report.json`） |
| 重命名 | **5/5 成功**（补齐 `ARKIVOC`、`Chem Pharm Bull` 期刊映射后全部规范化；sidecar 随文件改名） |
| PDF 身份核验 | **4 通过**（3 篇 DOI 命中、1 篇标题 token 命中），**1 无法核验**（J-STAGE 扫描页 3 页拼接仅抽出 92 字符样板文字 → 记 `text_too_thin`，不算失败、不进 `missing_pdf.csv`） |
| SI 状态 | 5 篇均 `not_mentioned`（V0.1 只记录、不下载 SI） |
| 幂等复跑 | 再跑 handoff：**0 次重复下载**，5 篇识别为 `skipped_existing`（sidecar DOI 索引生效） |
| 失败隔离 | 5 篇下载失败不影响 5 篇成功文件归档与重命名 |

> 说明：本次是 **Smoke 模式**（每查询 Top-100）；正式全量检索请用 `--per-query 400+` 并配置
> `OPENALEX_API_KEY`。化学领域经典文献多为闭源，Sci-Hub 镜像在开发网络不可用，归档成功率取决于
> OA/机构访问；失败清单会完整写入 `missing_pdf.csv`，不阻断成功文件。
> 首轮真实下载报告（10 尝试 / 5 成功）随后被“幂等复跑”覆盖为 `skipped_existing` 版本，
> 首轮明细保留在 `phobol/handoff_download.log`。

---

## 已知限制

1. **召回依赖本地排序阈值（本仓库实测的最大局限）**：`--llm-fraction` 之外的候选会记 `DEFERRED`
   而非删除，但不会进入 LLM 精判。真实 smoke run 的抽样审计估计默认 12% 漏斗的候选池召回仅约 13%
   （n=60，量级估计）；SYNERGY+ 离线评测也显示 95% 召回需筛读约 83% 候选池。**不要把 V0.1 的默认
   配置当作“找全”工具**；需要高召回时显著调大 `--llm-fraction` 并复核 `deferred.csv`。
2. **OpenAlex 免费额度很低**（按 IP 共享），正式大规模检索建议申请 API key；
   本仓库默认预算保守（0.05 USD/次）。
3. **Trace 到 `BLOCKED` 时需人工干预**：例如模型服务不可用；修复后续跑即可。
4. **PDF 身份核验只看首页**；扫描版/图片版 PDF 若前 3 页拼接文本少于 200 字符，记 `unverified`（不算失败）；
   只有文本充足且 DOI 与标题都对不上时才记 `identity_mismatch`。
5. **SI（supporting information）不下载**，只记录是否提及。
6. **API 审计口径**：`api_*` 事件记录成功的 OpenAlex 请求；失败/重试请求仍会被计费并计入
   `run.json` 的 `api.requests/cost_usd`，但不单独写 `api_fail` 事件（LLM 调用已做到逐次
   `llm_call` 审计）。
7. **下载/重命名沿用原 skill 的已知行为**（Sci-Hub 未收录新文献、PMC reCAPTCHA 冷却等），见下方原说明。

---

## 目录结构

```
lit-scout/
├── SKILL.md              # 唯一主 skill 定义（LitScout + 下载/重命名）
├── README.md
├── requirements.txt
├── pytest.ini            # pytest 收集 tests/ + benchmarks/
├── scripts/
│   ├── db.py             # NEW 两表 SQLite、去重、引文边
│   ├── expand.py         # NEW 单次语义扩词 + LLM 客户端 + topic.json 冻结
│   ├── search_loop.py    # NEW 检索 / 引文滚雪球 / 排序 / 批量精判 / 停止 / 续传
│   ├── handoff.py        # NEW 导出 / 下载衔接 / PDF 核验 / SI 状态
│   ├── download.py       # 原有：DOI → PDF（Sci-Hub 镜像链 + OA/PMC-PoW 回退）
│   └── rename.py         # 原有：元数据 → 化学归一化关键词重命名
├── tests/
│   ├── test_pipeline.py  # 检索/筛选/停止/续传离线测试
│   └── test_handoff.py   # 导出/去重/核验/幂等离线测试
└── benchmarks/
    ├── evaluate.py       # SYNERGY+ 池内召回 / WSS@95 / Token 比
    └── README.md
```

---

# 原 lit-organizer 下载/归档流程（已并入 LitScout）

OpenCode 文献一条龙 skill：**DOI → 下载 → 元数据 → 关键词重命名**，为化学/材料/生物文献库设计。

## 功能

- **下载**（`scripts/download.py`，纯标准库）
  - Sci-Hub 镜像链（实测优先级 `.ee → .vg → .ren → .ru …`），解析文章页 `<iframe id="pdf">` 从无防护宿主直连下载
  - 未收录/挑战页自动落 **OA 回退**：Semantic Scholar（免 key）→ PMC 解 SHA-256 PoW → 出版商直链
  - 同时产出 `.meta.json` 元数据 sidecar 供重命名消费
- **重命名**（`scripts/rename.py`，依赖 PyPDF2）
  - 命名格式：`{年份}_{作者}_{期刊缩写}_{标题关键词3-6实词}.pdf`
  - 化学归一化：`BF₃→BF3`、`R₂→R2`、`γ→gamma`、`RCu·BF₃→RCu_BF3`
  - 元数据优先级：sidecar > 人审文件名 > PDF 提取；幂等（已规范化的文件重跑跳过）

## 使用

```bash
SKILL=~/.config/opencode/skills/lit-scout/scripts

# 一条龙：批量下载 + 规范化重命名
printf '10.1021/ja00527a032\n10.1039/D3SC00127J\n' > dois.txt
python3 $SKILL/download.py --file dois.txt --out ./papers && \
python3 $SKILL/rename.py --dir ./papers

# 单篇
python3 $SKILL/download.py 10.1021/ja00466a059 --out ./papers

# 重命名预览 / 强制重处理
python3 $SKILL/rename.py --dir ./papers --dry-run
python3 $SKILL/rename.py --dir ./papers --force
```

## 已知行为

- Sci-Hub 对未收录 DOI（2021 年后新文献）返回 Verification 页而非 404 —— 属正常，自动走 OA 回退
- PMC 短时间重复请求会升级为 reCAPTCHA —— 冷却几分钟后恢复 PoW，重跑即可
- 镜像批量连打可能触发 IP 限流 —— 调大 `--sleep`（默认 1.5s）
- 关键词启发式可能丢核心概念 —— `SKILL.md` Phase 4 VERIFY 有人工复核项
