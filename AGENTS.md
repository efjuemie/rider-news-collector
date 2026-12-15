# rider-news-collector

## 1. 项目与平台
Windows 10/11 PowerShell 优先，路径用 pathlib，保持 macOS 可移植性。
Python 3.11+，asyncio 单进程异步。

## 2. 锁定技术栈
- 浏览与下载用 playwright（连接本机 Chrome CDP）、httpx、charset-normalizer。
- 解析用 trafilatura（bare_extraction，deduplicate=False）、gne（每次新建实例，normalize=False）、lxml。
- 存储用 sqlite3（WAL + 单实例 PID/文件锁）。
- CLI、配置与导出用 typer、rich、pyyaml、pyarrow。
- 测试用 pytest、pytest-asyncio、respx。

## 3. 目录布局
```text
config/{default,keywords,ringdata_selectors,media_templates}.yaml
scripts/launch_chrome_win.ps1
src/newscollector/{__init__,__main__,cli,config,lock,archive,runner,monitor,export}.py
src/newscollector/db/{schema,repository}.py
src/newscollector/index/{base,planner,ringdata_cdp,importer}.py
src/newscollector/fetch/{downloader,encoding,classifier,browser_fallback}.py
src/newscollector/parse/{base,trafilatura_engine,gne_engine,template_engine,pipeline}.py
tests/{fixtures,unit,integration}/
docs/
```

## 4. 数据契约
SQLite WAL，foreign_keys=ON，busy_timeout=10000。10 张核心表与 attempts 审计表如下。
```text
plans(plan_id, name UNIQUE, config_json, config_hash, created_at, status)
executions(execution_id, plan_id, started_at, ended_at, stop_reason, stats_json)
windows(window_id, plan_id, keyword, start_date, end_exclusive, parent_id, sort_order, reported_hits, page_size, next_page_no, status, error_msg, updated_at) UNIQUE (plan_id, keyword, start_date, end_exclusive, sort_order)
index_pages(page_id, window_id, page_no, record_count, page_fingerprint, first_provider_id, last_provider_id, status, fetched_at) UNIQUE (window_id, page_no)
index_records(index_pk, provider, provider_id, title_raw, publisher_raw, date_raw, summary_raw, detail_url, original_url, detail_status, detail_attempts, detail_error, first_seen_at, last_seen_at) UNIQUE (provider, provider_id)
query_hits(window_id, page_no, index_pk, keyword, position, seen_at) UNIQUE (window_id, page_no, index_pk)
url_targets(target_id, original_url, canonical_url UNIQUE, final_url, domain, fetch_status, attempts, next_retry_at, last_status_code, last_error, updated_at)
record_targets(index_pk, target_id, link_source) UNIQUE (index_pk, target_id)
snapshots(snapshot_id, target_id, content_hash, raw_path, encoding, status_code, final_url, page_class, tls_insecure_fallback, parse_status, parse_profile, fetched_at) UNIQUE (target_id, content_hash)
articles(article_id, target_id, snapshot_id, parser_name, parser_version, template_id, title, subtitle, content_raw, paragraphs_json, author_raw, source_raw, published_at_raw, section, edition, body_hash, quality_status, warnings_json, relevance_status, updated_at) UNIQUE (target_id, parser_name, parser_version)
attempts(attempt_id, stage, ref_id, execution_id, error_type, error_msg, status_code, duration_ms, created_at)
```
统一状态枚举为 `pending / running / succeeded / retry_wait / needs_browser / waiting_auth / blocked_or_paywall / unavailable / needs_review / failed`。

## 5. 学术底线与工程规范
- 严禁全角转半角、脱敏改写、用摘要冒充正文。保留原始段落顺序、中文标点及嵌套引语。
- 所有响应体均用 gzip 原子归档。不同媒体转载不去重。爬虫期不做相关性过滤，relevance_status 默认 unrated。
- 尽量不修改 AGENTS.md。严禁读取 data/、logs/、.local/、exports/ 下的大文件。
- HTML fixture 不超过 10KB，须标明 synthetic。优先单模块测试 `pytest tests/unit/test_xxx.py -q --tb=short`。
- 外部页面定位连续失败 2 次立即停止，输出不超过 50 行的诊断 JSON。

## 6. P1/P2 严禁实现项
- 禁止引入 Scrapy、Newspaper4k、PostgreSQL。
- 禁止分布式锁、租约、心跳、lease_owner、lease_until、claim_token。
- 禁止 Web UI（FastAPI/前端面板）。
- 禁止 XLSX 分段导出。
- 禁止报纸电子版逐日目录爬虫及 daily_coverage 表。
- 禁止主题建模、信源识别或大模型相关性打标。
