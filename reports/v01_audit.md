# LitScout V0.1 数据审计报告（Phase 0 / task-4B）

> 审计对象：`../phobol/`（V0.1 运行产物，**只读**）。
> 复算脚本：[`reports/audit_queries.py`](audit_queries.py)；机器可读结果：[`reports/audit_v01_result.json`](audit_v01_result.json)。
> 所有数字都来自脚本对原始文件的重新计算（`all_checks_pass: true`），不引用任何人工口述。

---

## 0. 数据基线与复现方式

| 项 | 值 | 来源 |
|---|---|---|
| 数据库 | `../phobol/lit_graph.sqlite`，54,452,224 bytes | 文件系统 |
| DB sha256 | `d4a3556ec5ea6f95e9c1cdb2eb9b18fdb2dbb89ab0f7cfb3125e3e2e3cc6e02d` | 脚本实测 |
| papers / edges | 10,033 / 506,689 | `SELECT COUNT(*)` |
| status | CONFIRMED 585 · DEFERRED 9445 · REJECTED 3 · PENDING 0 | `SELECT status,COUNT(*)` |
| depth | 0: 787 · 1: 5,270 · 2: 3,976 | `SELECT depth,COUNT(*)` |
| reason | LOW_SCORE 9,433 · LLM 579 · LLM_UNKNOWN 11 · LLM_REVIEW_FLAG 9 · LLM_UNCERTAIN_REVIEW 1 | `SELECT reason,COUNT(*)` |
| run.json | status `DEPTH_LIMIT`，wave 2，API 405 次 / $0.0477，LLM 71 calls / 145,325 tokens | `../phobol/run.json` |
| events.jsonl | 482 条事件 | 脚本解析 |
| 事件类型 | api_fetch 350 · llm_batch 60 · api_citations 47 · api_search 8 · rank 4 · stop 4 · screen_select 3 · wave 3 · expand_skip 2 · screen_resume 1 | 脚本聚合 |

**只读保证**：脚本先把 `lit_graph.sqlite` 复制到 `../_scratch/lit_graph.sqlite` 并校验 sha256 一致，再以
`file:...?mode=ro` 只读连接执行 SQL；从不写 `../phobol/`。

**复算命令**（在 `lit-scout/` 仓库根目录）：

```powershell
C:\Users\彭扬超\.conda\envs\dp4plus\python.exe reports\audit_queries.py
# 结果：终端摘要 + reports/audit_v01_result.json；全项自检通过时退出码 0
```

> 附注（代码版本）：本次运行由 `lit-organizer/scripts/search_loop.py`（运行后被重命名/重构为
> `lit-scout/scripts/search_loop.py`）产生；`events.jsonl`/`smoke_run.log`/`run.json` 是运行当时的
> 原始证据，本报告以其为准。原因码到状态的映射语义引用仓库内
> `scripts/search_loop.py:apply_judgements`（494-516 行），与 DB 中 reason 字符串逐一对齐。
> 交叉校验：run.json `api.requests=405` = api_search 8 + api_citations 47 + api_fetch 350 = 405；
> run.json `llm.calls=71` = 60 个成功批次 + 11 次重试调用（首段 19−15=4；续跑+W1 段
> 48−19−25=4；W2 段 71−48−20=3；中间的 smoke_run3 段在候选池上限处停止，未进入 LLM 精判）。

---

## A1. W0 初始 149 篇 CONFIRMED 的来源

### 现象

`run.json.waves[0]`：`new_confirmed=49, total_confirmed=198`。W0 结束时 CONFIRMED 是 **198**，
其中续跑段新增 49，因此**首段留下 149**。149 不是随手取整：它来自首段 15 个 `llm_batch`
的 `keep` 之和（150 篇精判 − 1 篇 keep=0）。

### 运行段拆分（events.jsonl 时间线）

| 阶段 | 时间（UTC） | 证据事件 | 数量 |
|---|---|---|---|
| W0 检索/排序/选批 | 09:34:01–09:34:19 | api_search ×8（800 returned / 787 unique inserted / 13 dup）、`screen_select {pending:787, to_llm:200, deferred_low_score:587}` | 待判 200 篇 |
| **首段 LLM 精判** | 09:34:24–09:36:25 | `llm_batch` ×15，每批 `n_papers=10`；合计 keep=**149**、drop=**1**、unknown=0 | **判 150 篇** |
| 首段中断 | 09:36:50 | `stop {status:"BLOCKED", reason:"LLM screening failed twice on 10 papers: empty model reply"}` | 剩余 **50** 篇未判（PENDING，写入 `run.json.screening_queue`） |
| **续跑段** | 09:42:42 | `rank {scored:50}` + `screen_resume {queued:50}` | 恢复 50 篇 |
| 续跑段 LLM | 09:43:03–09:43:44 | `llm_batch` ×5；合计 keep=**49**、drop=**1** | 判 50 篇 |
| W0 收口 | 09:43:44 | `wave {new_confirmed:49, total_confirmed:198, counts:{CONFIRMED:198, REJECTED:2, DEFERRED:587, PENDING:0, TOTAL:787}}` | — |

### 149 的两条独立复算路径（脚本内均为断言）

1. **首段 keep 之和**：15 × 10 = 150 篇精判，`keep=149`、`drop=1` → **CONFIRMED 149 / REJECTED 1**。
2. **W0 事件差**：`total_confirmed(198) − new_confirmed(49)` = **149**；
   且 `首段 149 + 续跑 49 = 198` = wave0 事件里的 CONFIRMED 数。

### 为什么是 149 而不是 150

- 首段实际精判 **150 篇**（15 批 × 10），其中 **1 篇被判 keep=0**：
  `W2888301682`（DOI `10.1021/acs.orglett.8b02330`，batch #7，09:35:11，depth 0）→ `REJECTED / LLM`。
  因此 150 judged = **149 CONFIRMED + 1 REJECTED**，与 `smoke_run.log` 首段冻结快照完全一致：

  ```json
  {"status":"BLOCKED","stop_reason":"LLM screening failed twice on 10 papers: empty model reply",
   "papers":{"PENDING":50,"DEFERRED":587,"CONFIRMED":149,"REJECTED":1,"TOTAL":787},
   "llm":{"calls":19}}
  ```

- 中断点剩余 50 篇 = `screen_select.to_llm(200) − 首段已判(150)`，与 `screen_resume.queued=50`
  完全对上；这 50 篇因 LLM 连续返回空回复而保持 PENDING，**没有被降级**，续跑段按
  `run["screening_queue"]` 原样重判（`scripts/search_loop.py:986-1005`），没有重复判分
  （60 个批次共 600 个 id，去重后仍 600）。
- `smoke_run.log` 记 `llm.calls=19`，而成功的 `llm_batch` 只有 15 个：**19 − 15 = 4 次调用花在
  同一个失败批次上**。与 stop_reason 的 "failed twice" 一致（`_judge_batch` 一次调用 + 最多一次
  重试 = 2 次调用，整批失败处理两次 ≈ 4 次）。失败批次不写 `llm_batch` 事件，故无法逐次还原，
  这里只把 19−15=4 作为可复算事实，调用次数归属为推断。

### 后续波段的 keep/drop/unknown（`llm_batch` 汇总，60 批 600 篇）

| 段 | 批数 | 判分 | keep | drop | unknown | 对应状态变化 |
|---|---|---|---|---|---|---|
| 首段（W0） | 15 | 150 | 149 | 1 | 0 | CONFIRMED 149 / REJECTED 1 |
| 续跑（W0） | 5 | 50 | 49 | 1 | 0 | CONFIRMED +49 / REJECTED +1 → W0 198/2 |
| W1 | 20 | 200 | 191 | 2 | 7 | CONFIRMED 389 / REJECTED 3 |
| W2 | 20 | 200 | 196 | 0 | 4 | CONFIRMED 585 / REJECTED 3 |
| **合计** | **60** | **600** | **585** | **4** | **11** | 585 CONFIRMED + 3 REJECTED + 12 DEFERRED(LLM) |

（585 keep 全部落 CONFIRMED；4 drop 中 3 篇落 REJECTED、1 篇落 DEFERRED/LLM_UNCERTAIN_REVIEW，
详见 A2；11 unknown 落 DEFERRED/LLM_UNKNOWN。）

### 结论

> **149 = W0 首段 150 篇精判中的 keep 数**（150 − 1 篇被拒）；它同时也是
> W0 收口 198 − 续跑新增 49。W0 的 149 不是"150 少 1 篇丢失"，而是**恰好 1 篇被判 reject**；
> 另有 50 篇因 LLM 空回复中断而留到续跑段（49 篇确认 + 1 篇拒绝）。

---

## A2. 600 篇 LLM 精判中未落入 CONFIRMED/REJECTED 的 12 篇

### 全景：600 篇精判 → 状态/原因映射（脚本断言通过）

| 状态 / reason | 数量 | 对应 LLM 判定语义（`apply_judgements`） |
|---|---|---|
| CONFIRMED / LLM | 576 | keep=1, review=0 |
| CONFIRMED / LLM_REVIEW_FLAG | 9 | keep=1, review=1（综述被保留并打标） |
| REJECTED / LLM | 3 | keep=0, review=0 |
| **DEFERRED / LLM_UNKNOWN** | **11** | keep=null（模型输出 unknown） |
| **DEFERRED / LLM_UNCERTAIN_REVIEW** | **1** | keep=0, review=1（边界拒绝，保留复核机会） |
| 合计 | **600** | = 585 CONFIRMED + 3 REJECTED + **12 DEFERRED** |

事件侧同口径复核：`sum(n_papers)=600`、去重 id=600、`keep=585`、`drop=4`、`unknown=11`；
585 + 3 + 12 = 600 且 585+4+11 = 600，两套计数一致。

### 12 篇清单（paper_id · reason · depth · wave/batch · score）

| # | paper_id | reason | wave | batch | depth | score | 标题（截断） |
|---|---|---|---|---|---|---|---|
| 1 | W4231763736 | LLM_UNCERTAIN_REVIEW | W1 | 26 | 1 | 0.430240 | Expedient Immobilization of TEMPO by Copper-Catalyzed Azide-… |
| 2 | W1972457568 | LLM_UNKNOWN | W2 | 59 | 2 | 0.369487 | A nitrile oxide based entry to 2,3-dihydropyran-4-ones… |
| 3 | W1988924624 | LLM_UNKNOWN | W1 | 32 | 1 | 0.410676 | Onium ylide chemistry. 5. Formaldehyde O-methylide… |
| 4 | W2004020082 | LLM_UNKNOWN | W1 | 33 | 1 | 0.407686 | Thermal and photochemical studies with stilbene oxides… |
| 5 | W2004485342 | LLM_UNKNOWN | W1 | 27 | 1 | 0.427095 | Cyclic carbonyl ylide formation from the rhodium(II)… |
| 6 | W2012394492 | LLM_UNKNOWN | W2 | 42 | 2 | 0.467339 | Configuration of a cis-Disubstituted Azomethine Ylide |
| 7 | W2033892387 | LLM_UNKNOWN | W1 | 37 | 1 | 0.395813 | Asymmetric synthesis XVII: Facile generation of a chiral… |
| 8 | W2049300680 | LLM_UNKNOWN | W1 | 29 | 1 | 0.419881 | Photochemical and thermal reactions of 5-oxabicyclo[2.1.0]… |
| 9 | W2080609370 | LLM_UNKNOWN | W2 | 52 | 2 | 0.391520 | A new and efficient strategy for non-stabilized azomethine… |
| 10 | W2093559358 | LLM_UNKNOWN | W1 | 25 | 1 | 0.436812 | 1,3-Dipole cascade. A new method for azomethine ylide… |
| 11 | W2949542095 | LLM_UNKNOWN | W2 | 57 | 2 | 0.376474 | Novel silicon-bridged macrocycles… |
| 12 | W2951031384 | LLM_UNKNOWN | W1 | 25 | 1 | 0.443008 | Furanone synthesis via an electrophilic capped carbonyl… |

（完整字段见 `reports/audit_v01_result.json` → `A2_llm_judged_600.not_confirmed_nor_rejected.papers`。）

### 原因分类与代码级解释

1. **11 篇 LLM_UNKNOWN**：模型回复合法（JSON 可解析、10 个 id 齐全），但 `keep` 值为
   `null`/unknown。`apply_judgements` 对 `keep is None` 的映射就是
   `DEFERRED / LLM_UNKNOWN`（`scripts/search_loop.py:498-500`）。这 11 篇**不是低分被截断**：
   score 0.369–0.467，全部是被主动送进 LLM 精判的候选；它们留在 DEFERRED。
2. **1 篇 LLM_UNCERTAIN_REVIEW**：`keep=0` 但 `review=1`，代码分支是
   "borderline reject → keep the review opportunity instead"，映射为
   `DEFERRED / LLM_UNCERTAIN_REVIEW`（`scripts/search_loop.py:508-511`），不落 REJECTED。
   这也解释了"`drop=4` 但 REJECTED 只有 3"的差额。
3. **为什么事件里数不出 12 个 id**：`llm_batch` 事件只记 `keep/drop/unknown` **聚合数**与
   `ids` 全列表，不记每篇的 review 标志；因此 12 篇的 id 来自 DB 的 `reason` 字段，
   再用事件聚合总数（600/585/4/11）交叉校验。两者完全对齐。

### 对 V0.2 的直接含义

- 12 篇 = **已精判但未决**（11 unknown + 1 边界综述），不是 LOW_SCORE 截断，应作为
  V0.2 重新精判的**高优先级队列**（score 高、有引文关系），而不是继续沉在 DEFERRED。
- V0.2 若沿用"DEFERRED 即低分"的假设会误伤这 12 篇；`reason` 字段必须在迁移时保留区分。

---

## A3. SYNERGY+ Filges_2018 未达 95% 召回的根因

### 复算（labels.csv ∩ works_1.zip，与 `benchmarks/evaluate.py` 同构实现）

| 指标 | 复算值 | 脚本断言 |
|---|---|---|
| labels.csv 记录数（labeled_records） | 6,047 | ✅ |
| included（label_included=1） | 138 | ✅ |
| excluded | 5,909 | ✅ |
| works_1.zip 内 work 元数据数（works_in_files） | 6,030 | ✅ |
| works 有、labels 无的节点（works_unlabeled_excluded） | 0 | ✅ |
| **有标签但缺 work 元数据（labeled_without_workfile）** | **17** | ✅ |
| 其中属于 included 的条数 | **17（全部 17 条都是 included）** | ✅ |
| 可参与排序的 included（rankable_included） | **121** | ✅ |
| 可排序 excluded | 5,909（= labeled_excluded，说明缺元数据的 17 条全在 included 侧） | ✅ |
| 无文本不可排序（unrankable_no_text） | 0 | ✅ |
| 摘要覆盖 with_abstract | 933 / 6,047 = 0.15429 | ✅ 与 synergy.json 一致 |
| positive_coverage = rankable_included / labeled_included | **121 / 138 = 0.8768115942** | ✅ |

### 95% 为什么不可达（纯算术）

- 95% 召回的目标命中数：`ceil(0.95 × 138) = **132** 条 included`；
- 池内最多只能命中 **121** 条（17 条 included 没有 work 元数据，无法进入排序/候选池）；
- `121 < 132`，**缺口 11 条**，池内最大召回 = `121/138 = 0.8768 < 0.95`。
- 因此 benchmark 结果为 `status: not_reached`、`screened_at_95: null`、`wss_at_95: null`，
  `not_reached_reason` 明确写"无 work 元数据 17 条"——这是**候选池构造问题**，不是排序算法失败。
  评测器在 `benchmarks/evaluate.py:274` 单独统计 `labeled_without_workfile`，并在 376/412 行
  用 `max_hits/labeled_pos` 判定 `not_reached`，没有用"池内 121 条"偷换分母。

### 缺 work 元数据的 17 条 included（可追溯）

全部 17 条在 labels.csv 中 **DOI/PMID 均为空**，属于人工加入的 included 记录
（灰色文献/无 DOI 条目），在 works_1.zip 的 OpenAlex 导出里没有对应 work：

`W3125425438, W3140407863, W4211200872, W3149807077, W2588271694, W33270799, W3123009801,
W4231138050, W4230697873, W3123506010, W3125029338, W3121801322, W3121561657, W3125810096,
W2900656794, W2915188330, W3125851831`

（对应 `../~/.synergy_dataset_source/synergy-dataset-plus/Filges_2018/labels.csv`；明细含 doi/pmid 字段，
见结果 JSON `A3_filges_2018_recall.included_without_work_metadata`。）

### 结论

> Filges_2018 未达 95% 不是"TF-IDF 排序差"，而是**评测协议的分母（138 条专家 included）大于
> 可排序候选池上限（121 条）**：17 条 included 无 work 元数据。只要评测继续用
> `recall_denominator = 全部 included`，任何方法在该综述都不可能到 95%。V0.2 若要保留该综述，
> 需先把 17 条无元数据 included 标记为"不可评测"并从分母剔除（或补元数据），否则应报告为
> `not_reached` 而非算法缺陷。

---

## A4. 引文边池内/池外比例

### 总体（edges 506,689 条）

| 方向 | 命中 papers | 比例 |
|---|---|---|
| `src` 在 papers 表内 | **506,689 / 506,689** | **100.00%** |
| `dst` 在 papers 表内 | **106,041 / 506,689** | **20.93%** |
| `dst` 不在 papers 表（池外） | **400,648 / 506,689** | **79.07%** |

去重：distinct src = 8,192；distinct dst = 263,663，其中 **254,586 个 dst 从未建节点**
（池内 distinct dst = 9,077）。

### 按 src depth 分层

| src depth | edges | dst 在池内 | dst 池内比例 | dst 池外 | dst 池外比例 | distinct src |
|---|---|---|---|---|---|---|
| 0 | 30,232 | 15,683 | 51.88% | 14,549 | 48.12% | 655 |
| 1 | 231,564 | 52,283 | 22.58% | 179,281 | 77.42% | 4,145 |
| 2 | 244,893 | 38,075 | 15.55% | 206,818 | 84.45% | 3,392 |
| 合计 | 506,689 | 106,041 | 20.93% | 400,648 | 79.07% | 8,192 |

（按 dst depth 看池内 106,041 条：depth0 15,111 · depth1 67,461 · depth2 23,469。）

### 为什么 79%+ 的 dst 不在 papers：代码级原因

`edges` 是**"引用关系"**而不是**"候选池"**：

1. 每插入一篇论文，就把该论文的**整个 OpenAlex `referenced_works` 列表**写成边：
   - W0 检索命中：`retrieve_queries` → `db.add_edges(conn, [(工作id, ref) for ref in referenced_works])`
     （`scripts/search_loop.py:813-816`）；
   - 展开时补元数据的参考文献：`_add_works_by_id`（`920-924`）；
   - 向前引文（被引）：`expand_citations`（`882-887`）；
   - seed DOI：`load_seed_dois`（`770-774`）。
2. 但**建 papers 节点**只发生在三类入口：W0 的 8 条检索（每条 1 页 100 篇）、
   展开 CONFIRMED 论文时按 `refs_per_paper/refs_review` 上限**批量 fetch 的参考文献**、
   以及向前引文结果。参考列表里的"引用的引用"（第二层）与向前引文论文自身的参考文献
   **只写边、不建节点**。
3. 所以：
   - `src` 一定是被插入过的论文 → **src 池内比例恒为 100%**（实测 506,689/506,689）；
   - `dst` 可能是从未被 fetch 的引用目标 → **79.07% 落在 papers 之外**；
   - depth 越深，dst 越可能是"只存边"的外围文献（depth0 48.12% → depth1 77.42% → depth2 84.45%）。

### 对 V0.2 的直接含义

- 共引/引文特征计算必须 **LEFT JOIN papers 并按 dst 是否在池内分层**，不能假设边两端都有元数据；
- 254,586 个池外 dst 是潜在的**扩展候选来源**（只差一次 metadata fetch），也是 V0.2 "引文边 → 候选"
  升级路径的原料；但当前它们既无标题也无状态，不能直接参与排序；
- 79% 池外比例**不是 bug**，是"先存结构、后补元数据"设计的结果；若 V0.2 要计算全图指标，
  需要显式定义"图"= papers 节点集，边是超集。

---

## 5. 自检汇总

`reports/audit_queries.py` 共 **36 条断言**，全部通过（`all_checks_pass: true`）：

| 组 | 断言数 | 内容 |
|---|---|---|
| A1 | 9 | 149 的两条路径、150=149+1、198=149+49、smoke 快照 149/1/50、200−150=50 |
| A2 | 8 | 600 唯一 id、reason↔状态映射 576+9+3+11+1、keep/drop/unknown 对账、12 篇构成 |
| A3 | 13 | 6047/5909/6030/138/17/121/0、正覆盖率 121/138、132 目标、not_reached、与 synergy.json 一致 |
| A4 | 6 | 506,689 / src 100% / dst 106,041 / 池外 400,648 / both-in、按 depth 合计 |

结果文件：`reports/audit_v01_result.json`（含全部中间量、paper id 列表、smoke 快照与 checks 明细）。
