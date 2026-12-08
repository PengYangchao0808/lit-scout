# LitScout · 文献获取与一文一档归档

> **V0.3 路由（2026-12-08 起，优先）**：全文获取不再自研，直接复用原 lit-organizer 下载
> Skill `scripts/download.py`（Sci-Hub 镜像链 + Semantic Scholar/OA/PMC-PoW 回退）；
> `fetch.py` 的合法 OA 瀑布只保留为历史兼容（Phobol 实测 1/41，不再作为主路径）。
> 标准命令：
>
> ```bash
> python scripts/litscout.py --workspace <ws> acq-queue --labels DIRECT,REVIEW --limit 40
> python scripts/download.py --file <ws>/exports/fulltext_queue.txt --out <ws>/downloads
> python scripts/litscout.py --workspace <ws> acq-bridge \
>   --downloads <ws>/downloads --queue <ws>/exports/fulltext_queue.jsonl
> # 或一步：python scripts/litscout.py --workspace <ws> fulltext-fetch --limit 40
> ```
>
> 采集状态与筛选状态解耦：`papers.acq_status`（PENDING/ACQUIRED/FAILED）与
> `label`/`evidence_level` 互不影响；下载失败的论文留在库里继续追引文。全文 Skill 的调用
> 与桥接结果写入 `events.jsonl`（`fulltext_skill_call` / `acq_bridge` / `acq_result`）。
> 以下 V0.2 `fetch.py` 细节保留作历史参考。

# LitScout V0.2 · Phase 1.5：文献获取与一文一档归档（`scripts/fetch.py`）

> 模块版本：`V0.2/1.5`（2026-12-08）
> 范围：`scripts/fetch.py`（本文件）、`tests/test_fetch.py`（全部离线测试）。
> **不修改** `download.py` / `rename.py` / `db.py` / 其他 scripts / schemas / SKILL / README。
> 输入：`<workspace>/lit_graph.sqlite` 中 `label IN (DIRECT, REVIEW)` 的论文。
> 输出：`<workspace>/archive/{year}_{first_author}_{journal}_{short_id}/`、`exports/manual_pdf_queue.csv`、
> `events.jsonl`、`fetch_report.json`。

---

## 1. 参考项目与许可证核查（2026-12-08 实测）

只吸收**方法思路**，不复制代码/文档文本。核查方式为 GitHub REST API
（`GET /repos/{owner}/{repo}` 的 `license` 字段）+ 仓库内 `LICENSE` / `README` 的
License 节 + 阅读其方法文档（SKILL.md）。

| 项目 | 仓库链接 | 许可证 | 核查证据 | 本次吸收的方法 |
|------|----------|--------|----------|----------------|
| Xuzhen-Li / literature-review-skills | <https://github.com/Xuzhen-Li/literature-review-skills> | **MIT** | API 返回 `"license": {"key": "mit", "name": "MIT License", "spdx_id": "MIT"}`；仓库根有 `LICENSE`（1066 B）。阅读 `skills/zotero-library-sync/SKILL.md` | ① 合法 OA 全文源顺序（OpenAlex → Unpaywall → Europe PMC → Semantic Scholar → arXiv），源失败换下一个；② `agent_retry` 记录每次尝试的工具/原因/方法；③ `pdf_status.csv` 逐行记录 `retrieval_route` 与 `pdf_status`；④ 只认 `%PDF-` 魔数，拒绝登录页/HTML；⑤ 无合法副本时不阻塞整批、给人工 please-fetch 清单；⑥ 边界：不用影子库、不重放浏览器 cookie、不代输密码/验证码/二次验证 |
| Researchzy / Researchzy-academic-skills | <https://github.com/Researchzy/Researchzy-academic-skills> | 根目录 **Apache-2.0**；其 `researchzy-download` 子 skill 为 **MIT** | API 返回 `"license": {"key": "apache-2.0", "name": "Apache License 2.0", "spdx_id": "Apache-2.0"}`；README “📄 License” 节明确 “Apache License 2.0, except researchzy-download, which is under the MIT License”。阅读 `plugins/researchzy-reading/skills/researchzy-download/SKILL.md` | ① 合法全文来源优先级（自有库 → PMC/Unpaywall/CC 出版商 PDF/arXiv → 用户自持出版商 API key）；② 逐篇 `manifest.json` 记录 route/attempts/oa 证据/大小/SHA-256；③ 下载后验证：文件存在、大小、`%PDF`、页数非 0、正文含标题/DOI/摘要；④ 状态分类语义（`rate_limited` / `oa_not_found` / `pdf_fetch_failed` / `failed_after_retry` 等）；⑤ 边界：不绕付费墙、不解验证码/机器人校验、不读 cookie/浏览器会话 |

**结论**：两个项目都是宽松开源许可证（MIT / Apache-2.0），可以合法参考其方法与流程设计。
本项目**未复制任何代码或文本**：`fetch.py` 是团队原创的纯标准库实现，只 `import` 复用本仓库既有的
`db.py`、`download.py`（后者的 `http_get/is_pdf/pmc_pow_get/s2_lookup/oa_fetch` 按原样调用，一字未改）。
若未来要把参考项目的代码并入本仓库，需按 MIT（保留版权与许可声明）或 Apache-2.0（保留 LICENSE/NOTICE）
补全声明；当前 Phase 1.5 不需要，也不存在声明义务。

### 1.1 与参考项目的关键差异（为什么不是照搬）

| 维度 | Xuzhen-Li | Researchzy | 本项目 fetch.py |
|------|-----------|------------|-----------------|
| 下载链 | OpenAlex→Unpaywall→Europe PMC→S2→arXiv | 自有库→PMC/Unpaywall/CC PDF/arXiv→自有 API key | **OpenAlex OA→出版商落地页→PMC PoW→Semantic Scholar**（Phase 1.5 冻结顺序，见 §2） |
| 影子库 | 明确禁止 | 明确禁止 | 明确禁止；**不调用** `download.py` 的 Sci-Hub 镜像链 |
| 上下文 | Zotero/文献管理 | 商业库 + MCP | 本地 SQLite 两表 + 一文一档，Agentic 流程（V0.2） |
| 状态记录 | `pdf_status.csv` | 逐篇 `manifest.json` | 归档内 `paper.meta.json`（`source_chain`）+ 失败队列 CSV + `events.jsonl` |
| 增量/幂等 | 有（不覆盖已存 PDF） | 有（逐篇 manifest） | 有（`paper.meta.json.verified=true` 即跳过；失败队列按 id 幂等更新） |
| SI（补充材料） | 无 | 无专门阶段 | **有**：落地页解析 + `si/` 下载 + `si_status` 四态（§5） |

---

## 2. 瀑布源顺序与理由

单篇文献按下面顺序尝试，**任何一步拿到 PDF 后停止**（未 verified 的 PDF 也算拿到，避免为扫描件
反复打网络；只有身份核验 `verified=false` 才继续找下一个源）：

| # | source 标识 | 具体做法 | 成功判据 | 失败时记入 `source_chain` 的 reason |
|---|-------------|----------|----------|--------------------------------------|
| 1 | `openalex_oa` | 先用 `pyalex.Works()[ids]`（50/批）批量补 `best_oa_location` / `oa_locations` / `locations[].pdf_url`；逐 URL 直连 GET（60 s 超时、≤80 MB、最多重试 1 次） | `download.is_pdf()` 且大小合规 | `error:<TypeError>` / `not_pdf(code,B)` / `too_large(B)` |
| 2 | `landing_page` | OpenAlex `primary_location` / `best_oa_location` / `locations[].landing_page_url`，缺失时用 `https://doi.org/{doi}`；解析 `citation_pdf_url` meta、`<link type=application/pdf>`、锚文本/`href` 含 pdf、`iframe/embed/object`；该阶段同时解析 SI 链接。doi.org 重定向直接落 PDF 也按本阶段 PDF 处理 | 同上 + 身份核验 | `error:` / `not_pdf` / `identity_mismatch` / `no_pdf_link`（chain 中体现为 landing 页 ok 但无 PDF 子项） |
| 3 | `pmc_pow` | 用 OpenAlex `ids.pmcid` 拼 `https://pmc.ncbi.nlm.nih.gov/articles/{PMCID}/pdf/`，**复用 `download.pmc_pow_get`**（SHA-256 PoW，最多重试 1 次） | `download.is_pdf()` | `miss:pow_fail_or_not_pdf`；无 PMCID → `skipped:no_pmcid` |
| 4 | `semantic_scholar` | **复用 `download.s2_lookup`**（元数据 + `openAccessPdf`），再**复用 `download.oa_fetch`**（有 PMC 走 PoW，否则 openAccessPdf 直链），最多重试 1 次 | `download.is_pdf()` | `miss:no_s2_metadata` / `miss:not-OA` / `miss:no_oa_pdf`；无 DOI → `skipped:no_doi` |

**顺序理由**

1. **OpenAlex 最先**：同一批元数据本来就要用来补 `journal` / `first_author`（归档目录命名需要），
   而 `best_oa_location.pdf_url` 是已登记的合法 OA 副本，最便宜、最稳定。
2. **出版商落地页第二**：OpenAlex 的 `pdf_url` 经常已过期（403/HTML 登录页/改版），落地页能重新解析出
   `citation_pdf_url` 等新鲜链接；**并且这是唯一能同时发现 SI 的页面**，一份 HTML 同时服务正文与附件。
3. **PMC PoW 第三**：化学/生物文献的 PMC 覆盖率很高且完全合法；PoW 是 NCBI 的计算型
   interlude（SHA-256 前缀零），秒级可解，复用了仓库已验证的 `pmc_pow_get`，不引入新依赖。
   若 NCBI 把 PoW 升级为 reCAPTCHA，本阶段直接记 `pow_fail_or_not_pdf` 并留待下次/人工，**不做任何绕过**。
4. **Semantic Scholar 最后**：无需 key、覆盖面广，但延迟与限流（429）风险最高，且 `openAccessPdf`
   质量参差；放在兜底位，仍复用 `download.py` 里已经调通的 `s2_lookup`/`oa_fetch`。

**法律边界（与 `download.py` 的差异）**：本模块只访问 OpenAlex OA、出版商公开页面、PMC、Semantic
Scholar 的开放获取副本；**不绕过付费墙、不模拟登录、不读取/重放 cookie、不输入任何凭据、不访问
Sci-Hub 或其他影子图书馆**。因此 `download.py` 里的 `scihub_fetch` 与本模块无关（该函数保持原样，
供 V0.1 手工 DOI 流程使用）。这一取舍与 Xuzhen-Li / Researchzy 两个参考项目的 guardrails 一致。

**可注入传输层**：`fetch_papers(..., http_get=..., session=...)`。注入时会在调用期间临时替换
`download.http_get`（`finally` 还原），所以第三、四步复用的 `pmc_pow_get` / `s2_lookup` / `oa_fetch`
同样走注入的 fake，测试可以**完全离线**。所有网络调用都有超时（页面 30 s、PDF 60 s）且最多重试 1 次。

---

## 3. 一文一档结构

```
<workspace>/
├── lit_graph.sqlite                     # papers.archive_path 指向下面的目录（相对路径）
├── archive/
│   └── 2021_Smith_JACS_W100/            # {year}_{first_author}_{journal}_{short_id}
│       ├── paper.pdf                    # 通过核验（或无法核验但确为 PDF）的全文
│       ├── paper.meta.json              # 归档元数据（见下表）
│       ├── text.txt                     # PyPDF2 前 80 页文本（供 digest/quote 校验）
│       └── si/                          # 支持信息；没有也保留空目录
│           ├── mmc1.pdf
│           └── mmc2.zip
├── exports/manual_pdf_queue.csv         # 失败/待人工补 PDF 队列
├── events.jsonl                         # 追加 {type:"fetch_result"} / {type:"fetch_finish"}
└── fetch_report.json                    # CLI 默认落盘的 report
```

**目录命名**

- 四段均做文件系统安全清洗：保留字母数字/连字符/汉字，空白→`_`，其余符号删除，超长截断；
  缺失字段用 `Unknown`（例如 `Unknown_Unknown_Unknown_W123`）。
- `year` 优先 DB 值，其次 OpenAlex `publication_year`；`first_author` 取 OpenAlex
  `authorships[0].author.display_name` 的**姓氏**（`Yoshinori Yamamoto` → `Yamamoto`）；
  `journal` 取 OpenAlex `primary_location.source.display_name`（回退 `best_oa_location` / `host_venue`）；
  `short_id` 是 OpenAlex Work ID（`W100`）。
- 目录名公开函数 `fetch.archive_dirname(year, first_author, journal, paper_id)`，测试与下游可复算。
- 同一篇论文重试时复用同名目录；不会产生 `_2` 副本（幂等）。历史不完整归档在同一目录内修复。

**`paper.meta.json` 字段**

| 字段 | 类型 | 说明 |
|------|------|------|
| `doi` | str/null | 规范化 DOI（小写、去 resolver 前缀） |
| `title` | str | DB 标题 |
| `year` | int/null | DB 年份优先 |
| `journal` | str/null | OpenAlex 来源刊名；缺失为 null |
| `first_author` | str/null | OpenAlex 第一作者全名；缺失为 null |
| `openalex_id` | str | 短 Work ID（`W...`） |
| `label` / `evidence_level` | str/null | 下载时 DB 中的筛选判定（只读快照） |
| `source_chain` | list | 每个源的 `{source,url,status,reason?,verified?,verified_by?}` 完整尝试记录 |
| `verified` | bool/null | 身份核验结论：true/false/null（null=无法核验，仍归档） |
| `si_status` | str | `found_downloaded` / `found_failed` / `none` / `unknown` |
| `fetched_at` | str | UTC ISO-8601 |
| 附加字段 | — | `verified_by`、`verification_reason`、`si_files`、`si_errors`、`source`、`archive_dir`、`pdf_bytes`、`pdf_sha256`、`pages_total`、`text_chars`、`fetcher` |

**DB 联动**：归档成功后 `db.set_archive(conn, paper_id, archive_path="archive/…", full_text=1)`，
`full_text=1` 仅当 `text.txt` 非空（扫描件为 0）。`digest_path` 留给 Phase 2（digest）填写。
`archive_path` 是下游解析归档目录的**唯一权威索引**（见 §9）。

**真实样例**（离线合成 fixture 跑出的归档，非网络结果）：

```json
{
  "doi": "10.1021/ja00527a032",
  "title": "Copper-Catalyzed Asymmetric Allylic Alkylation of Cyclic Ethers",
  "year": 2021,
  "journal": "JACS",
  "first_author": "Alice Smith",
  "openalex_id": "W100",
  "label": "DIRECT",
  "evidence_level": "E2",
  "source_chain": [
    {"source": "openalex_oa", "url": "https://publisher.example/oa/paper-a.pdf",
     "status": "ok", "verified": true, "verified_by": "doi"},
    {"source": "landing_page", "url": "https://doi.org/10.1021/ja00527a032",
     "status": "error", "reason": "OSError:fake: no route for https://doi.org/…"},
    {"source": "si_probe", "url": "https://doi.org/10.1021/ja00527a032",
     "status": "miss", "reason": "no html for SI probe"}
  ],
  "verified": true,
  "verified_by": "doi",
  "verification_reason": null,
  "si_status": "unknown",
  "si_files": [],
  "si_errors": [],
  "fetched_at": "2026-12-08T12:15:40+00:00",
  "archive_dir": "archive/2021_Smith_JACS_W100",
  "source": "openalex_oa",
  "pdf_bytes": 11001,
  "pdf_sha256": "b1e29e561e9f0706691dca870e09c4ca6fc777ffdb111175d3329a514aae9707",
  "pages_total": 1,
  "text_chars": 83,
  "fetcher": "V0.2/1.5"
}
```

---

## 4. 身份核验规则

对下载到的 PDF，用 PyPDF2 抽前 80 页文本，**只看第一页**做身份判定：

1. **DOI 命中**：规范化 DOI（`db.normalize_doi`：小写、去 `https://doi.org/` 前缀）出现在第一页文本
   （原样或去空白压缩后）→ `verified=true, verified_by="doi"`。
2. **标题 token 重叠**：否则把标题切成小写内容 token（去英文虚词、长度 ≥2），
   要求**至少 60% 的标题 token 出现在第一页** → `verified=true, verified_by="title"`
   （`title_overlap` 记录精确比例）。阈值与 `handoff.py` 的 V0.1 契约一致（0.6）。
3. **无法核验（verified=null，仍归档但下轮重试）**：
   - PDF 打不开/抽不出文本 → `reason="text_unreadable"`；
   - 标题没有可比对的英文 token（如纯中文标题）→ `reason="title_unverifiable"`；
   - 全文总字符 < 200（扫描件常见）→ `reason="text_too_thin"`（不当成身份不匹配）。
4. **明显不匹配（verified=false，不得作为 `paper.pdf`）**：有可比标题、文本足够长但重叠 <0.6，
   且第一页没有 DOI → `reason="identity_mismatch"`。此时：
   - 不会写入 `paper.pdf`；若目录里有上一次的 `paper.pdf/paper.meta.json/text.txt`，移入
     `<dir>/rejected/`（report 的 `rejected` 字段给出相对路径）；
   - 记入失败队列，reason 形如 `identity_mismatch(openalex_oa)`，`urls` 带出被拒链接。

**幂等语义**：只有 `paper.pdf + paper.meta.json(verified=true) + text.txt` 三者齐全才算
`complete`，下次运行直接跳过且**零网络请求**；`verified=null` 的归档视为不完整，下次会重试
（扫描件可借一次更好的源转成可核验版本）；只剩残缺文件的目录会被原位重写或拒收。

---

## 5. SI（Supporting Information）策略

- **发现**：优先复用瀑布阶段已经抓到的落地页 HTML（OpenAlex 落地页 / doi.org 解析页 / 出版商页）；
  若正文是从 OpenAlex 直链或 PMC/S2 拿到的、还没有落地页，则在正文归档成功后**补抓一次**落地页
  （`<workspace>/…/paper.pdf` 已落盘后才探测，失败只影响 SI 状态）。
- **匹配**：`<a>` 的 href + 锚文本 + `title`/`aria-label`/`data-title`，正则覆盖
  `Supporting Information` / `Supplementary` / `Supplemental` / `suppl` / `mmc\d` / `_si.` / `/si/`
  / `emmm` 等出版商命名；同一页面内去重、跨页面去重。
- **相对链接基准**：doi.org 会 302 到出版商页面而 `download.http_get` 只回字节、拿不到最终 URL，
  因此解析相对链接时优先用页面自己声明的 `<base href>`，其次 `<link rel="canonical">`，最后才退回
  请求 URL。实测 PLOS 页面没有 `<base>` 但有 canonical，修复后 `article/file?type=supplementary&id=…`
  能正确解析到 `journals.plos.org` 并下载到 SI（见 §8 真实冒烟）。
- **下载**：只允许 `.pdf/.docx/.doc/.xlsx/.xls/.zip/.csv/.txt`；单文件 ≤25 MB、每篇最多 5 个、
  30 s 超时、最多重试 1 次；文件名取 URL basename 并做安全清洗，无扩展名时按 `Content-Type` /
  `%PDF` / `PK` 魔数推断；同名自动加序号。**正文下载成功与 SI 下载互相独立**：SI 失败不改变
  `succeeded`/`verified`。
- **`si_status` 四态**：

| 值 | 含义 |
|----|------|
| `found_downloaded` | 找到了 SI 链接且至少 1 个文件落盘（部分失败时细节在 `si_errors`） |
| `found_failed` | 找到了链接但全部下载失败（403/超时/超大/类型不支持），原因在 `si_errors` |
| `none` | 落地页可读且确实没有 SI 链接 |
| `unknown` | 没有落地面/页面不可读（无法判断是否存在 SI），或正文不是从落地页链路拿到的 |

- report 的 `si_downloaded` 统计的是**落盘 SI 文件数**（不是篇数）；`meta.si_files[]` 含
  `url/file/bytes/sha256`。
- 上限理由：出版商 SI 常见几十 MB 的 zip/多文件包，无上限会拖垮整批；超限记
  `too_large(B)` 并继续下一篇，人工可从 `urls` 补下载。

---

## 6. 失败队列语义（`exports/manual_pdf_queue.csv`）

列固定为：`id,doi,title,year,label,reason,attempted_sources,urls,last_tried_at`（UTF-8、LF）。

- **逐篇即时写**：每出现一篇失败就把整表重写一次（含之前的历史行），因此进程中途崩溃也不会
  丢掉已发生的失败。
- **按 `id` 幂等 upsert**：同一篇重复失败只保留一行并刷新 `last_tried_at`；本次成功的论文
  从队列中删除（失败→成功会自动出队）；**不触碰**本次未处理到的其他行。
- **不阻塞**：单篇网络/解析/归档异常都被捕获为该篇失败（`internal_error:…`），其余论文继续；
  CLI 退出码始终为 0（失败信号是队列文件与 report，而不是退出码）。
- **`reason` 构成**：优先 `identity_mismatch(<源>)`；否则
  `all_sources_failed[source:reason; source:reason; …]`（每个源一条，最多 8 条）。
- **`urls`**：本次真正尝试过的 URL，`|` 分隔，供人工/浏览器直接补下载。

真实样例（离线合成 fixture，一次全源失败的输出）：

```csv
id,doi,title,year,label,reason,attempted_sources,urls,last_tried_at
W100,10.1021/ja00527a032,Copper-Catalyzed Asymmetric Allylic Alkylation of Cyclic Ethers,2021,DIRECT,all_sources_failed[openalex_oa:OSError:403 from publisher; landing_page:OSError:fake: no route for https://doi.org/10.1021/ja00527a032; pmc_pow:no_pmcid; semantic_scholar:no_s2_metadata],"openalex_oa,landing_page,pmc_pow,semantic_scholar",https://publisher.example/oa/paper-a.pdf | https://doi.org/10.1021/ja00527a032,2026-12-08T12:15:40+00:00
```

`events.jsonl` 每篇一条：

```json
{"type": "fetch_result", "status": "succeeded", "paper_id": "W100",
 "doi": "10.1021/ja00527a032", "title": "…", "label": "DIRECT",
 "archive_path": "archive/2021_Smith_JACS_W100", "source": "openalex_oa",
 "attempted_sources": null, "verified": true, "si_status": "unknown",
 "si_files": 0, "reason": null, "at": "2026-12-08T12:15:40+00:00"}
```

批结束追加 `{"type":"fetch_finish","attempted":N,"succeeded":N,"failed":N,
"skipped_existing":N,"si_downloaded":N,"at":…}`（同一 `events.jsonl`，与 Phase 1/2 的事件共用一个审计流）。

---

## 7. `fetch_papers()` report 字段

契约字段（下游可直接依赖）：

```json
{
  "attempted": 1,
  "succeeded": 1,
  "failed": 0,
  "skipped_existing": 0,
  "si_downloaded": 0,
  "verification": {"verified": 1, "unverified": 0, "mismatch": 0},
  "failures": []
}
```

附加审计字段：`version`、`phase`、`workspace`、`archive_root`、`queue_path`、
`started_at/finished_at`、`labels`、`dry_run`、`candidates_total`、`selected`、
`papers[]`（逐篇 `{id,doi,title,year,label,evidence_level,status,archive_path,source,
source_chain,verified,verified_by,verification_reason,si_status,si_files,reason,elapsed_ms}`）、
`openalex:{requested,enriched,warnings}`、`warnings[]`。

- `attempted = succeeded + failed`（跳过的已有归档不计入 attempted）。
- `verification` 只统计真正产出过 PDF 身份结论的篇数；`skipped_existing` 单独计数且视为 verified。
- `dry_run=True`：只返回 `papers[]` 计划（`planned: would_fetch|already_archived`），
  **不联网、不写归档/队列/事件/report**；`attempted=0`（CLI 的 `--dry-run` 会用
  `db.connect(create=True)` 做一次幂等的 V0.2 列迁移，只改 schema、不改数据）。
- 完整样例见 §3 的 `paper.meta.json` 与 §6 的队列行；CLI 默认把 report 写到
  `<workspace>/fetch_report.json`（`--json-out` 可改，`--dry-run` 下不写）。

---

## 8. 测试（全部离线）

```bash
cd lit-scout
C:\Users\彭扬超\.conda\envs\dp4plus\python.exe -m pytest tests/test_fetch.py -q
# 25 passed
C:\Users\彭扬超\.conda\envs\dp4plus\python.exe -m pytest tests -q
# 169 passed（2026-12-08 快照；含本文件 25 条；tests/ 还会随并行任务增加而变）
```

**真实网络冒烟（非 pytest，2026-12-08 本机网络）**：把真实 `phobol/lit_graph.sqlite` 复制到临时
workspace、给 3 篇 DIRECTION 候选打标后跑 `--dry-run`，正确列出 3 篇计划且不写归档；再用
`10.1371/journal.pone.0000308`（PLoS ONE，开放获取）做单篇实抓：

- 第 1 源 OpenAlex 给的 `pdf_url` 实际是 PMC PoW 页 → 记 `not_pdf(text/html, 1816B)`；
- 第 2 源 doi.org 落地页 → 解析出 `journals.plos.org/.../article/file?id=…&type=printable`
  → 下载成功，`verified_by="doi"`；
- 归档目录 `2007_Piwowar_PLoS_ONE_W2046766973/`，`paper.pdf` 91,408 B / 5 页 / `text.txt` 31,007 字符；
- canonical 相对链接修复后，同一页面 SI 链接解析到 `journals.plos.org` 并下载 2 个 `.docx`
  （`si_status="found_downloaded"`；另有 3 个链接返回非支持类型，记 `si_errors`，不影响正文）；
- 对同一 workspace 重跑：`attempted=0, skipped_existing=1`，验证真实数据上的幂等与零网络跳过。

pytest 套件本身仍然完全不联网（fake 传输层 + autouse 守卫）。

离线性保证：`FakeHttp` / `FakeSession` 注入 `http_get` / `session`；PDF 用 PyPDF2 现场生成
（EOF 后填充注释以超过 `download.is_pdf` 的 10 KB 门槛）；OpenAlex 元数据用 `openalex_lookup`
注入 fake；另有 autouse fixture 把真实 `download.http_get` 换成断言失败的守卫，任何漏网联网都会
立刻红。覆盖点：

| 覆盖点 | 测试 |
|--------|------|
| 瀑布顺序（OA 直连 → 落地页 → PMC → S2） | `test_openalex_first_archives_one_paper_per_dir`、`test_waterfall_openalex_fails_then_landing_page_with_si`、`test_pmc_pow_stage_reuses_download_function`、`test_semantic_scholar_stage` |
| 瞬时错误最多重试 1 次 | `test_transient_error_is_retried_once` |
| 身份核验：DOI / 标题 / mismatch / text_too_thin / text_unreadable / 纯中文标题 | `test_check_identity_rules`、`test_different_verification_paths`、`test_unreadable_pdf_is_archived_as_unverified` |
| 目录命名与 meta 字段 | `test_openalex_first_archives_one_paper_per_dir`、`test_work_info_and_archive_dirname` |
| SI 发现/下载/清空/失败/未知 | `test_waterfall_openalex_fails_then_landing_page_with_si`、`test_si_none_and_si_download_failure` |
| 失败入队不阻塞 + 队列去重/出队 | `test_identity_mismatch_not_archived_and_queue_does_not_block`、`test_queue_is_deduped_and_cleared_after_success` |
| 幂等（verified 跳过、零网络；不完整重抓；旧文件 rejected） | `test_skip_existing_verified_is_network_free_and_idempotent`、`test_incomplete_archive_is_refetched_and_replaced`、`test_mismatch_moves_previous_archive_into_rejected` |
| text.txt 生成与前 80 页上限 | `test_text_txt_caps_at_eighty_pages` |
| only-dois / limit / dry-run / 无 DOI / session / events / CLI | `test_only_dois_and_limit`、`test_only_dois_unknown_doi_produces_warning`、`test_dry_run_writes_nothing_and_does_not_network`、`test_no_doi_paper_uses_openalex_pdf`、`test_session_injection`、`test_cli_help_missing_db_and_dry_run` |
| OpenAlex 50/批与部分失败降级、链接解析纯函数 | `test_openalex_batches_of_fifty_and_partial_failure`、`test_extract_pdf_and_si_links` |

---

## 9. 已知限制

1. **Sci-Hub 不可用/不采用**：开发网络下 Sci-Hub 镜像普遍 challenge 或被墙；更重要的是 V0.2
   获取链只走合法 OA（与两个参考项目的 guardrails 一致），因此 `fetch.py` **不调用**
   `download.scihub_fetch`。旧 `download.py` 的镜像链保持原样，只服务 V0.1 手工 DOI 流程；
   两者的失败清单不互通。
2. **扫描件/无文本 PDF**：`verified=null`（`text_unreadable`/`text_too_thin`），`text.txt` 为空，
   `papers.full_text=0`；需要 Phase 2 的多模态路径（`read_bundle` 的 `needs_multimodal` /
   `chemdata_document render-page`）而不是把扫描件当失败。此类归档每轮会重试一次（可能仍无法核验）。
3. **大小与数量上限**：正文 PDF ≤80 MB、落地页 HTML ≤5 MB、每个 SI ≤25 MB 且每篇 ≤5 个；
   超限记 `too_large` 并换源/入队。出版商的大型 SI 数据包（几百 MB）需人工从 `urls` 下载。
4. **出版商反爬**：403 / Cloudflare / 登录页 / `text/html` 冒充 PDF 都会记 `not_pdf`/`error`；
   本模块**不**重放浏览器会话、不代填账号密码，也不会解验证码——这类文献直接进人工队列。
5. **PMC PoW 升级为 reCAPTCHA**：`pmc_pow_get` 返回 None（`pow_fail_or_not_pdf`），冷却后再跑即可；
   不绕过验证码。
6. **Semantic Scholar / OpenAlex 限流**：S2 无 key 时 429 常见；OpenAlex 免费额度按 IP 共享，
   `pyalex` 的 `api_key`/`email` 需在运行环境配置（本模块不写死、不读私密文件）。限流只会让
   单篇进入失败队列，不会误判成功。
7. **OpenAlex 不可用时的降级**：`--no-openalex` 或 pyalex 不可用/超时后，仍能用
   `https://doi.org/{doi}` 落地页 + Semantic Scholar 走完流程；但没有 PMCID 时 PMC 阶段跳过，
   `journal/first_author` 可能为 null（目录名用 `Unknown`）。
8. **文本抽取质量**：PyPDF2 对双栏/化学结构 PDF 抽取有噪声；`verified` 只看第一页 DOI/标题，
   属于"身份核验"而不是"内容完整性核验"；不 OCR。
9. **目录命名不唯一的历史字段**：`year/author/journal` 缺失时都叫 `Unknown`，但 `short_id`
   保证同一篇唯一；shell 里按目录名排序不等于按年份/影响排序。
10. **集成边界（已核对下游）**：`archive_path` 是唯一权威索引。V0.2 `screening.py` 的
    `_resolve_fulltext_path` 会先读 `papers.archive_path`（`archive/…/text.txt`），再回退
    `<archive_root>/<paper_id>/text.txt`；`read_bundle.py` 的 `_archive_path_from_db` 同样读
    `papers.archive_path`。所以 slug 目录布局与 Phase 2/筛选契约兼容，**但下游不要假设
    `archive_root/<paper_id>/text.txt` 一定存在**（本模块不制造重复目录；若下游只想要 per-id
    布局，应由下游从 DB 解析，而不是 fetch 复制一份全文）。
11. **未接入的源**：Unpaywall、Crossref、Europe PMC、arXiv、出版商 API key（Elsevier/Springer
    Nature/IEEE）都在参考项目里出现，但 Phase 1.5 冻结为四步瀑布；需要更高覆盖时按
    "新增一步、保持同一 `source_chain`/核验/队列语义"的方式扩展，不推翻现有结构。
12. **事件/队列写入是 best-effort**：磁盘满/权限问题时队列写入被静默降级（不中断下载），
    审计以 report 为准；`events.jsonl` 采用追加写，不做轮转。

---

## 10. 与既有脚本的关系

| 脚本 | 关系 |
|------|------|
| `scripts/download.py` | 只 `import` 复用 `http_get` / `is_pdf` / `pmc_pow_get` / `s2_lookup` / `oa_fetch`；**一字未改**；不调用其 Sci-Hub 镜像链。 |
| `scripts/rename.py` | V0.2 一文一档直接按归档规则建目录，不再把 PDF 平铺后重命名；`rename.py` 仍服务 V0.1 `/papers` 流程，未修改。 |
| `scripts/handoff.py` | V0.1 的编排（papers/ 平铺 + download/rename + 核验 + handoff_report）；V0.2 由 `fetch.py` 取代其归档职责；两者并存、目录不同，未修改 handoff。 |
| `scripts/db.py` | 只调用 `connect` / `get_paper` / `set_archive` / `normalize_doi` / `normalize_id` / `LABELS`；未修改。 |
| Phase 2（`read_bundle.py` / `digest.py` / `export.py`） | 消费 `archive/{slug}/paper.pdf`、`paper.meta.json`、`text.txt`、`si/`，并通过 `papers.archive_path` 定位；V0.2 归档结构即为其契约。 |

---

## 11. CLI

```bash
python3 scripts/fetch.py --workspace ./phobol
python3 scripts/fetch.py --workspace ./phobol --limit 5
python3 scripts/fetch.py --workspace ./phobol --only-dois dois.txt
python3 scripts/fetch.py --workspace ./phobol --dry-run
python3 scripts/fetch.py --workspace ./phobol --no-openalex --sleep 2
```

| 参数 | 含义 |
|------|------|
| `--workspace` | 运行目录（内含 `lit_graph.sqlite`）；`create=True` 只做幂等的 V0.2 列迁移 |
| `--labels` | 只处理这些 label（逗号分隔，默认 `DIRECT,REVIEW`） |
| `--limit` | 最多处理 N 篇候选（按 priority/score/id 排序后截断） |
| `--only-dois` | 只处理文件中的 DOI（每行一个，`#` 注释）；不在候选集合中的 DOI 记 warning |
| `--dry-run` | 只列计划，不联网、不写归档/队列/报告（DB 仅幂等列迁移） |
| `--sleep` | 每篇真实尝试后的礼貌间隔（默认 1.2 s） |
| `--no-openalex` | 跳过 OpenAlex 批量补 OA 位置（降级为 doi.org + S2） |
| `--json-out` | report 路径（默认 `<workspace>/fetch_report.json`） |

退出码：`0` = 流程完成（单篇失败看 `manual_pdf_queue.csv` 与 `fetch_report.json`）；
非 0 = 致命错误（如数据库不存在）。没有 `SATURATED` 之类停止条件的语义——获取是**可续跑**的，
再次运行会自动跳过已 verified 的归档并重试失败项。
