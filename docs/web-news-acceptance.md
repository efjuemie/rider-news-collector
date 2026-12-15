# 四家官方新闻网站离线验收报告

分支 `feature/official-news-sites`，W3 开始时 HEAD 为 `155d979791f534e1197d433c8ee22615cdf0ed95`。W3 以工作区差异交付，未暂存、未提交。验收对象为采集与导出程序。真实检索可用性、年度覆盖和正式采集结果仍待用户验证。

## 2026-12-16 验收结果

| 运行范围 | 结果 |
|---|---|
| 指定四文件（W3、O3 导出、M4 CLI 导出、M4 续跑隔离） | 52 passed，15.02 秒 |
| 全量 `pytest -q --tb=short`，含原 1,268 项基线所在测试集 | 1,717 passed，327.93 秒，无失败或跳过 |
| 额外重复测试，两种中断各 10 次 | 20 passed |

每轮均有一条相同的环境警告，`urllib3` 提示缺少可选 SOCKS 依赖 PySocks。未改动依赖。W3 仅改动 `src/newscollector/export.py` 和本报告所链接的人民网覆盖说明，新增本报告、Windows 手册和 `tests/integration/test_w3_websites_e2e_export.py`。

## 里程碑与证据

| 阶段 | 已交付内容 | 核验范围 |
|---|---|---|
| W0 · `320fbce` | 独立配置、词表、启动路径与浏览器参数 | 临时根目录验证路径、旧默认行为与隔离配置。W3 未访问或重新校验第一阶段正式库及历史备份 |
| W1 · `e328f20` | [探测记录](web-news-discovery.md)、网站公共逻辑、人民网、稿源审计 | 日期过滤、身份与来源、跨词去重、按年统计、共享快照隔离 |
| W2-1 · `c378d3c` | 新华网检索、CDP 响应匹配及正文模板 | 合成响应和模拟 CDP。开发期两次 403 后停止，未确认线上成功检索、实际排序或容量 |
| W2-2 · `8a1c1c6` | 中新网表单检索、历史编码和分页正文 | 日期区间、续页身份、正文合并与归档重放 |
| W2-3 · `155d979` | 央视网时间扫描、文字稿与节目实录 | 跳过过新页、乱序、截断、媒体排除 |
| W3 · 工作区 | 清单计数、四站集成与导出、验收及用户手册 | SQLite、gzip、CLI 和 Parquet 使用真实实现，HTTPX 使用 `MockTransport`。未启动真实浏览器，未发起线上请求 |

## 离线测试矩阵

下表中文件名相对 `tests/unit/`，以 `integration/` 开头的相对 `tests/`。为便于逐项定位，四站测试组指以下四个文件。

- `test_website_people_cn.py`
- `test_website_xinhua_net.py`
- `test_website_chinanews.py`
- `test_website_cctv_web.py`

| 编号 | 判定 | 对应测试文件与检查点 |
|---|---|---|
| T01 | 通过 | `test_w0_config_and_browser_launch.py`、`integration/test_w3_websites_e2e_export.py`，核对 84 个站词组合、日期、独立路径、旧四报建计划 |
| T02 | 通过 | `test_w0_config_and_browser_launch.py`、`test_browser_launch.py`、`test_website_xinhua_net.py`，模拟启动、端口及 profile 拒绝条件 |
| T03 | 通过 | 四站测试组，成功、明确零命中、空壳、限流和验证提示 |
| T04 | 通过 | 四站测试组、`integration/test_m4_resume_and_isolation.py`、`integration/test_w3_websites_e2e_export.py`，重复页、提交前回滚和恢复 |
| T05 | 通过 | `test_planner.py`、四站测试组，日期二分、倒序越界、乱序与容量截断 |
| T06 | 通过 | 四站测试组、`test_w1_audit.py`，新旧模板、标点、来源、摘要和非文字媒体 |
| T07 | 通过 | `test_website_people_cn.py`、`test_w1_audit.py`、`test_w1_audit_edges.py`、`integration/test_w3_websites_e2e_export.py`，六类来源、年份与旧计划隔离 |
| T08 | 通过 | 四站测试组、`test_w1_audit.py`、`test_w1_audit_edges.py`，主机边界、错稿、日期与数字、重定向和失败快照 |
| T09 | 通过 | 四站测试组、`integration/test_w3_websites_e2e_export.py`，两词保留十次命中、只下载五个目标，人民网两条不同 URL 同文保留 |
| T10 | 通过 | `integration/test_w3_websites_e2e_export.py`、`integration/test_o3_concurrency_interrupt_and_migration.py`、`integration/test_m4_resume_and_isolation.py`，协作中断、存储失败、临时文件及完整性 |
| T11 | 通过 | `integration/test_w3_websites_e2e_export.py`、`test_o3_monitor_cli_export.py`、`test_m4_cli_monitor_export.py`、`test_m1_offline_e2e.py`、`integration/test_m4_resume_and_isolation.py`，默认载体、列类型与顺序、审计文件、兼容字段 |
| T12 | 通过 | `integration/test_w3_websites_e2e_export.py` 解析手册命令并检查注册表。全量回归含 `test_newspaper_workercn.py`、`test_newspaper_people_daily.py`、`test_newspaper_cyol.py`、`test_newspaper_gmw.py`、`test_people_daily_auth_intervention.py`、`test_o2_concurrency_and_people_daily.py` |

## 验证方法与边界

- **隔离**　使用现有虚拟环境，在 `$env:TEMP` 内复制源码、配置、脚本、测试和文档，另设唯一的 pytest `--basetemp`。不复制业务目录。测试中的数据库和归档只落在临时目录。第一阶段数据库、旧 Chrome、9222、四报适配器和现有测试文件未改动。`config/default.yaml`、`config/keywords.yaml` 保留运行前已有的本地改动。
- **身份与正文**　核对官方主机边界、规范化标题及数字、日期、稿件身份和正文完整性，保留原始段落与引语。错稿及证据冲突进入复核，摘要、纯视频、音频、图集和专题不能充当正文。完整文字实录仍须通过正文核验。没有自动绕过访问限制的步骤。
- **RingData**　网站专属模板限定来源。同一快照上，网站通用解析器版本带站点后缀，RingData 使用原版本。`test_w1_audit_edges.py` 验证重解析后两类结果共存。
- **覆盖**　人民网和中新网支持日期范围，新华网和央视网按时间扫描并本地过滤。不能据截断推定完整覆盖；容量不足保留 `partial_capacity` 和可达边界。没有用固定的旧站上限推算四站覆盖。
- **恢复**　四站检索同时到达同步点，在正文请求中设置 `stop_event`，模拟 Ctrl+C 的停止路径，未发送实体键盘事件。另在正文归档写入时注入 `ENOSPC`，确认停止并由 `recover_storage()` 清理 `.tmp/*.gz`。中断、恢复和续跑后核对 `integrity_check=ok`、`foreign_key_check` 为空，续跑不重抓已提交页。
- **导出**　84 窗口用正式配置建计划。另用四站各两词的合成计划验证完整采集链路，为容纳 12 月样本将测试窗口延至 2027-01-01（不含）。五个 accepted 目标全数导出，保持 26 列、四份带 BOM 的 CSV、数据字典与原清单字段。`counts.articles` 统计导出行，顶层 `unique_targets` 统计筛选后唯一目标。两套查询均为每个目标选出一篇正文并按 `article_id` 排序，因此可跨写入批次按 ID 变化计数。另测两条已核验索引对应同一目标时为 2 行、1 个目标，筛选无匹配载体时为 0 行、0 个目标。

## 用户验收

依照 [Windows 操作手册](web-news-windows-guide.md) 先核对路径、初始化和一次性建计划，再由用户执行单站小样本，复核原文后逐站正式续跑。新华网须在独立的 9232 会话确认页面正常。完成后按[人民网覆盖记录](people-cn-pd-coverage.md)填入真实年度数据。离线通过不能替代用户对旧库取舍的判断。
