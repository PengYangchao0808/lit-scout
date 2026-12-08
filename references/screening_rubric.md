# LitScout V0.2 · 筛选 Rubric 与引文展开策略

> 本文件是 `SKILL.md` 的渐进式参考（按需加载）。DSH 负责语义判定，Python CLI 负责批量执行、
> 状态机与校验。任何标签/证据变化都会追加写入 `<workspace>/events.jsonl` 留痕。

---

## 1. 分工原则

| 层 | 负责 | 不负责 |
|----|------|--------|
| DSH（agent） | 读 `next-batch` 输出，按本 rubric 做语义精判；读全文/SI 后升级证据；写 Paper Card；决定读后补检 | 批量落库、状态机、schema 校验 |
| Python CLI (`litscout.py`) | 批量检索/引文展开、排队与优先级、schema+quote 校验、归档、导出、事件日志 | 判断论文相关性 |

---

## 2. 五分类标签（label）

| label | 含义（Phobol 语境） | 典型证据 |
|-------|---------------------|----------|
| `DIRECT` | 论文的核心内容就是 1,3-偶极环加成（机理/方法/底物拓展/全合成中的关键步骤），值得进入 ChemEx 数据抽取 | 标题/摘要明确报告该反应；全文有反应式/底物表/机理讨论 |
| `REVIEW` | 综述/展望/专题评述，系统覆盖该领域 | 标题含 review/perspective/advances，正文有系统引用与分类 |
| `SUPPORTING` | 提供有用背景、方法学工具、底物/试剂/表征信息，但不是该反应的核心报告 | 方法学论文顺带用一次；催化剂/配体综述；概念背景 |
| `EXCLUDE` | 与该主题无实质关系（误检、其他反应、纯生物/材料应用且无环加成化学） | 仅关键词碰撞；Diels–Alder 等无关反应 |
| `UNCERTAIN` | 仅凭当前证据无法判定（缺摘要、标题模糊、语言/扫描件不可读） | 保留待全文或人工复核，**不得删除** |

规则：

- 一条入口只给一个 `label`；证据不足时用 `UNCERTAIN`，不要猜。
- 旧 V0.1 `CONFIRMED` 的行在 V0.2 中 `label` 为 `NULL`（未重新精判），**禁止自动迁移为 `DIRECT`**；
  只有 DSH 读题录/全文后显式判定才能写入 label。
- `SUPPORTING` / `EXCLUDE` 不参与引文展开；`UNCERTAIN` 也不展开。

---

## 3. 证据等级（evidence_level）

| 等级 | 依据文本 | 适用 | quote 要求 |
|------|----------|------|-----------|
| `E0` | 仅元数据（标题/期刊/年份/引文） | 快速分诊、明显无关或明显相关 | 可无 quote |
| `E1` | 标题 + 摘要 | DSH 批量精判的默认上限 | `DIRECT`/`REVIEW` 必须给摘要中的原文 quote |
| `E2` | 全文正文（机器可读） | 读完 R1/R2 正文后升级 | quote 必须能在 `archive/<paper>/text.txt` 中定位 |
| `E3` | 全文 + SI/图表/实验节 | 读 R3/SI 后升级；化学数据抽取前的最低要求 | quote 定位同上，并注明页码/图表号 |
| `E4` | 人工复核 | 人工抽检、争议样本 | 可引用人工记录；若给 quote 仍校验 |

升降级规则：

- **升**：E1 → E2/E3 只能在 `read-bundle` 产出文本、且 quote 可定位后进行；必须写 `events.jsonl`
  （`evidence_upgrade`），记录 old/new、quote、依据页。
- **降**：全文复核发现标签错误时允许降级（如 `DIRECT`→`SUPPORTING`），同样必须留痕；
  降级不得删除论文。
- **禁止**：用摘要级证据（E1）冒充全文确认（E2/E3）；quote 必须逐字出现在被声明层级的文本里，
  禁止改写、拼接或编造。化学数值缺失统一写 `null` / `not_reported` / `not_checked`。

---

## 4. DSH 精判流程（每批）

1. `python scripts/litscout.py --workspace <ws> next-batch --size 20 --out batches/<id>.json`
   - 输出含 `paper_id/title/abstract/title_only/priority/co_citation/flags/evidence_ceiling`；
   - 无 12% 硬截断：所有未标注候选都按优先级可排队；`title_only=1` 表示无摘要。
2. DSH 逐篇判定，产出 `schemas/screening.schema.json` 定义的 JSON
   （`{schema:"litscout/screening/1", batch_id, judgments:[...]}`）。
3. `python scripts/litscout.py --workspace <ws> apply-screening --input <file>.json`
   - 校验 schema、paper_id 存在且尚未标注、E1 quote 能在 title/abstract 定位；
   - 失败会打印具体错误（不落库），修正后重交，**不要绕过校验**。
4. 需要全文时：`fetch` → `read-bundle` → 读 R1/R2/R3（多模态页面用 `read_image`/渲染）
   → 再用 E2/E3 判定。
5. 每轮结束用 `status` 查看 label/evidence/full-text/digest 覆盖。

批量大小建议：20 篇/批（DSH 语义负担与上下文成本平衡）；无摘要的 `title_only`
只能判到 `E0/E1`，拿不准就 `UNCERTAIN` 并进入全文队列。

---

## 5. 候选优先级（取消硬截断后的排序口径）

`next-batch` 内部按 `priority` 降序，V0.1.5 公式（可在 `screening.py` 参数化）：

```
priority = (0.35 * TFIDF(query clusters, title+abstract)
          + 0.45 * log1p(citation links to DIRECT/REVIEW anchors) 归一化
          + 0.20 * title term hit)
         * generic_noise_multiplier (命中 software/package/database/benchmark... 时 ×0.6)
```

- 共引只连**高置信锚点**（`label IN (DIRECT, REVIEW)`）；冷启动无锚点时退化为文本排序。
- 通用软件/方法论文用乘性降权（命中通用词时 ×0.6）并写 `flags`，**绝不删除**；它们通常是 `SUPPORTING`。
- 低分候选保留为未标注队列，对应旧 `DEFERRED` 语义（不是删除）。
- 该排序是"读什么优先"的建议，不是筛选结论；最终 label 必须由 DSH 给出。

---

## 6. 分级引文展开（`expand-citations`）

| 当前 label / 证据 | 向后引文（参考文献） | 向前引文（被引） |
|---|---|---|
| `DIRECT` · E2–E4 | 全量（≤2000） | 限量（默认 200/篇） |
| `DIRECT` · E0–E1 | 限量 200 | 限量 200 |
| `REVIEW` | 优先展开，全量（≤2000） | 限量 200 |
| `SUPPORTING` / `EXCLUDE` / `UNCERTAIN` | 不展开 | 不展开 |
| label = NULL（含旧 CONFIRMED） | 不展开，等待重新精判 | 不展开 |

展开发起前必须已有 label（DSH 判定）；展开得到的新论文只入库为未标注候选，不自动继承父标签。
预算与失败按 `run.json` / `events.jsonl` 记录，API 失败不得被解释为"检索饱和"。

---

## 7. Quote 校验规则（`apply-screening` 强制执行）

1. 归一化：小写、压缩空白、统一连字符/引号；其余按原文比对。
2. `E1`：quote 必须是 `title + abstract` 的子串（长度 ≥ 8 字符），否则拒绝。
3. `E2/E3`：quote 必须能在 `archive/<paper_id>/text.txt` 定位；找不到或缺少全文文件时拒绝落库
   （先 `fetch`/`read-bundle`）。
4. `E4`：允许人工记录；若提供 quote 仍按 E2/E3 规则校验。
5. 每个 `DIRECT`/`REVIEW` 的 E1–E3 判定都必须带 quote；`EXCLUDE` 建议带反证 quote。

---

## 8. 校准集（Phase 0.3，待人工盲标）

- `calibration/blind_50_worksheet.csv`：50 篇分层抽样，无任何标签/暗示字段；人工盲标 5 分类 + E0–E4。
- 其中 10 篇标完后写入本节作为 rubric 示例（`## 9. 校准示例`），另外 40 篇冻结为
  `calibration/blind_40_frozen.jsonl`，**严禁**在开发/调参中读取其标签。
- 在 40 篇评测集上的指标（池内 Recall、误杀率、E1 一致率）只有在标签到位后才可报告；
  不得用推测标签冒充实测。

## 9. 校准示例（待人工盲标后补齐）

_（等待 10 篇人工校准标签；在此之前本 skill 不声称已验证筛选准确率。）_
