import sqlite3
from datetime import datetime, timezone
from enum import StrEnum
from pathlib import Path


class TaskStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    RETRY_WAIT = "retry_wait"
    NEEDS_BROWSER = "needs_browser"
    WAITING_AUTH = "waiting_auth"
    BLOCKED_OR_PAYWALL = "blocked_or_paywall"
    UNAVAILABLE = "unavailable"
    NEEDS_REVIEW = "needs_review"
    FAILED = "failed"


STATES = ", ".join(repr(s.value) for s in TaskStatus)
WINDOWS_SQL = f"""CREATE TABLE IF NOT EXISTS windows(
 window_id INTEGER PRIMARY KEY, plan_id INTEGER NOT NULL REFERENCES plans,
 keyword TEXT NOT NULL, start_date TEXT NOT NULL, end_exclusive TEXT NOT NULL,
 parent_id INTEGER REFERENCES windows, sort_order TEXT NOT NULL DEFAULT 'date_desc',
 reported_hits INTEGER, page_size INTEGER, next_page_no INTEGER NOT NULL DEFAULT 1,
 status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ({STATES},'split','partial_capacity')),
 error_msg TEXT, updated_at TEXT NOT NULL,
 source_id TEXT NOT NULL DEFAULT 'ringdata', pagination_state_json TEXT,
 next_retry_at TEXT, retry_count INTEGER NOT NULL DEFAULT 0,
 CHECK(start_date < end_exclusive), UNIQUE(plan_id,source_id,keyword,start_date,end_exclusive,sort_order));
"""
SCHEMA = f"""
CREATE TABLE IF NOT EXISTS plans(
 plan_id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, config_json TEXT NOT NULL,
 config_hash TEXT NOT NULL, created_at TEXT NOT NULL,
 status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ({STATES})));
CREATE TABLE IF NOT EXISTS executions(
 execution_id INTEGER PRIMARY KEY, plan_id INTEGER NOT NULL REFERENCES plans,
 started_at TEXT NOT NULL, ended_at TEXT, stop_reason TEXT, stats_json TEXT);
{WINDOWS_SQL}
CREATE TABLE IF NOT EXISTS index_pages(
 page_id INTEGER PRIMARY KEY, window_id INTEGER NOT NULL REFERENCES windows,
 page_no INTEGER NOT NULL CHECK(page_no>0), record_count INTEGER NOT NULL,
 page_fingerprint TEXT NOT NULL, first_provider_id TEXT, last_provider_id TEXT,
 status TEXT NOT NULL CHECK(status IN ({STATES})), fetched_at TEXT NOT NULL,
 UNIQUE(window_id,page_no));
CREATE TABLE IF NOT EXISTS index_records(
 index_pk INTEGER PRIMARY KEY, provider TEXT NOT NULL, provider_id TEXT NOT NULL,
 title_raw TEXT NOT NULL, publisher_raw TEXT, date_raw TEXT, summary_raw TEXT,
 detail_url TEXT, original_url TEXT,
 detail_status TEXT NOT NULL DEFAULT 'pending' CHECK(detail_status IN ({STATES})),
 detail_attempts INTEGER NOT NULL DEFAULT 0, detail_error TEXT,
 next_retry_at TEXT, detail_retry_count INTEGER NOT NULL DEFAULT 0,
 first_seen_at TEXT NOT NULL, last_seen_at TEXT NOT NULL,
 source_id TEXT NOT NULL DEFAULT 'ringdata', carrier TEXT NOT NULL DEFAULT 'unknown',
 edition_raw TEXT, author_raw TEXT, UNIQUE(provider,provider_id));
CREATE TABLE IF NOT EXISTS query_hits(
 window_id INTEGER NOT NULL REFERENCES windows, page_no INTEGER NOT NULL,
 index_pk INTEGER NOT NULL REFERENCES index_records, keyword TEXT NOT NULL,
 position INTEGER NOT NULL, seen_at TEXT NOT NULL, observed_detail_url TEXT, UNIQUE(window_id,page_no,index_pk),
 FOREIGN KEY(window_id,page_no) REFERENCES index_pages(window_id,page_no)
 DEFERRABLE INITIALLY DEFERRED);
CREATE TABLE IF NOT EXISTS url_targets(
 target_id INTEGER PRIMARY KEY, original_url TEXT NOT NULL, canonical_url TEXT NOT NULL UNIQUE,
 final_url TEXT, domain TEXT NOT NULL,
 fetch_status TEXT NOT NULL DEFAULT 'pending' CHECK(fetch_status IN ({STATES})),
 attempts INTEGER NOT NULL DEFAULT 0, next_retry_at TEXT, last_status_code INTEGER,
 retry_count INTEGER NOT NULL DEFAULT 0, last_error TEXT, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS record_targets(
 index_pk INTEGER NOT NULL REFERENCES index_records, target_id INTEGER NOT NULL REFERENCES url_targets,
 link_source TEXT NOT NULL, UNIQUE(index_pk,target_id));
CREATE TABLE IF NOT EXISTS snapshots(
 snapshot_id INTEGER PRIMARY KEY, target_id INTEGER NOT NULL REFERENCES url_targets,
 content_hash TEXT NOT NULL, raw_path TEXT NOT NULL, encoding TEXT, status_code INTEGER,
 final_url TEXT, page_class TEXT NOT NULL, tls_insecure_fallback INTEGER NOT NULL DEFAULT 0,
 parse_status TEXT NOT NULL DEFAULT 'pending' CHECK(parse_status IN ({STATES})),
 parse_profile TEXT, fetched_at TEXT NOT NULL, UNIQUE(target_id,content_hash));
CREATE TABLE IF NOT EXISTS articles(
 article_id INTEGER PRIMARY KEY, target_id INTEGER NOT NULL REFERENCES url_targets,
 snapshot_id INTEGER NOT NULL REFERENCES snapshots, parser_name TEXT NOT NULL,
 parser_version TEXT NOT NULL, template_id TEXT, title TEXT, subtitle TEXT, content_raw TEXT NOT NULL,
 paragraphs_json TEXT NOT NULL, author_raw TEXT, source_raw TEXT, published_at_raw TEXT,
 section TEXT, edition TEXT, body_hash TEXT NOT NULL, quality_status TEXT NOT NULL,
 warnings_json TEXT NOT NULL, relevance_status TEXT NOT NULL DEFAULT 'unrated',
 updated_at TEXT NOT NULL,
 intro_title TEXT, carrier TEXT NOT NULL DEFAULT 'unknown', source_id TEXT NOT NULL DEFAULT 'ringdata',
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
"""


def as_utc(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def utc_stamp(value):
    return as_utc(value).isoformat(timespec="microseconds")


def migrate(db: sqlite3.Connection):
    if db.in_transaction:
        raise RuntimeError("migrate() must be called outside an active transaction")
    db.create_function("utc_stamp", 1, utc_stamp, deterministic=True)
    changed = False
    added_hit_status = False
    source = "TEXT NOT NULL DEFAULT 'ringdata'"
    carrier = "TEXT NOT NULL DEFAULT 'unknown'"
    counter = "INTEGER NOT NULL DEFAULT 0"
    additions = {
        "snapshots": dict(identity_json="TEXT"),
        "record_targets": dict(verified_snapshot_id="INTEGER", verify_status="TEXT",
                               verify_carrier="TEXT", verify_warnings_json="TEXT"),
        "url_targets": dict(retry_count=counter),
        "query_hits": dict(observed_detail_url="TEXT", hit_status="TEXT", error_msg="TEXT"),
        "windows": dict(source_id=source, pagination_state_json="TEXT", next_retry_at="TEXT", retry_count=counter),
        "index_records": dict(source_id=source, carrier=carrier, edition_raw="TEXT", author_raw="TEXT",
                              next_retry_at="TEXT", detail_retry_count=counter),
        "articles": dict(intro_title="TEXT", carrier=carrier, source_id=source, images_json="TEXT NOT NULL DEFAULT '[]'"),
    }
    legacy = ("plan_id", "keyword", "start_date", "end_exclusive", "sort_order")
    legacy_indexes = {
        idx[1] for idx in db.execute("PRAGMA index_list(windows)") if idx[2]
        and tuple(col[0] for col in db.execute("SELECT name FROM pragma_index_info(?) ORDER BY seqno", (idx[1],))) == legacy
    }
    # SQLite requires disabling FK enforcement before BEGIN for a parent table rebuild.
    if legacy_indexes:
        db.execute("PRAGMA foreign_keys=OFF")
    try:
        with db:
            db.execute("BEGIN IMMEDIATE")
            for table, fields in additions.items():
                existing = {r[1] for r in db.execute(f"PRAGMA table_info({table})")}
                for name, definition in fields.items():
                    if name not in existing:
                        changed = True
                        if table == "query_hits" and name == "hit_status":
                            added_hit_status = True
                        db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
                        # Legacy HTTP attempts include short retries. Reserve one scheduled retry
                        # for prior failures, leaving never-requested cooldown rows at zero.
                        if table == "url_targets" and name == "retry_count":
                            db.execute("""UPDATE url_targets SET retry_count=1
                                WHERE fetch_status='retry_wait' AND attempts>0""")
                        if name == "detail_retry_count":
                            db.execute("""UPDATE index_records SET detail_retry_count=1
                                WHERE detail_status='retry_wait' AND detail_attempts>0""")
                if table in ("windows", "index_records", "url_targets"):
                    db.execute(f"""UPDATE {table} SET next_retry_at=utc_stamp(next_retry_at)
                        WHERE next_retry_at IS NOT NULL AND next_retry_at!=utc_stamp(next_retry_at)""")
            if added_hit_status:
                from ..index.newspapers.gmw import parse_pubtime

                # Attempts identify a plan, not the window that supplied the bad date.
                db.create_function("valid_pubtime", 1, lambda raw: parse_pubtime(raw) is not None)
                db.execute("""WITH errors AS (
                    SELECT a.ref_id AS index_pk,e.plan_id,a.error_msg
                    FROM attempts a LEFT JOIN executions e USING(execution_id)
                    WHERE a.stage='detail' AND a.error_type='InvalidDate'
                ), candidates AS (
                    SELECT DISTINCT h.index_pk,w.plan_id,i.detail_error
                    FROM query_hits h JOIN windows w USING(window_id) JOIN index_records i USING(index_pk)
                    WHERE i.provider='gmw_gmrb' AND i.detail_status='needs_review'
                        AND i.detail_error LIKE 'invalid_date%' AND NOT valid_pubtime(i.date_raw)
                        AND NOT EXISTS (SELECT 1 FROM record_targets r WHERE r.index_pk=h.index_pk)
                ), evidence AS (
                    SELECT c.*,count(*) OVER (PARTITION BY index_pk) AS possible_plans FROM candidates c
                )
                UPDATE query_hits AS h SET hit_status='invalid_date',
                    error_msg=coalesce(e.error_msg,c.detail_error,'invalid_date')
                FROM evidence c JOIN windows w ON w.plan_id=c.plan_id
                LEFT JOIN errors e ON e.index_pk=c.index_pk AND (e.plan_id=c.plan_id
                    OR (e.plan_id IS NULL AND c.possible_plans=1))
                WHERE h.window_id=w.window_id AND h.index_pk=c.index_pk AND
                    (e.index_pk IS NOT NULL OR c.possible_plans=1)""")
            if legacy_indexes:
                objects = db.execute("""SELECT name,sql FROM sqlite_master WHERE tbl_name='windows'
                    AND type IN ('index','trigger') AND sql IS NOT NULL""").fetchall()
                db.execute(WINDOWS_SQL.replace("IF NOT EXISTS windows(", "windows_m3("))
                columns = ",".join(r[1] for r in db.execute("PRAGMA table_info(windows)"))
                db.execute(f"INSERT INTO windows_m3({columns}) SELECT {columns} FROM windows")
                db.execute("DROP TABLE windows")
                db.execute("ALTER TABLE windows_m3 RENAME TO windows")
                for name, sql in objects:
                    if name not in legacy_indexes:
                        db.execute(sql)
            if changed or legacy_indexes:
                if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                    raise sqlite3.IntegrityError("Integrity check failed during migration")
                if db.execute("PRAGMA foreign_key_check").fetchone():
                    raise sqlite3.IntegrityError("Foreign key violation during migration")
    finally:
        if legacy_indexes:
            db.execute("PRAGMA foreign_keys=ON")


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, isolation_level=None)
    db.row_factory = sqlite3.Row
    try:
        db.executescript("PRAGMA busy_timeout=10000; PRAGMA journal_mode=WAL; PRAGMA foreign_keys=ON;" + SCHEMA)
        migrate(db)
    except BaseException:
        db.close()
        raise
    return db
