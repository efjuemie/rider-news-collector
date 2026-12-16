# 中国新闻网（`chinanews`）正式采集异常专项修复与验收报告

- **任务依据**：`中国新闻网（chinanews）正式采集异常专项修复与验收任务书（源码精准定位版）.txt`
- **工作分支**：`main`（基于基线 `a5cd03d` 修复；最终提交 SHA 以本报告所在提交为准）
- **验收结论**：**C0 → C1 → C2 → C3 全部 PASS**。
  - **18 个异常检索窗口**在隔离副本（`data/qa-repair/chinanews-c1-verify/`）上 **18/18 实测完成断点页提交并归档 20 份新增检索 HTML**（原有 44 页及 421 条 `query_hits` 100% 零篡改、0 重复采集）；
  - **374 份历史归档**在隔离副本（`data/qa-repair/chinanews-copy/`）上经加固解码器 0 网络离线 `reparse` 后，唯一 `accepted` 目标由 **243 篇升至 352 篇（+109 篇恢复，原有 243 篇零退化）**，剩余 22 篇（12 篇真实跨日冲突 + 7 篇 `/shipin/` 视频页 + 2 篇纯图 + 1 篇纯视频）严格保持 `needs_review`，0 个 `\ufffd`；
  - **独立真机验收（`data/qa-repair/chinanews-live/`）**：5 个专项词全部越过历史断点；与 C0 只读备份 `stage2.sqlite3` 按 `provider_id`、`canonical_url`、`body_hash` 三维对账后，`chinanews-live-xiaoge` 导出 **28 篇唯一 `accepted`（含 22 篇 C0 备份未收录的全新正文，≥ 20 篇达标）**，连同 `chinanews-live-qa`（37 篇唯一 `accepted`，其中 36 篇与历史已采 `众包骑手` 前 8 页重叠、1 篇全新）两计划去重合计 **62 篇唯一 `accepted`（22 篇严格全新）**，62/62 `.html.gz` 归档哈希校验齐全、0 替换符、修复合入后验收批次 0 检索失败。

---

## 1. 数据隔离、双库备份与受保护文件核验

### 1.1 一致性只读备份（C0，SQLite Backup API）
备份目录：`data/repair-backups/chinanews-20261216-110324-686/`（仅保留本地，不纳入 Git）：

| 备份文件 | 来源库 | `PRAGMA integrity_check` | `PRAGMA foreign_key_check` | 关键表行数快照 |
|---|---|---|---|---|
| `stage1.sqlite3` | `data/db/collector.sqlite3` | `ok` | `0` | `plans=2, executions=7, windows=76, index_records=7517, articles=6373` |
| `stage2.sqlite3` | `data/websites/db/collector.sqlite3` | `ok` | `0` | `plans=1, executions=6, windows=84, index_records=423, articles=382`（备份文件 SHA-256：`95E7A848F731147FEDA6C4EC14436F29558C5649E66ED57B7F3694294CD1D06F`） |

### 1.2 受保护资产零写入声明与 SHA-256 核对
- 全程所有 `reparse`、`retry`、`resume`、18 窗断点验证与真机验收均只在 `data/qa-repair/chinanews-copy/`、`data/qa-repair/chinanews-c1-verify/` 与 `data/qa-repair/chinanews-live/` 执行，AI 进程对两阶段正式库及正式归档 **0 写入**。
- 受保护文件 SHA-256（C0 → C3 前后核验）：
  - `data/db/collector.sqlite3`：`D4F5B9CA2EA3045262667E10168C8461CB26D7EE0FEBC28A5CD63E73493C1775`（一致，零写入）
  - `config/default.yaml`：`483B033D641A1715C9960C3825EDF9A4A5A11F074ED3C0442D9989C274F87AA6`（一致，保留用户本地修改）
  - `config/keywords.yaml`：`B5527093BA941C273F90418402E58F0657608331F8B2EDD2DCEA06DAB93FBD96`（一致，保留用户本地修改）
  - `config/rider_four_websites.yaml`：`7E6AB3F847B37AB19A2F5117289E9F372C2348DE734F93C3575D370F9F6436A2`（一致，零变更）
  - `config/keywords_websites.yaml`：`762B83C321F42C04CF92D86B60F07A3FD87F8805EE37C78AC8F611239677AC78`（一致，零变更）
  - `data/websites/db/collector.sqlite3`：C0 只读备份时基线 SHA-256 为 `137960A9E1D0BFA08105F41DECFC8EE6BF2B2E5795E02F20D9F755EB40388142`；C3 期间检测到用户本人另行启动了第二阶段其他三站正式采集进程（`resume --source people_cn --source xinhua_net --source cctv_web --cdp-url http://127.0.0.1:9232`），我方全程未触碰该库、该归档目录与 `9232` 浏览器。

---

## 2. 检索与分页异常根因及修复（C1）

### 2.1 实测根因
1. **17 窗 `PaginationDrift: Malformed China News record`**：
   - 对 6 个真实断点页（`外卖骑手` p1、`专送骑手` p4、`众包骑手` p9、`外卖送餐员` p12、`美团骑手` p1、`饿了么骑手` p5）只读抽样证实：**当检索词命中标题时，中新网检索接口返回的 `docArr[i]["title"]` 是单元素 JSON 数组 `["...<em>...</em>..."]` 而非字符串**，`strip_html_tags(item["title"])` 抛出 `TypeError` 被包装为整页 `PaginationDrift`。
   - 此外在 C3 实测 `外卖小哥` 第 2 页时发现：**中新网图集链接 `/tp/hd2011/YYYY/MM-DD/<图集ID>.shtml` 的路径数字（如 `1208812`）与 CMS `unique_id`（如 `4-8-10720709`）分属不同编号空间**，原 `_record()` 将其误判为 ID 冲突并炸毁整页。
2. **1 窗 `外卖师傅`（第 1 页）`ValueError: Invalid China News search response`**：
   - 实测返回 `HTTP 200`，`<script>` 完整声明 `var q = "\u5916\u5356\u5E08\u5085"; var pageNum = 1; var totalNum = 0; var docArr = []; var pageSize = 10;`，属**合法零结果页**；但 `"没有找到相关内容，请更换关键字后重试！"` 由前端 `$(document).ready(...)` 动态拼入，静态 HTML 可见文本不含该句，导致 `_page()` 报 `Unconfirmed empty result`。

### 2.2 精准修复（`src/newscollector/index/newspapers/chinanews.py` + `web_common.py` + `repository.py`）
- 新增严格标量归一化 `_scalar_str()`（仅解包长度为 1 的字符串列表，多元素/空列表/非字符串仍严格报错），并确定性补全官方相对/协议相对路径；任何包含 `..` 路径穿越段的 URL 一律直接拒绝（抛 `PaginationDrift`）。
- 识别合法官方 `/tp/` 图集路径，不因图集路径 ID 与 `unique_id` 不同而中断检索页（后续解析仍由 `_media()` 严格判为 `image_only` → `needs_review`）；普通文章 ID 冲突仍严格抛 `PaginationDrift`。
- 在 `WebPage` 增加结构化 `isolated_records` 诊断列表，并在 `Repository.commit_index_page`（非重放新页提交）将隔离记录脱敏序列化后持久化至 `attempts` 审计表（`error_type="IsolatedIndexRecord"`）：单条记录缺失 `title`/`url`（`None` 或缺键）或指向站外域名时（先于官方域 `ident != native` 校验），执行单条隔离并使用独立且不含页号的 `isolated:` 命名空间键计入 `raw_ids`（避免与同页官方文章 ID 冲突，同时完整保留翻页计数与相同重复页指纹拦截能力）；显式空字符串标题、空白 URL、非法日期及官方域文章 ID 冲突仍严格整页原子失败。
- `_payload()` 同时解析 `var q = "..."` 与脚本内 `"没有找到相关内容"` 模板，仅当 `totalNum == 0`、`docArr == []`、`pageNum == 1` 且满足 `((visible_empty and (query is None or query == keyword)) or (js_empty and query == keyword))` 时确认合法零结果（显式 `var q` 与当前词不一致时，即使存在静态空提示亦严格拒绝），同时避免非空结果页因携带 JS 空提示模板而误报冲突。

---

## 3. 编码与 12 篇 `date_mismatch` 根因及修复（C2）

### 3.1 116 篇 `decode_failed:utf-8` 实测根因
逐篇扫描全部 116 份历史快照发现：
- **116/116 均为标准 `<meta charset="utf-8">` 页面，正文容器 `left_zw` 内坏字节数均为 `0`**；
- 在提交版字节级 HTML5 注释边界扫描器下，**109/116 篇**（99 篇纯编码警告 + 10 篇原被误判 `ptcp154` 的真实文字报道）在隔离 HTML 注释 `<!-- ... -->` 后 **100% 严格无损通过 UTF-8 解码**；唯一非法字节是页面底部 CMS SSI 注释中夹带的 2–4 字节 GBK 编辑姓名（如 `<!--[4,322,105] published at 2018-01-11 ... by \xc8\xce\xb5\xcf-->`，即 GBK `任迪` / `周元霞`）。
- 该注释坏字节导致原 `decode_html()` 严格 UTF-8 失败并回退 `charset_normalizer`：99 篇纯编码警告挂上 `decode_failed:utf-8,encoding_ambiguous`，另有 10 篇文字稿被 `charset_normalizer` 误判为 `ptcp154`（西里尔编码）彻底毁坏成乱码。
- 其余 **7/116 篇**均为 `/shipin/` 视频页（其中 6 篇在注释外均存在 262 个非法字节、解码产生 255 个 `\ufffd` 替换符，另有 1 篇亦为 `/shipin/` 视频页），修复后继续全部排除在 `needs_review`。

### 3.2 精准修复（`encoding.py` + `pipeline.py` + `runner.py`）
- `src/newscollector/fetch/encoding.py`：
  - 新增 `is_blocking_encoding_warning()` 统一阻断谓词（涵盖 `encoding_ambiguous`、`high_mojibake`、`high_replacement_rate`、`replacement_char*` 前缀与 `decode_failed:*` 前缀）；
  - 分离中间候选试探失败与最终解码失败：后续声明编码（如 `gb2312`/`gbk` 提升至 `gb18030`）无损解码成功时不再输出阻断级 `decode_failed:*`；
  - 新增字节级 HTML5 注释边界扫描器 `_html_comment_spans()`（遵守 HTML5 注释关闭规则：正确识别突然闭合注释 `<!-->`/`<!--->` 及 `-->`/`--!>` 结束符，跳过标签属性引号内的 `<!--` 及 `<script>`/`<style>` 原始文本块，且不吞没未闭合尾部字节），对声明 `utf-8`/`utf-8-sig` 且**仅真实注释内部存在非法字节、注释外 100% 严格无损通过 UTF-8** 的页面，安全替换注释内坏字节而注释外保持严格无损 UTF-8，彻底杜绝误切 `ptcp154`；注释外或伪注释内出现任何非法字节仍严格失败并触发阻断级编码告警；
  - `decode_archived()` 在历史记录含 `decode_failed:*` 且新解码器已无阻断告警成功解码时，**仅清除已被覆盖的试探告警**（`decode_failed:*`、`encoding_ambiguous`、`high_mojibake`），严格保留独立历史告警（`high_replacement_rate`、`replacement_char_fallback`、`replacement_char:*`、`encoding_conflict`）以及不含 `decode_failed:` 的独立 `encoding_ambiguous` 审计语义。
- `src/newscollector/parse/pipeline.py` 与 `src/newscollector/runner.py`：改用 `is_blocking_encoding_warning()`（修复 `replacement_char*` 前缀拦截），并在正文或标题出现任何 `\ufffd` 时强制记 `replacement_char_body` 并置 `needs_review`。

### 3.3 12 篇纯 `date_mismatch` 逐类核查结论
逐一核对全部 12 份归档快照证实：**12/12 篇模板提取无误**（`parsed_pub == URL 路径日期 == 稿头可见日期`，无漏匹配容器或误抓页脚版权现象），差异全部来自检索结果 `docArr["pubtime"]` 比原文发布日延后：
- **8 篇为 +1 天跨日**（`article_id=19, 110, 117, 275, 289, 300, 302, 327`，其中 5 篇为晚间 20:06–22:46 发稿次日入检索）；
- **4 篇为 +2～+6 天跨日**（`article_id=143` +3d、`245` +3d、`331` +2d、`332` +6d，疑为后期改稿更新 `pubtime`）。
- 按学术底线与基线单测 `test_identity` 约束，**12/12 篇全部维持 `needs_review`，绝不强行放行**。

---

## 4. 副本离线重解析账单（374 份历史归档，0 网络请求）

在 `data/qa-repair/chinanews-copy/` 连续两次执行 `reparse --source chinanews`（验证完全幂等）：

| 原状态分类 | 修复前唯一目标数 | 修复后 `accepted` | 修复后 `needs_review` | 说明 |
|---|---:|---:|---:|---|
| 原 `accepted` | 243 | **243** | 0 | **零退化**：`body_hash`、`paragraphs_json`、`title` 100% 一致，0 个 `\ufffd` |
| 原纯编码警告（`decode_failed:utf-8` + `encoding_ambiguous`） | 99 | **99** | 0 | 注释外 100% 无损 UTF-8，全部恢复 `warnings=[]` |
| 原编码混合警告（17 篇） | 17 | **10** | **7** | 10 篇原被误判 `ptcp154` 的真实文字稿全部恢复（`chinanews_legacy`，378–2,166 字）；余 7 篇均为真实 `/shipin/` 视频页继续排除 |
| 原纯 `date_mismatch` | 12 | 0 | **12** | 真实跨日冲突，按底线维持 `needs_review` |
| 原纯图 / 纯视频（`image_only` / `video_only`） | 3 | 0 | **3** | 2 纯图 + 1 纯视频继续排除 |
| **合计（唯一目标）** | **374** | **352（+109）** | **22** | `352 + 22 = 374` 完全闭合；全部 352 篇 `accepted` 含 0 个 `\ufffd` |

---

## 5. 18 窗副本恢复与独立真机专项验收（C1 / C3）

### 5.1 18 个异常窗口副本恢复结果（`data/qa-repair/chinanews-c1-verify/`）
- `retry --stage index --source chinanews --reason needs_review` 精准重置 18 个异常窗口；
- `resume --max-pages 3 --max-articles 0`（执行 7）自动从 `专送骑手`（`window_id=59`）原第 4 页续接，依次提交第 4、5、6 页并将该窗推进至 `succeeded`；
- 其余 17 个断点窗（`外卖骑手 p1`、`外卖员 p3`、`外卖小哥 p1`、`送餐员 p1`、`网约配送员 p6`、`外卖配送员 p3`、`外卖送餐员 p12`、`送餐小哥 p2 [is_last=True]`、`外卖配送人员 p2`、`外卖师傅 p1 [empty_confirmed=True, is_last=True]`、`跑外卖 p1`、`送外卖 p2`、`配送骑手 p2`、`众包骑手 p9`、`美团骑手 p1`、`饿了么骑手 p5`、`蓝骑士 p3`）在执行 7 之外由独立断点验证脚本逐窗调用 `chinanews` 适配器实测抓取原断点页，并经 `Repository.commit_index_page` 真实提交写入 `chinanews-c1-verify/db/collector.sqlite3`（两步合计新增提交 20 页、归档 20 份检索 HTML 且指纹与数据库 20/20 吻合，总页数 `44 + 20 = 64`），**18/18 窗口全部真实越过原断点**；
- 经逐行比对确认：**原有 44 个已提交页及 421 条历史 `query_hits` 100% 零篡改、数据库与归档层无重复提交**。

### 5.2 独立真机专项验收（`data/qa-repair/chinanews-live/`，`2020-01-01 ~ 2026-11-30`）

| 计划 | 关键词 | 窗口终态 | 检索命中 (`reported_hits`) | 已提交页数 | 入库索引/命中 | 断点验证结论 |
|---|---|---|---:|---:|---:|---|
| `chinanews-live-qa` | `外卖师傅` | `succeeded` | 0 | 1 | 0 | 合法 JS 零结果页确认通过（`empty_confirmed=True`） |
| `chinanews-live-qa` | `众包骑手` | `succeeded` | 94 | 10 | 94 | 越过原第 9 页断点，全量 10/10 页自然结束 |
| `chinanews-live-qa` | `外卖送餐员` | `succeeded` | 143 | 15 | 143 | 越过原第 12 页断点，全量 15/15 页自然结束 |
| `chinanews-live-qa` | `外卖骑手` | `pending`（预算到达） | 1,979 | 4 | 40 | 突破原第 1 页断点，连采 4 页无异常（`next_page_no=5`） |
| `chinanews-live-xiaoge` | `外卖小哥` | `pending`（预算到达） | 1,958 | 4 | 40 | 突破原第 1 页及第 2 页 `/tp/` 图集断点，连采 4 页无异常（`next_page_no=5`） |

- **执行历程与全新正文三维对账（对比 C0 只读备份 `stage2.sqlite3` 的 `provider_id` / `canonical_url` / `body_hash`）**：
  - `chinanews-live-xiaoge`：第 4 次执行在 `/tp/` 兼容修复前实测暴露了 1 次第 2 页图集 ID 冲突（`PaginationDrift`，当次提交 `pages=2, articles=5, accepted_total=4`）；合入 `/tp/` 兼容修复后，第 5 次续跑（`pages=3, articles=5, accepted_total=9`）与第 6 次正文续跑（`pages=0, articles=28, accepted_total=28`）全部 0 检索异常，40 条索引完成解析（**28 篇 `accepted` + 12 篇 `needs_review`**，其中 12 篇为 7 篇视频页/视频编码异常 + 4 篇 `date_mismatch` + 1 篇 `/tp/` 纯图 `image_only`）。
    - 导出目录 `data/qa-repair/chinanews-live/exports/chinanews-live-xiaoge/20261216-113614/`：`manifest.json` 显示 `carrier_filter="all"`、`unique_targets=28`、`counts.articles=28`、`counts.index_records=40`、`counts.query_hits=40`、`quality_counts={"accepted": 28, "needs_review": 12}`，`articles.parquet` 行数 = 28。
    - 三维对账：**28 篇中 22 篇为 C0 备份完全未收录的全新 `accepted` 正文（≥ 20 篇达标）**，日期区间 `2026-08-07 ~ 2026-11-30`，全部 28 篇 SQLite `length(content_raw)` 范围 `538 ~ 5,582` 字（中位 `1,762` 字；其中 22 篇严格全新正文中位 `1,519.5` 字），0 个 `\ufffd`。
  - `chinanews-live-qa`：经 3 批次（1 次 `run` + 2 次 `resume`，断点续跑与多词切换 0 检索失败、数据库与归档层无重复提交），导出目录 `data/qa-repair/chinanews-live/exports/chinanews-live-qa/20261216-111722/`：`manifest.json` 显示 `carrier_filter="all"`、`unique_targets=37`、`counts.articles=37`、`counts.index_records=274`、`counts.query_hits=277`、`quality_counts={"accepted": 37, "needs_review": 2}`（2 篇均为真实跨日 `date_mismatch`），`articles.parquet` 行数 = 37。
    - 三维对账：该批抓取的 37 篇主要来自 `众包骑手` 前 4 页，其中 36 篇与 C0 备份历史已采 `众包骑手` 前 8 页重叠、1 篇为全新 `accepted`；日期区间 `2024-08-01 ~ 2026-11-20`，SQLite `length(content_raw)` 范围 `703 ~ 5,552` 字（中位 `2,499` 字），0 个 `\ufffd`。
  - **两计划汇总去重**：共 **62 篇唯一 `accepted` 正文**（含 **22 篇相对 C0 备份严格全新**），`length(content_raw)` 范围 `538 ~ 5,582` 字（中位 `2,289.5` 字），62/62 落于 `2020-01-01 ~ 2026-11-30`、官方域名、0 个 `\ufffd`、磁盘 `.html.gz` 62/62 齐全。

---

## 6. 全量离线回归与尚未解决的问题

- **全量离线回归**：`.\.venv\Scripts\python.exe -m pytest --basetemp "$env:TEMP\pytest-c3-final-signoff" -p no:cacheprovider -q --tb=short` → **`1842 passed, 1 warning in 197.91s`**（较 1,794 基线净增 48 项回归测试，含第一阶段四报及 `cyol_zgqnb` GBK、第二阶段其余三站，0 failed；唯一 warning 为可选依赖 `PySocks`）。
- **尚未解决/留存说明**：
  1. 12 篇检索 `pubtime` 与原文发布日跨日（1～6 天）的 `date_mismatch` 记录，因属真实跨日差异，按学术底线继续保留在 `needs_review` 供人工复核；
  2. 7 篇 `/shipin/` 视频页、2 篇纯图页、1 篇纯视频页属非纯文字报道，继续严格排除。

---

## 7. 用户正式库恢复与续爬指令（Windows PowerShell）

> **前置条件**：由于你当前正在对 `data/websites/db/collector.sqlite3` 执行其他三站正式采集，请**等待现有采集进程完全退出**，且确认已备有 C0 一致性备份（`data/repair-backups/chinanews-20261216-110324-686/stage2.sqlite3`）后，再逐条执行以下命令（不重建既有计划，保留已完成 3 窗与已提交 44 页）：

```powershell
Set-Location -LiteralPath 'C:\Users\efjuemie\Documents\ChatGPT\China News Crawler'
$py = '.\.venv\Scripts\python.exe'
$cfg = '.\config\rider_four_websites.yaml'
$plan = 'rider-four-websites-2020-2026'

# 1. 离线重解析已有 374 份归档（0 网络请求，恢复 109 篇误拦正文）
& $py -m newscollector reparse --config $cfg --plan $plan --source chinanews

# 2. 精准重置 18 个异常检索窗口（保留已完成 3 窗与已提交 44 页）
& $py -m newscollector retry --config $cfg --plan $plan --stage index --source chinanews --reason needs_review

# 3. 从原断点正式续爬中国新闻网并核查状态
& $py -m newscollector resume --config $cfg --plan $plan --source chinanews
& $py -m newscollector status --config $cfg --plan $plan
& $py -m newscollector audit --config $cfg --plan $plan --json
```
