# 四家官方网站检索与正文探测记录

依据 2026-12-15 调度方提供的只读实测结果整理。W1 仅实现人民网，其余三站为 W2 设计依据。下列命中量均为检索端当时的返回值，不能推断可访问页数、已采集正文数或报纸覆盖率。未提供的入口跳转、字符集、页尾行为和容量上限均保留为待核实项。

## SourceCapabilities 对照

| source_id | supports_date_filter | supports_sort | pagination_type | page_size | max_pages / display_cap | supports_direct_fulltext | requires_browser |
|---|---|---|---|---:|---|---|---|
| people_cn | 是 | 是，时间倒序 | page | 10 | 未实测，默认不设 | 否，另取原文 | 否 |
| xinhua_net | 否 | 是，时间倒序 | page | 10（配置值） | 未实测，不设 | 否，另取原文 | 是，支持隔离 CDP |
| chinanews | 是 | 时间排序 | page | 10 | 未知 | 否，另取原文 | 检索无需 |
| cctv_web | 无任意起止日 | 是，时间倒序 | page | 10 | 未实测，不设 | 否，另取原文 | 检索无需 |

### 人民网 · people_cn

入口 `http://search.people.cn/s`。页面参数 `st=1` 对应新闻标签，实际为 `type=1, sortType=2, isFuzzy=true`。没有证据确认 `_` 的含义，直连请求不需要它，也不固定时间戳。HTTPX 直连 POST `http://search.people.cn/search-platform/front/search` 返回 HTTP 200、UTF-8 JSON。请求头为 `Content-Type: application/json`、`Origin: http://search.people.cn` 和上述入口作为 Referer。

| 请求字段 | W1 选择及实测依据 |
|---|---|
| key / page / limit | 原关键词、从 1 开始的页码、10 |
| hasTitle / hasContent / belongsId | true / true / 空数组 |
| isFuzzy | false 精确短语。极低概率词 `zqxvkm987654不存在词` 返回 0，打开模糊匹配后返回 745725，存在单字误命中 |
| type | 0 全网，含主站、地方频道和人民日报转载。2 对“外卖骑手”返回 0 |
| sortType | 0 按 displayTime 倒序，1 和 2 均非时间倒序 |
| startTime / endTime | 北京时间 Unix 毫秒，0 表示无界。实现用起日零时至排他结束日零时前 1 毫秒，并本地复核日期 |

2025 年 1 月窗口返回 611 条，所见 displayTime 均在当月，来源包括“人民网－人民日报”“人民网－《人民日报》”“人民网－河北频道”。精确词“外卖骑手”全时段返回 7700 条，2020–2024 年分别返回 0、77、921、915、861 条。索引可能从 2021 年末附近开始，单词零命中不能证明该年没有报道。

成功响应为 `code="0"`，data 含 total、size、current、pages、records。零命中同时核对 total=0、pages=0 和空数组。按页码与计数判断末页，拒绝重复页、游标停滞和缺记录的矛盾响应。超过阈值按时间窗口二分，较新窗口先行，单日仍超限记 partial_capacity。验证码、限流、空壳、非零代码均不能确认零命中。

记录含 id、contentId、title、url、originName、belongsName、displayTime、inputTime、author、content、hasVideo、hasImg、domain、source、originalName、subtitle、pretitle。标题与摘要可含 em 高亮，content 仅供摘要。正文限 people.com.cn 及其官方子域，排除旧图文数据库 data.people.com.cn。现代 /n1/、/n2/ 页面为 UTF-8，标题 h1，正文 #rm_txt_zw 或 .rm_txt_con，.channel 或 .col-1-1 含时间及来源，meta 可见 publishdate、source、contentid。2021 年还见 GB18030/GBK、.rm_txt_con、#rwb_zw 与 .box_con。

网站转载仍记 people_cn、website。仅 paper.people.com.cn 的 /rmrb/ 或 /rmrbhwb/ 原页并有版次证据才标 newspaper。稿源依据正文来源和列表出版者分层，不能用域名或正文提及代替。审计口径见 [人民网覆盖记录](people-cn-pd-coverage.md)。

### 新华网 · xinhua_net（W2-1）

Vite/React 入口 `https://so.news.cn/#search/<searchFields>/<keyword>/<curPage>/<sortField>`，0 分别表示全文和按时间排序。脚本与网络记录确认 GET `https://so.news.cn/getNews?lang=cn&curPage=1&searchFields=0&sortField=0&keyword=...`，前端期待 code === 200 与 content。

脚本 `index-roHurOro.js` 显示，`content` 含 `resultCount`、`pageCount`、`results`。只有成功且无限制提示的 0、0、空数组组合可确认零结果。`des` 仅作摘要，不跟随 `recommendation`。接口无起止日参数，按时间倒序读取并在本地过滤。

2026-12-15 调度方在 `www.news.cn` 的 politics、sikepro 样本确认正文位于 `#detail`，页头有 `.header-time` 和 `.source`。来源优先保留可见行，避免通用 meta“新华网”覆盖“来源：新华社”。历史域名 `xinhuanet.com` 的模板以合成样本回归。

直接 HTTPX 和自动化 Playwright Chrome 各一次均收到 HTTP 403、openresty/1.27.1.1、“当前用户较多，请稍后重试”。连续两次后停止。尚无成功检索响应样本，实际排序稳定性、末页和容量仍需用户在可见隔离会话（`--config config/rider_four_websites.yaml --port 9232`）复核。不得在受限会话外循环重试。

### 中国新闻网 · chinanews（W2-2）

已验证入口为表单 POST `https://sou.chinanews.com.cn/search/news`，HTTPX 返回 200。字段为 q、searchField=all、sortType=time、dateType=all 或 custom、startDate 与 endDate（YYYY-MM-DD）、channel=all、空 editor、shouQiFlag=show、pageNum=1。2020 全年自定义窗口返回 317 条，全时段为 2335 条，可按日期二分。

据 2026-12-15 探测，Origin 为 `https://sou.chinanews.com.cn`，Referer 为该站 `/search.do`。custom 的结束日期含当日。按时间倒序读取脚本中的 `docArr` JSON 数组，核对 `pageNum`、`totalNum`、`pageSize=10` 和实际条数。仅当首屏总数为零、数组为空、显示“没有找到相关内容”且无验证或限流提示，才确认空结果。尚未确认容量上限。

`unique_id` 末段与原文 URL 的数字 ID 对齐。去掉 title 中的高亮标签，采用 pubtime，`content_without_tag` 仅作摘要比对。另见 createtime、primary_channel、thumbnail_file。官方域为 chinanews.com.cn 和历史域 chinanews.com。

2026 与 2020 原页均用 h1 和 `.left_zw`。新版头部为 `.content_left_time`，旧版为 `.left-t` / `.left-time`。忽略侧栏 `.news_source` 和正文内的日期、来源，去掉字号、分享、互动控件。来源区分中新社、中新网、他媒转载和未知。旧页由 fetch/encoding.py 解码 GBK、GB18030 或 UTF-8。分页仅跟随同主机、同文章路径的连续编号链接，按序合并正文，排除推荐、纯视频与图集。分页行为以离线合成样本验证。

### 央视网文字新闻 · cctv_web（W2-3）

据 2026-12-15 调度方实测，HTTPX GET `https://search.cctv.com/search.php?qtext=...&type=web&sort=date&datepid=1&channel=&vtime=-1&page=1` 返回 200 和 UTF-8 HTML。每页 10 条，样例显示“共1650条”。从 `.outer li` 或 `.tuwenjg li` 读取结果，解析 `link_p.php?targetpage=<编码后的原文地址>&point=web_normal&ref=...` 中的目标地址。直链与解码后的地址均限定为 cctv.com、cntv.cn 及其子域。仅在出现“抱歉，没有找到‘…’的相关网页结果”（页面使用中文双引号）、无结果项且页外无访问限制信号时确认零结果。

`datepid` 的 1 至 5 依次为不限、一天、一周、一月、一年内，无自选区间。按 `page=N` 或“下一页”倒序扫描，在本地过滤过新的记录。续跑保留跳过页和已提交页的指纹及排序状态，避免置顶或单页乱序触发早停。实际可访问上限未知。若翻页结束或尾页截断时仍未确认单调越过起始日，提交可达记录并标记 `partial_capacity`，记录最早可达日期。

jingji.cctv.com、news.cctv.com、business.cctv.com 和带完整实录的 v.cctv.com 可见 `h1`、`#content_area` / `.content_area`、`.info` / `.info1`（来源与时间）和 meta source、contentid。核对稿头日期及 URL 与 contentid 的稿件编号。旧版 `#text_area`、`.cnt_bd` 和 `.cnt_body` 仅用合成样本验证。实测 news.cctv.com 的 `ARTIMDIUULyhVYq3AFtKSmiD261215.shtml` 仅含视频，两个正文区域均为空。此类页面保留索引，禁止用简介或图注补齐。完整节目文字实录须通过与文字新闻相同的正文和身份校验。
