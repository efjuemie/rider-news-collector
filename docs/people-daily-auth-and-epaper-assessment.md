# 人民日报人工验证、单页复核与电子报评估

## 先判断在哪里暂停

旧路径从 Chrome 同步限定域的 Cookie，再由 httpx 单独请求。Chrome 中已打开的文章可读，只能说明那次浏览成功。独立 HTTP 请求没有沿用该标签页的导航和页面执行环境，收到的验证页也不会自动出现在 Chrome 中。仅凭第一篇出现 validateCode 无法判定网站触发验证的具体条件。

现在给 `run` 或 `resume` 传入 `--cdp-url` 后，人民日报默认复用一次 CDP 连接，在首个已有上下文中新建一个可见标签页，按顺序打开检索页和详情页。正常退出只关本次自建页。受限时尝试置前并保留页面供本人处理，不关闭原标签页、上下文或 Chrome。配置文件 `config/newspapers/people_daily.yaml` 的 `cdp_fetch_mode: cookies` 可选用原 Cookie 路径，注入测试 transport 时也使用该路径。没有 CDP 时没有可见登录态。带 CDP 的 `auth-check` 始终使用可见模式。

| 诊断代码 | 证据 | 人工操作 |
|---|---|---|
| `captcha_required` | 校验验证码、人机验证、validateCode 表单或验证码图片 | 在保留页自行验证。若反复出现，停止访问并核实许可及频率 |
| `login_expired` | 401、登录跳转、登录表单、未登录占位、noaccess()、凭证 JSON | 确认账号及机构权限，在独立窗口重新登录 |
| `cdp_connect_failed` | 端口不通、连接失败或无上下文 | 检查独立 Chrome 和端口。这时可能没有新标签页 |
| `access_denied` | 403、拒绝访问、无权访问或账号受限页 | 停止请求，先联系机构或平台核实账号授权 |

验证码表单中附带的账号风险提醒仍按验证码处理。429、503 带有明确验证码、登录墙或拒绝访问证据时暂停等待人工处理。普通 429、503 及其他瞬时错误仍按原策略退避。认证异常在归档前中止，已提交页和正文不回滚。人民日报不会在当前轮自动反复验证，其他报纸继续独立运行。终端标准错误显示中文提示，标准输出的 JSON 可读 `auth_diagnostics`。诊断中的安全地址指向原请求，便于复核，页面重定向后的敏感地址不会作为检查链接输出。不要分享 Cookie、令牌或完整浏览器会话。

## Windows VS Code 操作

以下步骤供有相应访问及采集授权的使用者执行。本轮仅做离线测试。使用项目根目录的 PowerShell，确认已安装项目及依赖。示例使用现有计划，替换为自己的计划名和配置文件。已有采集进程时，先用第二终端监控，等进程正常结束或安全暂停后再运行复核和恢复命令。

### 0. 升级并核对历史记录

先按[停采、备份与升级](collection-stability-acceptance.md#停采备份与升级)在项目根目录完成备份和 `init`。保持 `data/html` 原位，在 VS Code PowerShell 执行以下离线操作。

```powershell
$py = ".\.venv\Scripts\python.exe"
$plan = "rider-four-newspapers-2020-2026"
foreach ($source in "people_daily","workercn_grrb") {
    & $py -m newscollector reparse --plan $plan --source $source
    if ($LASTEXITCODE -ne 0) { throw "$source 重解析失败" }
}
& $py -m newscollector audit --plan $plan --json
```

2026-12-15 临时副本中，1,087 条验证码快照均保留，相关的空白非 accepted 文章行已清理。原始 gzip 和 attempts 不变。详情阶段共 1,099 条 waiting_auth，解析阶段的 1,087 条与详情有重叠，不能相加。重复 reparse 不会请求站点。后续人工验证并补采通过全部身份核验后，旧验证快照转 unavailable，新详情、下载和解析均为 succeeded，关联核验为 accepted。模拟恢复已验证 26 列正文导出。全量离线测试 1,040 项通过。未在线验证真实账号或补采结果。

其他三报原 30 条包括工人日报 17 条邻篇、7 条不存在提示、2 条海报，光明日报 1 条链错，以及 3 条短图说或制图。它们不属于认证失败。详见[逐条核查及新增样本](collection-stability-acceptance.md#历史样本核查)。

### 1. 启动独立 Chrome

```powershell
$py = ".\.venv\Scripts\python.exe"
$plan = "rider-four-newspapers-2020-2026"
$cfg = ".\config\default.yaml"
$cdp = "http://127.0.0.1:9222"
& $py -m newscollector browser-launch --port 9222 --url https://data.people.com.cn/rmrb/
```

在独立窗口登录并手动完成网站要求的验证，确认能正常阅读授权范围内的目标文章。保持窗口打开，勿把本机 CDP 端口对外开放。如果已有保留页，直接在该页处理。若启动命令保持前台运行，可在另一个终端重设以上四个变量后继续。

### 2. 同一进程内续跑

若已有 `waiting_auth` 断点，先执行第 3 步。否则直接运行下列命令。

```powershell
& $py -m newscollector resume --config $cfg --plan $plan --source people_daily --cdp-url $cdp
```

- `run`、`resume`、`auth-check` 在交互终端传入 `--cdp-url` 时默认启用 `--wait-for-human`。非 TTY 或显式 `--no-wait-for-human` 时不等键盘输入。Cookie 模式和 CDP 连接失败时也无法原页等待。
- 在置前的采集标签页完成验证或登录。待目标正文或检索页显示后，回终端按 Enter。程序只读当前 DOM，不刷新、不重新请求。若仍有可见认证遮罩或正文仍在加载，程序继续等待。收到 401/403 后，须观察到页面从受限或未加载状态变为可核验的目标页。仅修改注释、隐藏元素或已加载页面的页脚不能确认恢复。
- 即使提交后地址仍为 `/member/validateCode`，程序也会按当前任务核验。详情须通过正文和身份检查，短讯同样适用。检索页须能从地址、有效表单字段或可见查询摘要确认原关键词及起止日期。页面参数、分页和结果链接中的查询不得冲突。零结果同样需要核验。若提示无法确认，请在同一标签页返回原检索结果后再按 Enter。
- 正式采集中，若出现 `template_miss`、`title_mismatch` 等提示，先确认目标页已正确显示再按 Enter。未通过的人工恢复页不归档。核验通过后，同一标签页继续下一篇。等待期间其他三报可继续采集。
- `q` 加回车只暂停人民日报，Ctrl+C 通知全部来源安全停止。等待进程保存断点，勿强制关闭。若拒绝访问持续存在，请先核实授权。

### 3. 恢复已有的 waiting_auth

仅在采集已停止且需要重置历史认证断点时执行。只读复核时只执行第一行并去掉 `--reset-on-ok`，不执行续跑分支。采集中正在等待按键时，直接按第 2 步操作。

```powershell
$check = & $py -m newscollector auth-check --config $cfg --plan $plan --source people_daily --cdp-url $cdp --reset-on-ok --json | ConvertFrom-Json
if ($LASTEXITCODE -eq 0 -and $check.status -eq 'accessible') {
    & $py -m newscollector resume --config $cfg --plan $plan --source people_daily --cdp-url $cdp
} elseif ($check.status -eq 'no_pending') {
    Write-Host '没有待检目标，未自动续跑。'
}
```

`auth-check` 只导航一次，不归档、不推进页码。按 Enter 后读取原标签页。仍受限时继续等待，选择退出则返回 `waiting_auth`。页面已开放但身份不符时返回 `unconfirmed`。两者退出码均为 1，均不重置。若历史快照出现 `id_mismatch`，保留标签页供复查。没有待检目标时返回 `no_pending`，退出码也是 0，不自动续跑。

| 输出字段 | 含义 |
|---|---|
| `page_accessible` | 当前页已通过验证码、登录和访问限制检查 |
| `identity_verified` | 正文通过标题、日期、版次、独立 ID、本报归属与正文质量检查，或检索页通过分页与记录检查，人工恢复时还须匹配原查询。失败时查看 `quality_status`、`warnings` |
| `batch_authorization` | `single_page_verified_only` 仅说明本次会话的受检页通过，后续批量访问仍可能要求验证 |

仅前两项都为真时返回 `accessible`，显式指定 `--reset-on-ok` 才重置该报详情及索引的认证断点。

定向测试 288 项通过（人民日报认证 217 项、O1 稳定性与重试 71 项），耗时 35.59 秒。全量离线测试 1,268 项通过，0 失败，耗时 121.61 秒。两次运行各有 1 条 urllib3 警告，提示未安装可选依赖 PySocks。验证使用模拟 Chrome、模拟终端及临时 SQLite，未连接真实站点或核实账号权限。

### 4. 其他三报与四报续跑

人民日报仍待授权时可单独运行其余三报。若四报原进程尚在运行，等待即可。以下两条按需选一，不同时启动两个采集器。

```powershell
& $py -m newscollector resume --config $cfg --plan $plan --source workercn_grrb --source gmw_gmrb --source cyol_zgqnb
# 四报同跑，CLI 的 CDP 地址只传给人民日报
& $py -m newscollector resume --config $cfg --plan $plan --cdp-url $cdp
```

### 5. 在第二终端只读监控 WAL

```powershell
$py = ".\.venv\Scripts\python.exe"
$plan = "rider-four-newspapers-2020-2026"
$cfg = ".\config\default.yaml"
while ($true) {
    & $py -m newscollector status --config $cfg --plan $plan
    Start-Sleep -Seconds 30
}
# 在此终端按 Ctrl+C 停止监控后查看审计
& $py -m newscollector audit --config $cfg --plan $plan --json
```

每次查询读取一个一致快照。查看各报的阶段计数、当前页和 `attempts` 的 `auth_reason`。历史失败次数在恢复后仍保留。仅续跑三报时，所选来源完成与全计划仍待认证可以同时成立。

### 续跑结束后导出

```powershell
& $py -m newscollector audit --config $cfg --plan $plan --json
$out = "data/exports/four-newspapers-$(Get-Date -Format yyyyMMdd-HHmmss-fff)"
& $py -m newscollector export --config $cfg --plan $plan --carrier newspaper --out $out
```

## 公开电子报作为补充来源的可行性

**建议维持人民数据主路径。** 下述评估依据任务提供的路径样例与本地项目约束。未联网核查站点条款、接口或逐期留存，未查询正式数据库。无法据此确定精确改版日期、最早可访问日期、连续覆盖率或采集许可。

| 2020–2026 回溯中可能遇到的格式 | 核对依据及风险 |
|---|---|
| 旧版 `/rmrb/html/YYYY-MM/DD/nw.D110000renmrb_...htm` | 日期拆为年月和日，文件名还含其他标识。仅凭日期和标题不能可靠推导文章地址 |
| 新版 `/rmrb/pc/content/YYYYMM/DD/content_....html` | 年月连写，内容编号须由实际版面链接核实。不能假定与旧编号一一对应 |

跨版本可能出现旧链失效、迁移重定向、同日版次调整或只有版面而无文章正文。早期某日仍可读不能证明整年留存，近期缺页也不能直接记为零命中。若缺少可用的原生全文关键词检索接口，单篇 URL 无法支持七年全量关键词召回，更无法独立估计漏检率。公开可读性也不能证明批量获取、长期存储或再分发已经获准。实际使用前应核对平台条款、机构许可、允许的访问方式和速率、保存与引用范围。遇到权限限制应停止并联系授权方。

1. **当前主路径**。在允许范围内低频使用 `data.people.com.cn`，由本人在可见 Chrome 中处理验证。保持标题、日期、版次、稳定标识和报刊归属校验，不以摘要替代正文。
2. **未来定向补采**。仅在用户明确放宽范围且授权允许后，针对任务估计的约 1,100 个已入库 `(date_raw, edition_raw, title_raw)` 组合，按已有日期和版次定向核对相应目录。逐篇核验正副标题、同名稿、版次及正文来源，记录原始链接和冲突，疑似匹配留待人工确认。此法只能补已知记录，无法发现全部漏检。按 `AGENTS.md` 第 6 节，本轮没有实现逐日目录爬虫，也没有新增 `daily_coverage` 表。
3. **机构授权导出**。若站点限制持续，优先申请按关键词和时间范围导出的授权索引。现有 `import-index` 支持 CSV、JSON、JSONL，需提供稳定的 `provider_id` 和 `title_raw`，链接不得带凭据。每个文件代表一个完整窗口，先在独立计划核对字段、来源和重复项。该命令使用默认配置，仅导入索引，不代表获得全文授权，也不能直接代替正文验收。
