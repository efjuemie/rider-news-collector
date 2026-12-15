-- Frozen M1 schema with synthetic rows.

CREATE TABLE IF NOT EXISTS plans(
 plan_id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, config_json TEXT NOT NULL,
 config_hash TEXT NOT NULL, created_at TEXT NOT NULL,
 status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending', 'running', 'succeeded', 'retry_wait', 'needs_browser', 'waiting_auth', 'blocked_or_paywall', 'unavailable', 'needs_review', 'failed')));
CREATE TABLE IF NOT EXISTS executions(
 execution_id INTEGER PRIMARY KEY, plan_id INTEGER NOT NULL REFERENCES plans,
 started_at TEXT NOT NULL, ended_at TEXT, stop_reason TEXT, stats_json TEXT);
CREATE TABLE IF NOT EXISTS windows(
 window_id INTEGER PRIMARY KEY, plan_id INTEGER NOT NULL REFERENCES plans,
 keyword TEXT NOT NULL, start_date TEXT NOT NULL, end_exclusive TEXT NOT NULL,
 parent_id INTEGER REFERENCES windows, sort_order TEXT NOT NULL DEFAULT 'date_desc',
 reported_hits INTEGER, page_size INTEGER, next_page_no INTEGER NOT NULL DEFAULT 1,
 status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending', 'running', 'succeeded', 'retry_wait', 'needs_browser', 'waiting_auth', 'blocked_or_paywall', 'unavailable', 'needs_review', 'failed','split','partial_capacity')),
 error_msg TEXT, updated_at TEXT NOT NULL,
 CHECK(start_date < end_exclusive), UNIQUE(plan_id,keyword,start_date,end_exclusive,sort_order));

CREATE TABLE IF NOT EXISTS index_pages(
 page_id INTEGER PRIMARY KEY, window_id INTEGER NOT NULL REFERENCES windows,
 page_no INTEGER NOT NULL CHECK(page_no>0), record_count INTEGER NOT NULL,
 page_fingerprint TEXT NOT NULL, first_provider_id TEXT, last_provider_id TEXT,
 status TEXT NOT NULL CHECK(status IN ('pending', 'running', 'succeeded', 'retry_wait', 'needs_browser', 'waiting_auth', 'blocked_or_paywall', 'unavailable', 'needs_review', 'failed')), fetched_at TEXT NOT NULL,
 UNIQUE(window_id,page_no));
CREATE TABLE IF NOT EXISTS index_records(
 index_pk INTEGER PRIMARY KEY, provider TEXT NOT NULL, provider_id TEXT NOT NULL,
 title_raw TEXT NOT NULL, publisher_raw TEXT, date_raw TEXT, summary_raw TEXT,
 detail_url TEXT, original_url TEXT,
 detail_status TEXT NOT NULL DEFAULT 'pending' CHECK(detail_status IN ('pending', 'running', 'succeeded', 'retry_wait', 'needs_browser', 'waiting_auth', 'blocked_or_paywall', 'unavailable', 'needs_review', 'failed')),
 detail_attempts INTEGER NOT NULL DEFAULT 0, detail_error TEXT,
 first_seen_at TEXT NOT NULL, last_seen_at TEXT NOT NULL,
 UNIQUE(provider,provider_id));
CREATE TABLE IF NOT EXISTS query_hits(
 window_id INTEGER NOT NULL REFERENCES windows, page_no INTEGER NOT NULL,
 index_pk INTEGER NOT NULL REFERENCES index_records, keyword TEXT NOT NULL,
 position INTEGER NOT NULL, seen_at TEXT NOT NULL, UNIQUE(window_id,page_no,index_pk),
 FOREIGN KEY(window_id,page_no) REFERENCES index_pages(window_id,page_no)
 DEFERRABLE INITIALLY DEFERRED);
CREATE TABLE IF NOT EXISTS url_targets(
 target_id INTEGER PRIMARY KEY, original_url TEXT NOT NULL, canonical_url TEXT NOT NULL UNIQUE,
 final_url TEXT, domain TEXT NOT NULL,
 fetch_status TEXT NOT NULL DEFAULT 'pending' CHECK(fetch_status IN ('pending', 'running', 'succeeded', 'retry_wait', 'needs_browser', 'waiting_auth', 'blocked_or_paywall', 'unavailable', 'needs_review', 'failed')),
 attempts INTEGER NOT NULL DEFAULT 0, next_retry_at TEXT, last_status_code INTEGER,
 last_error TEXT, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS record_targets(
 index_pk INTEGER NOT NULL REFERENCES index_records, target_id INTEGER NOT NULL REFERENCES url_targets,
 link_source TEXT NOT NULL, UNIQUE(index_pk,target_id));
CREATE TABLE IF NOT EXISTS snapshots(
 snapshot_id INTEGER PRIMARY KEY, target_id INTEGER NOT NULL REFERENCES url_targets,
 content_hash TEXT NOT NULL, raw_path TEXT NOT NULL, encoding TEXT, status_code INTEGER,
 final_url TEXT, page_class TEXT NOT NULL, tls_insecure_fallback INTEGER NOT NULL DEFAULT 0,
 parse_status TEXT NOT NULL DEFAULT 'pending' CHECK(parse_status IN ('pending', 'running', 'succeeded', 'retry_wait', 'needs_browser', 'waiting_auth', 'blocked_or_paywall', 'unavailable', 'needs_review', 'failed')),
 parse_profile TEXT, fetched_at TEXT NOT NULL, UNIQUE(target_id,content_hash));
CREATE TABLE IF NOT EXISTS articles(
 article_id INTEGER PRIMARY KEY, target_id INTEGER NOT NULL REFERENCES url_targets,
 snapshot_id INTEGER NOT NULL REFERENCES snapshots, parser_name TEXT NOT NULL,
 parser_version TEXT NOT NULL, template_id TEXT, title TEXT, subtitle TEXT, content_raw TEXT NOT NULL,
 paragraphs_json TEXT NOT NULL, author_raw TEXT, source_raw TEXT, published_at_raw TEXT,
 section TEXT, edition TEXT, body_hash TEXT NOT NULL, quality_status TEXT NOT NULL,
 warnings_json TEXT NOT NULL, relevance_status TEXT NOT NULL DEFAULT 'unrated',
 updated_at TEXT NOT NULL,
 UNIQUE(target_id,parser_name,parser_version));
CREATE TABLE IF NOT EXISTS attempts(
 attempt_id INTEGER PRIMARY KEY, stage TEXT NOT NULL, ref_id INTEGER NOT NULL,
 execution_id INTEGER REFERENCES executions, error_type TEXT, error_msg TEXT,
 status_code INTEGER, duration_ms INTEGER, created_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS pending_windows ON windows(plan_id,status,start_date DESC,end_exclusive DESC,sort_order);
CREATE INDEX IF NOT EXISTS hits_record ON query_hits(index_pk);
CREATE INDEX IF NOT EXISTS links_target ON record_targets(target_id);
CREATE INDEX IF NOT EXISTS pending_fetch ON url_targets(fetch_status,next_retry_at,domain);
CREATE INDEX IF NOT EXISTS pending_parse ON snapshots(parse_status);
CREATE INDEX IF NOT EXISTS pending_detail ON index_records(detail_status);
CREATE INDEX IF NOT EXISTS attempt_ref ON attempts(stage,ref_id);
CREATE INDEX IF NOT EXISTS execution_plan ON executions(plan_id,ended_at);

INSERT INTO plans VALUES(1,'old','{}','hash','then','pending');
INSERT INTO executions VALUES(2,1,'then','later','done','{}');
INSERT INTO windows(window_id,plan_id,keyword,start_date,end_exclusive,parent_id,updated_at)
VALUES(7,1,'外卖骑手','2026-11-01','2026-12-01',NULL,'then'),
      (8,1,'外卖骑手','2026-11-01','2026-11-16',7,'then');
INSERT INTO index_records(index_pk,provider,provider_id,title_raw,first_seen_at,last_seen_at,original_url)
VALUES(4,'ringdata','key','原题','then','then','https://example.org/news');
INSERT INTO index_pages VALUES(3,8,1,1,'digest','key','key','succeeded','then');
INSERT INTO query_hits VALUES(8,1,4,'外卖骑手',1,'then');
INSERT INTO url_targets VALUES(5,'https://example.org/news','https://example.org/news',
 'https://example.org/news','example.org','succeeded',1,NULL,200,NULL,'then');
INSERT INTO record_targets VALUES(4,5,'original_url');
INSERT INTO snapshots VALUES(6,5,'hash','raw.gz','utf-8',200,'https://example.org/news','article',0,'succeeded','test','then');
INSERT INTO articles VALUES(9,5,6,'test','1',NULL,'标题','副题','原文','["原文"]','作者','来源','日期',
 '栏目','版次','hash','accepted','[]','unrated','then');
INSERT INTO attempts VALUES(1,'fetch',5,2,NULL,NULL,200,10,'then');
