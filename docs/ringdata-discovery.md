# 锐研新闻库探测记录

现场探测日期为 2026-12-15。以下站点行为及命中量来自项目方在已登录的独立 Chrome 中完成的 CDP 探测。M2-B 使用合成响应做离线回归，尚未执行真实原文烟雾验收。配置见 `config/ringdata_selectors.yaml`。

## 1. 列表只有索引信息

浏览器打开以下地址，关键词按 URL 编码。所有接口均由正常页面操作触发，程序只监听响应。

```text
https://www.ringdata.com/news/result?keywords={keyword}&featureDatabase=&media=&startTime={start}&endTime={end}&sortType=1
```

列表请求为 `POST /api/news/v1/ESQuery`。下表只列实测字段，省略未用于适配的内容。

| 位置 | 字段 | 含义 |
|---|---|---|
| 请求体 | `newsType`、`keywords`、`media` | 实测新闻类型为 1，媒体为空，关键词按窗口传入 |
| 请求体 | `startDate`、`endDate`、`sortType` | 两端日期均包含，默认按时间降序 |
| 请求体 | `from`、`pageSize` | 从 1 起的页号、实际每页条数 |
| 响应 | `data.esSearchResult.total` | 总命中数 |
| 响应 | `data.esSearchResult.esHitList` | 记录数组 |
| 数组元素 | `id`、`entity.title` | 提供方记录 ID、标题 |
| 数组元素 | `entity.media_name`、`entity.pub_time` | 媒体、发布时间 |
| 数组元素 | `entity.ctHighLight` | 高亮摘要，原样写入摘要字段 |

列表没有原文 URL。结果容器为 `.result-list`，记录行为 `.result-list .list-item`。搜索控件为 `.search-btn`。标题元素 `h3.title a.responsive-xs-title` 由 Vue 路由处理，实测 href 为空。标题缺失时，只有 DOM 行数与响应记录数一致才按位置补标题。没有可靠的记录 ID 时停止采集。

图表空态也会出现 `.el-empty.chart-empty`。仅看到 `.el-empty` 不能确认零命中。采集端需同时收到有效列表响应、总数为 0、记录数组为空且 DOM 无记录行。

已登录页面仍会调用 `POST /api/login/v1/userInfo/permission`，实测 HTTP 200 且业务码为 0。仅文档导航用 URL 判断登录跳转。XHR 和 fetch 依据 HTTP 401 或响应体中的登录失效信号判断。失效后等待人工恢复登录。

## 2. 详情页提供公开原文链接

将列表 ID 编码后填入 `https://www.ringdata.com/news/detail?id={id}`，由页面触发 `POST /api/news/v1/searchEntityById`。

| 响应字段 | 处理方式 |
|---|---|
| `data.url` | 原文链接，交给公开网页下载、gzip 归档和正文解析流程 |
| `data.title`、`data.mediaName`、`data.pubTime` | 详情标题、媒体和时间，可与索引核对 |
| `data.content` | 仅作死链参考，不作为公开原文入库 |

缺少有效原文链接时保留索引，不把摘要或详情文本计入验收篇数。诊断不保存原始响应头、账号、标题或正文样本。

## 3. 每页最多实测 50 条，时间排序仅支持降序

分页容器为 `.el-pagination`。点击 `.el-pagination .btn-next` 后，`from` 从 1 变为 2，实测前两页记录 ID 零重叠。探测成功要求记录集合变化，仅页码改变不足以证明翻页成功。

`.responsive-xs-select-total` 提供每页 20、30、50 条。选择“每页50条”后请求中的 `pageSize` 为 50，响应实际返回 50 条。配置中的 `selectors.page_size_option` 设为 `null` 可保留页面当前值。对 1,803 条结果，按每页 20 条计算需 91 页，按 50 条计算需 37 页。每个满页可承载的记录增加到 2.5 倍，详情访问量不变。

`.responsive-xs-select-sort` 只有“按时间降序”（1）和“按相关度”（2）。相关度排序不能替代时间升序。单日命中超过配置展示上限时标记 `partial_capacity`。默认配置的 10,000 条是工程阈值，现场只验证了前两页，未验证最深可翻页数。

## 4. 搜索日期为闭区间

| 起始日 | 结束日 | 命中数 |
|---|---|---:|
| 2026-11-01 | 2026-11-01 | 68 |
| 2026-11-02 | 2026-11-02 | 240 |
| 2026-11-01 | 2026-11-02 | 308 |

单日查询均有结果，且 68 + 240 = 308。锐研使用闭区间。CLI 输入的两端日期都包含在内。内部窗口为 `[start_date, end_exclusive)`，在客户端生成结果页地址时取 `startTime = start_date`、`endTime = end_exclusive - 1 day`。例如内部 11 月 1 日至 8 日前映射为 1 日至 7 日。直接探测使用用户输入的闭区间，不重复减一天。

## 5. 关键词包含关系仅在已核查范围内成立

核查窗口为 2026-11-01 至 2026-11-07。

| 短词 | 命中数 | 长词 | 命中数 | 记录级核查 |
|---|---:|---|---:|---|
| 送餐员 | 33 | 外卖送餐员 | 4 | 长词结果 4/4 均在短词集合内 |
| 外卖骑手 | 1,803 | 京东外卖骑手 | 5 | 尚未跨全页核对，保留两个词 |

命中量差异不能证明集合包含关系。第一组的 100% 只适用于此次窗口，不能直接推广到其他日期。后续应对完整结果集按记录 ID 比较。

## 四天吞吐估算

按单个详情标签页、连续运行 96 小时估算，可用时间为 345,600 秒。列表缺少原文链接，每条新索引通常需要一次详情访问。`detail_delay_seconds` 默认在 0.5 至 1.2 秒均匀抖动，平均 0.85 秒。仅 1,803 次详情等待就约需 25.5 分钟，另有导航、响应读取、重试及公开原文处理时间。

| 假设每条索引的有效平均耗时 | 四天可处理的索引数 |
|---:|---:|
| 2 秒 | 172,800 |
| 3 秒 | 115,200 |
| 5 秒 | 69,120 |

以上为情景估算。真实合格篇数还取决于可用时长、链接有效率、下载成功率和解析通过率。建议四天采集保持时间倒序和每页 50 条，按节律访问详情，同时异步下载已解析出的公开链接。先用真实短窗口的耗时和通过率校准估算。

## M2 现场验收

在已登录的项目独立 Chrome 保持打开时执行。

```powershell
.\.venv\Scripts\python.exe -m newscollector inspect-ringdata --keyword 外卖骑手 --start 2026-11-01 --end 2026-11-07
.\.venv\Scripts\python.exe -m newscollector m2-smoke --keyword 外卖骑手 --start 2026-11-01 --end 2026-11-07 --target-articles 20
```

检查 `data/diagnostics/ringdata_inspect.json` 的翻页与详情证据。烟雾命令最多处理 5 页，最多尝试目标篇数两倍的候选记录，每批最多 4 条。整页索引计入 `indexed`，新补齐链接计入 `details_resolved`，成功下载可解析文章计入 `downloaded`，解析质量通过计入 `accepted`。

验收看 `passed >= 20`、`mojibake = 0`、`unbalanced_quotes = 0`。结合 `sample_articles` 中的本地文章编号抽查归档与正文，尤其是嵌套引语。引号配对自检不能排除整段遗漏。
