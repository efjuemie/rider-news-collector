# 人民网能否补足《人民日报》稿件

**当前结论待定。** W3 只验证统计方法。下表留给用户完成 `people_cn` 真实采集后填写，旧图文库继续暂停。统计区间为北京时间 2020-01-01 至 2026-11-30，2026 年只覆盖前 11 个月。

## 开发期观察

据 [2026-12-15 只读探测记录](web-news-discovery.md)，精确词“外卖骑手”全时段返回 7,700 条检索命中，2025 年 1 月窗口返回 611 条，出现“人民网－人民日报”“人民网－《人民日报》”及“人民网－河北频道”等来源。该词在 2020 年窗口返回 0，需关注早期索引缺口。以上仅是单词检索端的观察，无法推算各年本报全文数量、覆盖率或真实零报道。

## 生成年度 × 稿源表

完成人民网采集并退出采集进程后，在项目根目录的 PowerShell 中运行。第一条可单独查看完整 JSON，第二段读取同一份审计口径并排列表格。

```powershell
.\.venv\Scripts\python.exe -m newscollector audit --config .\config\rider_four_websites.yaml --plan rider-four-websites-2020-2026 --json
```

```powershell
$report = .\.venv\Scripts\python.exe -m newscollector audit --config .\config\rider_four_websites.yaml --plan rider-four-websites-2020-2026 --json | ConvertFrom-Json
$report.sources.people_cn
$report.people_cn_provenance.rows | Sort-Object year,provenance_class | Format-Table year,provenance_class,indexed_records,accepted_articles,earliest_date,latest_date -AutoSize
$report.people_cn_provenance.by_year
$report.people_cn_provenance.by_provenance
```

将 `rows` 逐行填入下表，记录运行日期和未完成窗口。`by_year`、`by_provenance` 分别用于核对年度和分类合计。年份、最早和最晚日期取索引日期，无法判定的年份记 `unknown`。索引按 `index_pk` 跨关键词计一次，正文按核验通过的唯一目标计一次。缺行不能填零，检索命中量也不能充当报纸出版总量。

| 年份 | 稿源分类 | 索引数 | accepted 正文数 | 最早索引日期 | 最晚索引日期 |
|---|---|---:|---:|---|---|
| 待采集 | — | — | — | — | — |

## 稿源判定

优先采用正文来源行 `original_source`，缺少有效来源时参考索引 `publisher_raw`。仅凭人民网域名或正文提及“人民日报”不能认定本报稿。所有记录保留 `source_id=people_cn`。网站转载仍为 `website`，只有核实电子报原页和版次证据才可记 `newspaper`。

| 分类 | 归类依据 |
|---|---|
| `peoples_daily_main` | 明确署为《人民日报》本报，单独评估 |
| `peoples_daily_overseas` | 明确署为《人民日报海外版》，与本报分列 |
| `people_cn_main` | 人民网主站署源，无地方频道证据 |
| `people_cn_local` | 人民网地方频道署源或相应频道证据 |
| `external_repost` | 其他明确来源的转载，含不能直接归为本报的客户端署源 |
| `unknown_source` | 无可用来源或频道证据，保留待核 |

## 是否永久停用旧图文库

1. 对照 `sources.people_cn` 和 `window_audit.csv` 逐词检查未完成、受限、`partial_capacity` 及 `needs_review` 窗口。记录受影响年份和可能缺口。
2. 单独检查本报各年有效篇数、日期跨度、空档和未通过原因。抽核稿头、日期、标题、版次与原文，尽可能用已知本报样本核对漏检，尤其关注 2020 年。海外版、主站稿和转载不能替代本报样本。
3. 若各研究年份和关键时段均满足研究设计，来源可复核、缺口可解释，且研究无需原版面等网站缺失信息，用户可记录依据并决定永久停用。若仍有系统性空档、来源冲突或原版证据需求，保留待评估结论和缺口清单。审计不会自动恢复、迁移或删除 `people_daily` 数据。
