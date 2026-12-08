# LitScout V0.1 · 本地排序/筛选效率评测（benchmarks/）

本目录独立评测 LitScout V0.1 两段式筛选中的**第一段：本地 TF-IDF 粗排**，
并给出第二段（批量 LLM 精判）token 成本的**估算**。评测数据来自公开系统综述
数据集 **SYNERGY+**，标签为真实专家 include/exclude，指标真实可复现。

> **不修改**的是被测对象本身：本目录只读数据、只写 `benchmarks/` 下的文件，
> 不改 `scripts/`、`tests/`、`SKILL.md`、根 `README.md`。

- 入口：`benchmarks/evaluate.py`
- 单测：`benchmarks/test_evaluate.py`（36 passed，**合成 fixture 只测代码路径**）
- 结果：`benchmarks/results/synergy.json`（逐综述+汇总）、
  `benchmarks/results/synergy_summary.md`（人读版）、
  `benchmarks/results/synergy_reviews5.json`（`--reviews 5` 的示例输出）

---

## 1. 数据来源（真实数据，2026-12-08 实测）

| 项目 | 值 |
|---|---|
| 数据集 | **SYNERGY+**（系统综述筛选金标准） |
| 数据论文 | SYNERGY+ 数据集（dataverse.nl 发布；PyPI `synergy-dataset` 2.3 默认集合即 SYNERGY+） |
| DOI | `10.34894/DDCVCV`（dataverse.nl） |
| 版本 | **4.0**（release `2026-12-03T12:02:33Z`） |
| 文件数 | **622** 个文件（120 个目录 = 119 个综述 + 顶层 `codebook.pdf`/`reviews.csv`） |
| 总大小 | **1.50 GB**（dataverse 清单 `dataFile.filesize` 求和） |
| 综述数 | **119** |
| 已标注记录 | **494,338** 条（全部 119 个 `labels.csv` 逐行统计） |
| included | **10,755** 条（整体入选率 **2.18%**） |
| 单综述规模 | 记录数 206–47,131（中位 2,284）；included 2–1,841（中位 45） |
| 获取方式 | dataverse API `:persistentId/versions/4.0` 文件清单 → 按综述用 `access/datafiles/{ids}` 打包下载（zip 内保留 `synergy-dataset-plus/<综述>/<文件>` 路径）。**未下载全量 1.5 GB**，只取本次 10 个综述（约 54 MB）。 |

> 说明：`synergy_dataset==2.3` 包内 `download_raw_dataset_plus()` 的 docstring 写
> “~11GB”，与本次 dataverse v4.0 清单实测 **1.50 GB** 不符（应是旧版本/旧统计口径）；
> 本报告一律以实测清单为准。

### 1.1 每个综述的文件与字段（实测）

```
synergy-dataset-plus/<Key>_<Year>/
├── labels.csv                  # 专家筛选标签（本评测的 ground truth）
├── metadata.json               # 综述元数据：key / publication.doi / eligibility_criteria / data.n_records / data.n_records_included
├── metadata_publication.json   # 综述自身的 OpenAlex Work 记录（公开题名、年份、DOI、作者、references…）
├── CITATION.txt                # 单综述引用信息
├── CITATION_collection.txt     # （部分综述有）集合引用信息
└── works_*.zip                 # OpenAlex Work 元数据分块（每块 20 条 JSON 数组）
```

**`labels.csv` 列**（实测全部 119 文件一致）：

```
openalex_id, doi, pmid, lens_id, label_included, label_abstract_included
```

- `openalex_id`：`https://openalex.org/W...`
- `label_included`：**1 = 专家纳入，0 = 专家排除**（本评测直接使用）
- `label_abstract_included`：题录/摘要阶段的标签（部分综述为空，V0.1 未使用）
- 实测标签取值只有 `0`/`1`；10 个评测综述内 `openalex_id` 无重复

**`works_*.zip` 内 Work 对象的字段**（OpenAlex Work，实测含）：
`id`, `display_name`/`title`, `doi`, `publication_year`, `abstract_inverted_index`,
`abstract_inverted_index_cleaned`, `open_access`, `cited_by_count`, `referenced_works`,
`authorships`, `primary_topic`, `keywords`, `mesh`, `type` 等。
摘要以 inverted index 形式给出，评测内按位置重建为纯文本。

> **API 行为实测（重要）**：`synergy_dataset.Dataset.iter()/.to_dict()` 在 SYNERGY+
> 下会**只保留 open-access 且有有效摘要（≥20 词或 ≥100 字符）的 Work**，因此
> `Dataset.counts` 明显小于 `labels.csv` 行数（本例 10 个综述摘要覆盖率仅
> 3.9%–62.9%）。为保持“候选池 = 该综述**已人工筛选**的全部记录”，
> `evaluate.py` 直接读 `labels.csv` + `works_*.zip`，不走该过滤（缺摘要的记录用
> 标题参与排序，不剔除）。

---

## 2. 评测综述的选择（10 个）

选择规则（写进 `evaluate.py:DEFAULT_REVIEW_KEYS`，可复现）：

1. `labels.csv` 存在且 `label_included=1` 的记录数 ≥ 15（保证 WSS@95 有统计意义；
   119 个综述中 **108 个**满足该条件）；
2. 覆盖不同学科、不同候选池规模（206–8,669）、不同入选率（0.90%–23.06%）；
3. works 分块体积适中（单综述 ≤ 15 MB），可在普通带宽下复现。

| # | 综述 key | 学科（人工归类） | 年度 | 池记录 | included | 入选率 | 摘要覆盖 | works 体积 |
|---|---|---|---:|---:|---:|---:|---:|---:|
| 1 | `Hanlon_2022` | 医学/风湿（衰弱） | 2022 | 206 | 16 | 7.77% | 38.3% | 0.65 MB |
| 2 | `Brons_2024` | 机器学习/移动健康 | 2024 | 275 | 39 | 14.18% | 62.9% | 1.04 MB |
| 3 | `Abgaz_2023` | 软件工程（微服务） | 2023 | 733 | 33 | 4.50% | 40.1% | 1.51 MB |
| 4 | `Eggmann_2023` | 口腔材料（树脂基生物材料） | 2023 | 828 | 23 | 2.78% | 32.1% | 2.29 MB |
| 5 | `Cozim-Melges_2024` | 环境/生物多样性 | 2024 | 1,786 | 320 | 17.92% | 35.5% | 5.31 MB |
| 6 | `Rinne_2021` | 地理/公共健康 | 2021 | 1,765 | 407 | 23.06% | 46.5% | 5.98 MB |
| 7 | `Clarinval_2021` | 计算机/可视化 | 2021 | 2,126 | 127 | 5.97% | 21.3% | 5.04 MB |
| 8 | `Appenzeller-Herzog_2019` | 医学（Wilson 病） | 2019 | 2,896 | 26 | 0.90% | 21.2% | 6.27 MB |
| 9 | `Filges_2018` | 教育/社会科学 | 2018 | 6,047 | 138 | 2.28% | 15.4% | 10.50 MB |
| 10 | `Hall_2011` | 软件工程（缺陷预测） | 2011 | 8,669 | 104 | 1.20% | 3.9% | 14.79 MB |

合计候选池 **25,331** 条已标注记录 / **1,233** 条 included。

> **领域局限**：SYNERGY+ v4.0 的 119 个综述中**没有化学/催化**综述（全库标题扫描
> `chem/catal/synthes/polymer` 命中 0）。本子集最接近材料的是口腔材料
> `Eggmann_2023`；与 LitScout 的化学用例存在领域差异（见 §7）。

---

## 3. 评测协议（离线候选池，不调用 OpenAlex / LLM）

**候选池定义**：每个综述的候选池 = `labels.csv` 与 `works_*.zip` 的交集，
即“该综述**已人工筛选**的记录”。标签 = 专家的 include(1)/exclude(0)。

硬约束（代码强制执行，均可在结果 JSON 的 `pool` 字段核对）：

| 约束 | 实现 |
|---|---|
| **无标签外部引文节点必须排除、不得当负例** | 只对 `labels.csv` 中存在的 `openalex_id` 打分；works 中多出的节点计入 `pool.works_unlabeled_excluded` 并从池中剔除（本次 10 综述为 **0** 条；但协议与单测保证该行为） |
| 有标签但缺 work 元数据 | 不可排序，单列 `pool.labeled_without_workfile`，**不当负例**；若因此 95% 召回不可达则标记 `not_reached`（`Filges_2018` 17 条即此情况） |
| **主题查询不得用 included 标签** | 查询 = 综述**公开标题**，只取 `metadata_publication.json` 的 `display_name`/`title`；缺失标题则拒绝评测（`ValueError`）。未使用摘要/关键词/检索式/任何标签 |
| 并列分数确定性 | 余弦相似度并列时按 `openalex_id` 升序，保证结果可复现 |

**本地排序**：`sklearn` TF-IDF（`ngram_range=(1,2)`, `sublinear_tf=True`,
`stop_words="english"`, `strip_accents="unicode"`），文档 = `title + ". " + abstract`
（无摘要时仅 title），IDF 在候选池内拟合，按与查询的余弦相似度降序。

**指标**（P = 池内 included 数，N = 池内已标注记录数，按 `evaluate.py` 实现）：

| 指标 | 定义 |
|---|---|
| `Recall@x%` | 取排序前 `k = ceil(x% * 可排序记录数)` 条，命中 included / P |
| `screened_at_95` | 按排序依次筛读，累计命中 `ceil(0.95*P)` 条 included 时已筛读的条数；`screened_at_95_frac = screened_at_95 / N`（即“池内 95% 召回需要筛多少”） |
| `WSS@95` | `0.95 - screened_at_95 / N`（Work Saved over Sampling；1 = 最优，0 = 等于随机筛，负值 = 比随机筛还差） |
| `not_reached` | 池内最大可达召回 `< 0.95` 时（included 记录缺 work 元数据/无文本）→ `status="not_reached"`、`wss_at_95=null`，**不强行计算** |

---

## 4. 结果（**实测**）

主结果：`benchmarks/results/synergy.json` / `synergy_summary.md`
（命令 `--dataset synergy --reviews 10`，10 个综述，25,331 条候选池记录）

### 4.1 逐综述

| 综述 | 年度 | 池记录 | included | 入选率 | R@10% | R@20% | R@50% | 95%召回需筛 | 筛读比例 | WSS@95 | 状态 |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|
| `Hanlon_2022` | 2022 | 206 | 16 | 7.77% | 0.438 | 0.750 | 1.000 | 98 | 47.57% | 0.4743 | reached |
| `Brons_2024` | 2024 | 275 | 39 | 14.18% | 0.179 | 0.410 | 0.641 | 268 | 97.45% | -0.0245 | reached |
| `Abgaz_2023` | 2023 | 733 | 33 | 4.50% | 0.364 | 0.515 | 0.636 | 609 | 83.08% | 0.1192 | reached |
| `Eggmann_2023` | 2023 | 828 | 23 | 2.78% | 0.043 | 0.217 | 0.652 | 758 | 91.55% | 0.0345 | reached |
| `Cozim-Melges_2024` | 2024 | 1,786 | 320 | 17.92% | 0.106 | 0.203 | 0.506 | 1,702 | 95.30% | -0.0030 | reached |
| `Rinne_2021` | 2021 | 1,765 | 407 | 23.06% | 0.088 | 0.224 | 0.538 | 1,597 | 90.48% | 0.0452 | reached |
| `Clarinval_2021` | 2021 | 2,126 | 127 | 5.97% | 0.354 | 0.591 | 0.819 | 1,887 | 88.76% | 0.0624 | reached |
| `Appenzeller-Herzog_2019` | 2019 | 2,896 | 26 | 0.90% | 0.115 | 0.308 | 0.769 | 1,823 | 62.95% | 0.3205 | reached |
| `Filges_2018` | 2018 | 6,047 | 138 | 2.28% | 0.486 | 0.609 | 0.804 | — | — | null | **not_reached** |
| `Hall_2011` | 2011 | 8,669 | 104 | 1.20% | 0.654 | 0.760 | 0.865 | 7,663 | 88.40% | 0.0660 | reached |

`Filges_2018` 未达标原因（按规则**不计算** WSS@95）：138 条 included 中 17 条
在 works 分块中缺 work 元数据（无法参与排序），池内最大可达召回 121/138 =
**0.8768 < 0.95**，需要命中 132 条，故 `not_reached`。

### 4.2 汇总

| 指标 | 宏平均（逐综述） | 微平均（按 included 加权） |
|---|---:|---:|
| Recall@10% | **0.2828** | 0.2271 |
| Recall@20% | **0.4586** | 0.3666 |
| Recall@50% | **0.7232** | 0.6350 |
| 达到 95% 召回所需筛读比例（9 个达到者） | **0.8284**（82.84%） | — |
| WSS@95（9 个达到者） | **0.1216** | — |
| included 可排序覆盖率 | 0.9877 | — |
| 摘要覆盖率（池内） | 0.3173 | — |

**95% 召回达标：9/10 个综述 reached，1 个 not_reached（`Filges_2018`）。**

### 4.3 关键发现（实测，可直接引用）

1. **本地 TF-IDF 粗排本身达不到 95% 召回目标**：10 个综述平均要把候选池的
   **82.84%** 全部筛读完，才能覆盖 95% 的 included；WSS@95 宏平均只有 **0.1216**。
2. **高入选率综述几乎无加速空间**：`Cozim-Melges_2024`（17.92%）、`Rinne_2021`
   （23.06%）的 WSS@95 分别只有 **-0.0030** 与 **0.0452** —— 当被纳入文章占比高时，
   任何“只筛子集”的策略都会损失召回（甚至比随机筛更差）。
3. **表现最好的是低入选率、术语高度集中的综述**：`Appenzeller-Herzog_2019`
   （Wilson 病，0.90%）WSS@95 = **0.3205**（只需筛 62.95% 即可覆盖 95% 召回）。
4. **与随机基线的对比**：WSS@95 > 0 表示优于“随机顺序筛读”基线；本子集中
   3 个综述 ≈ 0 或为负（`Brons_2024` -0.0245、`Cozim-Melges_2024` -0.0030），
   说明 TF-IDF 粗排在部分主题上并不比随机好多少。
5. 摘要缺失影响排序质量：池内平均只有 **31.7%** 记录带摘要，`Hall_2011` 仅 3.9%，
   其 Recall@10% 却最高（0.654）—— 因为该综述标题术语（fault prediction /
   software engineering）与候选标题高度重合，靠标题即可区分。

---

## 5. 批量 LLM token 成本（**估算**，非实测）

用 `--llm-top-frac f` 表示“本地 TF-IDF 排序后送 LLM 精判的候选比例”，
按需求给定的 LitScout 批量提示词构造估算：

```
M = ceil(f * N)                                        # 送 LLM 的条数
full_screen_tokens_est = ceil(N/B)*I + ceil(C_all/T)   # 全量批处理 LLM 基线
litscout_tokens_est    = ceil(M/B)*I + ceil(C_topM/T)  # LitScout 两段式
```

其中 `B=10` 篇/批、`I=400` token 共享指令、`T=4` 字符/token，
`C_all`/`C_topM` = 全池/前 M 条的 `title+abstract` 字符数（N=可排序池条数）。
**这是估算**：未调用真实 LLM，未计分词器差异与输出 token。

主结果（f = 0.10，10 个综述汇总）：

| 项目 | 值（估算） |
|---|---:|
| 可排序候选池记录 | 25,312 |
| LitScout 送 LLM 精判 | 2,535（10.02%） |
| 全量批处理 LLM | **3,294,481** tokens |
| LitScout 两段式 | **349,482** tokens |
| 比值 LitScout / 全量 | **0.1061**（估算节省 ~89.39%） |
| 该 f 下管线召回天花板（宏平均 Recall@10%） | **0.2828** |

> ⚠️ **必须一起读的结论**：f=0.10 时 token 省 ~89%，但管线召回天花板只有
> 28.28%，离 95% 目标很远。若要把 95% 召回保住，实测需要送 LLM 的比例
> ≈ **82.84%**（即 `screened_frac_at_95`），此时 token 节省将远小于 89%。
> 即 **“token 节省”与“召回目标”是此消彼长的取舍**，不能只引用 0.1061 这个比值。
> 由于 f 的取值取决于 95% 召回要求，`evaluate.py` 不把它写成单一结论数字，
> 而是同时报告 `screened_frac_at_95`（达到 95% 所需比例，实测）与
> `recall_ceiling_at_llm_frac`（给定 f 的召回上限，实测）。

---

## 6. 实测 / 估算 / 未完成（三分法）

| 类别 | 内容 | 证据 |
|---|---|---|
| **实测（可复现）** | 数据集规模 119 综述 / 494,338 记录 / 10,755 included；10 个综述的池规模、Recall@10/20/50%、screened_at_95、WSS@95、not_reached 判定 | `benchmarks/results/synergy.json`（含每综述 raw count 与状态）；`synergy_summary.md` |
| **实测（可复现）** | SYNERGY+ 文件数 622 / 1.50 GB / v4.0 release 时间、各综述 works 分块数 | dataverse 清单缓存 + `dataset` 字段 |
| **估算（标注了公式）** | 全量批处理 vs LitScout 的 token 数、比值 0.1061、召回天花板 0.2828 | `token_estimate` 字段，`method="estimate"` |
| **未完成 / 不做** | 真实 LLM 调用与实测 token；开放文献空间（OpenAlex 全库）上的召回；化学领域综述（SYNERGY+ 无） | 见 §7 |

---

## 7. 局限

1. **离线候选池 ≠ 开放文献空间**：本评测的候选池是“该综述已经人工筛过的记录”。
   真实 LitScout 面对的是 OpenAlex 检索回来的集合，池的规模、主题分布、
   摘要可得性都不同；本评测**不含候选池本身的召回率**（检索召回不在测量范围）。
2. **引文子图只含已标注候选**：works 中无专家标签的外部引文节点被排除
   （本次 10 综述为 0 条），因此没有把“未标注的引文”误当负例；但也意味着
   评测无法覆盖“引文扩展引入的新节点”这一场景。
3. **查询只用公开标题**：真实 LitScout 的查询可含用户问题/关键词/摘要，
   TF-IDF 效果可能不同（通常更强）。此处是**防标签泄漏**下的保守下界。
4. **摘要覆盖率低**：SYNERGY+ 池内平均仅 31.7% 记录带摘要（`Hall_2011` 3.9%），
   大量记录只能用标题参与排序；真实筛选通常有题录+摘要，效果可能不同。
5. **IDF 在池内拟合**：离线评测协议决定；在线 LitScout 在“本次候选集”上拟合，
   池规模/构成会影响 IDF 权重。
6. **`not_reached` 是真实缺失而非失败**：`Filges_2018` 的 17 条 included 缺
   work 元数据，池内 95% 召回**不可达**，按规则不计算 WSS@95，不做替代计算。
7. **token 数字是估算**：公式仅由“10 篇/批 + 400 token 共享指令 + 字符数/4”推算，
   未计分词器差异、输出 token、失败重试；比值 0.1061 不能当作实测成本。
8. **领域差异**：SYNERGY+ v4.0 无化学/催化综述；本子集为 CS/医学/口腔材料/
   环境/教育/ML健康/地理健康，对 LitScout 的化学用例只能作方法学参考。
9. **单测用合成 fixture**：`test_evaluate.py` 里的数据是构造的，只验证代码路径
   与指标公式（如 WSS@95 = 0.75 的手算例），**不代表任何真实结果**。

---

## 8. 复现

依赖：Python 3.11.9、`scikit-learn 1.7.2`、`numpy 2.3.3`、`requests 2.32.5`
（`pip install synergy-dataset` 可选，用于交叉核对 API；`evaluate.py` 本身只用
sklearn + 标准库，下载时才用 requests）。

```bash
cd lit-organizer

# 主结果：10 个综述（约 54 MB 数据；已缓存在 ~/.synergy_dataset_source）
python benchmarks/evaluate.py --dataset synergy --reviews 10 \
    --out benchmarks/results/synergy.json \
    --markdown-out benchmarks/results/synergy_summary.md

# 任务书里的示例命令（5 个综述）
python benchmarks/evaluate.py --dataset synergy --reviews 5 \
    --out benchmarks/results/synergy_reviews5.json

# 指定综述 / 完整数据集缓存的根目录 / 不联网
python benchmarks/evaluate.py --dataset synergy \
    --review-keys Hanlon_2022,Hall_2011 --no-download \
    --out benchmarks/results/synergy_2reviews.json

# 通用离线 JSONL（无网络；每行 {"id","title","abstract","label"}）
python benchmarks/evaluate.py --dataset local --input candidates.jsonl \
    --query "your review title" --out benchmarks/results/local_demo.json

# 单测（不联网，全部合成 fixture）
python -m pytest benchmarks/test_evaluate.py -q     # 36 passed
```

缓存位置：`$SYNERGY_PATH`（默认 `~/.synergy_dataset_source/`），
`synergy-dataset-plus/<Key>/` 下按需下载；dataverse 文件清单缓存
`listing_v4.0.json`。加 `--no-download` 时缺失文件只计入 `skipped`，不联网。

`evaluate.py` 的 `--dataset synergy` 会自动补下缺失文件；若网络不可用/下载超时，
缺失综述会进 `summary.skipped`（带原因），其余综述照常评测；一条都不成功时退出码 2。

---

## 9. 文件清单

| 文件 | 说明 |
|---|---|
| `evaluate.py` | 评测入口（synergy / local 两模式；指标 + token 估算 + Markdown 渲染） |
| `test_evaluate.py` | 36 个离线单测（合成 fixture，只测代码路径/公式） |
| `results/synergy.json` | **实测主结果**：10 综述逐条指标 + 汇总 + 数据集规模 + 局限 |
| `results/synergy_summary.md` | 上述结果的 Markdown 人读版 |
| `results/synergy_reviews5.json` | 任务书示例命令 `--reviews 5` 的输出（5 综述子集） |
