# 人民网稿源年度覆盖记录

当前尚无正式采集结果。单关键词探测见[四站记录](web-news-discovery.md)，不据此判断能否替代人民日报图文数据库。

用户完成采集后可在项目根目录运行以下只读命令，计划名按实际值填写。

```powershell
$report = .\.venv\Scripts\python.exe -m newscollector audit --config config/rider_four_websites.yaml --plan rider-four-websites-2020-2026 --json | ConvertFrom-Json
$report.people_cn_provenance.rows | Format-Table
```

按索引日期分年，跨关键词合并相同索引，accepted 按验证通过的唯一目标计数。by_year 和 by_provenance 分别给出年度与稿源合计。结合 window_status 检查未完成窗口，缺行不能直接解释为零报道。

| 稿源分类 | 年份 | 索引数 | accepted 正文数 | 最早索引日期 | 最晚索引日期 |
|---|---|---:|---:|---|---|
| 待采集 | — | — | — | — | — |

本报 peoples_daily_main 与海外版 peoples_daily_overseas 分列，另列人民网主站 people_cn_main、地方频道 people_cn_local、他媒转载 external_repost 和来源不明 unknown_source。
