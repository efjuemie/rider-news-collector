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
.\.venv\Scripts\python.exe -m newscollector init
```

默认 SQLite 文件为 `data/db/collector.sqlite3`。四报检索响应单独归档到 `data/html/index`，正文快照仍保存在 `data/html` 下的两位散列目录。单个数据库只允许一个写入进程。采集中可在第二个 PowerShell 窗口执行 status 和 audit。

## 用户真机核验

以下操作由用户在有访问权限的环境中执行。probe 仅探测一个检索页，不启动批量采集。站点行为与限制见 [发现记录](docs/newspaper-discovery.md)。

```powershell
.\.venv\Scripts\python.exe -m newscollector probe --source workercn_grrb --keyword 外卖骑手 --start 2026-11-01 --end 2026-11-07
.\.venv\Scripts\python.exe -m newscollector probe --source people_daily --keyword 外卖骑手 --start 2026-11-01 --end 2026-11-07
.\.venv\Scripts\python.exe -m newscollector probe --source cyol_zgqnb --keyword 外卖骑手 --start 2026-11-01 --end 2026-11-07
.\.venv\Scripts\python.exe -m newscollector probe --source gmw_gmrb --keyword 外卖骑手 --start 2026-11-01 --end 2026-11-07
```

人民日报需要登录时，可用下列命令启动独立 Chrome，在该窗口手动登录并保持窗口打开。采集时提供 `--cdp-url http://127.0.0.1:9222`。probe 默认不读取 CDP 登录状态。光明日报不提供 CDP 地址时会启动独立浏览器。

```powershell
.\.venv\Scripts\python.exe -m newscollector browser-launch --url https://data.people.com.cn/rmrb/
```

### 小样本

使用独立方案名。每个来源最多请求一个逻辑检索页、处理五个正文任务。容量探测也消耗页预算，光明日报的单个逻辑页可能包含多次原始翻页。预算耗尽后未处理的任务保留为 pending。若未启动 CDP，请省略最后的 `--cdp-url` 和地址。

```powershell
.\.venv\Scripts\python.exe -m newscollector plan create --config config/rider_four_newspapers.yaml --name rider-sample
.\.venv\Scripts\python.exe -m newscollector run --plan rider-sample --max-pages 1 --max-articles 5 --cdp-url http://127.0.0.1:9222
.\.venv\Scripts\python.exe -m newscollector status --plan rider-sample
.\.venv\Scripts\python.exe -m newscollector audit --plan rider-sample --json
.\.venv\Scripts\python.exe -m newscollector export --plan rider-sample --carrier newspaper --out data/exports/sample
```

## 七年范围正式采集

在[验收表](docs/newspaper-acceptance.md)确认样本后创建正式方案。每个方案只创建一次。默认并发四报，可重复指定 `--source` 选择一家或多家。需要登录时在 run 和 resume 后加上前述 CDP 选项。不同方案共享已成功下载的相同 URL。

```powershell
$plan = "rider-four-newspapers-2020-2026"
.\.venv\Scripts\python.exe -m newscollector plan create --config config/rider_four_newspapers.yaml
.\.venv\Scripts\python.exe -m newscollector run --plan $plan
```

按一次 Ctrl+C 停止领取新任务，等待在途请求和提交完成。异常退出后用 resume 恢复 running 任务并清理临时 gzip。已提交页不会重新请求。恢复结果和执行记录中的 `orphan_archives` 列出正文归档目录中没有对应快照的文件。旧版写入该目录的检索响应仍可能列出，程序不会自动移动或删除这些文件。以下命令按需执行。

```powershell
$plan = "rider-four-newspapers-2020-2026"
.\.venv\Scripts\python.exe -m newscollector status --plan $plan
.\.venv\Scripts\python.exe -m newscollector audit --plan $plan --json
.\.venv\Scripts\python.exe -m newscollector resume --plan $plan
```

### 重试、增量与离线重解析

retry 仅重置所选阶段，随后执行 resume。transient 匹配 failed 和 retry_wait，请先核查错误并等待限流解除。认证过期时先重新登录，再按实际阶段重置。分页漂移应先核查页指纹和站点结构，确认后才用 `--reason needs_review`。all 同时匹配上述四种状态。解析失败可在修订模板后执行 reparse，它只读取归档。

```powershell
$plan = "rider-four-newspapers-2020-2026"
.\.venv\Scripts\python.exe -m newscollector retry --plan $plan --stage fetch --reason transient
.\.venv\Scripts\python.exe -m newscollector retry --plan $plan --stage index --source people_daily --reason waiting_auth
.\.venv\Scripts\python.exe -m newscollector retry --plan $plan --stage detail --source people_daily --reason waiting_auth
.\.venv\Scripts\python.exe -m newscollector resume --plan $plan --source people_daily --cdp-url http://127.0.0.1:9222
.\.venv\Scripts\python.exe -m newscollector plan add-keywords --plan $plan --keyword 外卖配送员 --keyword 送餐小哥
.\.venv\Scripts\python.exe -m newscollector resume --plan $plan
.\.venv\Scripts\python.exe -m newscollector reparse --plan $plan --source cyol_zgqnb
.\.venv\Scripts\python.exe -m newscollector export --plan $plan --carrier newspaper --out data/exports/four-newspapers
```

`--carrier` 可选 newspaper、website、unknown、all，仅筛选正文。省略或指定 all 时，四报导出全部载体，纯 RingData 方案保留 M1 导出格式。使用自定义存储路径时，每条命令传入相同的 `--config`。导出目录请按批次分开，避免覆盖同名文件。

