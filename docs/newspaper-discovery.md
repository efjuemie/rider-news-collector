# 报刊检索与正文核验

## 工人日报（workercn_grrb）

本轮依据提供的站点实测结构开发，使用合成样本离线验证。尚无已验证的最大页数或展示上限。

### 单页诊断

```powershell
.\.venv\Scripts\python.exe -m newscollector probe --source workercn_grrb --keyword 外卖骑手 --start 2026-11-01 --end 2026-11-07
```

命令仅请求检索首页，不访问详情、不打开数据库、不归档响应。默认仅向终端输出统计信息，省略关键词、文章、请求头和响应内容。仅在显式提供 `--out` 时新建文件，拒绝覆盖已有文件，`--config` 指向主配置。失败时返回非零退出码，诊断仅含来源、状态、异常类别和可用的 HTTP 状态码。

成功诊断的 `plan_action` 由命中总数和来源容量决定。可完整翻页时返回 `collect`，需要按日期倒序二分时返回 `split`，已无法细分时返回 `partial_capacity`。探测本身不创建窗口。

### 创建计划

`plan create --name pilot --source workercn_grrb` 为每个关键词创建一个全时段窗口。可重复指定 `--source`，命令行优先于主配置的 `sources: [workercn_grrb]`。未指定来源时保留 RingData 按月倒序建窗。

### 搜索与分页

- 配置见 `config/newspapers/workercn.yaml`。从中工网检索页发起 GET `https://www.workercn.cn/cms/front/paper/search`，使用 `siteID=122`、单个 `query`、`sort=date` 和 `pageSize=15`。无需 CDP。
- 输入日期包含末日。内部保存半开区间，发送时把 `end_exclusive` 减一天作为 `endDate`。先探测全时段，只有已知容量不足时才倒序二分。无法按日期继续拆分时标记 `partial_capacity`。
- `status=1` 后读取 `data.total` 和 `data.data`。第一请求的 `pageIndex=0` 对应内部第 1 页。未到末页时将下一页的 `page_no` 与 `page_index` 一起写入窗口。只有总数和记录数都为零时确认空结果。
- 检索项的 `content` 仅作摘要。去掉高亮标签后保留原文及标点。由 `grrb-20261130-5-0` 得到 `/papers/grrb/2026/11/30/5/news-1.html`，仅末段编号加一。保留版面段的前导零。
- 根据中工网域名与 `/papers/grrb/` 路径识别报纸，检索响应带有 `paperName` 时同时校验其值。重启后可用已存链接或合法的 grrb 编号恢复详情地址。其他中工网页面标记网站，外域标记未知。

### 正文与存储

详情页以 UTF-8 解析。模板在 `config/media_templates.yaml`，按域名和路径限定。依次提取 `pretitle`、`ctitle`、`subtitle`、`editor` 和 `lai`，从署期分出报纸名、日期和版次。正文只取 `#ccontent` 下的段落，剔除导航、图片区和署期区。正文定位失败时标记 `needs_review` 和 `template_miss`，不使用可能包含邻篇的整页文本。

普通检索和详情响应按原始字节原子归档。直接详情用 `detail_url` 关联目标，`record_targets.link_source` 按计划记录链接来源。索引记录和索引导出中的 `original_url` 保持空值。详情快照、文章和详情状态在同一数据库事务中提交。

离线样本位于 `tests/fixtures/newspapers/`。单条样本用于详情与探测测试。跨页测试会生成 15 条不同编号的首页记录。总数为正时，空页、未满的中间页和条数不足的末页均视为异常。多页窗口在末页提交前按索引记录去重核对总数，覆盖不足时回滚末页并标记 `needs_review`。复核期间禁止追加新页。

## 光明日报（gmw_gmrb）

依据提供的实测结构接入，本轮仅使用合成样本离线验证。配置见 `config/newspapers/gmw.yaml`。只读诊断命令如下。

```powershell
.\.venv\Scripts\python.exe -m newscollector probe --source gmw_gmrb --keyword 外卖骑手 --start 2020-12-01 --end 2020-12-31
```

### 首页与翻页

Playwright 默认启动无头 Chrome，启动失败回退到 Chromium。显式传入 `cdp_url` 时复用本机浏览器，退出时只关闭本次新开的标签页。连续翻页使用 `async with GmwAdapter() as adapter` 复用页面。

入口为 `https://zhonghua.gmw.cn/gmrb.htm`，用 `q` 传关键词，`c=g` 选择光明日报电子报，`adv=true`、`tt=false`、`fm=false`、`limitTime=-`，起止时间留空。页面自行请求 `/service/getToken.do` 并计算检索参数。读取匹配关键词和页码 `cp` 的 `/service/search.do` JSONP，后续调用页面的 `searchPage(word, pageNum)`。遇到 `token=wait` 或 `isBlock=true` 返回 `retry_wait`。总数为正但列表为空、页码或条数矛盾时拒绝该页。

站点按发布时间降序返回全时段结果，实测每页 10 条，日期参数无效。`probe` 只看原始首页，`reported_hits` 和 `raw_total` 均为站点总数，不写入窗口。采集按 `pubtime` 保留左闭右开的日期区间，跳过过新的记录，遇到早于起日的记录或到达末页即停止。窗口总数保留为空，仅在确认整个窗口无记录时报 0。

实测站点即使有命中也返回 `page.pageCount=0`。与前端一致，按 `page.totalCount / page.numPerPage` 向上取整得到有效页数，例如 272 条、每页 10 条共 28 页。非零页数必须与计算值一致，零命中时也接受 1 页。`result.total` 和 `result.count` 如有值，去除逗号与空白后须分别等于 `page.totalCount`，否则拒绝该响应，避免误报空结果。

游标中的 `page_no` 是下一逻辑页，`raw_page` 是下一站点页，另存站点总数 `raw_total` 和有效页数 `page_count`。一次最多扫描 30 个原始页。连续遇到过新的页面达到上限时，用返回的游标继续重试，不提交空页。

恢复断点和连续跳页时，每页都与已有游标核对总数和有效页数。任一变化，`fetch_page` 抛出 `PaginationDrift`，不返回可提交的页面。适配器本身不写库。采集调用方用 `with repo.pagination_guard(window_id):` 包住 `await adapter.fetch_page(...)`，仓储捕获漂移后将窗口标记为 `needs_review`，记录原因并重新抛出异常，保留原页码和游标。仅在抓取成功后调用 `commit_index_page`，提交阶段已内置相同保护。

### 载体与正文

仅将 `epaper.gmw.cn/gmrb/` 下署名为空或与光明日报一致的记录识别为报纸。其他光明网频道或其他报纸路径标为网站，署名冲突或外域标为未知。保留已确认的网站标记。编号取日期目录与文件名，忽略查询参数。`synopsis` 仅作摘要。

详情按 UTF-8 解码。新版取 `.m-article-text` 下的 `.m-article-main`，空标题标签只回退到紧邻的段落，避免将正题误作引题。旧版取 `#articleContent`。两套模板均按完整 CSS 类名匹配，允许同一元素带有 `clearfix` 等其他类。从署期提取报纸名、年月日和版次。正文按 DOM 顺序保留段落、换行、全角标点和嵌套引语，移除工具栏、前后篇和返回链接、图片导航及脚本样式。正文容器缺失时标记 `template_miss`，转人工复核。

## 人民日报（people_daily）

依据提供的实测结构开发，使用 synthetic 样本离线验证。尚未确认检索展示上限。

实测反馈显示，使用默认 `python-httpx` 标识的检索请求收到 HTTP 418。检索和详情请求统一发送 Windows Chrome 131 的 `User-Agent` 和 `Accept-Language: zh-CN,zh;q=0.9`。离线测试核对请求头，站点是否接受该请求仍待实测。

### 检索与断点

使用 httpx GET 请求 `https://data.people.com.cn/rmrb/s`，传入 `type=1`、`tr=A`、从 1 开始的 `pageNo`、`pageSize=50` 和由 httpx 编码一次的 `qs` JSON。将窗口起日和截止日前一天分别作为 `dataTime.start`、`dataTime.end`，两端均包含。以 OR 连接 title、subTitle、introTitle、authors、contentText，启用正题、作者、正文高亮，按 dataTime 降序排列。

读取脚本中的 `totalRecords`、`pageNo`、`pageSize` 和列表类名 `sreach_li`（站点原拼写）。仅在总数和条目数均为零时确认空结果。逐页核对条数，游标保存下一页 `page_no`、总数 `raw_total`、计算页数 `page_count` 和实际页大小 `page_size`。恢复时若分页信息变化，抛出 `PaginationDrift`，由调用方使用仓储的 `pagination_guard` 保留断点。

从 h3 注释中的规范链接提取 `rmrb:日期/版号/标识`。缺失时将 ISO 日期、两位版次（如 07版）和标题用竖线连接，取 UTF-8 字节的 SHA-256 前 16 个十六进制字符，加前缀 `rmrb:hash:`。列表摘要仅写入 `summary_raw`。

### 登录与全文

默认只用 HTTP。显式构造 `PeopleDailyAdapter(cdp_url=...)` 时从已连接 Chrome 的首个上下文读取适用于检索和详情地址的 Cookie，仅在内存中使用，不打开页面或关闭 Chrome。两类请求均检查 HTTP 401、登录重定向、未登录标题、noaccess 和登录表单。遇到认证墙时抛出 `AuthRequiredError`，该来源保留断点等待登录。只读 `probe` 返回 `waiting_auth`，不写归档或数据库。

仅将本报数据库及电子报域名下的 `/rmrb/` 与相符署名判为报纸。保留已确认的网站分类，排除海外版及人民网频道。将 `open_detail_link` 转为绝对详情地址，带检索页 Referer 请求 `/rmrb/pd.html`。检索与详情响应按原始字节归档。路径 C 使用 `commit_direct_detail` 入库，`original_url` 保持 NULL。

在 `.div_detail` 内提取引题、正题、副题和作者，从 `.sha_left` 读取报纸、日期、版次与版名。正文仅取 `#FontZoom`，清除高亮标签并保留内部文字，排除脚本、样式、导航、字号工具和相关报道。混合段落与换行按 DOM 顺序保留，沿用已有质量检查。

## 中国青年报（cyol_zgqnb）

### 检索与断点

根据提供的实测结果，检索表单位于 `https://sou.cyol.com/header/0.htm` iframe。外层地址不变，提交后输入框会清空。用 httpx 将表单直接 POST 到 `http://sou.cyol.com/servlet/SearchServlet.do`，无需浏览器。表单默认用 UTF-8 编码，可在 `config/newspapers/cyol.yaml` 将 `request_encoding` 设为 gbk。响应独立使用 `decode_html` 解码。除只读 probe 外，先归档 HTTP 响应原始字节，再判断状态、解压和解析。

固定提交 `op=adv`、`isall=1`、`paperName=中国青年报`、`sort=date`、空 siteID 和 `nodeID=0`。allContentKey 取窗口关键词，dateFrom、dateEnd 均含当天，结束日期取窗口右边界前一天。pageNo 从 1 开始，pager.offset 每页递增 20。恢复时用窗口和持久化游标重新提交目标页，校验偏移、查询条件、原始总数和页数。仅在无结果行且出现“找不到和您的查询”时确认空结果。

### 原始条目与文章

先按“约有 N 项符合”和 TableBody1、TableBody2 原始行数校验分页。新稿统一指向 /pc/content/，标识为 `zgqnb:YYYYMM/DD/文件主名`。旧稿标识为 `zgqnb:YYYY-MM/DD/文件主名`。游标保存 keyword 和每篇新稿已见的版式 seen_layouts。恢复时先核对关键词、日期和报纸，再发出请求。旧游标缺少关键词时须从窗口首页重新核验。

probe 始终报告原始总数。采集时非末页的 reported_hits 留空，末页填入原始总数减去已确认的 PC/Pad 配对数。同一标识在窗口内同时出现两种版式才扣减一次。数据库按原始版式序列核对页指纹，按整窗唯一文章数核对末页总数。同版重复或旧稿重叠导致数量不符时回滚该页，将窗口标为 needs_review。

从 jsg1 标题末尾读取署名，jsg2 只作摘要。仅将 zqb.cyol.com 的 /pc/content/、/pad/content/、/html/ 下署名相符或缺失的记录判为报纸。保留已确认的网站分类，并用详情来源复核青年参考、青年作家报和中青在线等署名。

新版从 .article 的 h3、h1、h2 和 .sec 提取标题与署名信息，正文取 #content.article-text，排除末尾单独成段的日期版次。旧版从 .text_c 和 .lai 提取元数据，存在 enpcontent 起始标记时只取起止标记之间的正文段落，保留其中的来源行。两版均排除导航、图片区和脚本。
