# 四报采集稳定性与并发优化验收

2026-12-15 · Windows PowerShell · Python 3.11.16 · 基线 `f2fc55a`

定向测试 288 项通过（人民日报认证 217 项、O1 稳定性与重试 71 项），耗时 35.59 秒。全量离线测试 1,268 项通过，0 失败，耗时 121.61 秒。两次运行各有 1 条 urllib3 警告，提示未安装可选依赖 PySocks。本次复审累计新增 70 项用例，覆盖认证遮罩、401/403 恢复、正文加载、短讯、检索绑定、临时错误重试和 Linux 控制台功能键。

本轮使用临时 SQLite、合成页面、模拟 HTTP 与 Chrome，未访问正式库或外网。内存库核验确认 11 张表及 articles 三列唯一键保持不变，临时导出测试确认 articles.parquet 为 26 列。AGENTS.md、config/default.yaml 和 config/keywords.yaml 的 SHA-256 与本轮开始时一致。两份配置已有的本地差异（H6）未纳入修复。

下方历史样本和临时副本数据来自上一轮核查，本轮未复核这些数量。模拟补采不代表真实站点已解除验证。

## 历史样本核查

按抓取时间区分原 30 条与副本新增 5 条。下表编号均为 `index_pk`。

| 原样本 | 编号 | 核查和处理 |
|---|---|---|
| 工人日报邻篇 17 条 | 657、1369、1538、2155、2196、3948、4123、4346、4347、4362、4468、4474、4488、5393、5486、5518、5519 | 个别版面的索引编号按 N+1 拼接后指向邻篇。例如 2196 取回 4468 对应的救人报道。不能用相邻编号猜测原稿。全部保留 title_mismatch、needs_review |
| 工人日报越界 7 条 | 1965、4368、5487、1367、1294、5373、5824 | 解码后仅有“此信息不存在”和换行。无正文容器，快照、下载和核验均为 unavailable，警告 not_found，不自动重试 |
| 工人日报海报 2 条 | 3216《快递员、外卖员防护知识知多少？》、4863《快递、外卖小哥疫情防护指南》 | 标题、来源、日期可取，空 `#ccontent` 配合 `#imgs img`。各保留一条原始图片地址到 articles.images_json，正文仍为空，标 image_only、needs_review |
| 光明日报链错 1 条 | 2627 | 索引《奋斗，新时代青春的底色》指向新华社《习近平向东帝汶当选总统奥尔塔致贺电》。单独回放原归档仍为 title_mismatch、needs_review |
| 中青报短稿 | 1695 | 《图片新闻》完整图说 65 字 |
| 工人日报短稿 | 5250 | 《为“八大群体”送体检》完整图说 74 字 |
| 工人日报制图稿 | 5245 | 仅 8 字“策划/制图:张菁”，没有文字报道 |

三篇短稿保留 low_quality、too_short，不降低 80 字阈值，不补写正文。副本另有工人日报 5933、5975、6013、6022 标题不符，6008《烈日下的奔波》53 字，均继续拦截。工人日报和光明日报按规范化后的主标题及引题、副题组合比对，允许栏目、实体、全半角、空白与标点差异。规范化结果不写回原文。

### 临时副本验收

- 计划 `rider-four-newspapers-2020-2026` 分来源离线重解析人民日报 1,087、工人日报 3,096 条。人民日报 1,087 条验证码快照关联的非 accepted 空行全部清理，快照、下载、详情及核验均为 waiting_auth。详情阶段总计 1,099 条待认证，与解析阶段有重叠。仅人工通过验证后再补采。
- 全库 5,969 条快照的标识、归档路径、哈希和抓取信息保持一致，1,094 条 attempts 完整保留。对比重解析前后的文章 ID、目标、快照、标题、原文、段落及正文哈希，三报 4,840 条 accepted 全部一致，其中工人日报 3,063、中青报 1,063、光明日报 714。另一个计划的 6 条 accepted 也未变化。
- 计划 quality_counts 为 accepted 4,840、needs_review 24、low_quality 4。当时排除了 waiting_auth、unavailable 快照及已有有效 accepted 正文的目标下的失败版本。本轮改为按核验状态与抓取时间判断，保留比有效正文更新的未解决失败。历史失败仍可通过审计核查。`PRAGMA integrity_check` 返回 ok，`PRAGMA foreign_key_check` 返回 0 行。副本按 newspaper 导出 `articles.parquet` 共 4,840 行、26 列，全部为非空 accepted 正文，未混入验证码页。
- 将 `data/html/index/37/379a3bdb23faf4d149d162321e595a2f4ddf947394ddd8793548b362a002a686.html.gz` 只读解压，经 MockTransport 交给 CyolAdapter。原计划第 35 号窗口“外卖师傅”在副本中重试后提交成功，empty_confirmed=True、is_last=True、reported_hits=0。新版列表仅允许唯一零计数横幅行和空提示行，无链接及结果行 class。多余行、矛盾计数、验证墙、关键词不符均拒收。
- 合成验证页经重解析进入 waiting_auth，不自动请求。模拟人工验证后的补采通过身份检查，详情、下载、解析均 succeeded，关联 accepted，旧快照 unavailable，26 列 Parquet 仅含新正文。

## 里程碑与复现

| 阶段 | 范围 | 证据 |
|---|---|---|
| 基线 | M1–M4 | 任务书记录 529 项，HEAD 为 6b63ca4 |
| O1 | B01–B05 | 交接确认通过。当前 O1 专项文件含 71 项，未提供当时独立全量耗时与总数 |
| O2 | B06–B09 | 交接记录累计 744 项通过。当前 O2 专项文件含 119 项 |
| O3 | B10、㉑、㉒、文档 | 新增 20 项单元和 3 项集成测试。专项 23 项用时 2.20 秒，当时全量 767 项 |
| 生产修复复审 | C1、H1–H5、M1–M5、L1 | 三报专项 200 项，含最终审计新增的 23 项边界回归测试。全量 967 项通过 |
| 人民日报认证介入 | 四类诊断、可见标签页、单页复核、四报隔离 | 新增 48 项。保留既有用例，纯 HTTP 403 的原归档预期按新契约调整为认证暂停且不归档 |
| 正式采集剩余问题 | 零结果、标题、空响应、海报、验证码清理及监控 | 在 1,015 项基线上新增 25 项。迁移测试核对旧列逐值一致及新列默认空列表，导出测试核对有效质量计数和保留的失败审计 |
| 统一审计修复 | C1、H1–H5、M1–M6 | 在 1,040 项基线上新增 70 项离线回归测试，覆盖凭证过滤、认证暂停与复核、标题和正文保护、重试、零结果、质量计数与历史清理幂等性 |
| 边界复审 | C1、H2、H3、H4、M1、M3、M5 | 在 1,110 项基线上新增 56 项离线用例，覆盖配置与诊断凭证、可见验证码与独立验证页、数字分隔符与栏目名、同哈希身份冲突、跨行及 meta 跳转、旧版零结果关键词和共享目标重取后的质量计数 |

O1 和 O2 已作为工作区增量存在。按 O3 验收时的 pytest 收集结果，除上述三个阶段的专项文件外，原有模块共 554 项，含 M4 集成 11 项、CLI 与导出 15 项、runner 10 项。该统计包含既有模块中新加的用例。历史里程碑数字按任务书和交接记录列示。

```powershell
& .\.venv\Scripts\python.exe -m pytest tests/unit/test_people_daily_auth_intervention.py -q --tb=short
& .\.venv\Scripts\python.exe -m pytest tests/unit/test_o3_monitor_cli_export.py tests/integration/test_o3_concurrency_interrupt_and_migration.py -q --tb=short
& .\.venv\Scripts\python.exe -m pytest -q --tb=short
git diff --check -- . ':!config/default.yaml' ':!config/keywords.yaml'
```

本次沙箱无法访问系统默认 pytest 子目录，测试时通过 PYTEST_ADDOPTS 指定工作区 .pytest_cache 下独立的 --basetemp 目录。常规用户环境可直接运行上列命令。本轮修改范围的 Git 空白检查通过，Windows 的 LF/CRLF 提示为换行转换提醒。

## B01–B10 验收矩阵

源码路径相对 `src/newscollector/`。下列结论限定于离线场景。

| 问题 | 根因 | 改动与文件 | 验证与结论 |
|---|---|---|---|
| B01 | 发现待认证任务即整源退出 | runner.py、db/repository.py 按阶段和端点暂停 | ⑫、⑲ 通过，区分已有断点与本轮人工暂停 |
| B02 | 单篇异常提前返回，瞬态状态码分类不全 | runner.py、fetch/downloader.py、fetch/classifier.py 区分任务、窗口、域名及存储异常 | ⑦–⑩、㉑ 通过，单篇隔离，存储失败停止领取 |
| B03 | 全部检索完成后才消费正文 | runner.py 在索引页事务提交后消费本报任务 | ⑥ 通过，第二页受阻时第一页已处理 |
| B04 | 过新页扫描上限被算成失败 | index/newspapers/gmw.py、runner.py 持久化 scan_continue 游标并检查日期顺序 | ⑳ 通过，续接及乱序均有覆盖 |
| B05 | 领取仅考虑 pending | config.py、db/schema.py、db/repository.py、runner.py 增量补列、UTC 到期领取、退避与冷却 | ⑨–⑪、㉒ 通过，跨轮重试有上限 |
| B06 | 共用 CLI 的 CDP 地址 | runner.py 仅向人民日报传递该参数 | ⑮ 通过，光明日报默认独立运行 |
| B07 | 单报逐条串行 | runner.py、db/repository.py、fetch/downloader.py 实现有界 worker、领取与预算预留 | ①–⑤、㉑ 通过 |
| B08 | 重建连接，验权前归档 | index/newspapers/people_daily.py、archive.py、cli.py 复用客户端、限制 Cookie 作用域、先验权、退出清理 | ⑬–⑭、probe 三条退出路径通过 |
| B09 | 位置链接会漂移，弱标题校验及失败覆写风险 | index/newspapers/people_daily.py、db/repository.py、runner.py 选择最新可用证据，多维核验，保留失败快照和旧有效正文 | ⑯–⑲、㉒ 通过 |
| B10 | 状态合并、混用整计划结果、按 URL 错计来源 | monitor.py、runner.py、cli.py、db/repository.py、export.py、index/importer.py 分离状态、共享核验查询、保留配置、保护诊断字段 | O3 单元 20 项通过，列名、顺序、类型及审计头一致 |

## 离线专项结果

### 并发与限速 ①–⑤

主要证据为 `tests/unit/test_o2_concurrency_and_people_daily.py` 的 test_limits_and_claims、test_concurrent_budget_refund、test_parse_does_not_block_next_download 和 M4 预算用例。

- ① 单报 10 个 URL，以事件屏障模拟在途延迟，峰值断言为 2，单域上限为 2。
- ② 双报 20 个唯一 URL，全局峰值为 3，每域最多 2，可控时钟下同域启动间隔至少 0.5 秒。
- ③ 同报多关键词、跨报共享 URL 时每个唯一 URL 只下载一次，链接按来源核验。
- ④ 页与正文预算在并发领取时受限，无效领取可退回预算。
- ⑤ 解析线程受阻时仍能启动下载，SQLite 操作留在主线程，请求期间不持有事务。上述峰值用于验证调度约束，不能据此推算真机采集速度。

### 隔离与重试 ⑥–⑫

主要证据为 `tests/unit/test_o1_stability_and_retry.py` 的 test_page_two、test_retry_one_of_nine、test_dead、test_host_cooldown、test_exhaust、test_offsets 和 test_existing_auth。

- ⑥ 第二页异常或认证墙不影响第一页已发现的正文。
- ⑦ 9 篇中第 2 篇分别模拟超时、503、408、418，首轮其余 8 篇 accepted，模拟等待 15 秒后恢复到 9 篇。
- ⑧ 404、410 标 unavailable，单次请求后不自动重试。
- ⑨ 429 按 Retry-After 冷却，秒数与日期格式均有测试，其他域可继续。
- ⑩ 关闭抖动后按 15、60、180 秒推进模拟时钟，额度耗尽标 failed。
- ⑪ 超出等待上限返回 retry_wait 和 UTC 到期时间，异时区排序与空闲等待均有断言。
- ⑫ 已有认证断点与本轮新触发的暂停分开处理。人民日报详情采集在本轮产生认证暂停诊断后，停止领取本报剩余详情、解析和公开链接任务，其他三报继续。

### 人民日报 ⑬–⑲

证据见 `tests/unit/test_newspaper_people_daily.py`、O2 专项文件及 `tests/integration/test_m4_resume_and_isolation.py`。

- ⑬ Cookie 兼容模式复用同一客户端，首次同步保留 domain、path 和 secure。仅旧 probe 允许刷新 Cookie 后重检。采集及 auth-check 遇到认证限制立即停止该端点。
- ⑭ 登录表单、认证重定向、401、noaccess 等认证响应不会写入正文归档。普通稿件中“登录”字样可保留。
- ⑮ test_cdp_scope 断言 CLI 地址只传给 people_daily。
- ⑯ 高亮、合法栏目括注及标题组合通过比对，原始全角字符与引语保留。
- ⑰ 标题、日期、版次、稳定 ID 和报刊归属冲突不进入有效导出，非认证失败页面留存诊断。
- ⑱ 后续失败解析保留旧 accepted 稿件。迁移后自动续跑跳过同来源已有成功正文，显式 reparse 仍可读取归档。
- ⑲ test_auth_resume 与 M4 恢复用例检查恢复断点、旧页及成功稿件复用。

### 光明日报与中断迁移 ⑳–㉒

- ⑳ O1 test_gmw_scan 在扫描 30 页后持久化 raw_page=31，模拟调用顺序为 1 到 32。日期趋势、乱序页、站点冷却和游标漂移另有回归。
- ㉑ `tests/integration/test_o3_concurrency_interrupt_and_migration.py` 用 MockTransport、3 个在途 worker、9 个目标、磁盘 WAL 和 HtmlArchive。第一组用 SIGINT 处理器相同的 stop_event 模拟 Ctrl+C，首轮完成 3 条，恢复后每个 URL 共请求 1 次。第二组在 gzip 已落盘、快照已写入但事务未提交时注入 SQLite I/O 错误，首轮快照为 0，重新打开后重取 3 个未提交目标。两组最终均为 9 个不同目标、9 个快照、9 篇 accepted、9 行 × 26 列，正文逐条与归档核对。重复入库、漏采、残留临时文件和未关联正文归档均为 0。此处模拟中断事件，未向真实终端发送操作系统信号。
- ㉒ 在空库恢复基线列布局后用 SQL 写入旧记录，含 2 个来源、2 页、3 条索引与命中、2 个目标、1 篇已验收旧稿和 1 个待重试目标。连续两次 connect 后逐行对比旧列。到期时间从 `2023-01-01T08:00:00+08:00` 规范为 `2023-01-01T00:00:00.000000+00:00`，其余旧值一致。两次 integrity_check 均为 ok，foreign_key_check 均为空。仅恢复工人日报时只下载到期目标，原文章整行不变，导出 2 行 × 26 列，未核验的人民日报共享链接未输出。

### B10 与旧断言

`tests/unit/test_o3_monitor_cli_export.py` 覆盖终端与 JSON、带空格和单引号的配置路径、两种执行范围、真实 AsyncClient 的成功、待认证和异常释放、导出契约、凭证诊断和 13 组命令参数。工人日报单独完成时 status 与 selected_status 为 succeeded，stop_reason 为 completed，计划及只读报告仍为 waiting_auth。status/audit 显示最近结束的执行，旧记录缺失的 selected_status 为 null。

旧测试调整沿用 O1、O2 的工作区改动。M4 与下载器把可恢复错误由 failed 改断言 retry_wait，使用零等待或受控时钟，解析拒收按 needs_review 重置。光明日报断言改为 scan_continue，核对原始页大小与日期趋势；人民日报断言覆盖客户端复用、失效重检与验权后归档。O3 未修改旧测试。

## 数据契约与安全核验

- 11 张业务及审计表集合迁移前后一致，保留 `UNIQUE(target_id, parser_name, parser_version)`、原计划名称与 WAL。未新增调度表。
- `articles.parquet` 的 26 列按测试中的独立字段清单比较 Arrow schema。article_id 为 int64，paragraphs、matched_keywords 为 list<string>，其余 23 列为 string。仅导出非空 accepted 稿及合格关联。新关联需要核验通过并匹配当前快照，旧空核验字段仅允许同来源。身份冲突和低质样本未进入正文。
- `window_audit.csv`、`media_coverage.csv`、`crawl_failures.csv`、`domain_metrics.csv` 的表头顺序和行数与预期及 `manifest.json` 一致。监控及覆盖表均按来源和目标去重，正文按合格索引关联输出。载体筛选仅作用于正文。近期吞吐取过去 60 秒更新的有效目标数，包括重解析。运行中、待办、成功、待重试、待认证、待复核、不可用和失败分别计数。
- 监控不回显异常原文。模拟 Cookie 与 Authorization 诊断未泄露到受测 CLI、审计记录及 CSV，旧错误字段在导出时受保护，未改写学术正文。未接触用户凭证。
- 手动命令经 Typer 参数解析检查。备份与校验在临时库运行，三个日期副本分别校验起止日期、独立数据库路径、4 个来源及 20 个窗口。未执行真实 probe、受限登录、联网 run 或 resume。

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

1. **人民日报**。HTTP 200 的“校验验证码”页会在归档前暂停该报详情请求。离线重解析保留历史验证码证据。仅当人民日报直连目标的最新有效快照仍为验证页且无已验收正文时，才标记 `waiting_auth`。补采同哈希错稿后，旧验证快照退役为 `unavailable`，重解析后错稿仍为 `needs_review`。同一条记录可能同时在详情和解析阶段计数，请按阶段核对。仅在唯一文章容器中提取正文。两套模板未命中时，可在同一容器内尝试 `#articleContent` 等明确正文区。标题、日期、版次、独立页面 ID 和本报归属须全部核验，请求 URL 不能自证。邻篇、空正文、摘要或身份冲突均不导出。旧快照缺少身份记录且仅因 `template_miss` 被拒时，离线重解析后仍待复核。核查该来源的其他待复核详情后，可用 `retry --plan $plan --stage detail --source people_daily --reason needs_review` 再补采。同哈希响应仍须完整核验，历史身份冲突继续拒收。

```powershell
$py = ".\.venv\Scripts\python.exe"
$plan = "rider-four-newspapers-2020-2026"
foreach ($source in "people_daily","workercn_grrb") {
    & $py -m newscollector reparse --plan $plan --source $source
    if ($LASTEXITCODE -ne 0) { throw "$source 重解析失败" }
}
& $py -m newscollector audit --plan $plan --json
```

传入 `--cdp-url` 时，人民日报默认在独立 Chrome 的已有上下文中复用一个可见采集标签页。验证码、登录失效或拒绝访问时会保留该页并尝试置前，CDP 连接失败则先检查端口。其他三报继续运行。标准输出保留 JSON，中文提示写入标准错误。详见[人工验证、单页复核与公开电子报评估](people-daily-auth-and-epaper-assessment.md)。

交互终端中请在当前采集标签页手动验证，回终端按 Enter 直接核验当前 DOM。仅在进程已退出且留下 `waiting_auth` 时，按下列步骤复核历史断点。单页复核不归档、不推进断点，仍受限时选择退出或核验未通过时退出码为 1。

```powershell
& $py -m newscollector auth-check --plan $plan --source people_daily --cdp-url http://127.0.0.1:9222 --json
```

仅当退出码为 0 且 JSON 的 `status` 为 `accessible` 时执行以下命令。`no_pending` 不触发续跑。也可在上一步加 `--reset-on-ok`，成功后跳过两条 retry，直接 resume。

```powershell
& $py -m newscollector retry --plan $plan --stage detail --source people_daily --reason waiting_auth
& $py -m newscollector retry --plan $plan --stage index --source people_daily --reason waiting_auth
& $py -m newscollector resume --plan $plan --source people_daily --cdp-url http://127.0.0.1:9222
```

2. **光明日报“送餐员”第 6 页**。保留前 5 页和原始断点。`2003-05-30- 00:00:00` 按 2003 年 5 月 30 日判断范围，9 条均在窗口外时正常结束。首次以可写方式打开旧库时，迁移为 `query_hits` 增加 `hit_status` 和 `error_msg`。日期或时间非法的命中标为 `invalid_date`，保留原值并排除在采集和导出范围外。其他计划的合法命中可照常使用。通过 `audit --json` 的 `attempts` 查看本次运行的 `InvalidDate`。迁移前可只读执行 `status` 和 `audit --json`。仅当记录仍为 `needs_review`、错误以 `invalid_date` 开头、日期无效且无关联目标时，才按执行归属或唯一候选计划回填。历史审计不能单独证明同计划各窗口的日期均无效。同页同 ID 混有非法日期时优先保留窗口内合法记录。

3. **中国青年报“外卖师傅”第 1 页**。新版须有中青在线全文检索系统标识、唯一零计数、明确的 0-0 范围和 `#result_list` 内的“没有找到相应的记录”。旧版须有完整的“找不到和您的查询…相符”提示。新版横幅中的查询词不能为空。按空白分词后，每个词都须与请求关键词完全相同，允许重复，忽略大小写。遇验证、结果行、绝对或相对文章链接、统计矛盾均不确认零结果。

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
