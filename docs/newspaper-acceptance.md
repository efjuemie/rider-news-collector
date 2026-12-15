# 四报采集验收记录

## 离线验收

本轮在 Windows PowerShell、项目虚拟环境执行。系统临时目录拒绝 pytest 创建夹具，因此在测试进程中把 TMP 和 TEMP 指向工作区的 .pytest_cache。测试数据库、归档和导出均为临时数据。没有运行真实采集或在线探测。

| 命令 | 通过 | 失败 | 跳过 |
|---|---:|---:|---:|
| `.\.venv\Scripts\python.exe -m pytest tests/unit/test_newspaper_workercn.py tests/unit/test_newspaper_cyol.py tests/integration/test_m4_resume_and_isolation.py -q --tb=short` | 54 | 0 | 0 |
| `.\.venv\Scripts\python.exe -m pytest -q --tb=short` | 529 | 0 | 0 |

原有 525 项测试全部通过。新增 4 项离线回归，覆盖工人日报空 body 后的正文分类与模板提取、登录表单与正文共存、中青报标题边缘零宽字符，以及四报检索归档与正文快照分离。两次执行各有一条 urllib3 关于未安装可选 PySocks 依赖的警告。

详情解析出公网链接后，同一方案再次命中该稿件时会追加关键词，正文只下载一次。复用两份 RingData 归档并限制每次复核一篇时，首次执行记录为 `pending` 和 `budget_reached`，仅剩第二篇待复核。即使首篇的复核结果为 `unknown`，恢复后也会完成第二篇，按 newspaper 筛选时仅导出已确认为报纸的稿件。

| 阶段 | 离线范围 | 主要证据 |
|---|---|---|
| M1 | WAL、单实例锁、分页事务、导入、压缩归档、解码与正文质量、旧版导出 | test_schema_and_repo、test_lock、test_archive、test_downloader、test_parse_pipeline、test_m1_offline_e2e |
| M2 | Chrome 启动、CDP 认证与页面定位、异常诊断 | test_browser_launch、test_ringdata_cdp |
| M3-A | 旧库迁移、窗口容量、来源隔离、详情直存、工人日报 | test_m3_migration_and_framework、test_newspaper_workercn |
| M3-B | 光明日报、人民日报、中国青年报的翻页、版式和载体判断 | test_newspaper_gmw、test_newspaper_people_daily、test_newspaper_cyol |
| M4 单元 | 切窗顺序、容量不足、认证与漂移、失败重试、预算、下载后解析恢复、CLI 参数转发、详情错误 | tests/unit/test_m4_runner.py |
| M4 审计回归 | 同位置不同稿件、同稿链接变体、共享归档复核、跨方案详情调度、详情转公网、网站记录隔离、未关联归档、重试历史与旧版导出 | tests/unit/test_m4_cli_monitor_export.py |
| M4 集成 | 下表六类场景、CLI 配置与监控、重解析与筛选 | tests/integration/test_m4_resume_and_isolation.py |

### 第 6.2 节故障注入

| 场景 | 注入与验收结果 |
|---|---|
| 1. 分页中断 | 工人日报第一页请求中设置停止事件，提交后断点为 2。新适配器只取第二页，页、记录、命中、文章各两行。 |
| 2. 提交前中断 | 在页事务写完后、提交前分别抛出异常和执行子进程 os._exit(1)。硬退出以 .tmp/barrier.gz 证明到达屏障。重启前页、命中、记录、目标和关联均无残留。恢复后临时文件清空，页完整写入，外键和完整性检查通过。 |
| 3. 成功复用 | 完成后再次运行及恢复，同一 URL 的下载次数仍为 1。 |
| 4. 追加关键词 | 先采集“外卖骑手”，再两次追加“外卖员”。新增窗口数依次为 1 和 0，旧窗保持成功。两条命中归入同篇正文，导出同时保留两个关键词。 |
| 5. 四报隔离 | 四个任务在异步屏障会合。分别模拟人民日报详情认证过期、工人日报索引 HTTP 503。每次其余三报均有已接受正文，报纸筛选导出三家，故障保留在审计文件。 |
| 6. POST 与 GBK | 中国青年报重建适配器后从偏移 20 请求第 2 页。22 条原始结果合并同稿版式后得到 21 条独立命中、21 篇通过质量检查的文章。GBK 旧版正文保留“第１批”和嵌套引语。 |

## 导出契约

纯 RingData 方案省略 carrier 或指定 `--carrier all` 时沿用 M1 的 23 列 articles 和六项 counts。包含报刊或指定 newspaper、website、unknown 之一时启用下列格式。

人民日报数据库中的位置链接可能指向不同稿件。新写入的直存目标按来源、提供方和稿件 ID 区分。升级已有库时先执行 init，新增的 `query_hits.observed_detail_url` 保存后续每次命中的详情地址。旧命中回退到已有记录，无法仅凭位置链接还原已被覆盖的历史正文。

- `articles.parquet` 只输出非空、质量为 accepted 的正文。每个目标取最近通过的解析结果，按关联索引记录输出。matched_keywords 仅来自该方案的命中证据。报刊筛选以文章复核后的 carrier 为准。
- `index_records.parquet` 与 `query_hits.parquet` 保留方案内全部索引和命中。路径 C 的 original_url 保持空值，article_url 沿用 M3 约定回填数据库详情链接，detail_url 保留原始详情地址，final_url 记录实际响应地址。
- `window_audit.csv` 保留父窗、子窗、游标和状态。统计完成率时不要把 split 父窗作为未完成任务。未知报告量在终端显示为短横线。
- `media_coverage.csv` 每个来源三行。windows 和三类载体的来源总数在每行重复，不可相加。indexed_records 按索引载体统计，accepted_articles 按正文载体统计。缺少载体的窗口故障归入 unknown。
- `crawl_failures.csv` 记录当前未解决的异常任务，`domain_metrics.csv` 记录域名下载情况。所有审计 CSV 均为 UTF-8-SIG，正文筛选不影响审计范围。
- `manifest.json` 中 counts 为实际输出行数，carrier_filter 标明正文范围。window_status、quality_counts 和 source_summary 保留全方案统计。字段释义见导出目录的 `data_dictionary.md`。

正文列顺序如下。

```text
article_id, title, subtitle, intro_title, content_raw, paragraphs,
publication_date_index, publication_date_page, publisher_raw, original_source,
source_id, carrier, author, section, edition, article_url, detail_url, final_url,
provider_id, matched_keywords, crawl_time, parser_name, parser_version,
quality_status, relevance_status, raw_html_path
```

## 真机小样本与断点续跑复测结果（2026-12-15 独立隔离目录验证，未启动正式全量采集）

在独立隔离临时目录（不写入正式库 `data/db/collector.sqlite3`）执行：关键词 `外卖骑手`，窗口 `2026-12-01` 至 `2026-12-14`；先运行 `run --max-pages 1 --max-articles 2`，核验检查点与状态后再运行 `resume --max-pages 1 --max-articles 2`，最后执行 `export --carrier newspaper`。四家报刊并发执行全程未启用 CDP（纯 HTTP + 光明日报无头 Chrome），未记录任何 Cookie 或凭据。

| 来源 | 只读 `probe`（2026-11） | 第 1 轮 `run`（页 / 索引 / 正文） | 第 2 轮 `resume`（增量页 / 累计索引 / 累计正文） | 载体与原文抽查 | 失败 / 孤立快照 |
|---|---|---|---|---|---|
| `workercn_grrb` | `succeeded`（10/10） | 1 页 / 15 条（共 25）/ 2 篇 `accepted` | +1 页（断点第 2 页）/ 25 条 / **4 篇 `accepted`** | 全部 `newspaper`，`template` 提取；含引题、作者、版次（`01版`/`05版`）、980–1040 字、0 乱码、gzip 存在 | 0 失败 / 0 孤立 |
| `people_daily` | `succeeded`（12/12） | 1 页 / 7 条 / 2 篇 `accepted` | +0 页（0 重复）/ 7 条 / **4 篇 `accepted`** | 全部 `newspaper`，路径 C `template` 提取；含副标题、作者、版次（`07版`/`11版`）、版名（人文/特别报道）、1210–4644 字、0 乱码、gzip 存在 | 0 失败 / 0 孤立 |
| `cyol_zgqnb` | `succeeded`（原始 16 → 去重 8） | 1 页 / 9 条 / 2 篇 `accepted` | +0 页（0 重复）/ 9 条 / **4 篇 `accepted`** | 全部 `newspaper`，`template` 提取；PC/Pad 去重生效，标题无零宽字符，含引题、作者、版次（`01版`/`03版`）、2394 字、0 乱码、gzip 存在 | 0 失败 / 0 孤立 |
| `gmw_gmrb` | `succeeded`（272 条 / 28 页） | 1 页 / 7 条 / 2 篇 `accepted` | +0 页（0 重复）/ 7 条 / **4 篇 `accepted`** | 全部 `newspaper`，`template` 提取；新版 `<h1></h1><p>` 偏移解析准确，含副标题、作者、版次（`04版`/`07版`）、1268–1868 字、0 乱码、gzip 存在 | 0 失败 / 0 孤立 |

- [x] 四报只读 `probe` 全部返回规范脱敏诊断（≤50 行 JSON），不写库不写归档。
- [x] 四报限额 `run --max-pages 1 --max-articles 2` 与 `resume --max-pages 1 --max-articles 2` 实测通过，合计 16 篇 `accepted` 报纸正文（每报 4 篇），0 失败，0 重复翻页，0 孤立归档（`orphan_archives: []`）。
- [x] 导出目录齐全（`articles.parquet`、`index_records.parquet`、`query_hits.parquet`、`media_coverage.csv`、`window_audit.csv`、`crawl_failures.csv`、`domain_metrics.csv`、`manifest.json`、`data_dictionary.md`），`articles.parquet` 精确符合 26 列契约且所有样本 `has_replacement_char=false`、`raw_html_exists=true`。
- [ ] **历史人民日报认证提醒（正式 7 年全量采集前由用户确认）**：人民日报数据库对近数日文章可直接 HTTP 获取全文，对更早历史年份（2020–2026-11）在未登录状态下会返回 `noaccess()` 并自动标记 `waiting_auth`（不会阻塞其余三报）；正式全量采集前如需历史全文，先运行 `python -m newscollector browser-launch --url https://data.people.com.cn/rmrb/` 登录并通过 `--cdp-url http://127.0.0.1:9222` 复用登录态。


