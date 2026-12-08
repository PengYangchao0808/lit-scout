# DSH 原生能力盘点（Phase 0 / task-4A）

> 目的：为 LitScout V0.2 的重构确定**可依赖的工具边界**——哪些能力可以写进 SKILL/流程，哪些必须降级或绕过。
> 方法：本会话对每项能力**实际发起工具调用**并记录返回；不假设、未验证的接口一律标注 `unavailable` 或
> `limitation`。验证时间：2026-12-08（UTC−6，America/Guatemala），会话模型 deepseek-v4.1-flash，宿主 DSH Web GUI
> `http://127.0.0.1:49422`。
> 证据文件：真实 PDF 取自 `../phobol/papers/`（11 个文件中的 5 个 PDF），渲染/裁剪产物在
> `../_scratch/alcaide_p1.png`、`../_scratch/alcaide_crop.png`、`../_scratch/alcaide_crop.jpg`。

> **V0.3 更新（2026-12-08 实测）**
> 1. `web_search` 从“补充通道”**升级为 P0 主检索手段**：本机返回 10 条来源、可连续多轮调用；
>    限制是单次无分页/无年份过滤，靠“搜→读→反思→再搜”的多轮递归覆盖，而不是靠批量分页。
> 2. **headless 无 `web_search`**：`dsh --profile headless` 实际会话只挂载了 `web_fetch`
>    （候选工具清单里有 web 插件，但模型侧没有 search 工具）。因此 V0.3 检索循环**必须**在
>    交互式顶层 Agent 跑；headless 仅可用于不依赖搜索的批处理。
> 3. 全文获取改走原 lit-organizer 下载 Skill `scripts/download.py`（Sci-Hub 镜像链 + OA/PMC-PoW），
>    `fetch.py` 的合法 OA 瀑布降级为历史兼容；桥接用 `scripts/fulltext_bridge.py` / `fulltext-fetch`。
> 4. 2026-12-08 实测：`scripts/download.py` 对 V0.2 失败 DOI 的前 3 篇全部成功
>    （`sci-hub.ru`，167/106/233 KB），证明“复用已有全文 Skill”可行。

---

## 1. 总表

| # | 能力（工具） | 可用性 | 一句话结论 | LitScout V0.2 用途 |
|---|---|---|---|---|
| A1 | `web_search`（联网检索） | ✅ verified | 本次调用返回 10 条来源（标题+摘要片段+URL+日期），无全文 | 发现/交叉核对；不能替代 OpenAlex 批量检索 |
| A2 | `web_fetch`（网页/JSON 抓取） | ✅ verified（HTML/JSON） | HTTP 200，网页转文本、JSON 原样返回 | 抓 OpenAlex/Crossref/PubMed 元数据、网页摘要 |
| A2b | `web_fetch`（PDF） | ❌ limitation | 任何 PDF URL 都报 `unsupported content type "application/pdf"` | **不可**直接抓 PDF；改走 pwsh 下载 + 本地解析 |
| A3 | `chemdata_document`（PDF 读取/渲染/裁剪） | ❌ unavailable（配置缺陷） | 4 个子命令全部 `python_unavailable`；底层脚本可直接运行（已验证） | 全文/页码/渲染/裁剪的证据层，**需先修宿主配置** |
| A4 | `read_image`（读图） | ✅ verified | PNG 1020×1320、JPEG 600×400 均成功返回图像 | 扫描页/反应式/底物表的人工读图与复核 |
| A5 | `skill`（加载技能） | ✅ verified | `chemdata` v0.1.6 加载成功，返回 base dir 与完整指令 | Phase 1 化学抽取的既定技能入口 |
| A6 | 辅助工具（pwsh/read/write/edit/glob/grep/team_task/todo） | ✅ verified | 本任务全程使用，见 §7 | CLI 执行、文件审计、任务协作 |

---

## 2. A1 · `web_search`

**调用示例**

```
web_search(queries=["1,3-dipolar cycloaddition Huisgen reaction review 2024 azide alkyne"])
```

**实测结果摘要**

- 返回 **10 条来源**，每条含标题、摘要片段、URL、日期；例：
  Wiley `10.1002/cbdv.202400109`（2024, "A New Insight Into The Huisgen Reaction: Heterogeneous
  Copper Catalyzed Azide-Alkyne Cycloaddition…"）、ScienceDirect 2025 综述
  `S0040402025006179`、scilit、PubMed related 等。
- 结果是**检索片段**，不是全文；同一来源可能出现多个镜像条目（Wiley / scilit 重复）。
- 可控参数只有 `queries`（1–10 个），无分页/站点过滤/年份过滤参数（本会话工具签名如此）。

**对 LitScout 的用途（V0.3 起）**

- **P0 主检索通道**：每轮用 2–5 条 query 发现综述/课题组/期刊页，再用 `web_fetch` 真读页面，
  从读到的内容里提炼下一轮线索；V0.3 的召回不依赖 OpenAlex 分页，而依赖多轮反思式检索。
- 交叉核对 DOI/标题、补摘要、找合法 OA 副本。
- 局限照旧：单次最多 10 条、无分页/站点/年份过滤；**不要用一次 web_search 的结果充当全部候选**，
  也不要声称覆盖/召回率。

---

## 3. A2 · `web_fetch`

### 3.1 HTML / JSON —— ✅ verified

| 调用 | 结果 |
|---|---|
| `web_fetch("https://api.openalex.org/works/W2110148683")` | HTTP 200；返回**完整 JSON**：`title="Novel 1,3-dipolar cycloaddition of diazocarbonyl compounds to alkynes catalyzed by InCl3 in water"`、`doi=10.1039/b311763d`、`publication_year=2004`、`referenced_works`（17 条 OpenAlex ID）、`abstract_inverted_index`、`type=article` 等 |
| `web_fetch("https://en.wikipedia.org/wiki/1,3-Dipolar_cycloaddition")` | HTTP 200；正文被转换为 markdown 风格纯文本（标题/表格/引用链接保留），末尾提示 `Content truncated. Fetch a more specific URL or section for the full text.` |

**结论**：网页/JSON 抓取可用且质量足够做元数据补充；OpenAlex API JSON 可直接经
`web_fetch` 读取（含 `referenced_works`），这是不依赖 PyAlex 的备用数据通道。

### 3.2 PDF —— ❌ limitation（3/3 复现）

| 调用 | 返回 |
|---|---|
| `web_fetch("https://www.w3.org/WAI/ER/tests/xhtml/testfiles/resources/pdf/dummy.pdf")` | `Error: unsupported content type "application/pdf; qs=0.001"` |
| `web_fetch("https://hal.science/hal-03553460v1/file/2014%20MOLCAA%20.pdf")`（真实化学论文 PDF） | `Error: unsupported content type "application/pdf"` |
| `web_fetch("https://arxiv.org/pdf/1706.03762")` | `Error: unsupported content type "application/pdf"` |

**结论**：`web_fetch` **不做 PDF 文本抽取**，遇到 `application/pdf` 直接拒绝。任何"用 web_fetch
读 PDF"的设计都不可行。已实测可行的替代管线见 §5.3（pwsh 下载 → 本地 `document.py` 解析）。

---

## 4. A3 · `chemdata_document`（重点：不可用，但能力本身可恢复）

### 4.1 实测：DSH 工具层全部失败（`python_unavailable`）

| 调用（真实 PDF：`../phobol/papers/…Oida….pdf` / `…Alcaide….pdf`） | 返回 |
|---|---|
| `chemdata_document(command="pages", pdf=…Oida….pdf)` | `{"ok":false,"error":{"code":"python_unavailable","message":"Python interpreter not found at python","details":{"pythonPath":"python"}}}` |
| `chemdata_document(command="text", pdf=…Oida….pdf, page=1)` | 同上 |
| `chemdata_document(command="render-page", pdf=…Alcaide….pdf, page=1, dpi=100)` | 同上 |
| `chemdata_document(command="crop", image=…alcaide_p1.png, bbox="100,100,700,500")` | 同上（连不依赖 PDF 的 crop 也在网关预检失败） |
| `chemdata_chem(command="canonicalize", smiles="O=C1N(C)C(=O)C1")` | 同上 → **整个 `chemdata_*` 家族（17 个工具）共用同一 Python 网关，全部不可用** |

### 4.2 根因（代码级，已定位）

1. `dsh-plugin-chemdata/src/index.js:36`：
   `export const DEFAULT_PYTHON_PATH = process.env.CHEMDATA_PYTHON || 'python'`；
   插件配置项 `pythonPath` 缺省即裸字符串 `"python"`。
2. `dsh-plugin-chemdata/src/python.js:86-102`：`createPython()` 用 **`existsSync(pythonPath)`**
   做预检，`existsSync("python")` 在 DSH 进程工作目录下必然为 false → 直接返回
   `python_unavailable`，**不会退回到 PATH 查找**。
3. 插件自带的 `dsh-plugin-chemdata/cordis.patch.yml` 写的是 `config: {}`；本机
   `~/.dsh/profiles/desktop/cordis.patch.yml` 没有 `chemdata` 覆盖项 → 走的正是缺省值 `"python"`。
4. `python` 在外部 shell 里其实可用（`where python` → `E:\Anaconda\python.exe`，3.12.7），
   但插件从不查 PATH，因此与机器是否装了 Python 无关。

### 4.3 修复指引（**属于宿主/Profile 配置改动，本任务写作用域外，未擅自修改**）

- 方案一（推荐）：给 `chemdata` 插件配置 `pythonPath: "E:\\Anaconda\\python.exe"`
  （该解释器已实测具备 `pypdf` + `PyMuPDF` + `rdkit`）；或
- 方案二：为 DSH 宿主进程设置环境变量 `CHEMDATA_PYTHON=<绝对路径>`；
- 改完需让插件重新加载（DSH 重启或对应插件重载），之后 `chemdata_document` 才可用。
- ⚠️ 不推荐指向 `C:\Users\彭扬超\.conda\envs\dp4plus\python.exe`：该环境只有旧名 `PyPDF2`、
  没有 `pypdf`/`PyMuPDF`，`pages` 能跑但 `render-page` 会报 `provider_not_configured`。

### 4.4 已验证的绕过（不依赖 DSH 插件，直接跑脚本）

`chemdata` 技能的确定性脚本是独立的 Python CLI，用绝对路径解释器可直接执行（**已实测**）：

```powershell
$py = 'E:\Anaconda\python.exe'
$scripts = 'E:\...\dsh-plugin-chemdata\skills\chemdata\scripts'
cd $scripts
& $py document.py pages   --pdf  ..\phobol\papers\2004_Alcaide_ARKIVOC_….pdf --json
& $py document.py text    --pdf  … --page 1 --json
& $py document.py search  --pdf  … --query nitrone --json
& $py document.py render-page --pdf … --page 1 --dpi 120 --out ..\_scratch\alcaide_p1.png --json
& $py document.py crop    --image ..\_scratch\alcaide_p1.png --bbox 100,100,700,500 --out crop.png --json
```

| 子命令 | 实测结果 |
|---|---|
| `pages` | Alcaide 2004 PDF：`pages=16, encrypted=false, provider=pypdf, sha256=036d0f6a…dfad` |
| `text --page 1` | `charCount=2369, isBlank=false, provider=pypdf`，正文首行 "Issue in Honor of Prof. Enrique Meléndez ARKIVOC 2004 (iv) 137-152" |
| `search --query nitrone` | `matchCount=3`，命中页 2 的 `"…inter and intramolecular nitrone-alkene(alkyne) cy cloaddition…"` |
| `render-page` | `provider=pymupdf, dpi=120, bytes=214536`，写出 `alcaide_p1.png`（1020×1320） |
| `crop` | `provider=PIL, size=[600,400]`，写出 `alcaide_crop.png` |
| `sha256` | `851bd0ba…19a76`，与 `render-page` 输出一致 |

**已发现的 PDF 兼容性问题**：`../phobol/papers/1968_Oida….pdf` 被 pypdf 判为 `is_encrypted=true`
（老式 J-STAGE 空密码加密），`document.py` 会拒绝并要求 `--password`。V0.2 的 `read-bundle`/PDF
读取必须处理"encrypted 但空密码"这一类旧 PDF（先试空密码，再试 PyMuPDF 直读，并记录 flag）。

---

## 5. A4 · `read_image`

| 调用 | 结果 |
|---|---|
| `read_image(../_scratch/alcaide_p1.png)`（1020×1320，render-page 产物） | ✅ 返回图像（页面全幅、正文清晰可读，可肉眼核对标题/摘要/结构式） |
| `read_image(../_scratch/alcaide_crop.jpg)`（600×400，PIL 转出的 JPEG） | ✅ 返回图像（crop 区域的页眉/作者/摘要开头清晰可读） |

- 支持的格式：PNG、JPEG 均实测通过（WebP/GIF 未测，不声称）。
- 行为：工具会把原图归一化复制到 `~/.dsh/attachments/v1/objects/<sha256 前两位>/…`，返回图像本身；
  大图会被自动缩放（本会话预览未缩放）。
- **对 LitScout 的用途**：扫描版 PDF / 反应式 / 底物表 / 结构式的"看图"环节；与
  `document.py crop` 配合可只渲染需要复核的区域，避免整页读图。

---

## 6. A5 · `skill`（技能清单与加载验证）

**加载实测**：`skill(name="chemdata")` 成功，返回
`Base directory: E:\Calculations\AI4S_ML_Studys\Phobol\dsh-plugin-chemdata\skills\chemdata\`、
版本 `0.1.6`、完整指令（Discover/Retrieve/Resolve/Reconstruct/Verify 五步、
`document.py/chemistry.py/normalize.py/evidence.py` 等确定性工具契约、`provider_not_configured`
降级规则）。说明技能加载机制、相对路径解析、`allowed-tools` 均工作正常。

**本会话可用技能清单**（来自会话 `available_skills` 目录；除 chemdata 外未逐一加载，仅列目录）：

| skill | 说明（目录摘要） | LitScout 相关性 |
|---|---|---|
| `chemdata` | 化学文献 → ReviewPackage 抽取、条件/产率归一化、结构校验、证据锚点 | **高**（Phase 1 抽取主入口） |
| `dsh-doc` | DSH 自身文档：插件/工具/技能/Profile/Cordis API 的设计与排障 | 中（修 `chemdata` pythonPath 配置时用） |
| `office` | Office/PDF 渲染、转换、重算（需先加载才启用 office_* 工具） | 低 |
| `office-docx` / `office-pptx` / `office-xlsx` | Word/PPT/Excel 读写校验 | 低 |
| `diagnose-windows-sandbox-acl` | Windows 沙箱 ACL 拒访诊断修复 | 低（本会话 danger-full-access） |

> 说明：`office*` 与 `dsh-doc` 属于"目录可见、按需加载"；本任务未使用，未验证其内部工具行为。

---

## 7. A6 · 辅助工具（本任务全程实际使用）

| 工具 | 实测用途 | 结论 |
|---|---|---|
| `pwsh` | 执行 `C:\Users\彭扬超\.conda\envs\dp4plus\python.exe`、复制 SQLite、`Invoke-WebRequest` 下载 PDF、`git log` 查历史 | ✅ 可执行外部程序，**有网络出口**（arXiv PDF 2,215,244 bytes 下载成功，magic `%PDF-1.5`） |
| `read` / `write` / `edit` / `glob` / `grep` | 读取 run.json / db.py / synergy.json，写审计脚本与报告，检索代码字符串 | ✅ |
| `team_task_get` / `team_task_update` | 读取并认领 `task-4`（claim → in_progress） | ✅ |
| `todo_write` | 多步任务进度管理 | ✅ |
| `subagent` / `workflow` | 本会话为子代理（delegation depth 1 = 上限，剩余 0 层） | ❌ 不可用（层级限制，非工具缺陷） |

---

## 8. 对 LitScout V0.2 的结论与建议管线

### 8.1 可依赖 / 不可依赖

| 环节 | 结论 |
|---|---|
| 文献元数据获取 | ✅ `web_fetch` 直接读 OpenAlex API JSON（含 `referenced_works`、`abstract_inverted_index`） |
| 网页型元数据（出版商页、PubMed） | ✅ `web_fetch` 转文本可用（长页会截断，需按 section 再取） |
| PDF 抓取 | ❌ `web_fetch` 不行；✅ `pwsh Invoke-WebRequest` 下载 + magic 校验 |
| PDF 文本/页码/搜索/渲染/裁剪 | ⚠️ DSH 工具层不可用（配置缺陷）；✅ 绕过方式：绝对路径 Python + `document.py` CLI（已实测） |
| 扫描页/图/反应式视觉复核 | ✅ `read_image`（PNG/JPEG） |
| 化学结构/条件/产率确定性校验 | ❌ 当前 `chemdata_*` 全部不可用；修好 `pythonPath` 后可用；绕过方式同上（`chemistry.py` 等 CLI） |
| 技能加载 | ✅ `skill` 正常工作 |

### 8.2 推荐 PDF 管线（已逐步实测）

```
web_search/web_fetch  →  找到 OA/落地页
        ↓
pwsh Invoke-WebRequest 下载  →  校验 magic bytes（%PDF-）
        ↓
document.py pages / text / search                  （pypdf，E1/E2 证据；index-build 未单独实测）
        ↓ 需要图/结构式时
document.py render-page --dpi 150 → crop → read_image（视觉复核，E3）
        ↓
evidence.py verify（修好网关后） / 自建 quote 校验
```

**实测验证**：`https://arxiv.org/pdf/1706.03762` → `Invoke-WebRequest` 下载 2,215,244 bytes，
magic `25 50 44 46 2d 31 2e 35`（`%PDF-1.5`）→ `document.py pages` 返回 `pages=15`，
`text --page 1` 返回 `charCount=2859`（首行 "Provided proper attribution is provided…"），
`search --query self-attention` 返回 `matchCount=25`。整条链路无 DSH 插件参与。

**现实告警**：OA 链接可能返回 HTML 而不是 PDF——HAL 链接下载到的文件 magic 是 `3c 21 64 6f 63 74 79 70`
（`<!doctyp`），`document.py` 正确报 `missing_input: invalid pdf header`。下载后必须校验 magic，
不能只看 `.pdf` 后缀。

### 8.3 待办（需要 Lead/宿主处理，超出本任务写作用域）

1. 给 `chemdata` 插件配置 `pythonPath`（推荐 `E:\Anaconda\python.exe`）或设 `CHEMDATA_PYTHON`，
   然后重载插件——这是恢复 `chemdata_document/chemistry/normalize/evidence` 全套能力的**唯一根治**方式。
2. 旧 PDF（如 1968 Oida，空密码加密）的读取策略需在 V0.2 `read-bundle` 里显式定义。
3. 若 V0.2 想摆脱对插件网关的依赖，可把 `document.py` 一类 CLI 以绝对路径直接调用（本报告 §4.4
   已给出完整命令），但需自行维护 Python 环境（pypdf + PyMuPDF + rdkit）。

---

## 9. 证据索引

| 证据 | 位置 |
|---|---|
| `web_fetch` OpenAlex JSON（W2110148683） | 本文件 §3.1（调用记录） |
| `web_fetch` PDF 拒绝 ×3 | 本文件 §3.2 |
| `chemdata_document` 失败返回 ×4 + `chemdata_chem` ×1 | 本文件 §4.1 |
| 插件源码根因 | `dsh-plugin-chemdata/src/index.js:36`、`src/python.js:86-102`、`cordis.patch.yml` |
| `document.py` 绕过实测输出 | 本文件 §4.4（pages=16 / text charCount=2369 / search matchCount=3 / render 214,536 bytes / crop 600×400 / sha256 851bd0ba…） |
| 渲染图与裁剪图 | `../_scratch/alcaide_p1.png`（214,536 bytes, sha256 851bd0ba…）、`../_scratch/alcaide_crop.jpg`（54,928 bytes） |
| PDF 下载链路实测 | 本文件 §8.2（arXiv PDF 2,215,244 bytes → pages=15 / text charCount=2859 / search matchCount=25） |
| 技能加载 | 本文件 §6（chemdata v0.1.6，base dir 已解析） |
