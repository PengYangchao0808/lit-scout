# calibration · 50 篇人工盲标集（Phase 0.3）

> 目的：为 LitScout V0.2 的五分类筛选建立**人工金标准校准集**，同时为 `references/screening_rubric.md`
> 提供可引用的校准示例。本目录下的文件由 [`sample_blind_50.py`](sample_blind_50.py) 以固定 seed
> 从 V0.1 运行库只读抽样生成，可完整复现。

---

## 1. 文件清单（先分清"能看/不能看"）

| 文件 | 内容 | 谁可以看 |
|---|---|---|
| `blind_50.jsonl` | 50 篇抽样**台账**：含 `legacy_status` / `legacy_score` / `sample_stratum` 等旧标签字段 | **仅审计/复现用。严禁给标注人、严禁在标注阶段打开** |
| `blind_50_worksheet.csv` | **人工盲标表**，7 列：`paper_id,doi,title,label,evidence_level,quote,notes`；label/evidence_level/quote/notes 全空 | 标注人 |
| `blind_50_annotation_packet.md` | **标注材料包**：序号 + DOI/年份/标题/摘要，**不含任何旧状态/分数/分层字段** | 标注人 |
| `blind_50_manifest.json` | 抽样参数、seed、池大小、文件 sha256、自检结果、10/40 划分 | 审计/复现 |
| `sample_blind_50.py` | 抽样脚本（可复现） | 审计/复现 |

> 标注人只需要 **`blind_50_worksheet.csv` + `blind_50_annotation_packet.md`** 两个文件；
> 两者用 `paper_id` 对齐，序号（01–50）用于交流，不承载任何标签信息。

## 2. 抽样口径（可复现）

- **来源**：`../phobol/lit_graph.sqlite`（V0.1 运行库，10,033 papers；只读，先复制到 `../_scratch/`
  再连接）。
- **seed**：`20261208`（固定）。
- **分层**：

  | 层 `sample_stratum` | 池 | 抽 | 说明 |
  |---|---|---|---|
  | `CONFIRMED` | V0.1 CONFIRMED 585 篇 | 20 | 旧引擎判为相关，人工盲标复核其准确率 |
  | `DEFERRED` | V0.1 DEFERRED 9,445 篇 | 20 | 旧引擎未喂给 LLM 的低分池（不是删除），盲标估计漏检 |
  | `RANDOM` | 全部 10,033 篇均匀抽样 | 10 | 去重后从未被前两层抽中的 id 里取，估计整体分布 |

- **抽样顺序**（写死在脚本里）：`rng = random.Random(20261208)` →
  ① `rng.sample(sorted(CONFIRMED ids), 20)`；② `rng.sample(sorted(DEFERRED ids), 20)`；
  ③ `rng.shuffle(sorted(all ids))` 后取前 10 个不在①②中的 id。
- **标注表行序**：用 `random.Random(20261209)` 单独洗牌（避免"按层排序"泄漏分层信息；
  序号 01–50 与抽样层无对应关系）。JSONL 台账里仍按 C1–C20 / D1–D20 / R1–R10 顺序。
- **本次实际构成**（`blind_50_manifest.json` 实测）：
  CONFIRMED 层 20/20、DEFERRED 层 20/20；RANDOM 层的 10 篇按旧 status 为 **CONFIRMED 1 + DEFERRED 9**
  （RANDOM 层本来就不分层，这个构成只用于审计，**不要**据此反推任何一篇的旧状态）。

复现命令（在 `lit-scout/` 根目录）：

```powershell
C:\Users\彭扬超\.conda\envs\dp4plus\python.exe calibration\sample_blind_50.py
# 或使用已有 DB 副本：
# …\python.exe calibration\sample_blind_50.py --db ..\_scratch\lit_graph.sqlite
```

复现后 `blind_50_manifest.json.outputs.*.sha256` 应与本次一致；若不一致，先检查源库 sha256
（manifest 内 `source_db.sha256`）。

## 3. 标注口径（与 `references/screening_rubric.md` 一致）

### 3.1 五分类 `label`（单选，必填）

| label | 含义（Phobol / 1,3-偶极环加成语境） | 典型证据 |
|---|---|---|
| `DIRECT` | 论文核心内容就是 1,3-偶极环加成（机理/方法/底物拓展/全合成关键步骤），值得进入 ChemEx 数据抽取 | 标题/摘要明确报告该反应；全文有反应式/底物表/机理 |
| `REVIEW` | 综述/展望/专题评述，系统覆盖该领域 | 标题含 review/perspective/advances，正文有系统引用分类 |
| `SUPPORTING` | 提供有用背景、方法学工具、底物/试剂/表征信息，但不是该反应的核心报告 | 方法学论文顺带用一次；催化剂/配体综述；概念背景 |
| `EXCLUDE` | 与主题无实质关系（误检、其他反应、纯生物/材料应用且无环加成化学） | 仅关键词碰撞；Diels–Alder 等无关反应 |
| `UNCERTAIN` | 仅凭当前证据无法判定（缺摘要、标题模糊、语言/扫描件不可读） | 保留待全文或人工复核，**不得猜** |

一条记录只给一个 label；证据不足用 `UNCERTAIN`，不要用"可能相关"凑答案。

### 3.2 证据等级 `evidence_level`（单选，必填）

| 等级 | 依据文本 | 本次校准集的适用说明 |
|---|---|---|
| `E0` | 仅元数据（标题/期刊/年份） | 明显无关或明显相关时可用 |
| `E1` | 标题 + 摘要 | **本次 50 篇的默认上限**（材料包给的文本） |
| `E2` | 全文正文（机器可读） | 自行按 DOI 找到并读完正文后可用，必须给可定位 quote |
| `E3` | 全文 + SI/图表/实验节 | 读过 SI/图表后可用 |
| `E4` | 人工复核 | 争议样本/二次确认时用 |

规则（与 rubric §3/§7 一致）：

1. `DIRECT` / `REVIEW` 在 `E1`–`E3` 必须给 **`quote`**：逐字出现在所声明层级的文本里
   （E1 = 标题+摘要中的原文，≥8 字符）；找不到就降级/改 `UNCERTAIN`。
2. `E0` 可无 quote；`EXCLUDE` 建议给"反证 quote"（如标题里的无关反应名）。
3. **禁止**用摘要证据（E1）冒充全文确认（E2/E3）；quote 不得改写、拼接、编造。
4. 只记录原文事实；缺数据就写 `UNCERTAIN` 或 `notes` 说明"not_reported"，不要脑补。

### 3.3 回填方式

1. 打开 `blind_50_worksheet.csv`，逐行填写 `label`、`evidence_level`、`quote`、`notes`；
   不要改动 `paper_id`/`doi`/`title` 列，不要增删行。
2. `label` 只能取 5 个枚举值之一；`evidence_level` 只能取 `E0`–`E4` 之一。
3. 未标完的行保持为空；**空 = 未标**，不要用空表示 EXCLUDE。
4. 回填前用下面片段自检（在 `lit-scout/` 根目录）：

```python
import csv
LABELS = {"DIRECT", "REVIEW", "SUPPORTING", "EXCLUDE", "UNCERTAIN"}
LEVELS = {"E0", "E1", "E2", "E3", "E4"}
rows = list(csv.DictReader(open("calibration/blind_50_worksheet.csv", encoding="utf-8-sig")))
assert len(rows) == 50
bad = [r["paper_id"] for r in rows if (r["label"] or r["evidence_level"]) and
       (r["label"] not in LABELS or r["evidence_level"] not in LEVELS)]
assert not bad, bad
need_quote = [r["paper_id"] for r in rows
              if r["label"] in ("DIRECT", "REVIEW") and r["evidence_level"] in ("E1", "E2", "E3")
              and not r["quote"].strip()]
assert not need_quote, need_quote
print("ok")
```

## 4. 10 篇 rubric 开发 / 40 篇冻结评测集的划分

按 rubric §8 的约定：**10 篇用于起草/举例（写入 `references/screening_rubric.md` 的校准示例），
另外 40 篇标注完成后冻结为评测集，开发/调参阶段不得读取其标签。**

- **rubric 开发 10 篇**（各层按抽样顺序取前 4/4/2；paper_id 同时出现在 worksheet/packet 中）：

  ```
  W2952608173  W2034975291  W1972012127  W3016541156      (CONFIRMED 层前 4)
  W2011132477  W2108691288  W1995472315  W1986243816      (DEFERRED  层前 4)
  W2339100111  W3004757854                                (RANDOM    层前 2)
  ```

- **评测集 40 篇**：其余 40 篇（清单见 `blind_50_manifest.json → eval_40.ids`）。
- 回填标签后：
  1. 10 篇的标签 + quote 摘录进 `references/screening_rubric.md` 的"校准示例"节；
  2. 40 篇另存为 `calibration/blind_40_frozen.jsonl`（在 `blind_50.jsonl` 的 40 条记录上补
     `label/evidence_level/quote/annotator/annotated_at` 字段）。
- ⚠️ **本次没有生成 `blind_40_frozen.jsonl`**：在人工标签到位前，任何"预填标签"都是伪造。
  本目录所有文件当前 **0 个标签**（`label/evidence_level/quote/notes` 全空），这是有意为之。

## 5. 防泄漏约定（必须遵守）

1. 标注阶段**禁止打开** `blind_50.jsonl`（含 `legacy_status/legacy_score/sample_stratum`）。
2. **禁止**按下表顺序推断旧状态：worksheet 行序是独立洗牌（seed+1），与抽样层无关；
   不要用"前 20 行是 CONFIRMED"之类的假设。
3. **禁止**查询 `../phobol/lit_graph.sqlite` 的 `status/score/reason` 来"核对"待标论文
   （那是标签泄漏，会让校准集失效）。
4. 40 篇评测集冻结后，**禁止**在规则/阈值/提示词调参时读取其人工标签；只在最终报告时一次性评测。
5. 允许标注人自行检索 DOI/读原文（这是标注的一部分）；但 E2/E3 的 quote 必须可在对应文本定位。

## 6. 数据质量提示（抽样实测，标注时请注意）

- **26/50 篇没有摘要**（CONFIRMED 层 17 篇、DEFERRED 层 5 篇、RANDOM 层 4 篇）：
  这些只能给 `E0`/`E1`（标题级），拿不准就 `UNCERTAIN`；若要升级证据，请按 DOI 找原文，
  用 `E2/E3` + 可定位 quote。
- 50 篇全部有 DOI；`is_review=1` 仅 2 篇；年份范围 1969–2020；摘要最长 1200 字符（脚本截断，
  原始摘要更长时以原文为准）。
- 本集是 **1,3-偶极环加成**主题（8 条检索式，depth 0–2）。它校准的是"筛选判定"，不是
  ChemEx 数据抽取质量；抽取质量另按 `references/screening_rubric.md` 与 chemdata 合同评测。

## 7. 预期用途（标签到位后）

| 指标 | 定义 | 说明 |
|---|---|---|
| 旧 CONFIRMED 准确率 | 20 篇 CONFIRMED 中人工判 DIRECT/REVIEW 的比例 | 衡量 V0.1 精确率 |
| DEFERRED 漏检率 | 20 篇 DEFERRED 中人工判 DIRECT/REVIEW 的比例 | 衡量 V0.1 召回风险（这批是低分池） |
| RANDOM 分布 | 10 篇随机样本的 5 分类分布 | 估计整体相关率 |
| 与旧标签一致率 | 可映射部分（DIRECT/REVIEW→CONFIRMED；EXCLUDE→REJECTED）的 Cohen's κ | 不预期的部分（SUPPORTING/UNCERTAIN）单独报告 |

在人工标签到位前，**不报告任何"已验证准确率"**；本目录与 `references/dsh-capabilities.md`、
`reports/v01_audit.md` 中的数字均为数据审计值，不是筛选质量指标。
