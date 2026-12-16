# 四家新闻网站采集手册（Windows 10/11 PowerShell）

以下联网步骤由用户本人执行。使用项目已有的虚拟环境，在同一个 PowerShell 窗口中逐段运行。若命令报错，先停下排查。每次打开新终端先执行准备段。

```powershell
Set-Location -LiteralPath 'C:\Users\efjuemie\Documents\ChatGPT\China News Crawler'
$py = '.\.venv\Scripts\python.exe'
$cfg = '.\config\rider_four_websites.yaml'
$plan = 'rider-four-websites-2020-2026'
```

所有命令都要带第二阶段配置。核对启动输出中的绝对路径，数据库应以 `data\websites\db\collector.sqlite3` 结尾，归档、日志、诊断和导出都在 `data\websites\` 下。Chrome 仅使用 `.local\websites-chrome-profile` 和本机端口 `9232`。若看到第一阶段的 `data/db/collector.sqlite3`、`.local/chrome-profile` 或 `9222`，立即停止。不要操作旧库、旧浏览器或旧计划。

## 1. 初始化独立存储

首次运行，或在磁盘故障解除且采集进程退出后恢复临时文件。

```powershell
.\.venv\Scripts\python.exe -m newscollector init --config .\config\rider_four_websites.yaml
```

## 2. 首次创建计划

```powershell
.\.venv\Scripts\python.exe -m newscollector plan create --config .\config\rider_four_websites.yaml --name rider-four-websites-2020-2026
```

预期初始 84 个窗口（4 站 × 21 词），北京时间 2020-01-01 至 2026-11-30，含首尾。后续日期二分可能增加窗口。已有同名计划直接续跑。

## 3. 人民网小样本试采

如需先检查检索入口，可选择执行这一条只读探测。它不推进计划。

```powershell
& $py -m newscollector probe --config $cfg --source people_cn --keyword 外卖骑手 --start 2025-01-01 --end 2025-01-31
```

试采会写入第二阶段计划。每次最多处理一页、三篇，实际通过数可能更少。检查路径、状态、稿头日期、来源和正文段落，可用第 6 步导出抽查。

```powershell
& $py -m newscollector resume --config $cfg --plan $plan --source people_cn --max-pages 1 --max-articles 3
& $py -m newscollector status --config $cfg --plan $plan
```

可选，逐站试采中新网和央视网。

```powershell
& $py -m newscollector resume --config $cfg --plan $plan --source chinanews --max-pages 1 --max-articles 3
& $py -m newscollector resume --config $cfg --plan $plan --source cctv_web --max-pages 1 --max-articles 3
& $py -m newscollector status --config $cfg --plan $plan
```

## 4. 确认试采后正式续跑

### HTTPX 直连三站

优先人民网。逐条执行，等上一条退出后再开始下一条。同一数据库只运行一个采集进程。需要中断时按一次 Ctrl+C，等待退出后重复对应的 `resume` 命令，已提交页保留。

```powershell
& $py -m newscollector resume --config $cfg --plan $plan --source people_cn
& $py -m newscollector resume --config $cfg --plan $plan --source chinanews
& $py -m newscollector resume --config $cfg --plan $plan --source cctv_web
```

### 新华网单独使用可见 Chrome 和 CDP

1. 启动隔离浏览器。

```powershell
.\.venv\Scripts\python.exe -m newscollector browser-launch --config .\config\rider_four_websites.yaml --port 9232 --url "https://so.news.cn/#search/0/%E5%A4%96%E5%8D%96%E9%AA%91%E6%89%8B/1/0"
```

2. 在新窗口确认 `.local\websites-chrome-profile`、端口 `9232`，并看到正常检索结果。保持该窗口打开。若出现空壳、验证码或访问限制，暂停该站。
3. 在 PowerShell 连接同一会话续跑。重开终端后若浏览器已退出，从本节第 1 条重新开始。

```powershell
.\.venv\Scripts\python.exe -m newscollector resume --config .\config\rider_four_websites.yaml --plan rider-four-websites-2020-2026 --source xinhua_net --cdp-url http://127.0.0.1:9232
```

## 5. 进度与年度稿源审计

采集退出后查看各站窗口、失败、待重试和通过数。按[人民网覆盖记录](people-cn-pd-coverage.md)复核 `people_cn_provenance.rows`，再决定是否停用旧人民日报库。

```powershell
& $py -m newscollector status --config $cfg --plan $plan
.\.venv\Scripts\python.exe -m newscollector audit --config .\config\rider_four_websites.yaml --plan rider-four-websites-2020-2026 --json
```

## 6. 按需恢复并导出

以下是针对第二阶段三站常见故障与本次修复后历史任务恢复的独立命令。执行前确认没有其他采集进程在写库；`reparse` 仅重解析本地归档快照，无需联网。

### 6.1 本次三站故障修复后的历史任务恢复清单

1. **新华网（`xinhua_net`）**：离线重解析已归档的历史快照（修复 `article_id_mismatch`，无需重新下载）：

```powershell
& $py -m newscollector reparse --config $cfg --plan $plan --source xinhua_net
```

2. **央视网（`cctv_web`）**：重置此前因内联 Cookie 脚本误报 `Sensitive URL in response` 而失败的 `fetch` 任务，然后续跑：

```powershell
& $py -m newscollector retry --config $cfg --plan $plan --source cctv_web --stage fetch --reason transient
& $py -m newscollector resume --config $cfg --plan $plan --source cctv_web
```

3. **人民网（`people_cn`）**：重置此前因默认请求头触发创宇盾 403 而置为 `waiting_auth` 的索引窗口，然后续跑：

```powershell
& $py -m newscollector retry --config $cfg --plan $plan --source people_cn --stage index --reason waiting_auth
& $py -m newscollector resume --config $cfg --plan $plan --source people_cn
```

4. **新华网（`xinhua_net`）后续正式续跑**：确认端口 `9232`（`.local\websites-chrome-profile`）隔离 Chrome 正在运行后，再按第 4 节命令执行 `resume --source xinhua_net --cdp-url http://127.0.0.1:9232`。

5. **中国新闻网（`chinanews`）专项恢复（第 6 次正式执行历史异常）**：等待其他采集进程退出后，按顺序离线重解析历史 374 份归档、重置 18 个异常检索窗口并续跑（保留已完成 3 窗与已提交 44 页，不重建计划）：

```powershell
& $py -m newscollector reparse --config $cfg --plan $plan --source chinanews
& $py -m newscollector retry --config $cfg --plan $plan --stage index --source chinanews --reason needs_review
& $py -m newscollector resume --config $cfg --plan $plan --source chinanews
& $py -m newscollector status --config $cfg --plan $plan
& $py -m newscollector audit --config $cfg --plan $plan --json
```

### 6.2 通用按需恢复示例

```powershell
& $py -m newscollector retry --config $cfg --plan $plan --source people_cn --stage index --reason transient
& $py -m newscollector retry --config $cfg --plan $plan --source people_cn --stage fetch --reason transient
& $py -m newscollector reparse --config $cfg --plan $plan --source people_cn
```

### 6.3 正式导出与核对

正式导出使用新目录。保留配置 `export.default_carrier=all`，省略 `--carrier`，所有通过核验的网站正文都会纳入。核对 `manifest.json` 中 `carrier_filter` 为 `all`，`counts.articles` 为 Parquet 行数，`unique_targets` 为其中唯一目标数。一个目标关联多个已核验索引时，行数可以更大。审计 CSV 保留全部载体。

```powershell
$out = "data/websites/exports/websites-$(Get-Date -Format yyyyMMdd-HHmmss-fff)"
& $py -m newscollector export --config $cfg --plan $plan --out $out
Get-Content -LiteralPath "$out/manifest.json" -Raw -Encoding UTF8 | ConvertFrom-Json
```

## 故障排查

- **HTTP 403/429、创宇盾 CloudWAF、验证码或访问限制**　人民网偶发创宇盾 `cli_ip` 瞬态 403（“请稍后重试”）会自动进入 `retry_wait`（默认 15 秒冷却）并在续跑时恢复；若遇到硬拦截（如 `rule_id=80001`）或验证码，程序会停在 `waiting_auth` 并输出非空脱敏 `auth_diagnostics` 及恢复命令，此时暂停受限站，切勿绕过验证。新华网若出现 403 或空壳，需先人工确认 9232 可见会话正常。
- **`partial_capacity`**　检索可达范围不足。检查 `window_audit.csv` 的日期边界和 `error_msg`，记录最早可达日期。不能把截断窗口计为成功或零命中。
- **`needs_review`**　对照 `crawl_failures.csv`、原始快照、标题数字、稿头日期与最终链接。摘要、视频简介和图注不能充当正文。
- **9232 被占用或 profile 不符**　停止连接，核对是否为本项目的隔离窗口。保留 9222 和第一阶段会话，不强制结束其他 Chrome 进程。
- **磁盘不足**　等待进程退出，恢复可用空间，执行第 1 步再续跑。不要删除数据库、WAL 或归档。
