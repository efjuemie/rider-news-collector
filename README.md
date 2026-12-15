# rider-news-collector

在 Windows 10/11 的 PowerShell 中，从仓库根目录开始。四报方案覆盖 2020-01-01 至 2026-11-30（含首尾），每家报纸为 `config/keywords.yaml` 的 5 个 primary 词各建一个完整时间窗。窗口按时间倒序处理，超过容量时优先处理较新的半窗。无法继续切分的窗口标为 `partial_capacity`，请在审计中核对。

## 安装与离线验证

使用 Python 3.11 或以上版本。下列命令直接调用虚拟环境，无需更改 PowerShell 执行策略。安装依赖和浏览器需要联网，pytest 使用离线样本。

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-lock.txt
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
.\.venv\Scripts\python.exe -m playwright install chromium
.\.venv\Scripts\python.exe -m pytest tests/integration/test_m4_resume_and_isolation.py -q --tb=short
.\.venv\Scripts\python.exe -m pytest -q --tb=short
```

默认 SQLite 文件为 `data/db/collector.sqlite3`。四报检索响应单独归档到 `data/html/index`，正文快照仍保存在 `data/html` 下的两位散列目录。单个数据库只允许一个写入进程。采集中可在第二个 PowerShell 窗口执行 status 和 audit。

## 并发、重试与进度

每页索引、命中、目标和游标在同一事务提交，随后本报消费已发现的任务。普通单篇失败会记录在案，认证墙只暂停受影响的端点。分页异常保留窗口供复核，存储故障停止新领取。光明日报扫描到单轮上限会保存原始页游标继续扫描。人民日报串行访问数据库详情，传入 CDP 地址后默认复用可见标签页，拦截页不归档。标题、日期、版次、稳定 ID 或报刊身份冲突的页面留作复核。

默认值见 `config/default.yaml`。公开原文共用下载器，每报的下载 worker 上限沿用 `fetch.per_host_concurrency`。默认全局 28、每域 3、同域请求启动间隔至少 0.5 秒。每次领取一条，先预留预算；解析与归档在线程中处理，SQLite 写入由主事件循环完成。

| 配置 | 默认值 | 用途 |
|---|---|---|
| `scheduler.detail_workers_per_source` | `1` | 数据库详情并发，可填正整数或按来源映射，缺省来源为 1 |
| `fetch.max_attempts` | `2` | 单次下载的短尝试上限 |
| `retry.auto_enabled` | `true` | 自动领取到期任务，关闭后需人工核查和重置 |
| `retry.backoff_seconds` | `[15, 60, 180]` | 跨轮退避秒数，超过序列长度沿用末值，服务端 Retry-After 优先 |
| `retry.jitter_ratio` | `0.2` | 本地退避时间上下浮动 20% |
| `retry.max_auto_retries` | `3` | 调度层额外补采次数，认证暂停不消耗次数 |
| `retry.max_idle_wait_seconds` | `120` | 最近到期时间超过此值时结束本轮并提示续跑 |

run/resume 的 `status`、`selected_status` 和 `stop_reason` 描述本次所选来源，`plan_status` 汇总全计划。例如工人日报完成时可返回 succeeded，仍有人民日报待登录时计划显示 waiting_auth。status/audit 的 `status` 为计划状态，`selected_sources` 和 `selected_status` 对应最近结束的执行，旧记录可能缺少该字段值。各报按阶段累计任务数，running、pending、retry_wait、failed、unavailable 独立显示，blocked 汇总需浏览器和付费墙。任务成功数包含索引等阶段。

`next_retry_at` 为最早的已知 UTC 到期时间，无时间显示 null。`accepted` 按来源和已核验目标去重，`articles_per_minute` 统计过去 60 秒更新的这些有效正文，包含成功重解析，空窗为 0.0。`quality_counts` 按有效解析行统计，排除待认证、不可用快照及同目标已有有效 accepted 正文时的历史失败行。多版 accepted 仍按解析版本计数。四报 `articles.parquet` 固定 26 列，按有效目标与索引的关联输出，多个索引关联同一目标时行数可能大于去重数。详见[稳定性验收报告](docs/collection-stability-acceptance.md)。

## 本轮离线核查

全量离线测试 1,040 项通过。副本导出的 `articles.parquet` 共 4,840 行、26 列。

临时副本清理了 1,087 条人民日报验证码空文章，保留快照与尝试记录。中青报“外卖师傅”原归档中的计数横幅和空提示各占一个表格行，已在副本确认零结果。正式库尚未执行恢复。

原 30 条未接受样本中，工人日报 17 条邻篇和光明日报 1 条链错仍拦截，工人日报 7 条不存在提示转为 unavailable，2 条纯图海报保留元数据和 `images_json`，以 `image_only` 待复核。3 条短图说或制图仍低于 80 字。副本另有 4 条标题不符、1 条短稿。详见[逐条核查](docs/collection-stability-acceptance.md#历史样本核查)。标题规范化仅用于比对，原文、标点和段落保持不变。

## 升级与真机操作（仅由用户本人执行）

以下命令在仓库根目录的 Windows PowerShell 执行。命令按用途分段，先核对小样本，再决定是否启动正式采集。使用默认路径，已有正式计划无需再次创建。若改过存储路径，备份时替换数据库路径，相关命令统一传同一个 `--config`。

### 停采、备份与升级

在 Windows VS Code 项目根目录打开 PowerShell。先按一次 Ctrl+C，等待旧进程退出。下面使用 SQLite 在线备份接口读取包含已提交 WAL 的一致快照，校验成功才执行初始化。备份只包含数据库，原始归档仍需保留在 `data/html`。首次安装没有数据库时直接执行 init。

```powershell
$py = ".\.venv\Scripts\python.exe"
$db = "data/db/collector.sqlite3"
if (Test-Path -LiteralPath $db -PathType Leaf) {
    $backup = "$db.$(Get-Date -Format yyyyMMdd-HHmmss-fff).bak"
    & $py -c "import sqlite3,sys; from pathlib import Path; src=sqlite3.connect(Path(sys.argv[1]).resolve().as_uri()+'?mode=ro',uri=True); dst=sqlite3.connect(sys.argv[2]); src.backup(dst); ok=dst.execute('PRAGMA integrity_check').fetchall()==[('ok',)] and not dst.execute('PRAGMA foreign_key_check').fetchall(); dst.close(); src.close(); sys.exit(0 if ok else 1)" $db $backup
    if ($LASTEXITCODE -ne 0) { throw "备份或校验失败，请停止升级" }
    Write-Output $backup
}
# 已按开发模式安装的环境会直接使用工作区新版源码，无新增依赖
& $py -m pytest -q --tb=short
if ($LASTEXITCODE -ne 0) { throw "离线测试失败，请停止升级" }
& $py -m newscollector init
if ($LASTEXITCODE -ne 0) { throw "初始化失败，请检查数据库和磁盘" }
```

init 幂等补列、规范化重试时间、恢复中断任务并清理临时归档。它保留原计划、成功页、正文与已发布的 gzip，发现孤立归档只报告路径。

### 人民日报独立登录

```powershell
$py = ".\.venv\Scripts\python.exe"
& $py -m newscollector browser-launch --url https://data.people.com.cn/rmrb/
```

在独立窗口手动登录并保持打开，后续命令可在另一个终端执行。尤其在访问第 20 页以后的历史记录时，需用有权限的账号复核。CDP 连通仅表明浏览器可用，实际权限以受限页响应和审计结果为准。`--cdp-url` 只传给 people_daily，光明日报默认独立无头运行。probe 不读取 CDP 登录态。不要在命令、配置或报告中粘贴 Cookie 或令牌。

### 四报历史小样本

每个时间段先对四报各做一次单页 probe，再用独立配置目录、数据库和归档限量采集。脚本只复制配置，按日期改写副本中的检索区间。每次运行使用新的样本目录。每报最多 1 个逻辑检索页、5 个正文任务，容量判断也占页预算，光明日报的逻辑页可能涉及多次原始翻页。零命中或仅完成容量判断时可能没有正文。若连续两次定位失败，请停止并检查诊断。站点行为见仓库中的 `docs/newspaper-discovery.md`。

```powershell
$py = ".\.venv\Scripts\python.exe"
$batch = Get-Date -Format yyyyMMdd-HHmmss-fff
$papers = @("workercn_grrb", "people_daily", "cyol_zgqnb", "gmw_gmrb")
foreach ($month in @("2020-01", "2023-01", "2026-11")) {
    $start = "$month-01"
    $end = "$month-07"
    $sample = "rider-sample-$month-$batch"
    $root = "data/samples/$sample"
    $cfg = "$root/config/rider_four_newspapers.yaml"
    & $py -c "import sys,shutil,yaml; from pathlib import Path; p=Path(sys.argv[1]); shutil.copytree('config',p.parent); d=yaml.safe_load(p.read_text(encoding='utf-8')); d['search'].update(start_date=sys.argv[2],end_date=sys.argv[3]); p.write_text(yaml.safe_dump(d,allow_unicode=True),encoding='utf-8')" $cfg $start $end
    if ($LASTEXITCODE -ne 0) { throw "样本配置生成失败" }
    foreach ($paper in $papers) {
        & $py -m newscollector probe --config $cfg --source $paper --keyword 外卖骑手 --start $start --end $end
        if ($LASTEXITCODE -ne 0) { Write-Warning "$paper 探测未通过，请核对诊断和权限" }
    }
    & $py -m newscollector plan create --config $cfg --name $sample
    if ($LASTEXITCODE -ne 0) { throw "样本计划创建失败" }
    & $py -m newscollector run --config $cfg --plan $sample --max-pages 1 --max-articles 5 --cdp-url http://127.0.0.1:9222
    if ($LASTEXITCODE -ne 0) { throw "样本执行异常" }
    & $py -m newscollector status --config $cfg --plan $sample
    & $py -m newscollector audit --config $cfg --plan $sample --json
    & $py -m newscollector export --config $cfg --plan $sample --carrier newspaper --out "$root/out"
}
```

人工对照原页核查标题、日期、版次、报刊归属、段落、中文标点和嵌套引语。检查 `waiting_auth`、`needs_review`、最近重试时间和覆盖率。历史页面、登录状态、限流与真实覆盖率需用户记录。

### 正式计划续跑

已存在的计划直接执行以下命令。省略 `--source` 选择计划内全部来源，可重复指定该参数选择子集。未使用登录态时可去掉 CDP 选项和地址。

```powershell
$py = ".\.venv\Scripts\python.exe"
$plan = "rider-four-newspapers-2020-2026"
& $py -m newscollector resume --plan $plan --cdp-url http://127.0.0.1:9222
```

仅全新数据库且确认尚无该计划时，先执行一次 `& $py -m newscollector plan create --config config/rider_four_newspapers.yaml`，再执行上述 resume。按一次 Ctrl+C 后等待在途任务提交；异常中断时，下次 resume 会恢复 running 任务并清理临时文件。已提交页不重抓，未提交的下载可能重发。`orphan_archives` 也可能包含旧检索响应，请自行核查。

### 正式采集异常恢复顺序

先按一次 Ctrl+C，等待正式采集进程退出。以下命令沿用现有计划。只在停采后执行 `reparse` 和 `retry`，每条 `resume` 结束后再启动下一条。`auth-check` 和 `resume` 会访问站点，`reparse`、`retry` 和 `audit` 均可离线执行。

1. **人民日报**。HTTP 200 的“校验验证码”页会在归档前暂停该报详情请求。离线重解析可识别历史验证码快照，保留原始证据，将没有已验收正文的相关任务转为 `waiting_auth`。同一条记录可能同时在详情和解析阶段计数，请按阶段核对。已有真实正文的快照可通过备用正文容器恢复，须核对标题、日期、版次、稳定 ID 和本报归属。空正文、摘要或错稿仍需复核。

```powershell
$py = ".\.venv\Scripts\python.exe"
$plan = "rider-four-newspapers-2020-2026"
foreach ($source in "people_daily","workercn_grrb") {
    & $py -m newscollector reparse --plan $plan --source $source
    if ($LASTEXITCODE -ne 0) { throw "$source 重解析失败" }
}
& $py -m newscollector audit --plan $plan --json
```

传入 `--cdp-url` 时，人民日报默认在独立 Chrome 的已有上下文中复用一个可见采集标签页。验证码、登录失效或拒绝访问时会保留该页并尝试置前，CDP 连接失败则先检查端口。其他三报继续运行。标准输出保留 JSON，中文提示写入标准错误。详见[人工验证、单页复核与公开电子报评估](docs/people-daily-auth-and-epaper-assessment.md)。

待采集进程退出并手动完成验证后，执行一次只读复核。只检查一个代表性详情或检索页，不归档、不推进断点。仍受限或无法确认页面时退出码为 1，不要循环重试。

```powershell
& $py -m newscollector auth-check --plan $plan --source people_daily --cdp-url http://127.0.0.1:9222 --json
```

仅当返回 `accessible` 时执行以下命令。也可在上一步加 `--reset-on-ok`，成功后跳过两条 retry，直接 resume。

```powershell
& $py -m newscollector retry --plan $plan --stage detail --source people_daily --reason waiting_auth
& $py -m newscollector retry --plan $plan --stage index --source people_daily --reason waiting_auth
& $py -m newscollector resume --plan $plan --source people_daily --cdp-url http://127.0.0.1:9222
```

2. **光明日报“送餐员”第 6 页**。保留前 5 页和原始断点。`2003-05-30- 00:00:00` 按 2003 年 5 月 30 日判断范围，9 条均在窗口外时正常结束。入库记录保留原始日期，无法解析的记录单独标为 `needs_review`，可在 `attempts` 查看 `InvalidDate`。

3. **中国青年报“外卖师傅”第 1 页**。检索页显示 0 项、范围 0-0 和“没有找到相应的记录”时确认空结果。空白、验证、提示缺失或计数矛盾的页面仍需复核。

以下两组命令按来源、阶段和原因重置，不能限定关键词。先检查同报是否还有其他待复核索引窗口，避免一并重置。`resume` 也会执行该报其他可领取任务。

```powershell
& $py -m newscollector retry --plan $plan --stage index --source gmw_gmrb --reason needs_review
& $py -m newscollector resume --plan $plan --source gmw_gmrb

& $py -m newscollector retry --plan $plan --stage index --source cyol_zgqnb --reason needs_review
& $py -m newscollector resume --plan $plan --source cyol_zgqnb
& $py -m newscollector audit --plan $plan --json
```

4. **工人日报**。离线重解析已区分不存在提示和海报。对已确认的错稿、短稿及纯图稿不做批量重试。继续采集尚未完成的任务时执行以下命令。

```powershell
& $py -m newscollector resume --plan $plan --source workercn_grrb
& $py -m newscollector audit --plan $plan --json
```

核对索引窗口和各来源的 accepted 计数。人民日报仍待认证时也可导出已有合格正文，须同时保留审计结果，注明缺口。

### 只读监控、离线重解析与导出

采集中可在第二个终端读取 WAL 快照。

```powershell
$py = ".\.venv\Scripts\python.exe"
$plan = "rider-four-newspapers-2020-2026"
& $py -m newscollector status --plan $plan
& $py -m newscollector audit --plan $plan --json
```

停采后导出。若尚未执行本次离线重解析，先按上文处理两报，再核对审计。

```powershell
$py = ".\.venv\Scripts\python.exe"
$plan = "rider-four-newspapers-2020-2026"
& $py -m newscollector audit --plan $plan --json
$out = "data/exports/four-newspapers-$(Get-Date -Format yyyyMMdd-HHmmss-fff)"
& $py -m newscollector export --plan $plan --carrier newspaper --out $out
```

### 其他按需操作

retry 仅重置选定阶段。transient 匹配 failed 和 retry_wait，请先核查错误并等待限流解除。分页漂移应先核查页指纹和站点结构，确认后才用 `--reason needs_review`。all 还包括 waiting_auth 和 needs_review。以下为独立示例，恢复时可使用上面的正式续跑命令。

```powershell
$py = ".\.venv\Scripts\python.exe"
$plan = "rider-four-newspapers-2020-2026"
& $py -m newscollector retry --plan $plan --stage fetch --reason transient
& $py -m newscollector plan add-keywords --plan $plan --keyword 外卖配送员 --keyword 送餐小哥
& $py -m newscollector reparse --plan $plan --source cyol_zgqnb
```

`--carrier` 可选 newspaper、website、unknown、all，仅筛选正文。省略或指定 all 时，四报导出全部载体，纯 RingData 方案保留 M1 导出格式。使用自定义存储路径时，每条命令传入相同的 `--config`。导出目录请按批次分开，避免覆盖同名文件。

可参照[原四报验收表](docs/newspaper-acceptance.md)记录样本。不同计划在同一数据库内共享已成功下载的相同 URL，跨报使用前仍须核验来源。

