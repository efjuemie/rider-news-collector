import hashlib
import json
import sqlite3
from contextlib import contextmanager
from dataclasses import fields, replace
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import parse_qsl, quote, urlsplit

from ..archive import HtmlArchive, decompress_http_body
from ..config import Config, validate_config_urls
from ..fetch.downloader import FetchResult, Snapshot, canonicalize_url
from ..index.base import IndexPageResult, IndexRecordInput, PaginationDrift, validate_page_count
from ..index.importer import has_credentials, safe_diagnostic, valid_url
from ..index.newspapers.cyol import CyolPage
from ..index.newspapers.gmw import GmwPage
from ..index.newspapers.people_daily import checked_document
from ..index.newspapers.web_common import WebPage
from ..index.planner import Window, bisect_window
from ..parse.base import ParseResult
from .schema import TaskStatus, connect, utc_stamp


def now():
    return utc_stamp(datetime.now(timezone.utc))


def _usable_detail(source, carrier, url):
    url = (url or "").strip()
    if not valid_url(url):
        return None
    parts = urlsplit(url)
    host = parts.hostname
    if source == "people_daily":
        if carrier == "website":
            return url if host.endswith(".people.com.cn") and host != "data.people.com.cn" else None
        for key, value in parse_qsl(parts.query, keep_blank_values=True):
            if key.lower() in ("position", "pageno") and not (
                    value.isascii() and value.isdecimal() and (key.lower() == "position" or value.strip("0"))):
                return None
        return url if (parts.scheme, host, parts.path) == (
            "https", "data.people.com.cn", "/rmrb/pd.html") else None
    domains = {"workercn_grrb": "workercn.cn", "cyol_zgqnb": "cyol.com", "gmw_gmrb": "gmw.cn"}
    domain = domains.get(source)
    if domain and host != domain and not host.endswith("." + domain):
        return None
    return url


class Repository:
    def __init__(self, db_path: Path, *, readonly=False):
        self.readonly = readonly
        if readonly:
            self.db = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)
            self.db.row_factory = sqlite3.Row
            self.db.execute("PRAGMA foreign_keys=ON")
            self.db.execute("BEGIN")
            if "hit_status" not in {r[1] for r in self.db.execute("PRAGMA table_info(query_hits)")}:
                for name in ("_hits", "_links", "scope", "_parse_tasks", "tasks"):
                    setattr(self, name, getattr(self, name).replace(" AND h.hit_status IS NULL", ""))
        else:
            self.db = connect(db_path)
        self.db.create_function("usable_detail", 3, _usable_detail, deterministic=True)

    def close(self):
        self.db.close()

    @contextmanager
    def transaction(self):
        self.db.execute("BEGIN IMMEDIATE")
        with self.db:
            yield self.db.execute

    def create_plan(self, name: str, config: Config, windows=()) -> int:
        validate_config_urls(config.newspapers)
        validate_config_urls(json.loads(config.config_json))
        with self.transaction() as execute:
            plan_id = execute("""INSERT INTO plans(name,config_json,config_hash,created_at)
                                 VALUES(?,?,?,?)""",
                              (name, config.config_json, config.config_hash, now())).lastrowid
            self._insert_windows(plan_id, windows)
            return plan_id

    def get_plan(self, name: str):
        return self.db.execute("SELECT * FROM plans WHERE name=?", (name,)).fetchone()

    def create_execution(self, plan_id: int) -> int:
        with self.transaction() as execute:
            execute("UPDATE plans SET status='running' WHERE plan_id=?", (plan_id,))
            return execute("INSERT INTO executions(plan_id,started_at) VALUES(?,?)",
                           (plan_id, now())).lastrowid

    def finish_execution(self, execution_id: int, stop_reason: str, stats: dict,
                         status: str = "succeeded"):
        with self.transaction() as execute:
            execute("UPDATE executions SET ended_at=?,stop_reason=?,stats_json=? WHERE execution_id=?",
                    (now(), stop_reason, json.dumps(stats, ensure_ascii=False), execution_id))
            execute("""UPDATE plans SET status=? WHERE plan_id=(
                    SELECT plan_id FROM executions WHERE execution_id=?)""", (status, execution_id))

    def _insert_windows(self, plan_id, windows, parent_id=None):
        self.db.executemany("""INSERT INTO windows(
            plan_id,source_id,keyword,start_date,end_exclusive,sort_order,parent_id,updated_at)
            VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(plan_id,source_id,keyword,start_date,end_exclusive,sort_order)
            DO NOTHING""", ((plan_id, w.source_id, w.keyword, w.start_date.isoformat(),
                             w.end_exclusive.isoformat(), w.sort_order, parent_id, now()) for w in windows))

    def upsert_windows(self, plan_id: int, windows):
        with self.transaction():
            before = self.db.total_changes
            self._insert_windows(plan_id, windows)
            added = self.db.total_changes - before
            if added:
                self.db.execute("UPDATE plans SET status='pending' WHERE plan_id=?", (plan_id,))
            return added

    def list_pending_windows(self, plan_id: int, source_id: str | None = None):
        return self.db.execute("""SELECT * FROM windows WHERE plan_id=? AND status='pending'
            AND (? IS NULL OR source_id=?) ORDER BY start_date DESC,end_exclusive DESC,sort_order ASC""",
            (plan_id, source_id, source_id)).fetchall()

    def split_window(self, window_id: int, reported_hits=None):
        with self.transaction() as execute:
            row = execute("""SELECT * FROM windows WHERE window_id=?
                          AND status IN ('pending','running')""", (window_id,)).fetchone()
            if not row:
                raise ValueError("Window cannot be split")
            window = Window(row["keyword"], date.fromisoformat(row["start_date"]),
                            date.fromisoformat(row["end_exclusive"]), row["sort_order"], row["source_id"])
            children = bisect_window(window)
            execute("""UPDATE windows SET status='split',reported_hits=coalesce(?,reported_hits),
                       updated_at=? WHERE window_id=?""", (reported_hits, now(), window_id))
            self._insert_windows(row["plan_id"], children, window_id)
            if execute("SELECT count(*) FROM windows WHERE parent_id=?", (window_id,)).fetchone()[0] != 2:
                raise ValueError("Conflicting child window")

    def _link_target(self, pk, target, window, record, stamp):
        row = self.db.execute("SELECT link_source FROM record_targets WHERE index_pk=? AND target_id=?",
                              (pk, target)).fetchone()
        evidence = {"plans": {}}
        if row:
            if row[0].lstrip().startswith("{"):
                evidence = json.loads(row[0])
            else:
                evidence["legacy"] = row[0]
        plan = str(window["plan_id"])
        observed = evidence["plans"].get(plan, {})
        if isinstance(observed, str):  # Earlier M1 stored just the URL for each plan.
            observed = {"original_url": observed}
        observed.setdefault("source", "original_url" if record.original_url else "detail_url")
        observed.setdefault("first_seen_at", stamp)
        observed["last_seen_at"] = stamp
        for field in ("original_url", "publisher_raw", "date_raw", "detail_url", "title_raw", "summary_raw"):
            if not observed.get(field):
                observed[field] = getattr(record, field)
        keywords = observed.setdefault("keywords", [])
        if window["keyword"] not in keywords:
            keywords.append(window["keyword"])
        evidence["plans"][plan] = observed
        self.db.execute("""INSERT INTO record_targets(index_pk,target_id,link_source,verify_status)
            VALUES(?,?,?,?) ON CONFLICT(index_pk,target_id) DO UPDATE SET link_source=excluded.link_source""",
            (pk, target, json.dumps(evidence, ensure_ascii=False, separators=(",", ":")),
             None if record.source_id == "ringdata" else "pending"))

    @staticmethod
    def _direct_key(record):
        # M3 WorkerCN details are public paper links with an existing HTTP key.
        if record.source_id == "workercn_grrb":
            return canonicalize_url(record.detail_url)
        parts = (record.source_id, record.provider, record.provider_id)
        return "direct://" + "/".join(quote(part, safe="") for part in parts)

    def _store_target(self, pk, window, r, stamp):
        url = r.original_url or r.detail_url
        if not valid_url(url):
            raise ValueError("Invalid target URL")
        canonical = canonicalize_url(url) if r.original_url else self._direct_key(r)
        if r.original_url and r.source_id != "ringdata":
            # A paper ID survives changes to the search/referral parameters.
            existing = self.db.execute("""SELECT target_id FROM record_targets
                WHERE index_pk=? AND EXISTS (
                    SELECT 1 FROM json_each(CASE WHEN json_valid(link_source) THEN link_source END, '$.plans')
                    WHERE type='object' AND json_extract(value,'$.source')='original_url')
                ORDER BY target_id LIMIT 1""", (pk,)).fetchone()
            if existing:
                self._link_target(pk, existing[0], window, r, stamp)
                return existing[0]
        target = self.db.execute("""INSERT INTO url_targets(original_url,canonical_url,domain,updated_at)
            VALUES(?,?,?,?) ON CONFLICT(canonical_url) DO UPDATE SET updated_at=excluded.updated_at
            RETURNING target_id""", (url, canonical, urlsplit(url).hostname, stamp)).fetchone()[0]
        self._link_target(pk, target, window, r, stamp)
        return target

    def commit_index_page(self, window_id: int, page: IndexPageResult, *, execution_id=None):
        with self.pagination_guard(window_id):
            self._commit_index_page(window_id, page, execution_id=execution_id)

    @contextmanager
    def pagination_guard(self, window_id: int):
        """Flag drift during fetch or commit without holding a transaction across I/O."""
        try:
            yield
        except PaginationDrift as exc:
            # Keep the review flag even though all page writes rolled back.
            with self.transaction() as execute:
                execute("""UPDATE windows SET status='needs_review',error_msg=?,updated_at=?
                           WHERE window_id=?""", (str(exc), now(), window_id))
            raise

    def _commit_index_page(self, window_id: int, page: IndexPageResult, *, execution_id=None):
        ids = [r.provider_id for r in page.records]
        stamp, number = now(), page.page_no
        with self.transaction() as execute:
            window = execute("SELECT * FROM windows WHERE window_id=?", (window_id,)).fetchone()
            if not window or number < 1:
                raise ValueError("Invalid window or page")
            source = window["source_id"]
            if source in ("workercn_grrb", "people_daily", "cyol_zgqnb") and window["next_page_no"] > 1:
                for field in ("reported_hits", "page_size"):
                    value = getattr(page, field)
                    if value is not None and window[field] is not None and value != window[field]:
                        raise PaginationDrift(f"Changed {field} during pagination")
            if window["status"] == "needs_review" and number >= window["next_page_no"]:
                # Legacy RingData explicitly confirms EOF without a count or a data page.
                # Retain the diagnostic and cursor; never append a page during review.
                if (source == "ringdata" and window["error_msg"] == "Page fingerprint drift"
                        and number == window["next_page_no"] and not ids and page.is_last and page.empty_confirmed
                        and window["reported_hits"] is None and page.reported_hits is None
                        and window["page_size"] is None and page.page_size is None):
                    execute("UPDATE windows SET status='succeeded',updated_at=? WHERE window_id=?", (stamp, window_id))
                    return
                raise ValueError("Cannot append to needs_review window")
            records = []
            for record in page.records:
                if has_credentials(record.original_url) or has_credentials(record.detail_url):
                    raise ValueError("Sensitive index URL")
                if record.source_id not in ("ringdata", source):
                    raise ValueError("Record source_id conflicts with window source_id")
                if record.provider not in ("ringdata", source):
                    raise ValueError("Record provider conflicts with source_id")
                records.append(replace(record, source_id=source, provider=source))
            web_raw = isinstance(page, WebPage) and bool(page.raw_ids)
            web_eof = (isinstance(page, WebPage) and not ids and page.is_last and number > 1
                       and page.reported_hits == window["reported_hits"] and page.page_size == window["page_size"]
                       and page.page_size and 0 < (page.reported_hits or 0) <= (number - 1) * page.page_size)
            if not ids and not web_raw and not web_eof:
                if (window["reported_hits"] or 0) > 0 or (page.reported_hits or 0) > 0:
                    if source != "ringdata":
                        raise PaginationDrift("Incomplete page with positive reported_hits")
                    raise ValueError("Empty page conflicts with positive reported_hits")
                if page.empty_confirmed is not True:
                    raise ValueError("Empty page requires empty_confirmed=True")
            fingerprint = page.page_fingerprint
            replay = number < window["next_page_no"]
            if replay:
                prior = execute("SELECT page_fingerprint FROM index_pages WHERE window_id=? AND page_no=?",
                                (window_id, number)).fetchone()
                if not prior or prior[0] != fingerprint:
                    raise PaginationDrift("Page fingerprint drift")
                # A corrected hit and its URL association must become visible together.
                for position, r in enumerate(records, 1):
                    if isinstance(page, GmwPage):
                        if position in page.invalid_dates:
                            continue
                        corrected = execute("""UPDATE query_hits SET hit_status=NULL,error_msg=NULL,observed_detail_url=?
                            WHERE window_id=? AND page_no=? AND hit_status='invalid_date'
                            AND index_pk=(SELECT index_pk FROM index_records WHERE provider=? AND provider_id=?)
                            RETURNING index_pk""", (r.detail_url, window_id, number, r.provider, r.provider_id)).fetchone()
                        if corrected:
                            execute("""UPDATE index_records SET date_raw=?,detail_error=NULL,detail_status=?,
                                detail_url=?,original_url=? WHERE index_pk=? AND detail_error GLOB 'invalid_date:*'""",
                                (r.date_raw, "succeeded" if r.original_url else "pending",
                                 r.detail_url, r.original_url, corrected[0]))
                    if not r.original_url:
                        continue
                    hit = execute("""SELECT i.index_pk FROM query_hits h JOIN index_records i USING(index_pk)
                        WHERE h.window_id=? AND h.page_no=? AND i.provider=? AND i.provider_id=?
                        AND NOT EXISTS (SELECT 1 FROM record_targets rt JOIN url_targets u USING(target_id)
                            WHERE rt.index_pk=i.index_pk AND u.canonical_url=?
                            AND CASE WHEN json_valid(rt.link_source)
                                THEN json_type(rt.link_source, ?) END IS NOT NULL)""",
                        (window_id, number, r.provider, r.provider_id, canonicalize_url(r.original_url),
                         f'$.plans."{window["plan_id"]}"')).fetchone()
                    if hit:
                        self._store_target(hit[0], window, r, stamp)
                        execute("""UPDATE index_records SET original_url=?,detail_status='succeeded'
                            WHERE index_pk=? AND original_url IS NULL AND NOT EXISTS (
                            SELECT 1 FROM query_hits h JOIN windows w USING(window_id)
                            WHERE h.index_pk=? AND w.plan_id<>?)""",
                            (r.original_url, hit[0], hit[0], window["plan_id"]))
                return
            if window["status"] in ("succeeded", "split", "partial_capacity"):
                raise ValueError(f"Cannot append to {window['status']} window")
            if number > window["next_page_no"]:
                raise ValueError("Skipped page")
            if web_raw and execute("""SELECT 1 FROM index_pages WHERE window_id=? AND page_fingerprint=?""",
                                   (window_id, fingerprint)).fetchone():
                raise PaginationDrift("Repeated web page")
            if ids and execute("""SELECT 1 FROM index_pages WHERE window_id=? AND page_no=?
                               AND page_fingerprint=?""", (window_id, number - 1, fingerprint)).fetchone():
                raise PaginationDrift("Repeated adjacent page")
            total = page.reported_hits if page.reported_hits is not None else window["reported_hits"]
            size = page.page_size or window["page_size"]
            if isinstance(page, CyolPage):
                # The servlet paginates raw layouts. C3 below counts distinct articles.
                validate_page_count(number, len(page.raw_ids), page.raw_total, size, page.is_last)
            elif web_raw:
                # Official search totals include out-of-window and off-site rows.
                if source in ("xinhua_net", "cctv_web"):
                    # Skipped newer pages do not advance the committed page number.
                    cursor = json.loads(window["pagination_state_json"] or "{}")
                    raw = cursor.get("raw_page", number)
                    accessible = total
                    if page.status == "partial_capacity":
                        accessible = min(total, (raw - 1) * size + len(page.raw_ids))
                    validate_page_count(raw, len(page.raw_ids), accessible, size, False)
                elif source == "chinanews" and page.status == "partial_capacity" and page.observed_cap:
                    boundary = (number - 1) * size + len(page.raw_ids)
                    accessible = page.observed_cap if boundary == page.observed_cap else total
                    validate_page_count(number, len(page.raw_ids), accessible, size, False)
                else:
                    validate_page_count(number, len(page.raw_ids), total, size, page.is_last)
            elif source != "ringdata" and not web_eof:
                validate_page_count(number, len(ids), total, size, page.is_last)
            if isinstance(page, WebPage) and page.isolated_records:
                for item in page.isolated_records:
                    diagnostic = json.dumps({"page_no": number, **item}, ensure_ascii=False, separators=(",", ":"))
                    self.record_attempt("index", window_id, execution_id, "IsolatedIndexRecord",
                                        safe_diagnostic(diagnostic)[:500])
            for position, r in enumerate(records, 1):
                invalid = isinstance(page, GmwPage) and position in page.invalid_dates
                error = f"invalid_date: {r.date_raw!r}" if invalid else None
                initial = "needs_review" if invalid else "succeeded" if r.original_url else "pending"
                row = execute("""INSERT INTO index_records(provider,provider_id,title_raw,publisher_raw,
                    date_raw,summary_raw,detail_url,original_url,detail_status,first_seen_at,last_seen_at,
                    source_id,carrier,edition_raw,author_raw,detail_error)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(provider,provider_id) DO UPDATE SET
                    carrier=CASE WHEN carrier='unknown' THEN excluded.carrier ELSE carrier END,
                    edition_raw=coalesce(index_records.edition_raw,excluded.edition_raw),
                    author_raw=coalesce(index_records.author_raw,excluded.author_raw),
                    title_raw=coalesce(nullif(index_records.title_raw,''),excluded.title_raw),
                    publisher_raw=coalesce(nullif(index_records.publisher_raw,''),excluded.publisher_raw),
                    date_raw=CASE WHEN provider='gmw_gmrb' AND detail_error GLOB 'invalid_date:*' THEN excluded.date_raw
                        ELSE coalesce(nullif(index_records.date_raw,''),excluded.date_raw) END,
                    summary_raw=coalesce(nullif(index_records.summary_raw,''),excluded.summary_raw),
                    detail_url=coalesce(nullif(index_records.detail_url,''),excluded.detail_url),
                    original_url=coalesce(nullif(index_records.original_url,''),excluded.original_url),
                    detail_status=CASE WHEN provider='gmw_gmrb' AND detail_error GLOB 'invalid_date:*' THEN excluded.detail_status
                        WHEN excluded.original_url IS NULL THEN detail_status ELSE 'succeeded' END,
                    detail_error=CASE WHEN provider='gmw_gmrb' AND detail_error GLOB 'invalid_date:*'
                        THEN NULL ELSE detail_error END,
                    last_seen_at=excluded.last_seen_at
                    WHERE excluded.detail_status!='needs_review' AND NOT EXISTS (
                        SELECT 1 FROM query_hits h JOIN windows w USING(window_id)
                        WHERE h.index_pk=index_records.index_pk AND h.hit_status IS NULL AND w.plan_id<>?)
                    RETURNING index_pk,detail_status,original_url,detail_url""",
                    (r.provider, r.provider_id, r.title_raw, r.publisher_raw, r.date_raw, r.summary_raw,
                     r.detail_url, r.original_url or None, initial,
                     stamp, stamp, r.source_id, r.carrier, r.edition_raw, r.author_raw, error, window["plan_id"])).fetchone()
                if row is None:
                    # Shared records retain the metadata visible to the first plan.
                    row = execute("""SELECT index_pk,detail_status,original_url,detail_url FROM index_records
                                   WHERE provider=? AND provider_id=?""", (r.provider, r.provider_id)).fetchone()
                    if not invalid:
                        execute("UPDATE index_records SET last_seen_at=? WHERE index_pk=?", (stamp, row[0]))
                pk = row[0]
                if web_raw and execute("SELECT 1 FROM query_hits WHERE window_id=? AND index_pk=?",
                                       (window_id, pk)).fetchone():
                    raise PaginationDrift("Overlapping web pages")
                execute("""INSERT INTO query_hits(window_id,page_no,index_pk,keyword,position,seen_at,observed_detail_url,hit_status,error_msg)
                        VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(window_id,page_no,index_pk)
                        DO UPDATE SET position=excluded.position,seen_at=excluded.seen_at""",
                        (window_id, number, pk, window["keyword"], position, stamp, r.detail_url,
                         "invalid_date" if invalid else None, error))
                if invalid:
                    self.record_attempt("detail", pk, execution_id, "InvalidDate", error)
                    continue
                if r.original_url:
                    self._store_target(pk, window, r, stamp)
                elif r.detail_url:
                    if not row["detail_url"] and source != "ringdata":
                        execute("UPDATE index_records SET detail_url=? WHERE index_pk=?", (r.detail_url, pk))
                    # Prefer this plan's resolved links over a direct copy from another plan.
                    targets = execute("""SELECT target_id FROM record_targets WHERE index_pk=?
                        AND CASE WHEN json_valid(link_source) THEN json_type(link_source, ?) END IS NOT NULL""",
                        (pk, f'$.plans."{window["plan_id"]}"')).fetchall()
                    if not targets:
                        targets = execute("""SELECT target_id FROM record_targets JOIN url_targets USING(target_id)
                            WHERE index_pk=? AND canonical_url=? AND fetch_status='succeeded'""",
                            (pk, self._direct_key(r))).fetchall()
                    for target, in targets:
                        self._link_target(pk, target, window, r, stamp)
            if page.is_last and total is not None and total > 0 and not (web_raw or web_eof):
                distinct = execute("SELECT count(DISTINCT index_pk) FROM query_hits WHERE window_id=?",
                                   (window_id,)).fetchone()[0]
                if distinct < total or (isinstance(page, CyolPage) and distinct != total):
                    reason = "on final page" if number == 1 else "across overlapping pages"
                    raise PaginationDrift(f"Incomplete distinct coverage {reason} ({distinct}/{total})")
            execute("""INSERT INTO index_pages(window_id,page_no,record_count,page_fingerprint,
                    first_provider_id,last_provider_id,status,fetched_at) VALUES(?,?,?,?,?,?,'succeeded',?)
                    ON CONFLICT(window_id,page_no) DO UPDATE SET record_count=excluded.record_count,
                    page_fingerprint=excluded.page_fingerprint,first_provider_id=excluded.first_provider_id,
                    last_provider_id=excluded.last_provider_id,status='succeeded',fetched_at=excluded.fetched_at""",
                    (window_id, number, len(ids), fingerprint, ids[0] if ids else None, ids[-1] if ids else None, stamp))
            state = json.dumps(page.next_page_state, ensure_ascii=False) if page.next_page_state is not None else None
            partial = isinstance(page, WebPage) and page.status == "partial_capacity"
            execute("""UPDATE windows SET next_page_no=max(next_page_no,?),updated_at=?,
                    pagination_state_json=?,reported_hits=?,page_size=coalesce(?,page_size),
                    error_msg=?,next_retry_at=NULL,retry_count=0,
                    status=CASE WHEN ? THEN 'partial_capacity' WHEN ? THEN 'succeeded' ELSE status END WHERE window_id=?""",
                    (number + 1, stamp, state, total, page.page_size,
                     (page.error_msg or "Search results exceed accessible pages") if partial else None,
                     partial, page.is_last, window_id))

    def _detail_windows(self, index_pk, plan_id):
        # Resolve only plans without a public link. Existing direct links may
        # be refreshed by an idempotent commit.
        return self.db.execute("""SELECT DISTINCT w.plan_id,w.keyword,h.observed_detail_url
            FROM query_hits h JOIN windows w USING(window_id)
            WHERE h.hit_status IS NULL AND h.index_pk=? AND (? IS NULL OR w.plan_id=?) AND NOT EXISTS (
                SELECT 1 FROM record_targets r WHERE r.index_pk=h.index_pk AND
                CASE WHEN json_valid(r.link_source) THEN
                    json_extract(r.link_source,'$.plans."' || w.plan_id || '".source')='original_url'
                    OR json_type(r.link_source,'$.plans."' || w.plan_id || '"')='text'
                    OR json_extract(r.link_source,'$.legacy') IS NOT NULL
                    ELSE 1 END
            )""", (index_pk, plan_id, plan_id)).fetchall()

    def commit_resolved_url(self, plan_id, index_pk, record, url):
        if not valid_url(url) or has_credentials(record.detail_url):
            raise ValueError("Invalid resolved URL")
        with self.transaction() as execute:
            windows = self._detail_windows(index_pk, plan_id)
            if not windows:
                raise ValueError("Unlinked detail")
            for window in windows:
                self._store_target(index_pk, window, replace(record, original_url=url), now())
            execute("""UPDATE index_records SET original_url=coalesce(original_url,?),
                detail_status='succeeded',detail_error=NULL,next_retry_at=NULL,detail_retry_count=0 WHERE index_pk=?""", (url, index_pk))

    def _direct_target(self, index_pk, plan_id, detail_url, *, refresh=False):
        row = self.db.execute("SELECT * FROM index_records WHERE index_pk=?", (index_pk,)).fetchone()
        windows = self._detail_windows(index_pk, plan_id)
        if not row or not windows or not (row["detail_url"] == detail_url or any(
                (w["observed_detail_url"] or "").strip() == detail_url for w in windows)):
            raise ValueError("Unknown direct detail")
        record = IndexRecordInput(**{f.name: row[f.name] for f in fields(IndexRecordInput)
                                     if f.name in row.keys()})
        record = replace(record, original_url=None, detail_url=detail_url)
        for window in windows:
            target = self._store_target(index_pk, window, record, now())
            if refresh:
                self.db.execute("""UPDATE record_targets SET link_source=json_set(link_source,?,?)
                    WHERE index_pk=? AND target_id=?""",
                    (f'$.plans."{window["plan_id"]}".detail_url', detail_url, index_pk, target))
        if refresh:
            self.db.execute("UPDATE url_targets SET original_url=?,domain=? WHERE target_id=?",
                            (detail_url, urlsplit(detail_url).hostname, target))
        return target

    def _identity(self, target_id, index_pk=None, observed_url=None):
        row = self.db.execute("""SELECT i.index_pk,i.detail_url,i.provider_id,i.title_raw,i.date_raw,
                i.edition_raw,i.publisher_raw FROM record_targets r JOIN index_records i USING(index_pk)
                WHERE r.target_id=? AND (? IS NULL OR r.index_pk=?) ORDER BY i.index_pk LIMIT 1""",
                (target_id, index_pk, index_pk)).fetchone()
        if row:
            if index_pk is None:
                hit = self.db.execute("""SELECT usable_detail(i.source_id,i.carrier,h.observed_detail_url) AS url
                    FROM query_hits h JOIN index_records i USING(index_pk)
                    WHERE h.hit_status IS NULL AND h.index_pk=? AND url IS NOT NULL ORDER BY seen_at DESC,window_id DESC,page_no DESC
                    LIMIT 1""", (row["index_pk"],)).fetchone()
                observed_url = hit[0] if hit else None
            return json.dumps(dict(row, observed_detail_url=observed_url), ensure_ascii=False)

    def prior_detail_identity(self, record, row, digest):
        prior = self.db.execute("""SELECT s.* FROM snapshots s JOIN url_targets u USING(target_id)
            WHERE u.canonical_url=? AND s.content_hash=? AND s.page_class='article'""",
            (self._direct_key(record), digest)).fetchone()
        if prior:
            return self.snapshot_identity({**row, **prior, "verified": None}, refetched=True)

    def snapshot_identity(self, row, *, refetched=False):
        """Bind each additional shared link once without changing the original capture."""
        legacy = row["identity_json"] is None
        if row["source_id"] == "people_daily" and (refetched or legacy or row["parse_status"] == "needs_review"):
            evidence = self.db.execute("""SELECT i.detail_error,r.verify_warnings_json,u.last_error,
                    group_concat(DISTINCT warning.value) AS warnings
                FROM index_records i LEFT JOIN record_targets r ON r.index_pk=i.index_pk AND r.verified_snapshot_id=?1
                LEFT JOIN url_targets u ON u.target_id=r.target_id
                LEFT JOIN articles a ON a.snapshot_id=?1 AND a.source_id=i.source_id
                LEFT JOIN json_each(a.warnings_json) warning
                WHERE i.index_pk=?2""", (row["snapshot_id"], row["index_pk"])).fetchone()
            # For other snapshot states only trust warnings bound to this exact capture.
            warnings = evidence if legacy or row["parse_status"] == "needs_review" else (
                evidence["verify_warnings_json"], evidence["warnings"])
            conflicts = [name + "_mismatch" for name in ("id", "title", "date", "edition", "publisher")
                         if any(name + "_mismatch" in (value or "") for value in warnings)]
            if conflicts:
                row = {**row, "legacy_conflicts": conflicts}
                if legacy:
                    return row
            # A later search alone cannot reconstruct the identity of a rejected capture.
            if legacy and evidence["warnings"] == "template_miss":
                return row if refetched else {**row, "legacy_conflicts": ["template_miss"]}
            if legacy and row["parse_status"] == "needs_review":
                return {**row, "legacy_conflicts": ["previously_rejected"]}
        if legacy:
            return row
        identity = json.loads(row["identity_json"])
        pk = row["index_pk"]
        if identity.get("index_pk", pk) != pk:
            identity = identity.get("shared", {}).get(str(pk))
            if identity is None:
                evidence = self._identity(row["target_id"], pk, row["observed_detail_url"])
                if not self.readonly:
                    self.db.execute("""UPDATE snapshots SET identity_json=json_insert(identity_json,?,json(?))
                        WHERE snapshot_id=?""", (f'$.shared."{pk}"', evidence, row["snapshot_id"]))
                identity = json.loads(evidence)
        return {**row, **identity}

    def record_detail_failure(self, index_pk, plan_id, url, snapshot, state, message, execution_id, deadline, count):
        # Called inside the detail attempt transaction.
        target = self._direct_target(index_pk, plan_id, url)
        result = FetchResult(state, 1, [snapshot], message, deadline)
        self._commit_fetch_result(target, result, execution_id, count, self._identity(target, index_pk, url))

    def commit_direct_detail(self, index_pk: int, raw_bytes: bytes, content_encoding: str,
                             status_code: int, final_url: str, detail_url: str, parse_result: ParseResult,
                             archive: HtmlArchive, source_id=None, carrier=None, *, plan_id=None,
                             snapshot=None, execution_id=None) -> int:
        if not valid_url(detail_url) or not valid_url(final_url) or not 200 <= status_code < 300:
            raise ValueError("Expected a valid successful detail response")
        if snapshot is None:
            if urlsplit(detail_url).hostname == "data.people.com.cn":
                checked_document(decompress_http_body(raw_bytes, content_encoding).decode("utf-8-sig", errors="replace"))
            path = archive.write_bytes(raw_bytes, content_encoding or "identity")
            snapshot = Snapshot(path, archive.read_decoded(path), status_code, final_url, "article", False)
        if parse_result.quality_status != "accepted" or not parse_result.body_text.strip():
            parse_result.quality_status = "needs_review"
        with self.transaction() as execute:
            target = self._direct_target(index_pk, plan_id, detail_url,
                                         refresh=parse_result.quality_status == "accepted")
            sid = self._commit_fetch_result(target, FetchResult(TaskStatus.SUCCEEDED, 1, [snapshot]),
                                            identity=self._identity(target, index_pk, detail_url))
            if source_id == "people_daily" and parse_result.quality_status == "accepted":
                execute("UPDATE snapshots SET identity_json=? WHERE snapshot_id=? AND identity_json IS NULL",
                        (self._identity(target, index_pk, detail_url), sid))
            article = self._commit_parse_result(sid, parse_result, source_id, carrier, None, index_pk)
            error = None
            if parse_result.quality_status != "accepted":
                error = ", ".join(parse_result.quality_warnings) or "Detail parse failed"
                self.record_attempt("detail", index_pk, execution_id, "DetailReview", error, status_code)
                execute("UPDATE url_targets SET fetch_status='needs_review',last_error=? WHERE target_id=?",
                        (error, target))
            execute("""UPDATE index_records SET detail_status=?,detail_error=?,
                detail_attempts=detail_attempts+?,next_retry_at=NULL,detail_retry_count=0 WHERE index_pk=?""",
                    ("needs_review" if error else "succeeded", error, int(bool(error)), index_pk))
            return article

    def commit_fetch_result(self, target_id: int, result: FetchResult, execution_id=None, *,
                            retry_count=0, record=None) -> int | None:
        with self.transaction():
            identity = (self._identity(target_id, record["index_pk"], record["observed_detail_url"])
                        if record else self._identity(target_id))
            return self._commit_fetch_result(target_id, result, execution_id, retry_count, identity)

    def _commit_fetch_result(self, target_id, result, execution_id=None, retry_count=0, identity=None):
        execute = self.db.execute
        snapshot_id = None
        stamp = now()
        if has_credentials(result.error):
            result.error = "Sensitive URL"
        for s in result.snapshots:
            if has_credentials(s.final_url):
                raise ValueError("Sensitive response URL")
            eligible = (result.fetch_status == TaskStatus.SUCCEEDED and s is result.latest
                        and s.page_class == "article")
            parse_status = "pending" if eligible else "unavailable"
            if s is result.latest and result.error == "external_host_redirect":
                parse_status = "needs_review"
            digest = s.raw_path.name.split(".")[0]
            row = execute("""INSERT INTO snapshots(target_id,content_hash,raw_path,encoding,
                status_code,final_url,page_class,tls_insecure_fallback,parse_status,fetched_at)
                VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(target_id,content_hash) DO UPDATE SET
                status_code=excluded.status_code,final_url=excluded.final_url,page_class=excluded.page_class,
                tls_insecure_fallback=excluded.tls_insecure_fallback,fetched_at=excluded.fetched_at,
                raw_path=excluded.raw_path,encoding=excluded.encoding,parse_status=excluded.parse_status
                WHERE snapshots.parse_status!='succeeded' AND NOT
                    (snapshots.page_class='article' AND snapshots.status_code BETWEEN 200 AND 299)
                RETURNING snapshot_id""", (target_id, digest, s.raw_path.as_posix(),
                s.decoded.encoding_field(), s.status_code, s.final_url, s.page_class, s.tls_insecure_fallback,
                parse_status, stamp)).fetchone()
            # A reused capture must not acquire the retry's identity, even if legacy evidence is NULL.
            if row is not None and identity:
                execute("UPDATE snapshots SET identity_json=? WHERE snapshot_id=? AND identity_json IS NULL",
                        (identity, row[0]))
            if row is None:
                row = execute("SELECT snapshot_id FROM snapshots WHERE target_id=? AND content_hash=?",
                              (target_id, digest)).fetchone()
            snapshot_id = row[0]
            if eligible:
                self._retire_auth(target_id, snapshot_id)
            elif s.page_class not in ("redirect", "article_part"):
                execute("""INSERT INTO attempts(stage,ref_id,execution_id,error_type,error_msg,status_code,created_at)
                        VALUES('fetch',?,?,?,?,?,?)""", (target_id, execution_id, s.page_class,
                        s.decode_error or (result.error if s is result.latest else s.page_class), s.status_code, stamp))
        last = result.latest
        if result.error and (not last or last.page_class == "redirect"):
            execute("""INSERT INTO attempts(stage,ref_id,execution_id,error_type,error_msg,created_at)
                    VALUES('fetch',?,?,'transient_error',?,?)""", (target_id, execution_id, result.error, stamp))
        execute("""UPDATE url_targets SET fetch_status=?,attempts=attempts+?,next_retry_at=?,retry_count=?,
                last_status_code=?,last_error=?,final_url=?,updated_at=? WHERE target_id=?""",
                (result.fetch_status, result.attempts, utc_stamp(result.next_retry_at) if result.next_retry_at else None,
                 retry_count, last.status_code if last else None,
                 result.error, last.final_url if last else None, stamp, target_id))
        return snapshot_id

    def _retire_auth(self, target_id, snapshot_id):
        self.db.execute("""UPDATE snapshots SET parse_status='unavailable'
            WHERE target_id=? AND snapshot_id<>? AND parse_status='waiting_auth'""", (target_id, snapshot_id))

    def mark_not_found(self, snapshot_id):
        with self.transaction() as execute:
            row = execute("""UPDATE snapshots SET page_class='not_found',parse_status='unavailable'
                WHERE snapshot_id=? AND NOT EXISTS (SELECT 1 FROM articles
                    WHERE snapshot_id=? AND quality_status='accepted') RETURNING target_id""",
                (snapshot_id, snapshot_id)).fetchone()
            if not row:
                return
            execute("""UPDATE articles SET quality_status='unavailable',warnings_json='["not_found"]'
                WHERE snapshot_id=? AND quality_status!='accepted' AND trim(content_raw)=''""", (snapshot_id,))
            execute("""UPDATE record_targets SET verify_status='unavailable',verified_snapshot_id=?,
                verify_warnings_json='["not_found"]' WHERE target_id=? AND verify_status IS NOT 'accepted'
                AND (verified_snapshot_id IS NULL OR verified_snapshot_id=?)""", (snapshot_id, row[0], snapshot_id))
            execute("""UPDATE url_targets SET fetch_status='unavailable',last_error='not_found',next_retry_at=NULL
                WHERE target_id=? AND NOT EXISTS (SELECT 1 FROM articles WHERE target_id=? AND quality_status='accepted')
                AND NOT EXISTS (SELECT 1 FROM snapshots WHERE target_id=? AND page_class='article'
                    AND parse_status NOT IN ('waiting_auth','unavailable'))""", (row[0], row[0], row[0]))

    def mark_auth_snapshot(self, snapshot_id, index_pk, older=()):
        with self.transaction() as execute:
            row = execute("""SELECT s.target_id,u.canonical_url FROM snapshots s JOIN url_targets u USING(target_id)
                JOIN record_targets r USING(target_id) WHERE s.snapshot_id=? AND r.index_pk=?""",
                (snapshot_id, index_pk)).fetchone()
            if not row or not row["canonical_url"].startswith("direct://people_daily/"):
                return
            execute("""DELETE FROM articles WHERE target_id=? AND quality_status!='accepted'
                       AND trim(content_raw)='' AND snapshot_id IN (SELECT value FROM json_each(?))""",
                    (row[0], json.dumps([snapshot_id, *older])))
            if older:
                execute("""UPDATE snapshots SET parse_status='unavailable' WHERE target_id=?
                    AND snapshot_id IN (SELECT value FROM json_each(?))
                    AND NOT EXISTS (SELECT 1 FROM articles WHERE snapshot_id=snapshots.snapshot_id
                        AND quality_status='accepted' AND trim(content_raw)<>'')""", (row[0], json.dumps(older)))
            accepted = execute("""SELECT snapshot_id FROM articles WHERE target_id=?
                AND quality_status='accepted' AND trim(content_raw)<>''""", (row[0],)).fetchall()
            if accepted:
                if not any(a[0] == snapshot_id for a in accepted):
                    execute("UPDATE snapshots SET parse_status='unavailable' WHERE snapshot_id=?", (snapshot_id,))
                return
            # Hash reuse makes snapshot IDs unreliable as a freshness indicator.
            if execute("""SELECT 1 FROM snapshots WHERE target_id=? AND snapshot_id<>?
                    AND page_class='article' AND status_code BETWEEN 200 AND 299
                    AND parse_status NOT IN ('waiting_auth','unavailable')
                UNION ALL SELECT 1 FROM snapshots s JOIN index_records i ON i.index_pk=?
                    WHERE s.snapshot_id=? AND s.parse_status IN ('waiting_auth','unavailable')
                    AND i.detail_status!='waiting_auth'""",
                       (row[0], snapshot_id, index_pk, snapshot_id)).fetchone():
                execute("UPDATE snapshots SET parse_status='unavailable' WHERE snapshot_id=?", (snapshot_id,))
                return
            self._retire_auth(row[0], snapshot_id)
            execute("UPDATE snapshots SET parse_status='waiting_auth' WHERE snapshot_id=?", (snapshot_id,))
            execute("""UPDATE record_targets SET verify_status='waiting_auth',verified_snapshot_id=?,
                    verify_warnings_json='["AuthRequiredError"]' WHERE target_id=? AND index_pk=?""",
                    (snapshot_id, row[0], index_pk))
            execute("""UPDATE url_targets SET fetch_status='waiting_auth',last_error='AuthRequiredError',
                    next_retry_at=NULL WHERE target_id=?""", (row[0],))
            execute("""UPDATE index_records SET detail_status='waiting_auth',detail_error='AuthRequiredError',
                    next_retry_at=NULL WHERE index_pk=?""", (index_pk,))

    def commit_parse_result(self, snapshot_id: int, result: ParseResult, *, source_id=None,
                            carrier=None, intro_title=None, index_pk=None) -> int:
        with self.transaction():
            return self._commit_parse_result(snapshot_id, result, source_id, carrier, intro_title, index_pk)

    def _commit_parse_result(self, snapshot_id, result, source_id, carrier, intro_title, index_pk):
        execute = self.db.execute
        row = execute("""SELECT s.target_id,s.parse_status,
                           coalesce(nullif(a.source_id,'ringdata'),i.source_id,'ringdata') AS source_id,
                           coalesce(nullif(a.carrier,'unknown'),i.carrier,'unknown') AS carrier
                       FROM snapshots s
                       LEFT JOIN articles a ON a.target_id=s.target_id AND a.parser_name=? AND a.parser_version=?
                       LEFT JOIN record_targets r ON r.target_id=s.target_id
                       LEFT JOIN index_records i ON i.index_pk=r.index_pk
                       WHERE s.snapshot_id=?
                       ORDER BY i.source_id='ringdata',i.carrier='unknown',i.index_pk LIMIT 1""",
                      (result.parser_name, result.parser_version, snapshot_id)).fetchone()
        if not row:
            raise ValueError("Unknown snapshot")
        if source_id is None:
            source_id = result.source_id if result.source_id and result.source_id != "ringdata" else row["source_id"]
        if source_id == "people_daily":
            self._retire_auth(row[0], snapshot_id)
        if carrier is None:
            carrier = result.carrier if result.carrier and result.carrier != "unknown" else row["carrier"]
        if row["parse_status"] == "needs_review" and execute(
                """SELECT 1 FROM articles WHERE target_id=? AND snapshot_id<>?
                   AND quality_status='accepted' AND trim(content_raw)<>''""", (row[0], snapshot_id)).fetchone():
            result.quality_status = "needs_review"
            result.quality_warnings.append("previously_rejected")
        if result.quality_status == "accepted" and not result.body_text.strip():
            result.quality_status = "needs_review"
        if index_pk is None and source_id != "ringdata":
            links = execute("""SELECT index_pk FROM record_targets JOIN index_records USING(index_pk)
                            WHERE target_id=? AND source_id=?""", (row[0], source_id)).fetchall()
            if len(links) == 1:
                index_pk = links[0][0]
        if index_pk is not None:
            # A rejected replacement must not revoke a previously verified, different article.
            execute("""UPDATE record_targets SET verified_snapshot_id=?,verify_status=?,verify_carrier=?,
                       verify_warnings_json=? WHERE target_id=? AND index_pk=? AND
                       (?='accepted' OR verify_status IS NOT 'accepted' OR verified_snapshot_id=?)""",
                    (snapshot_id, result.quality_status, carrier, json.dumps(result.quality_warnings, ensure_ascii=False),
                     row[0], index_pk, result.quality_status, snapshot_id))
        if result.quality_status != "accepted":
            # Only the same parser key can overwrite a row. Other versions retain their audit evidence.
            protected = execute("""SELECT article_id FROM articles WHERE target_id=?
                AND parser_name=? AND parser_version=? AND trim(content_raw)!=''
                AND (quality_status='accepted' OR ?)""",
                (row[0], result.parser_name, result.parser_version, not result.body_text.strip())).fetchone()
            if protected:
                execute("""UPDATE snapshots SET parse_status='needs_review'
                    WHERE snapshot_id=? AND NOT EXISTS
                    (SELECT 1 FROM articles WHERE articles.snapshot_id=snapshots.snapshot_id
                    AND quality_status='accepted')""", (snapshot_id,))
                self.record_attempt("parse", snapshot_id, None, "RejectedParse",
                                    ", ".join(result.quality_warnings) or result.quality_status)
                return protected[0]
        article = execute("""INSERT INTO articles(target_id,snapshot_id,parser_name,parser_version,
            template_id,title,subtitle,content_raw,paragraphs_json,author_raw,source_raw,published_at_raw,
            section,edition,body_hash,quality_status,warnings_json,updated_at,intro_title,carrier,source_id,images_json)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(target_id,parser_name,parser_version)
            DO UPDATE SET snapshot_id=excluded.snapshot_id,template_id=excluded.template_id,title=excluded.title,
            intro_title=coalesce(nullif(excluded.intro_title,''),articles.intro_title),
            carrier=excluded.carrier,source_id=CASE WHEN articles.snapshot_id=excluded.snapshot_id
                AND articles.source_id!='ringdata' AND articles.quality_status='accepted'
                THEN articles.source_id ELSE excluded.source_id END,
            subtitle=excluded.subtitle,content_raw=excluded.content_raw,paragraphs_json=excluded.paragraphs_json,
            author_raw=excluded.author_raw,source_raw=excluded.source_raw,published_at_raw=excluded.published_at_raw,
            section=excluded.section,edition=excluded.edition,body_hash=excluded.body_hash,
            quality_status=excluded.quality_status,warnings_json=excluded.warnings_json,
            images_json=excluded.images_json,updated_at=excluded.updated_at RETURNING article_id""",
            (row[0], snapshot_id, result.parser_name, result.parser_version, result.template_id,
             result.title, result.subtitle, result.body_text, json.dumps(result.paragraphs, ensure_ascii=False),
             result.author_raw, result.source_raw, result.published_at_raw, result.section, result.edition,
             hashlib.sha256(result.body_text.encode()).hexdigest(), result.quality_status,
             json.dumps(result.quality_warnings, ensure_ascii=False), now(),
             intro_title if intro_title is not None else result.intro_title,
             carrier, source_id, json.dumps(result.images, ensure_ascii=False))).fetchone()[0]
        status = {"accepted": "succeeded", "unavailable": "unavailable"}.get(result.quality_status, "needs_review")
        execute("""UPDATE snapshots SET parse_status=?,parse_profile=? WHERE snapshot_id=?
                AND (?='succeeded' OR NOT EXISTS (SELECT 1 FROM articles
                     WHERE snapshot_id=? AND quality_status='accepted' AND trim(content_raw)!=''))""",
                (status, result.parser_name, snapshot_id, status, snapshot_id))
        if status == "needs_review" and source_id == "people_daily" and index_pk is not None:
            error = ", ".join(result.quality_warnings) or "Detail parse failed"
            execute("""UPDATE url_targets SET fetch_status='needs_review',last_error=?,next_retry_at=NULL
                WHERE target_id=? AND fetch_status='waiting_auth' AND canonical_url LIKE 'direct://people_daily/%'""",
                (error, row[0]))
            execute("""UPDATE index_records SET detail_status='needs_review',detail_error=?,next_retry_at=NULL
                WHERE index_pk=? AND detail_status='waiting_auth' AND EXISTS (
                    SELECT 1 FROM record_targets JOIN url_targets USING(target_id)
                    WHERE index_pk=? AND verified_snapshot_id=? AND canonical_url LIKE 'direct://people_daily/%')""",
                (error, index_pk, index_pk, snapshot_id))
        if status == "succeeded" and index_pk is not None:
            execute("""UPDATE url_targets SET fetch_status='succeeded',last_error=NULL,next_retry_at=NULL
                WHERE target_id=? AND fetch_status IN ('needs_review','waiting_auth')
                AND EXISTS (SELECT 1 FROM record_targets WHERE target_id=? AND index_pk=?
                    AND verified_snapshot_id=? AND verify_status='accepted')""",
                (row[0], row[0], index_pk, snapshot_id))
            execute("""UPDATE index_records SET detail_status='succeeded',detail_error=NULL,next_retry_at=NULL
                WHERE index_pk=? AND EXISTS (SELECT 1 FROM record_targets r JOIN url_targets u USING(target_id)
                    WHERE r.index_pk=? AND r.verified_snapshot_id=? AND u.canonical_url LIKE 'direct://%')""",
                (index_pk, index_pk, snapshot_id))
        return article

    def record_attempt(self, stage: str, ref_id: int, execution_id: int | None,
                       error_type: str, error_msg: str, status_code=None, duration_ms=None):
        self.db.execute("""INSERT INTO attempts(stage,ref_id,execution_id,error_type,error_msg,status_code,
                        duration_ms,created_at) VALUES(?,?,?,?,?,?,?,?)""",
                        (stage, ref_id, execution_id, error_type, error_msg, status_code, duration_ms, now()))

    def recover_interrupted_runs(self):
        with self.transaction() as execute:
            # Manual retry clears the error but preserves cumulative attempts.
            execute("""UPDATE url_targets SET last_error=coalesce(last_error,'Interrupted')
                       WHERE fetch_status='running' AND attempts>0""")
            execute("""UPDATE index_records SET detail_error=coalesce(detail_error,'Interrupted')
                       WHERE detail_status='running' AND detail_attempts>0""")
            for table, column in (("plans", "status"), ("windows", "status"), ("index_pages", "status"),
                                  ("index_records", "detail_status"), ("url_targets", "fetch_status"),
                                  ("snapshots", "parse_status")):
                execute(f"UPDATE {table} SET {column}='pending' WHERE {column}='running'")
            execute("UPDATE executions SET ended_at=?,stop_reason='interrupted' WHERE ended_at IS NULL", (now(),))

    _hits = "FROM query_hits h JOIN windows w USING(window_id) WHERE w.plan_id=?1 AND h.hit_status IS NULL"
    # Legacy plain-text link sources have no plan restriction.
    _links = f"""WITH hits AS (
        SELECT h.*,usable_detail(i.source_id,i.carrier,h.observed_detail_url) AS usable_url,
               CASE WHEN i.source_id='people_daily' AND i.carrier!='website'
                    THEN usable_detail(i.source_id,i.carrier,i.detail_url) ELSE i.detail_url END AS fallback_url
        FROM query_hits h JOIN windows w USING(window_id) JOIN index_records i USING(index_pk)
        WHERE w.plan_id=?1 AND h.hit_status IS NULL), matched AS (
        SELECT index_pk,json_group_array(DISTINCT keyword) AS keywords,
               max(CASE WHEN rn=1 THEN usable_url END) AS observed_detail_url,max(fallback_url) AS fallback_url
        FROM (SELECT *,row_number() OVER (PARTITION BY index_pk ORDER BY
              (usable_url IS NOT NULL) DESC,seen_at DESC,window_id DESC,page_no DESC,position ASC) rn
              FROM hits) GROUP BY index_pk
    ), scoped AS (
        SELECT r.index_pk,r.target_id,m.keywords,r.verify_status,r.verify_carrier,r.verified_snapshot_id,
            CASE WHEN json_valid(r.link_source) THEN
                CASE json_type(r.link_source,'$.plans."' || ?1 || '"')
                    WHEN 'object' THEN json_extract(r.link_source,'$.plans."' || ?1 || '"')
                    WHEN 'text' THEN json_object('original_url',json_extract(r.link_source,'$.plans."' || ?1 || '"'))
                    ELSE CASE WHEN json_extract(r.link_source,'$.legacy') IS NOT NULL THEN '{{}}' END
                END
                ELSE '{{}}' END AS evidence
        FROM record_targets r JOIN matched m USING(index_pk)
    ), links AS (
        SELECT s.index_pk,s.target_id,s.evidence,s.verify_status,s.verify_carrier,s.verified_snapshot_id,
            CASE WHEN json_extract(evidence,'$.source')='detail_url'
                 THEN coalesce(json_extract(evidence,'$.detail_url'),u.original_url)
                 ELSE coalesce(json_extract(evidence,'$.original_url'),u.original_url) END AS article_url,
            coalesce(json_extract(evidence,'$.keywords'),s.keywords) AS keywords,
            CASE WHEN json_type(evidence,'$.publisher_raw') IS NULL THEN i.publisher_raw
                 ELSE json_extract(evidence,'$.publisher_raw') END AS publisher_raw,
            CASE WHEN json_type(evidence,'$.date_raw') IS NULL THEN i.date_raw
                 ELSE json_extract(evidence,'$.date_raw') END AS date_raw,
            CASE WHEN json_type(evidence,'$.detail_url') IS NULL THEN i.detail_url
                 ELSE json_extract(evidence,'$.detail_url') END AS detail_url
        FROM scoped s JOIN index_records i USING(index_pk) JOIN url_targets u USING(target_id)
        WHERE evidence IS NOT NULL AND (i.source_id!='people_daily' OR u.canonical_url NOT LIKE 'direct://%'
            OR usable_detail(i.source_id,i.carrier,
                coalesce(json_extract(evidence,'$.detail_url'),u.original_url)) IS NOT NULL)) """

    def quality_counts(self, plan_id: int):
        return dict(self.db.execute(self._links + """, graded AS (
            SELECT a.target_id,a.snapshot_id,s.fetched_at,
                CASE WHEN a.quality_status!='accepted' THEN a.quality_status
                     WHEN trim(a.content_raw)<>'' AND EXISTS (
                         SELECT 1 FROM links l JOIN index_records i USING(index_pk)
                         WHERE l.target_id=a.target_id AND ((l.verify_status IS NULL AND i.source_id=a.source_id)
                            OR (l.verify_status='accepted' AND l.verified_snapshot_id=a.snapshot_id)))
                     THEN 'accepted' ELSE 'needs_review' END AS quality
            FROM articles a JOIN snapshots s USING(snapshot_id)
            WHERE a.target_id IN (SELECT target_id FROM links)
              AND s.parse_status NOT IN ('waiting_auth','unavailable')
            UNION ALL
            -- A protected parser key leaves the rejected replacement without an article row.
            SELECT s.target_id,s.snapshot_id,s.fetched_at,'needs_review'
            FROM snapshots s WHERE s.parse_status='needs_review' AND s.target_id IN (SELECT target_id FROM links)
              AND NOT EXISTS (SELECT 1 FROM articles a WHERE a.snapshot_id=s.snapshot_id)
              AND EXISTS (SELECT 1 FROM attempts WHERE stage='parse' AND ref_id=s.snapshot_id
                          AND error_type='RejectedParse')
        ) SELECT quality,count(*) FROM graded g
          WHERE quality='accepted' OR EXISTS (
              SELECT 1 FROM links l WHERE l.target_id=g.target_id AND l.verified_snapshot_id=g.snapshot_id
                AND l.verify_status!='accepted'
          ) OR NOT EXISTS (
              SELECT 1 FROM graded b WHERE b.target_id=g.target_id AND b.quality='accepted'
                AND (b.fetched_at,b.snapshot_id)>=(g.fetched_at,g.snapshot_id))
          GROUP BY quality""", (plan_id,)))

    def export_queries(self, plan_id: int, carrier=None):
        unified = carrier not in (None, "all") or any(s != "ringdata" for s in self.plan_sources(plan_id))
        if carrier not in (None, "all", "newspaper", "website", "unknown"):
            raise ValueError("Invalid carrier")
        extra = ",i.source_id,i.carrier,i.author_raw,i.edition_raw" if unified else ""
        queries = {
            "query_hits": "SELECT h.window_id,h.page_no,h.index_pk,h.keyword,h.position,h.seen_at " + self._hits,
            "index_records": self._links + """, records AS (
                SELECT *,row_number() OVER (PARTITION BY index_pk ORDER BY target_id DESC) AS rn FROM links)
                SELECT i.index_pk,i.provider,i.provider_id,coalesce(json_extract(evidence,'$.title_raw'),i.title_raw) AS title_raw,
                CASE WHEN r.index_pk IS NULL THEN i.publisher_raw ELSE r.publisher_raw END AS publisher_raw,
                CASE WHEN r.index_pk IS NULL THEN i.date_raw ELSE r.date_raw END AS date_raw,
                CASE WHEN json_type(evidence,'$.summary_raw') IS NULL THEN i.summary_raw
                     ELSE json_extract(evidence,'$.summary_raw') END AS summary_raw,
                CASE WHEN r.index_pk IS NULL THEN coalesce(matched.observed_detail_url,matched.fallback_url)
                     ELSE r.detail_url END AS detail_url,
                CASE WHEN json_extract(evidence,'$.source')='detail_url' THEN NULL
                     ELSE r.article_url END AS original_url,
                CASE WHEN json_extract(evidence,'$.source')='detail_url' THEN i.detail_status
                     WHEN r.article_url IS NOT NULL THEN 'succeeded'
                     WHEN i.source_id!='ringdata' AND i.detail_status='succeeded' THEN 'pending'
                     ELSE i.detail_status END AS detail_status,
                i.detail_attempts,i.detail_error,
                coalesce(json_extract(evidence,'$.first_seen_at'),i.first_seen_at) AS first_seen_at,
                coalesce(json_extract(evidence,'$.last_seen_at'),i.last_seen_at) AS last_seen_at""" + extra + """
                FROM index_records i JOIN matched USING(index_pk)
                LEFT JOIN records r ON r.index_pk=i.index_pk AND r.rn=1 ORDER BY i.index_pk""",
            "articles": self._links + """, ranked AS (
                SELECT *,row_number() OVER (PARTITION BY target_id ORDER BY updated_at DESC,article_id DESC) AS rn
                FROM articles WHERE quality_status='accepted' AND trim(content_raw)<>''
                AND target_id IN (SELECT target_id FROM links))
                SELECT a.article_id,a.title,a.subtitle,a.content_raw,a.paragraphs_json AS paragraphs,
                m.date_raw AS publication_date_index,a.published_at_raw AS publication_date_page,
                m.publisher_raw,a.source_raw AS original_source,a.author_raw AS author,a.section,a.edition,
                m.article_url,u.canonical_url,s.final_url,m.detail_url AS index_url,
                m.keywords AS matched_keywords,
                a.parser_name,a.parser_version,a.quality_status,a.relevance_status,s.raw_path AS raw_html_path,
                s.fetched_at AS crawl_time FROM ranked a JOIN snapshots s USING(snapshot_id)
                JOIN url_targets u ON u.target_id=a.target_id JOIN links m ON m.target_id=a.target_id
                JOIN index_records i ON i.index_pk=m.index_pk
                WHERE a.rn=1 AND ((m.verify_status IS NULL AND a.source_id=i.source_id)
                    OR m.verify_status='accepted') ORDER BY a.article_id,m.index_pk""",
            "window_audit": """SELECT window_id,plan_id,keyword,start_date,end_exclusive,parent_id,sort_order,
                reported_hits,page_size,next_page_no,status,error_msg,updated_at,source_id,pagination_state_json
                FROM windows WHERE plan_id=? ORDER BY start_date DESC""",
            "crawl_failures": self._links + """SELECT target_id,domain,original_url,fetch_status,last_status_code,last_error,
                NULL AS article_id,NULL AS quality_status,NULL AS warnings_json
                FROM url_targets WHERE target_id IN (SELECT target_id FROM links)
                AND fetch_status NOT IN ('pending','running','succeeded')
                UNION ALL SELECT target_id,domain,original_url,fetch_status,last_status_code,last_error,
                article_id,quality_status,warnings_json FROM articles JOIN url_targets USING(target_id)
                WHERE target_id IN (SELECT target_id FROM links) AND quality_status!='accepted'""",
            "domain_metrics": self._links + """SELECT domain,count(*) AS targets,sum(attempts) AS attempts,
                sum(fetch_status='succeeded') AS succeeded,sum(fetch_status='blocked_or_paywall') AS blocked
                FROM url_targets WHERE target_id IN (SELECT target_id FROM links) GROUP BY domain""",
        }
        if unified:
            queries["articles"] = self.scope + """
                SELECT a.article_id,a.title,a.subtitle,a.intro_title,a.content_raw,a.paragraphs_json AS paragraphs,
                m.date_raw AS publication_date_index,a.published_at_raw AS publication_date_page,
                m.publisher_raw,a.source_raw AS original_source,i.source_id,v.carrier,
                coalesce(a.author_raw,i.author_raw) AS author,a.section,coalesce(a.edition,i.edition_raw) AS edition,
                m.article_url,m.detail_url,s.final_url,i.provider_id,m.keywords AS matched_keywords,
                s.fetched_at AS crawl_time,a.parser_name,a.parser_version,a.quality_status,a.relevance_status,
                s.raw_path AS raw_html_path FROM accepted_links v JOIN articles a USING(article_id)
                JOIN snapshots s USING(snapshot_id)
                JOIN links m ON m.target_id=v.target_id AND m.index_pk=v.index_pk JOIN items i ON i.index_pk=v.index_pk
                WHERE (?2 IS NULL OR v.carrier=?2) ORDER BY a.article_id,m.index_pk"""
            queries["crawl_failures"] = self.tasks + """SELECT * FROM tasks
                WHERE status NOT IN ('pending','running','succeeded') ORDER BY source_id,stage,ref_id"""
            queries["media_coverage"] = self.tasks + """, media(carrier) AS (
                VALUES('newspaper'),('website'),('unknown')
            ), totals AS (
                SELECT source_id,count(*) AS windows FROM windows WHERE plan_id=?1 GROUP BY source_id
            ), indexed AS (
                SELECT source_id,carrier,count(*) AS records FROM items GROUP BY source_id,carrier
            ), accepted AS (
                SELECT source_id,carrier,count(*) AS articles FROM accepted_links
                WHERE source_rank=1 GROUP BY source_id,carrier
            ), errors AS (
                SELECT x.source_id,coalesce(i.carrier,'unknown') AS carrier,count(*) AS failures
                FROM tasks x LEFT JOIN snapshots s ON x.stage='parse' AND x.ref_id=s.snapshot_id
                LEFT JOIN targets t ON x.source_id=t.source_id AND t.target_id=CASE x.stage
                    WHEN 'fetch' THEN x.ref_id WHEN 'parse' THEN s.target_id END
                LEFT JOIN items i ON i.index_pk=CASE WHEN x.stage='detail' THEN x.ref_id ELSE t.index_pk END
                WHERE x.status NOT IN ('pending','running','succeeded') GROUP BY x.source_id,coalesce(i.carrier,'unknown')
            ) SELECT source_id,carrier,windows,coalesce(records,0) AS indexed_records,
                sum(CASE WHEN carrier='newspaper' THEN coalesce(records,0) ELSE 0 END) OVER w AS newspaper,
                sum(CASE WHEN carrier='website' THEN coalesce(records,0) ELSE 0 END) OVER w AS website,
                sum(CASE WHEN carrier='unknown' THEN coalesce(records,0) ELSE 0 END) OVER w AS unknown,
                coalesce(articles,0) AS accepted_articles,coalesce(failures,0) AS failures
                FROM totals CROSS JOIN media LEFT JOIN indexed USING(source_id,carrier)
                LEFT JOIN accepted USING(source_id,carrier) LEFT JOIN errors USING(source_id,carrier)
                WINDOW w AS (PARTITION BY source_id) ORDER BY source_id,carrier"""
        for name, query in queries.items():
            params = (plan_id, None if carrier == "all" else carrier) if unified and name == "articles" else (plan_id,)
            yield name, self.db.execute(query, params)

    def window_stats(self, plan_id: int):
        return dict(self.db.execute("SELECT status,count(*) FROM windows WHERE plan_id=? GROUP BY status", (plan_id,)))

    def plan_sources(self, plan_id, requested=None):
        available = [r[0] for r in self.db.execute(
            "SELECT DISTINCT source_id FROM windows WHERE plan_id=? ORDER BY source_id", (plan_id,))]
        if requested and not set(requested).issubset(available):
            raise ValueError("Source is not part of this plan")
        return list(dict.fromkeys(requested or available))

    # Reuse the export evidence rules. A shared index record can point at a
    # different target in another plan.
    scope = _links + """, items AS (
        SELECT i.*,matched.observed_detail_url,matched.fallback_url FROM index_records i JOIN matched USING(index_pk)
    ), targets AS (
        SELECT i.source_id,l.target_id,min(i.index_pk) AS index_pk
        FROM links l JOIN items i USING(index_pk) GROUP BY i.source_id,l.target_id
    ), accepted_links AS (
        SELECT i.source_id,l.target_id,l.index_pk,a.article_id,coalesce(l.verify_carrier,a.carrier) AS carrier,
               row_number() OVER (PARTITION BY i.source_id,l.target_id ORDER BY l.index_pk) AS source_rank
        FROM links l JOIN items i USING(index_pk) JOIN (
            SELECT target_id,article_id,snapshot_id,carrier,source_id,row_number() OVER (
                PARTITION BY target_id ORDER BY updated_at DESC,article_id DESC) AS rn
            FROM articles WHERE quality_status='accepted' AND trim(content_raw)<>''
            AND target_id IN (SELECT target_id FROM targets)
        ) a USING(target_id)
        WHERE a.rn=1 AND ((l.verify_status IS NULL AND a.source_id=i.source_id) OR
            (l.verify_status='accepted' AND l.verified_snapshot_id=a.snapshot_id))
    ), details AS (
        SELECT i.*,coalesce(observed_detail_url,fallback_url) AS scoped_url,
            CASE WHEN detail_status='succeeded' THEN 'pending' ELSE detail_status END AS scoped_status
        FROM items i WHERE (coalesce(observed_detail_url,fallback_url) IS NOT NULL
            OR (source_id='people_daily' AND detail_status='waiting_auth'))
        AND NOT EXISTS (SELECT 1 FROM links l WHERE l.index_pk=i.index_pk AND
            (i.detail_status='succeeded' OR coalesce(json_extract(l.evidence,'$.source'),'')!='detail_url'))
    ) """

    # A successful RingData parse can still need newspaper-specific verification.
    _parse_tasks = scope + """, parse_tasks AS (
        SELECT i.source_id,i.index_pk,s.snapshot_id,a.source_id AS parsed_source,a.carrier AS parsed_carrier,
               l.verify_carrier,
               CASE WHEN i.source_id='ringdata' THEN s.parse_status
                    WHEN i.source_id='people_daily' AND s.parse_status='unavailable' THEN 'unavailable'
                    WHEN s.parse_status='waiting_auth' THEN 'waiting_auth'
                    WHEN l.verify_status IS NULL AND s.parse_status='succeeded'
                         AND a.source_id=i.source_id AND a.quality_status='accepted'
                         AND trim(a.content_raw)<>'' THEN 'succeeded'
                    WHEN s.parse_status='pending' AND a.article_id IS NULL THEN 'pending'
                    WHEN l.verified_snapshot_id=s.snapshot_id THEN
                        CASE l.verify_status WHEN 'accepted' THEN 'succeeded' WHEN 'failed' THEN 'failed'
                             ELSE 'needs_review' END
                    WHEN s.parse_status='running' THEN 'running'
                    WHEN EXISTS (SELECT 1 FROM snapshots newer WHERE newer.target_id=s.target_id
                        AND newer.snapshot_id>s.snapshot_id AND newer.page_class='article'
                        AND newer.status_code BETWEEN 200 AND 299) THEN s.parse_status
                    WHEN s.parse_status='needs_review' AND l.verify_status='accepted'
                         AND u.canonical_url LIKE 'direct://%' THEN 'needs_review'
                    ELSE 'pending' END AS status
        FROM links l JOIN items i USING(index_pk) JOIN snapshots s USING(target_id)
        JOIN url_targets u USING(target_id)
        LEFT JOIN articles a ON a.article_id=(SELECT article_id FROM articles
            WHERE target_id=s.target_id AND snapshot_id=s.snapshot_id
            ORDER BY updated_at DESC,article_id DESC LIMIT 1)
        WHERE s.page_class='article' AND s.status_code BETWEEN 200 AND 299
    ) """

    tasks = _parse_tasks + """, tasks AS (
        SELECT source_id,'index' AS stage,window_id AS ref_id,status,error_msg,NULL AS status_code
        FROM windows WHERE plan_id=?1 AND status!='split'
        UNION ALL SELECT source_id,'detail',index_pk,scoped_status,detail_error,NULL FROM details
        UNION ALL SELECT t.source_id,'fetch',target_id,fetch_status,last_error,last_status_code
        FROM targets t JOIN url_targets USING(target_id) WHERE canonical_url NOT LIKE 'direct://%'
        UNION ALL SELECT t.source_id,'parse',snapshot_id,t.status,parse_profile,status_code
        FROM parse_tasks t JOIN snapshots s USING(snapshot_id)
        WHERE NOT (t.source_id='people_daily' AND t.status='unavailable')
        AND NOT (t.source_id='people_daily' AND t.status='waiting_auth'
            AND EXISTS (SELECT 1 FROM snapshots newer WHERE newer.target_id=s.target_id
                AND newer.snapshot_id>s.snapshot_id AND newer.page_class='article'
                AND newer.parse_status!='unavailable' AND newer.status_code BETWEEN 200 AND 299))
        AND NOT (t.status IN ('needs_review','waiting_auth') AND EXISTS (
            SELECT 1 FROM articles a JOIN url_targets u USING(target_id)
            WHERE a.target_id=s.target_id AND u.canonical_url LIKE 'direct://%'
            AND a.quality_status='accepted' AND (a.snapshot_id>s.snapshot_id OR t.status='waiting_auth')))
    ) """

    def enforce_retry_limit(self, plan_id, source, maximum, auto=True):
        # A resumed plan may have reserved retries under a higher limit.
        for table, column, counter, attempts, error, scope in (
            ("windows", "status", "retry_count", "0", "error_msg", "plan_id=?1 AND source_id=?2"),
            ("index_records", "detail_status", "detail_retry_count", "detail_attempts", "detail_error",
             "index_pk IN (SELECT index_pk FROM details WHERE source_id=?2)"),
            ("url_targets", "fetch_status", "retry_count", "attempts", "last_error",
             "target_id IN (SELECT target_id FROM targets WHERE source_id=?2)"),
        ):
            # A first request deferred by host cooldown has a deadline but no attempts or retries.
            self.db.execute(self.scope + f"""UPDATE {table} SET {column}='failed',next_retry_at=NULL,
                {error}=coalesce({error},'Retry limit reached')
                WHERE {scope} AND (
                ({column}='pending' AND (?4=0 OR {counter}>=?3) AND ({counter}>0 OR ({attempts}>0 AND {error} IS NOT NULL)))
                OR ({column}='retry_wait' AND ((?4=0 AND ({attempts}>0 OR {counter}>0))
                    OR {counter}>?3 OR (?3=0 AND ({attempts}>0 OR next_retry_at IS NULL)))))""",
                            (plan_id, source, maximum, auto))

    def ready_tasks(self, plan_id, source, stage, auto, stamp):
        # Keep plan-specific link evidence in the same scope as retry and export.
        query, status, due, order = {
            "index": ("""SELECT * FROM windows WHERE plan_id=?1 AND source_id=?2""",
                      "status", "next_retry_at", "start_date DESC,end_exclusive DESC,sort_order LIMIT 1"),
            "detail": (self.scope + "SELECT * FROM details WHERE source_id=?2",
                       "scoped_status", "next_retry_at", "index_pk"),
            "fetch": (self.scope + """SELECT u.*,i.index_pk,i.title_raw,i.source_id,i.carrier,i.publisher_raw,i.provider_id,
                       i.date_raw,i.edition_raw,i.summary_raw,i.detail_url,i.observed_detail_url,NULL AS verified
                FROM targets t JOIN items i USING(index_pk) JOIN url_targets u USING(target_id)
                WHERE t.source_id=?2 AND u.canonical_url NOT LIKE 'direct://%'""", "u.fetch_status", "u.next_retry_at", "t.target_id"),
        }[stage]
        return self.db.execute(query + f""" AND ({status}='pending' OR
            (?3 AND {status}='retry_wait' AND ({due} IS NULL OR utc_stamp({due})<=?4)))
            ORDER BY {order}""", (plan_id, source, auto, utc_stamp(stamp))).fetchall()

    def claim_article(self, stage, row, auto, stamp, maximum):
        if stage == "fetch":
            table, key, status, counter, attempts = "url_targets", "target_id", "fetch_status", "retry_count", "attempts"
        else:
            table, key, status = "index_records", "index_pk", "detail_status"
            counter, attempts = "detail_retry_count", "detail_attempts"
        # A successful detail from another plan can still be unresolved here.
        pending = "succeeded" if stage == "detail" and row["detail_status"] == "succeeded" else "pending"
        return self.db.execute(f"""UPDATE {table} SET {status}='running'
            WHERE {key}=? AND {counter}<=? AND (next_retry_at IS NULL OR utc_stamp(next_retry_at)<=?)
            AND ({status}=? OR ({status}='retry_wait' AND ?
                AND (? > 0 OR ({attempts}=0 AND next_retry_at IS NOT NULL))))
            RETURNING {counter}""", (row[key], maximum, utc_stamp(stamp), pending, auto, maximum)).fetchone()

    def auth_blocks(self, plan_id, source):
        return self.db.execute(self.scope + """
            SELECT 'index',NULL FROM windows WHERE plan_id=?1 AND source_id=?2 AND status='waiting_auth'
            UNION SELECT 'detail',scoped_url FROM details WHERE source_id=?2 AND scoped_status='waiting_auth'
            UNION SELECT 'fetch',u.original_url FROM targets t JOIN url_targets u USING(target_id)
            WHERE t.source_id=?2 AND u.fetch_status='waiting_auth'""", (plan_id, source)).fetchall()

    def retry_deadlines(self, plan_id, source):
        return self.db.execute(self.scope + """
            SELECT 'index',next_retry_at FROM windows WHERE plan_id=?1 AND source_id=?2 AND status='retry_wait'
            UNION ALL SELECT 'detail',next_retry_at FROM details WHERE source_id=?2 AND scoped_status='retry_wait'
            UNION ALL SELECT 'fetch',u.next_retry_at FROM targets t JOIN url_targets u USING(target_id)
            WHERE t.source_id=?2 AND u.fetch_status='retry_wait'""", (plan_id, source)).fetchall()

    def retry(self, plan_id, sources, stage, reason):
        with self.transaction() as execute:
            return self._retry(execute, plan_id, sources, stage, reason)

    def reset_auth(self, plan_id, source):
        with self.transaction() as execute:
            return {stage: self._retry(execute, plan_id, [source], stage, "waiting_auth")
                    for stage in ("detail", "index")}

    def _retry(self, execute, plan_id, sources, stage, reason):
        table, key, column, clear = {
            "index": ("windows", "window_id", "status", "error_msg=NULL,retry_count=0,next_retry_at=NULL"),
            "detail": ("index_records", "index_pk", "detail_status", "detail_error=NULL,detail_retry_count=0,next_retry_at=NULL"),
            "fetch": ("url_targets", "target_id", "fetch_status", "last_error=NULL,retry_count=0,next_retry_at=NULL"),
        }[stage]
        states = {"transient": ["failed", "retry_wait"], "waiting_auth": ["waiting_auth"],
                  "needs_review": ["needs_review"], "all": ["failed", "retry_wait", "waiting_auth", "needs_review"]}
        execute(self.tasks + f"""UPDATE {table} SET {column}='pending',{clear} WHERE {key} IN (
            SELECT ref_id FROM tasks WHERE stage=?2 AND source_id IN (SELECT value FROM json_each(?3))
            AND status IN (SELECT value FROM json_each(?4))
            AND NOT (stage='detail' AND source_id='gmw_gmrb' AND coalesce(error_msg,'') GLOB 'invalid_date:*'))""",
                (plan_id, stage, json.dumps(sources), json.dumps(states[reason])))
        count = execute("SELECT changes()").fetchone()[0]
        if count:
            execute("UPDATE plans SET status='pending' WHERE plan_id=?", (plan_id,))
        return count

    def snapshots_for_parse(self, plan_id, source, pending=False):
        return self.db.execute(self._parse_tasks + """
            SELECT s.*,i.index_pk,i.observed_detail_url,i.detail_url,i.original_url,i.title_raw,i.carrier,i.publisher_raw,i.provider_id,i.date_raw,i.edition_raw,i.summary_raw,
                   i.source_id,
                   CASE WHEN i.source_id=t.parsed_source THEN nullif(t.parsed_carrier,'unknown')
                        ELSE t.verify_carrier END AS verified,
                   EXISTS (SELECT 1 FROM record_targets r JOIN index_records owner USING(index_pk)
                           WHERE r.target_id=s.target_id AND r.verified_snapshot_id=s.snapshot_id
                           AND owner.source_id=i.source_id AND s.parse_status!='pending') AS already_counted
            FROM parse_tasks t JOIN items i USING(index_pk) JOIN snapshots s USING(snapshot_id)
            WHERE t.source_id=?2 AND (?3=0 OR t.status='pending')
            ORDER BY s.snapshot_id""", (plan_id, source, pending))

