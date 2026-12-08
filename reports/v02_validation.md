# LitScout V0.2 实测验证报告

- 日期（UTC）：2026-12-08
- 环境：Windows / Python 3.11.9（dp4plus） / OpenAlex 免费额度（实测累计 $0.0527，剩余约 $0.0197）
- 工作区：`E:\Calculations\AI4S_ML_Studys\Phobol\Phobol`（冻结的 V0.1 Phobol 数据，未重跑原始检索）
- 代码：`lit-scout` 仓库（本次提交）

> 本报告只写实际执行过的数字；未执行的实验、未标注的盲标集、未达到的目标均明确标注。

---

## 0. 结论摘要

| 项目 | 结果 |
|------|------|
| 测试 | **235 passed**（`tests/` + `benchmarks/`，全离线） |
| V0.2 新契约消化候选池 | 10,781 篇（V0.1 冻结 10,033 + 引文扩展 687 + 定向补检 61） |
| DSH 5 分类精判 | **302 篇**（DIRECT 192 / REVIEW 28 / SUPPORTING 56 / EXCLUDE 22 / UNCERTAIN 4） |
| 证据等级 | E0 28 / E1 269 / **E2 5**（E2 全部来自全文复核升级） |
| 引文边 | 556,653（V0.1 506,689 + 分级展开新增） |
| 全文归档 | **6 篇**（V0.1 旧 PDF 迁入 5 + 真实 fetch 1）；SI 0 篇 |
| Paper Card digest | **5 篇**（强 schema 校验、E1→E2 升级 5 次留痕） |
| 读后补检 | 5 条定向查询 → 61 篇新候选 → **19 篇新增相关（DIRECT 12 / REVIEW 7）**，1 轮后停止 |
| 导出 | coverage 233 行 / library.bib 276 条 / chemex_manifest 276 行（5 条含 digest） |
| 旧 CONFIRMED 自动迁移 | **0**（525 篇旧 CONFIRMED 仍 `label=NULL`，220 篇为显式重判后才写 label） |

**未达成/未执行**：20–30 篇全文闭环（仅 6 篇可得全文）；40 篇化学盲测集（人工标签未提供）；
高召回声明（无金标准）；`batch-screen` L1 未在真实 backlog 上启用（DSH 精判为主路径）。

---

## 1. Phase 0：环境盘点与 V0.1 审计

见 `references/dsh-capabilities.md`、`reports/v01_audit.md`（36/36 断言可复算）。

关键结论：

- **DSH 原生能力实测**：`web_search` / `web_fetch`(HTML/JSON) / `read_image` 可用；`web_fetch` **不能抓 PDF**
  （unsupported content type）；**17 个 `chemdata_*` 工具当前 `python_unavailable`**（插件 `pythonPath` 未配置）。
  已验证回退：`E:\Anaconda\python.exe <plugin>/skills/chemdata/scripts/document.py pages|text|render-page --pdf ...`
  → `render-page` 输出 PNG 后由 `read_image` 读取（本轮实际用 24 页 PDF 验证：text 3,332 字符/页、
  render 226,715 B PNG、`read_image` 正常）。
- **W0 149 篇来源**：首段 15 个 LLM 批 ×10=150 篇，keep=149/drop=1；续跑 49 篇 → wave0=198。
- **12 篇未决**：600 篇精判 = CONFIRMED 576(LLM)+9(REVIEW_FLAG) + REJECTED 3 + DEFERRED 11(LLM_UNKNOWN)+1(UNCERTAIN)；
  12 个 id 全部列于审计报告，均为高分未决（score 0.369–0.467，非低分截断）。
- **Filges_2018 `not_reached`**：138 included 中 17 条缺 work 元数据（无 DOI/PMID）→ 可排序 121 条，
  达 95% 需 132 条，纯算术不可达。
- **引文边**：506,689 条中 src 100% 在 papers，dst 池外 79.07%（“引用的引用”只存边不建节点）。

## 2. Phase 1（V0.1.5）：CLI、契约、排序、展开、归档

### 2.1 统一 CLI 与筛选契约

`scripts/litscout.py` 提供 13 个子命令（expand/search/expand-citations/next-batch/apply-screening/
batch-screen/fetch/ingest-pdf/read-bundle/save-digest/export/status 等）。测试覆盖 schema、quote 定位、
重复判定拒绝、5 分类落库与 legacy 状态同步、旧 CONFIRMED 不迁移、分级展开策略等。

**真实 DSH 精判**（本会话真实执行，非模拟）：

- 第 1 批 20 篇（人工判定，16 DIRECT / 2 REVIEW / 2 SUPPORTING）；
- 4 路并行各 50 篇（200 篇：DIRECT 147 / REVIEW 16 / SUPPORTING 37，0 EXCLUDE/UNCERTAIN）；
- OA 候选集显式补判 21 篇 + 补检候选 61 篇（part0 31 + part1 30）。
- 全部经 `apply-screening` 的 JSON Schema + quote 原文定位校验后落库，共 **302 个 `label_set` 事件**。

### 2.2 局部共引排序（V0.1.5）离线对比

见 `reports/v015_bench.md`（SYNERGY+ 10 综述真实标签，5 种子）：

| 指标（anchor 来自 included，主设定） | V0.1（TF-IDF） | V0.1.5（+共引） | Δ |
|---|---:|---:|---:|
| Recall@10% | 29.31% | **47.36%** | **+18.05 ± 2.32 pp** |
| Recall@20% | 46.83% | **61.79%** | +14.96 pp |
| 达 95% 召回需筛读 | 79.08% | **74.31%** | −4.77 pp |
| WSS@95 | 0.159 | **0.207** | +0.048 |

对照（anchor 随机池）：收益缩小到 +1.14 pp（WSS），说明共引收益依赖 anchor 质量；消融显示共引净贡献
+14.37 pp R@10。**注意：这是离线候选池 + 模拟冷启动，不含真实检索召回与 DSH 精判误差。**

### 2.3 分级引文展开（真实 API）

`expand-citations --max-depth 2 --max-papers 40` 实测：

- considered 181（DIRECT 180 / REVIEW 21 中的可展开者），expanded 40（DIRECT 35 / REVIEW 5）；
- 向后引文 913 条、补元数据 531 篇入库；向前引文 15 次调用、210 篇返回、156 篇入库；
- 新增论文 **687** 篇、引文边 **+42,180**；fetch calls 25；预算内完成。

### 2.4 全文与 SI 获取（真实网络）

`fetch.py` 合法 OA 边界（OpenAlex OA → 出版商落地页 → PMC PoW → Semantic Scholar）：

| 批次 | 尝试 | 成功 | 失败主要原因 |
|---|---:|---:|---|
| DIRECT/REVIEW 前 25 篇 | 25 | **0** | 出版商 403/付费墙、无 PMCID、S2 not-OA |
| 已知 OA 候选 16 篇 | 16 | **1**（ANU 学位论文，title 核验通过） | 仓库 SSL/超时、HAL/落地页非 PDF、403 |
| 合计 | **41** | **1（2.4%）** | 失败明细全部写入 `exports/manual_pdf_queue.csv`（40 行） |

补充：V0.1 已有 5 篇真实 PDF 通过 `ingest-pdf` 迁入 V0.2 一文一档（4 篇可读：text 24k–55k 字符；
1968 Oida 为扫描件仅 126 字符，标 unverified）；未绕过任何付费墙。

### 2.5 候选池消化（10,781）

- 冻结池 10,033（禁止重复检索；`search` 对已完成查询自动跳过，仅执行 5 条补检查询）；
- 引文扩展新增 687、补检新增 61 → 总 10,781；
- 302 篇已 5 分类精判（2.8% 池），10,479 篇保持未标注队列（可继续 `next-batch` 消化）；
- `batch-screen`（可选 L1）本轮未启用：DSH 精判为主路径，且存量未超时预算。

## 3. Phase 2：深读、Paper Card、补检闭环

### 3.1 read-bundle

6 篇归档论文中 5 篇生成 R1/R2/R3 切片（`[Page N]` 锚点、References 起点识别、扫描页多模态分诊）；
ANU 学位论文 200 页，R2 自动截断到正文前段，`pages.json` 保留逐页文本。

### 3.2 Paper Card（digest）

5 篇保存 `digest.json + digest.md`，全部通过 `schemas/digest.schema.json` 强校验；**E1→E2 全文升级 5 次**，
均在 `events.jsonl` 留痕（`evidence_upgrade` + `digest_saved`）。每篇含 3–6 条带逐字 quote/页码的
key findings、pointer-only 的 data_inventory、2–5 条带 `source_paper_id` 的 new_leads。

### 3.3 读后补检闭环（1 轮）

- 从 5 份 Paper Card 汇总 23 条 new_leads；
- 选 5 条生成定向查询（RuAAC 一锅法 / 氯鎓离子半频哪醇重排 / 硝酮跨环环加成 / 手性二铑羰基叶立德 /
  β-内酰胺系链腈氧化物环加成），`search --query --tag lead-N`（唯一 qid，避免被“已检索”跳过）；
- 新增候选 **61** 篇，DSH 5 分类精判后 **19 篇新增相关（12 DIRECT + 7 REVIEW）**，约 31% 命中率；
- 因 OpenAlex 免费额度仅剩约 $0.02 且本轮已有正收益，**第 2 轮未执行**（如继续，应再跑一轮并在无新增收益时停止）。

### 3.4 导出

`export` 真实输出：`reports/coverage.csv`（233 行）、`exports/library.bib`（276 条）、
`exports/chemex_manifest.jsonl`（276 行，5 行含 digest pointer，其余 data_inventory=null）。
Manifest 只含定位信息，不写反应 SMILES/产率（由 ChemEx 另行抽取）。

## 4. 红线合规核查

| 红线 | 证据 |
|------|------|
| 仅两表 | `sqlite_master` = `papers, edges`；V0.2 字段通过幂等 `ALTER TABLE` 迁移 |
| 历史留痕 | 302 条 `label_set`、5 条 `evidence_upgrade`、5 条 `digest_saved`、46 条 `fetch_result`、13 条 `api_search`（含 5 条补检）、40 条 `expand_paper` |
| 不重复旧搜索 | 仅 5 条**新增**定向补检查询；V0.1 的 8 条原始查询未重跑（修复了 qid 冲突导致的误跳过，见提交 diff） |
| 旧 CONFIRMED 不自动迁移 | 525 篇旧 CONFIRMED 仍 `label=NULL`；220 篇 label 来自显式重判 |
| 不删除候选 | `papers` 行数单调增（10,033→10,781），无 DELETE；低分只进入未标注队列 |
| E1≠E2 | 302 篇中 269 篇 E1、28 篇 E0，仅 5 篇经全文升级 E2；无伪造 E2 |
| 无编造 quote | 所有落库 quote 经 `apply-screening` 原文定位校验；Paper Card quote 经 `digest` 全文定位校验 |
| 无编造化学数据 | digest data_inventory 为 pointer；缺失写 null/not_checked；manifest 不含 SMILES/产率 |

## 5. 成本

| 项目 | 实测 |
|------|------|
| OpenAlex API | 410 请求，**$0.0527**（免费额度累计；剩余约 $0.0197） |
| LitScout 内置 LLM（expand/batch-screen） | V0.2 本轮 **0 次调用**（DSH 精判替代；V0.1 历史 145,325 tokens 不重复计） |
| DSH agent 推理 | 本会话内完成，非 CLI 计量口径，未摊入上述成本 |
| 全文网络抓取 | 41 次尝试（合法 OA 源），无付费 |

## 6. 已知限制（如实）

1. **全文可得性是硬瓶颈**：Phobol 目标集多为 1980s–2010s 订阅期刊，合法 OA 成功率 2.4%；
   20–30 篇全文闭环目标未达成（实际 6 篇）。需要机构订阅或作者索取；不得绕过付费墙。
2. **盲标集缺失**：50 篇人工盲标集尚未标注（仅 `calibration/` 工作表），因此**不报告** Phobol 上的
   筛选准确率/召回率，也不声称达到 95% 召回；V0.1.5 排序收益仅为 SYNERGY+ 离线代理指标。
3. **chemdata 工具不可用**：按 `references/dsh-capabilities.md` 的回退路径使用 `document.py` + `read_image`；
   属环境配置问题（插件 `pythonPath`），修复后可直接用原生工具。
4. **共引排序依赖 anchor 质量**：随机 anchor 对照收益很小；冷启动时退化为文本排序。
5. **pool 消化仅 2.8%**：10,479 篇未标注队列仍需按预算继续 `next-batch`；本报告不宣称检索完备。
6. **补检只跑 1 轮**：受 OpenAlex 免费额度限制；下一轮应在预算内并遵守“无新增收益即停”。

## 7. 复现命令

```bash
# 迁移 V0.1 工作区并查看状态
python scripts/litscout.py --workspace ../Phobol status
# 5 条补检查询（追加，不重跑旧查询）
python scripts/litscout.py --workspace ../Phobol search --query "<lead query>" --tag lead-N --per-query 20
# 生成/校验/落库 DSH 精判
python scripts/litscout.py --workspace ../Phobol next-batch --size 20 --no-title-only
python scripts/litscout.py --workspace ../Phobol apply-screening --input judgments.json --dry-run
# 引文展开 / 全文归档 / 深读 / 导出
python scripts/litscout.py --workspace ../Phobol expand-citations --max-depth 2 --max-papers 40
python scripts/litscout.py --workspace ../Phobol fetch --labels DIRECT,REVIEW --limit 25
python scripts/litscout.py --workspace ../Phobol read-bundle --paper W2013157507
python scripts/litscout.py --workspace ../Phobol save-digest --paper W2013157507 --input card.json --upgrade
python scripts/litscout.py --workspace ../Phobol export
```
