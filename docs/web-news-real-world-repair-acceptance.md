# 三家官方新闻网站真实采集故障修复与 20 篇终版验收报告

- **任务依据**：`rider-news-collector 三站真实采集故障修复与20篇验收任务书（v2.0）.txt`
- **工作分支**：`feature/official-news-sites`（基于基线 `746ce76` 修复；完整修复提交 SHA 以本报告所在提交为准）
- **验证范围**：`xinhua_net`（新华网）、`cctv_web`（央视网）、`people_cn`（人民网）；`chinanews`（中国新闻网）已在试采执行 2 通过（3/3 `accepted`），按任务书免真机复测，仅保留离线回归保护。
- **验收结论**：**三站全部 PASS**。在完全隔离目录 `data/qa-repair/r3-20261216/` 中以高频词 `外卖骑手`（北京时间 `2020-01-01` 至 `2026-11-30`）完成分批跨页真机采集合计 **81 篇唯一 `accepted` 目标**（`cctv_web` 24 篇、`people_cn` 26 篇、`xinhua_net` 31 篇，均超过每站 20 篇唯一目标门槛；对应 82 条 Parquet 导出行及 76 份不同 `body_hash` 正文，跨频道转载按规范不去重）。

---

## 1. 数据隔离与受保护资产零变更证明（R0 → R3）

### 1.1 双库只读备份（SQLite Backup API）

备份目录：`data/repair-backups/20261216-011021/`（仅保留本地，不纳入 Git）：

| 备份文件 | 来源库 | `PRAGMA integrity_check` | `PRAGMA foreign_key_check` | 关键表行数快照 |
|---|---|---|---|---|
| `stage1.sqlite3` | `data/db/collector.sqlite3` | `ok` | `0` | `plans=2, executions=7, windows=76, index_records=7517, articles=6373` |
| `stage2.sqlite3` | `data/websites/db/collector.sqlite3` | `ok` | `0` | `plans=1, executions=6, windows=84, index_records=423, articles=382` |

### 1.2 受保护文件 SHA-256 前后一致核验

| 文件路径 | R0 基线 SHA-256 | R3 终态 SHA-256 | 状态 |
|---|---|---|---|
| `data/db/collector.sqlite3` | `D4F5B9CA2EA3045262667E10168C8461CB26D7EE0FEBC28A5CD63E73493C1775` | `D4F5B9CA2EA3045262667E10168C8461CB26D7EE0FEBC28A5CD63E73493C1775` | 一致（零写入） |
| `data/websites/db/collector.sqlite3` | `137960A9E1D0BFA08105F41DECFC8EE6BF2B2E5795E02F20D9F755EB40388142` | `137960A9E1D0BFA08105F41DECFC8EE6BF2B2E5795E02F20D9F755EB40388142` | 一致（零写入） |
| `config/default.yaml` | `483B033D641A1715C9960C3825EDF9A4A5A11F074ED3C0442D9989C274F87AA6` | `483B033D641A1715C9960C3825EDF9A4A5A11F074ED3C0442D9989C274F87AA6` | 一致（保留用户本地修改） |
| `config/keywords.yaml` | `B5527093BA941C273F90418402E58F0657608331F8B2EDD2DCEA06DAB93FBD96` | `B5527093BA941C273F90418402E58F0657608331F8B2EDD2DCEA06DAB93FBD96` | 一致（保留用户本地修改） |
| `config/rider_four_websites.yaml` | `C3DBAB31B59E53876B20D65A7CBF53C3023647D19E85D6FB5B3D0546674E2A58` | `C3DBAB31B59E53876B20D65A7CBF53C3023647D19E85D6FB5B3D0546674E2A58` | 一致（零变更） |
| `config/keywords_websites.yaml` | `A653F40BCFA98CA69186B05DE42428B8382796092513E05F0F7B1B785832B8FB` | `A653F40BCFA98CA69186B05DE42428B8382796092513E05F0F7B1B785832B8FB` | 一致（零变更） |

隔离浏览器说明：R3 新华网真机验收使用独立端口 `9242` 与隔离目录 `.local/qa-repair-r3-profile`（`scripts/launch_chrome_win.ps1` 的安全校验要求自定义 Chrome 配置目录必须位于项目 `.local/` 下且禁止指向 `.local/chrome-profile`，故未放在 `data/qa-repair/` 根目录下），全程未触碰第一阶段 `.local/chrome-profile`（9222）及用户第二阶段 `.local/websites-chrome-profile`（9232），验收结束后仅终止端口 `9242` 测试进程。

---

## 2. 三站真实故障根因、修复方案与历史副本复验

### 2.1 新华网（`xinhua_net`）

#### 根因定位
1. **历史执行 4 全量 `article_id_mismatch`（3/3 篇）**：`/getNews` 接口返回的 `contentId` 形如 `<8位日期><32位hex>_<32位hex>`，而页面 URL `/20260810/<32位hex>/c.html` 与 `<meta name="contentid">` 不含 `_<32位hex>` 后缀；原 `_native_id()` 正则带末尾 `$` 锚点，未能剥离日期前缀与二级后缀，导致 `article_ids` 集合长度为 2。

| 历史记录 | 检索 `provider_id`（保留不改） | 页面 `<meta name="contentid">` | URL ID | 修复前状态 | 历史副本 `reparse` 后 |
|---|---|---|---|---|---|
| `index_pk=20`（4,235 字） | `20260810838bcf1652b2488d9d861889fa5a6034_bdd39e8f66e44282b1cbf1f732e69901` | `20260810838bcf1652b2488d9d861889fa5a6034` | `838bcf1652b2488d9d861889fa5a6034` | `needs_review` (`article_id_mismatch`) | `accepted` (`[]`) |
| `index_pk=21`（1,308 字） | `202508019caa252a15d749af81fe3063e1f1ecd7_bdd39e8f66e44282b1cbf1f732e69901` | `202508019caa252a15d749af81fe3063e1f1ecd7` | `9caa252a15d749af81fe3063e1f1ecd7` | `needs_review` (`article_id_mismatch`) | `accepted` (`[]`) |
| `index_pk=22`（2,484 字） | `202505197162550bda8e40a8bdd0fecaa918891c_bdd39e8f66e44282b1cbf1f732e69901` | `202505197162550bda8e40a8bdd0fecaa918891c` | `7162550bda8e40a8bdd0fecaa918891c` | `needs_review` (`article_id_mismatch`) | `accepted` (`[]`) |

2. **R3 多页真机试采发现的两处边界问题**：
   - 同标签页翻页至第 2 页时仅改 `#search/0/<kw>/2/0` 哈希，SPA 不重发 `/getNews`，导致超时报 `Missing getNews response`。
   - 频道联发稿（如 `/fortune/20261130/<32hex>/c.html`）的检索 `contentId` 为 `20\d{6}<32hex>_<32hex>_[1-9]\d*`（槽位 ID），而 `original_url`、`final_url` 与 `<meta name="contentid">` 三者完全一致。

#### 最小修复与历史副本验证
- 在 `src/newscollector/index/newspapers/xinhua_net.py` 中保持 `_record()` 的 `provider_id` 生成不变；新增 `_comparable_id()` 严格归一化 `^(?:20\d{6})?([0-9a-f]{32})(?:_[0-9a-f]{32})?$`，并对精确匹配 `^20\d{6}[0-9a-f]{32}_[0-9a-f]{32}_[1-9]\d*$` 的联发槽位 ID 仅在前缀 8 位日期合法且与正文日期一致、URL 为现代 32 位十六进制文章 ID 且 `original_url` / `final_url` / `<meta name="contentid">` 三方同时存在且一致时放行（真实 ID 冲突、非法日期前缀、旧式数字 ID 混用或畸形后缀仍严格拦截）。
- `_capture()` 通过 `urlsplit(current_url).hostname == "so.news.cn"` 精确判断主机名，已位于新华检索页时先跳转 `about:blank` 再进入目标页路由，确保第 2 页起每次稳定触发 `/getNews`。
- 在隔离历史副本 `data/qa-repair/history-copy/` 连续两次执行 `reparse --source xinhua_net`：3/3 篇均幂等升级为 `accepted`（`warnings=[]`，`verify_status='accepted'`，`parser_version='1+xinhua_net'` 未改动全局版本），央视网历史 5 篇 `accepted` 零回归。

---

### 2.2 央视网（`cctv_web`）

#### 执行 3 与执行 5 逐条对账（只读 SQL 核实）
- **执行 3（3 篇任务）**：`target_id=11`（`local.cctv.com`）与 `target_id=13`（`people.cctv.com`）**2 篇 `accepted`**；`target_id=12`（`news.cctv.com`）失败于 `Sensitive URL in response`。
- **执行 5（20 篇任务，`target_id` 14–19、30–43）**：
  - **新增 3 篇 `accepted`**：`target_id=15`（`city.news.cctv.com`）、`16`（`jingji.cctv.com`）、`41`（`people.cctv.com`），累计 5 篇 `accepted`。
  - **17 篇全部失败**：`target_id=14, 17–19, 30–40, 42–43`，**17/17 均位于 `news.cctv.com`**，全部在归档前抛出 `ValueError("Sensitive URL in response")`（0 篇非文本/模板失败）。

#### 根因定位与最小修复
1. **归档误报 `Sensitive URL in response`**：`HtmlArchive.write_bytes()` 对整页 HTML 正文调用 `has_credentials()`，而 `importer.py` 的 `AUTH_PARAM` 包含 `;` 与 `cookie`，误匹配了所有 `news.cctv.com` 页面的公开内联脚本 `path=/";document.cookie = "HBB_HC=..."`。
   - **修复**：保留 `has_credentials(url)` 原有 URL 级严格校验不变；在 `src/newscollector/index/importer.py` 新增 `has_embedded_sensitive_url(text)` 并由 `src/newscollector/archive.py` 调用——仅在 `<script>...</script>` 块内对明确位于 JS 语句边界后的 `(?:window.)?document.cookie = "..."` 左侧赋值做豁免（右侧字符串值仍接受全量检测），其余全部文本继续经过与 `has_credentials()` 等价的严格检查，继续拦截 `/p;document.cookie=x`、`/p+;cookie=x`、`/p;jsessionid%20=x`、`;jsessionid=x`、`?access_token=`、`user:pass@host` 及 `data.people.com.cn` 非业务参数。
2. **2026 年新版 `news.cctv.com` 延迟注入正文（`arti_api_2026.js`）**：部分 2026 年 `news.cctv.com` 报道将 `<div id="content_area"></div>` 留空，将完整 `<p>...</p>` 正文放在同级前置内联脚本 `var contentdate = '...'` 中，原 `_clean(root)` 先删除 `<script>` 导致误判为 `['template_miss', 'video_only', 'empty']`。
   - **修复**：在 `src/newscollector/index/newspapers/cctv_web.py` 中新增 `_hydrate_contentdate(root)`：先移除 `<template>`，仅在 `#content_area` 确实为空时检查与 `#content_area` 同父级的可执行内联 `<script>`（排除 `<aside>`、`<template>`、`type="text/plain"` 及 `/*...*/`/`//` 注释内语句，不使用 `eval`），安全解码字符串并注入 `#content_area`，随后执行 `_clean(root)` 清理噪声，同时保持纯视频/空正文页面的严格拦截。

---

### 2.3 人民网（`people_cn`）

#### 根因定位
1. **默认请求头触发创宇盾 CloudWAF 硬拦截**：历史执行 1 归档的 1,232B HTML 证实，因 `WebNewsAdapter.search_request()` 未设置浏览器 `User-Agent`，`python-httpx` 请求触发 Knownsec CloudWAF 403（`rule_id=80001`）。
2. **创宇盾瞬态 `cli_ip` 403 错归为 `waiting_auth`**：补齐浏览器头并先访问 `GET http://search.people.cn/s` 获取 `__jsluid_h` 会话 Cookie 后，`POST /search-platform/front/search` 正常返回 200 JSON（`外卖骑手` 命中 7,541 条），但偶发返回 `error_403_type="cli_ip"`（“请稍后重试”）的瞬态 403；原 `detect_restriction` 将全部 403 判为终态 `waiting_auth`。
3. **`auth_diagnostics=[]` 诊断缺失**：`runner.py` 此前仅在 `source == "people_daily"` 时构造 `auth_diagnostic`，且 `cli.py:_show_auth` 硬编码人民日报文案。
4. **R2 真机试采发现的两处解析缺陷**：① 现代 `people.com.cn` 页面顶部存在空 Logo `<h1 class="cf">`，原 `title_xpath: '//h1'` 误取空标题报 `title_mismatch`；② 检索 `provider_id` 带 `10000`/`20000` 命名空间前缀，`/n2/` 地方频道 `<meta name="contentid">` 带 `L_` 前缀，导致误报 `article_id_mismatch`。

#### 最小修复与历史副本验证
- `src/newscollector/index/newspapers/web_common.py` 保持基类默认检索头 `{"Accept-Encoding": "identity"}` 不变（不改变 `chinanews`、`cctv_web`、`xinhua_net` 请求头），仅通过 `_search_headers()` 钩子由 `PeopleCnAdapter` 覆写标准 Chrome `User-Agent` 与 `Accept-Language`。
- `src/newscollector/index/newspapers/people_cn.py` 新增首次请求 `GET http://search.people.cn/s/` 会话初始化（先检测响应是否受限，若受限立即停止且不发 `POST`）、XHR 头、创宇盾硬拦截（`rule_id` / 疑似黑客攻击 / 验证码，含 HTTP 200 HTML 拦截页，最高优先级）→ `waiting_auth` 与瞬态 `cli_ip` 403 → `retry_wait`（默认 15s 冷却）分级，以及 `10000`/`20000`/`L_` 严格 ID 比对归一化（不改 `_record()` 生成的 `provider_id`，保留 6 类稿源分类）。
- `config/media_templates.yaml` 仅更新 `people_cn` 模板的 `title_xpath` 为 `'//h1[normalize-space(.)!=""]'`。
- `src/newscollector/runner.py` 与 `src/newscollector/cli.py` 为非 `people_daily` 来源补齐非空脱敏 `auth_diagnostics`（`inspect_url` 剥离所有查询参数与片段，补充 `window_id` / `page_no`，并在存在 `--cdp-url` 时透传给 `resume_commands`），同时完整保留 `people_daily` 原有认证输出与交互。
- 在隔离历史副本执行 `retry --stage index --reason waiting_auth` + `resume --source people_cn --max-pages 1 --max-articles 3` + `reparse --source people_cn`：检索命中 `reported_hits=81`，已提交 1 页（入库 9 条 `index_records` / 9 条 `query_hits`），3/3 篇实机报道全部 `accepted`（1,175 / 803 / 4,198 字）；终版代码下 `probe --source people_cn --keyword 外卖骑手 --start 2025-01-01 --end 2025-01-31` 实测返回 `status="succeeded", reported_hits=131, record_count=10`。

---

## 3. R3 统一终版 20 篇真机验收对账表

- **隔离目录**：`data/qa-repair/r3-20261216/`（计划名 `qa-three-sites-2020-2026`）
- **统一检索词与时间范围**：`外卖骑手`；`2020-01-01` 至 `2026-11-30`（`end_exclusive=2026-12-01`）
- **导出目录**：`data/qa-repair/r3-20261216/exports/qa-three-sites-2020-2026/20261216-013859/`

| 站点 (`source_id`) | 状态 | 检索总命中 (`reported_hits`) | 已提交页数 | 索引记录数 | 已抓取唯一目标 | 唯一 `accepted` 篇数 | `needs_review` 唯一目标 | `failed` / `waiting_auth` | 日期范围（均在目标区间内） | 正文字数（最小 / 中位 / 最大） | 续采验证 |
|---|---|---:|---:|---:|---:|---:|---:|---:|---|---|---|
| `cctv_web` | **PASS** | 1,650 | 5 | 41 | 24 | **24** | 0 | 0 / 0 | `2026-11-06 ~ 2026-11-30` | 147 / 1,272 / 2,849 | 3 批次（1 run + 2 resume） |
| `people_cn` | **PASS** | 7,541 | 4 | 39 | 27 | **26** | 1（`12371.people.com.cn` 模板空正文） | 0 / 0 | `2026-11-28 ~ 2026-11-30` | 268 / 1,855 / 4,341 | 2 批次（1 run + 1 resume） |
| `xinhua_net` | **PASS** | 3,958 | 8 | 75 | 34 | **31**（其中终版修复后新采 27 篇，另 4 篇为修复前抓回并经 `reparse` 通过） | 3（均为真实图集 `image_only`） | 0 / 0 | `2026-09-14 ~ 2026-11-30` | 144 / 2,169 / 5,471 | 4 次执行（IDs 6–9，CDP 9242，2 次续采） |
| `chinanews` | **免真机复测** | — | — | — | — | — | — | — | — | — | 仅离线回归保护（阶段二执行 2 已 3/3 通过） |
| **合计（3 站）** | **ALL PASS** | — | **17** | **155** | **85** | **81** | **4** | **0 / 0** | `2026-09-14 ~ 2026-11-30` | — | 全站均验证跨页与断点续采 |

### 导出与审计核对
- `manifest.json`：`carrier_filter="all"`、`unique_targets=81`、`counts.articles=82`（其中 1 篇新华网 `/fortune/` 联发稿被 2 条联发索引指向同一 `target_id`，故 Parquet 行数为 82、唯一目标数为 81；跨站/跨频道共有 76 份不同 `body_hash` 正文，按学术规范不同媒体转载不去重）、`counts.index_records=155`、`counts.query_hits=155`、`quality_counts={"accepted": 81, "needs_review": 4}`。
- 全部 82 条已通过导出链接在完成终版安全加固（B1–B4、W1/W4/W5）后已逐条重放验证：归档敏感 URL 校验全部通过（0 误报）、解析结果与原 `title` / `content_raw` / `accepted` 状态 100% 一致，日期严格落于 `2020-01-01 ~ 2026-11-30`，最终域名均属对应官方白名单域名，磁盘 `.html.gz` 原始快照 100% 存在。
- `audit --json` 中 `people_cn_provenance` 正常按六类输出：`people_cn_local`（20 索引 / 11 通过）、`external_repost`（10 / 9）、`peoples_daily_main`（7 / 6）、`people_cn_main`（1 / 0）、`unknown_source`（1 / 0）。

---

## 4. 全量离线回归测试与代码变更清单

- **全量回归命令**：`.\.venv\Scripts\python.exe -m pytest --basetemp "$env:TEMP\pytest-r3-signoff" -p no:cacheprovider -q --tb=short`
- **结果**：**`1794 passed, 1 warning in 173.02s`**（较 1,717 基线净增 77 项回归测试，0 failed；唯一 warning 为环境未安装可选依赖 `PySocks`）。
- **核心代码与模板改动**：
  - `src/newscollector/index/newspapers/xinhua_net.py`
  - `src/newscollector/index/importer.py`
  - `src/newscollector/archive.py`
  - `src/newscollector/index/newspapers/cctv_web.py`
  - `src/newscollector/index/newspapers/web_common.py`
  - `src/newscollector/index/newspapers/people_cn.py`
  - `src/newscollector/runner.py`
  - `src/newscollector/cli.py`
  - `config/media_templates.yaml`（仅 `people_cn` 模板 `title_xpath`）
- **新增 ≤10KB `synthetic` fixture**：
  - `tests/fixtures/websites/xinhua_net_search_suffixed.json`（116B）
  - `tests/fixtures/websites/cctv_web_inline_cookie.html`（92B）
  - `tests/fixtures/websites/cctv_web_2026_contentdate.html`（889B）
  - `tests/fixtures/websites/people_cn_waf_cli_ip.html`（203B）
  - `tests/fixtures/websites/people_cn_waf_rule80001.html`（199B）
  - `tests/fixtures/websites/people_cn_n2_empty_h1.html`（698B）

---

## 5. 用户正式库恢复与续跑 PowerShell 操作清单

> **前置条件**：执行正式库恢复前，请确认当前无其他 `newscollector` 采集进程正在写库，且已核实第二阶段正式库只读备份就绪（`data/repair-backups/20261216-011021/stage2.sqlite3`，`integrity_check=ok`）。

以下命令均面向第二阶段正式库（`data/websites/db/collector.sqlite3`），**切勿混用第一阶段配置或 9222 端口**。逐条执行，等待上一条完全退出后再运行下一条（更多说明见 [Windows 采集手册](web-news-windows-guide.md#63-正式导出与核对)）：

```powershell
Set-Location -LiteralPath 'C:\Users\efjuemie\Documents\ChatGPT\China News Crawler'
$py = '.\.venv\Scripts\python.exe'
$cfg = '.\config\rider_four_websites.yaml'
$plan = 'rider-four-websites-2020-2026'

# 1. 新华网：离线重解析已归档的历史 3 篇快照（修复 article_id_mismatch，不联网）
& $py -m newscollector reparse --config $cfg --plan $plan --source xinhua_net

# 2. 央视网：重置历史 18 篇因内联 Cookie 脚本误报而失败的 fetch 任务，然后续跑
& $py -m newscollector retry --config $cfg --plan $plan --source cctv_web --stage fetch --reason transient
& $py -m newscollector resume --config $cfg --plan $plan --source cctv_web

# 3. 人民网：重置历史 waiting_auth 索引窗口，然后续跑
& $py -m newscollector retry --config $cfg --plan $plan --source people_cn --stage index --reason waiting_auth
& $py -m newscollector resume --config $cfg --plan $plan --source people_cn

# 4. 新华网后续正式续跑：确认 9232 隔离浏览器已打开后执行
& $py -m newscollector browser-launch --config $cfg --port 9232 --url "https://so.news.cn/#search/0/%E5%A4%96%E5%8D%96%E9%AA%91%E6%89%8B/1/0"
& $py -m newscollector resume --config $cfg --plan $plan --source xinhua_net --cdp-url http://127.0.0.1:9232

# 5. 状态、审计与正式导出复核
& $py -m newscollector status --config $cfg --plan $plan
& $py -m newscollector audit --config $cfg --plan $plan --json
$out = "data/websites/exports/websites-$(Get-Date -Format yyyyMMdd-HHmmss-fff)"
& $py -m newscollector export --config $cfg --plan $plan --out $out
Get-Content -LiteralPath "$out/manifest.json" -Raw -Encoding UTF8 | ConvertFrom-Json
```
