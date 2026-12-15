import hashlib
import json
import sqlite3
from contextlib import contextmanager
from dataclasses import fields, replace
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import quote, urlsplit

from ..archive import HtmlArchive
from ..config import Config
from ..fetch.downloader import FetchResult, Snapshot, canonicalize_url
from ..index.base import IndexPageResult, IndexRecordInput, PaginationDrift, validate_page_count
from ..index.importer import valid_url
from ..index.newspapers.cyol import CyolPage
from ..index.planner import Window, bisect_window
from ..parse.base import ParseResult
from .schema import TaskStatus, connect


def now():
    return datetime.now(timezone.utc).isoformat()


class Repository:
    def __init__(self, db_path: Path, *, readonly=False):
        if readonly:
            self.db = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)
            self.db.row_factory = sqlite3.Row
            self.db.execute("PRAGMA foreign_keys=ON")
            self.db.execute("BEGIN")
        else:
            self.db = connect(db_path)

    def close(self):
        self.db.close()

    @contextmanager
    def transaction(self):
        self.db.execute("BEGIN IMMEDIATE")
        with self.db:
            yield self.db.execute

    def create_plan(self, name: str, config: Config, windows=()) -> int:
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
        self.db.execute("""INSERT INTO record_targets VALUES(?,?,?) ON CONFLICT(index_pk,target_id)
            DO UPDATE SET link_source=excluded.link_source""",
            (pk, target, json.dumps(evidence, ensure_ascii=False, separators=(",", ":"))))

    @staticmethod
    def _direct_key(record):
        # M3 WorkerCN details are public paper links with an existing HTTP key.
        if record.source_id == "workercn_grrb":
            return canonicalize_url(record.detail_url)
        parts = (record.source_id, record.provider, record.provider_id)
        return "direct://" + "/".join(quote(part, safe="") for part in parts)

    def _store_target(self, pk, window, r, stamp):
        url = r.original_url or r.detail_url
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

    def commit_index_page(self, window_id: int, page: IndexPageResult):
        with self.pagination_guard(window_id):
            self._commit_index_page(window_id, page)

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

    def _commit_index_page(self, window_id: int, page: IndexPageResult):
        ids = [r.provider_id for r in page.records]
        stamp, number = now(), page.page_no
        with self.transaction() as execute:
            window = execute("SELECT * FROM windows WHERE window_id=?", (window_id,)).fetchone()
            if not window or number < 1:
                raise ValueError("Invalid window or page")
            source = window["source_id"]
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
                if record.source_id not in ("ringdata", source):
                    raise ValueError("Record source_id conflicts with window source_id")
                if record.provider not in ("ringdata", source):
                    raise ValueError("Record provider conflicts with source_id")
                records.append(replace(record, source_id=source, provider=source))
            if not ids:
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
                # Only fill missing URL associations on a verified replay.
                for r in records:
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
            if ids and execute("""SELECT 1 FROM index_pages WHERE window_id=? AND page_no=?
                               AND page_fingerprint=?""", (window_id, number - 1, fingerprint)).fetchone():
                raise PaginationDrift("Repeated adjacent page")
            total = page.reported_hits if page.reported_hits is not None else window["reported_hits"]
            size = page.page_size or window["page_size"]
            if isinstance(page, CyolPage):
                # The servlet paginates raw layouts. C3 below counts distinct articles.
                validate_page_count(number, len(page.raw_ids), page.raw_total, size, page.is_last)
            elif source != "ringdata":
                validate_page_count(number, len(ids), total, size, page.is_last)
            for position, r in enumerate(records, 1):
                row = execute("""INSERT INTO index_records(provider,provider_id,title_raw,publisher_raw,
                    date_raw,summary_raw,detail_url,original_url,detail_status,first_seen_at,last_seen_at,
                    source_id,carrier,edition_raw,author_raw)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(provider,provider_id) DO UPDATE SET
                    carrier=CASE WHEN carrier='unknown' THEN excluded.carrier ELSE carrier END,
                    edition_raw=coalesce(index_records.edition_raw,excluded.edition_raw),
                    author_raw=coalesce(index_records.author_raw,excluded.author_raw),
                    title_raw=coalesce(nullif(index_records.title_raw,''),excluded.title_raw),
                    publisher_raw=coalesce(nullif(index_records.publisher_raw,''),excluded.publisher_raw),
                    date_raw=coalesce(nullif(index_records.date_raw,''),excluded.date_raw),
                    summary_raw=coalesce(nullif(index_records.summary_raw,''),excluded.summary_raw),
                    detail_url=coalesce(nullif(index_records.detail_url,''),excluded.detail_url),
                    original_url=coalesce(nullif(index_records.original_url,''),excluded.original_url),
                    detail_status=CASE WHEN excluded.original_url IS NULL THEN detail_status ELSE 'succeeded' END,
                    last_seen_at=excluded.last_seen_at
                    WHERE NOT EXISTS (SELECT 1 FROM query_hits h JOIN windows w USING(window_id)
                                      WHERE h.index_pk=index_records.index_pk AND w.plan_id<>?)
                    RETURNING index_pk,detail_status,original_url,detail_url""",
                    (r.provider, r.provider_id, r.title_raw, r.publisher_raw, r.date_raw, r.summary_raw,
                     r.detail_url, r.original_url or None, "succeeded" if r.original_url else "pending",
                     stamp, stamp, r.source_id, r.carrier, r.edition_raw, r.author_raw, window["plan_id"])).fetchone()
                if row is None:
                    # Shared records retain the metadata visible to the first plan.
                    row = execute("""UPDATE index_records SET last_seen_at=?
                                   WHERE provider=? AND provider_id=? RETURNING index_pk,detail_status,original_url,detail_url""",
                                  (stamp, r.provider, r.provider_id)).fetchone()
                pk = row[0]
                execute("""INSERT INTO query_hits(window_id,page_no,index_pk,keyword,position,seen_at,observed_detail_url)
                        VALUES(?,?,?,?,?,?,?) ON CONFLICT(window_id,page_no,index_pk)
                        DO UPDATE SET position=excluded.position,seen_at=excluded.seen_at""",
                        (window_id, number, pk, window["keyword"], position, stamp, r.detail_url))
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
            if page.is_last and total is not None and total > 0:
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
            execute("""UPDATE windows SET next_page_no=max(next_page_no,?),updated_at=?,
                    pagination_state_json=?,reported_hits=?,page_size=coalesce(?,page_size),
                    error_msg=NULL,status=CASE WHEN ? THEN 'succeeded' ELSE status END WHERE window_id=?""",
                    (number + 1, stamp, state, total, page.page_size, page.is_last, window_id))

    def _detail_windows(self, index_pk, plan_id):
        # Resolve only plans without a public link. Existing direct links may
        # be refreshed by an idempotent commit.
        return self.db.execute("""SELECT DISTINCT w.plan_id,w.keyword,h.observed_detail_url
            FROM query_hits h JOIN windows w USING(window_id)
            WHERE h.index_pk=? AND (? IS NULL OR w.plan_id=?) AND NOT EXISTS (
                SELECT 1 FROM record_targets r WHERE r.index_pk=h.index_pk AND
                CASE WHEN json_valid(r.link_source) THEN
                    json_extract(r.link_source,'$.plans."' || w.plan_id || '".source')='original_url'
                    OR json_type(r.link_source,'$.plans."' || w.plan_id || '"')='text'
                    OR json_extract(r.link_source,'$.legacy') IS NOT NULL
                    ELSE 1 END
            )""", (index_pk, plan_id, plan_id)).fetchall()

    def commit_resolved_url(self, plan_id, index_pk, record, url):
        if not valid_url(url):
            raise ValueError("Invalid resolved URL")
        with self.transaction() as execute:
            windows = self._detail_windows(index_pk, plan_id)
            if not windows:
                raise ValueError("Unlinked detail")
            for window in windows:
                self._store_target(index_pk, window, replace(record, original_url=url), now())
            execute("""UPDATE index_records SET original_url=coalesce(original_url,?),
                detail_status='succeeded',detail_error=NULL WHERE index_pk=?""", (url, index_pk))

    def commit_direct_detail(self, index_pk: int, raw_bytes: bytes, content_encoding: str,
                             status_code: int, final_url: str, detail_url: str, parse_result: ParseResult,
                             archive: HtmlArchive, source_id=None, carrier=None, *, plan_id=None) -> int:
        if not valid_url(detail_url) or not 200 <= status_code < 300:
            raise ValueError("Expected a valid successful detail response")
        with self.transaction() as execute:
            row = execute("SELECT * FROM index_records WHERE index_pk=?", (index_pk,)).fetchone()
            windows = self._detail_windows(index_pk, plan_id)
            if not row or not any((w["observed_detail_url"] or row["detail_url"]) == detail_url for w in windows):
                raise ValueError("Unknown direct detail")
            record = IndexRecordInput(**{f.name: row[f.name] for f in fields(IndexRecordInput)
                                         if f.name in row.keys()})
            for window in windows:
                observed = replace(record, original_url=None, detail_url=window["observed_detail_url"] or detail_url)
                target = self._store_target(index_pk, window, observed, now())
            path = archive.write_bytes(raw_bytes, content_encoding or "identity")
            snap = Snapshot(path, archive.read_decoded(path), status_code, final_url, "article", False)
            sid = self._commit_fetch_result(target, FetchResult(TaskStatus.SUCCEEDED, 1, [snap]))
            article = self._commit_parse_result(sid, parse_result, source_id, carrier, None)
            execute("UPDATE index_records SET detail_status='succeeded',detail_error=NULL WHERE index_pk=?", (index_pk,))
            return article

    def commit_fetch_result(self, target_id: int, result: FetchResult, execution_id=None) -> int | None:
        with self.transaction():
            return self._commit_fetch_result(target_id, result, execution_id)

    def _commit_fetch_result(self, target_id, result, execution_id=None):
        execute = self.db.execute
        snapshot_id = None
        stamp = now()
        for s in result.snapshots:
            eligible = (result.fetch_status == TaskStatus.SUCCEEDED and s is result.latest
                        and s.page_class == "article")
            parse_status = "pending" if eligible else "unavailable"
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
            if row is None:
                row = execute("SELECT snapshot_id FROM snapshots WHERE target_id=? AND content_hash=?",
                              (target_id, digest)).fetchone()
            snapshot_id = row[0]
            if not eligible and s.page_class != "redirect":
                execute("""INSERT INTO attempts(stage,ref_id,execution_id,error_type,error_msg,status_code,created_at)
                        VALUES('fetch',?,?,?,?,?,?)""", (target_id, execution_id, s.page_class,
                        s.decode_error or (result.error if s is result.latest else s.page_class), s.status_code, stamp))
        last = result.latest
        if result.error and (not last or last.page_class == "redirect"):
            execute("""INSERT INTO attempts(stage,ref_id,execution_id,error_type,error_msg,created_at)
                    VALUES('fetch',?,?,'transient_error',?,?)""", (target_id, execution_id, result.error, stamp))
        execute("""UPDATE url_targets SET fetch_status=?,attempts=attempts+?,next_retry_at=?,
                last_status_code=?,last_error=?,final_url=?,updated_at=? WHERE target_id=?""",
                (result.fetch_status, result.attempts, result.next_retry_at, last.status_code if last else None,
                 result.error, last.final_url if last else None, stamp, target_id))
        return snapshot_id

    def commit_parse_result(self, snapshot_id: int, result: ParseResult, *, source_id=None,
                            carrier=None, intro_title=None) -> int:
        with self.transaction():
            return self._commit_parse_result(snapshot_id, result, source_id, carrier, intro_title)

    def _commit_parse_result(self, snapshot_id, result, source_id, carrier, intro_title):
        execute = self.db.execute
        row = execute("""SELECT s.target_id,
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
        source_id = next((s for s in (source_id, result.source_id) if s and s != "ringdata"), row["source_id"])
        if carrier is None:
            carrier = result.carrier if result.carrier and result.carrier != "unknown" else row["carrier"]
        article = execute("""INSERT INTO articles(target_id,snapshot_id,parser_name,parser_version,
            template_id,title,subtitle,content_raw,paragraphs_json,author_raw,source_raw,published_at_raw,
            section,edition,body_hash,quality_status,warnings_json,updated_at,intro_title,carrier,source_id)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(target_id,parser_name,parser_version)
            DO UPDATE SET snapshot_id=excluded.snapshot_id,template_id=excluded.template_id,title=excluded.title,
            intro_title=coalesce(nullif(excluded.intro_title,''),articles.intro_title),
            carrier=excluded.carrier,source_id=excluded.source_id,
            subtitle=excluded.subtitle,content_raw=excluded.content_raw,paragraphs_json=excluded.paragraphs_json,
            author_raw=excluded.author_raw,source_raw=excluded.source_raw,published_at_raw=excluded.published_at_raw,
            section=excluded.section,edition=excluded.edition,body_hash=excluded.body_hash,
            quality_status=excluded.quality_status,warnings_json=excluded.warnings_json,
            updated_at=excluded.updated_at RETURNING article_id""",
            (row[0], snapshot_id, result.parser_name, result.parser_version, result.template_id,
             result.title, result.subtitle, result.body_text, json.dumps(result.paragraphs, ensure_ascii=False),
             result.author_raw, result.source_raw, result.published_at_raw, result.section, result.edition,
             hashlib.sha256(result.body_text.encode()).hexdigest(), result.quality_status,
             json.dumps(result.quality_warnings, ensure_ascii=False), now(),
             intro_title if intro_title is not None else result.intro_title,
             carrier, source_id)).fetchone()[0]
        status = {"accepted": "succeeded", "unavailable": "unavailable"}.get(result.quality_status, "needs_review")
        execute("UPDATE snapshots SET parse_status=?,parse_profile=? WHERE snapshot_id=?",
                (status, result.parser_name, snapshot_id))
        return article

    def record_attempt(self, stage: str, ref_id: int, execution_id: int | None,
                       error_type: str, error_msg: str, status_code=None, duration_ms=None):
        with self.transaction() as execute:
            execute("""INSERT INTO attempts(stage,ref_id,execution_id,error_type,error_msg,status_code,
                    duration_ms,created_at) VALUES(?,?,?,?,?,?,?,?)""",
                    (stage, ref_id, execution_id, error_type, error_msg, status_code, duration_ms, now()))

    def recover_interrupted_runs(self):
        with self.transaction() as execute:
            for table, column in (("plans", "status"), ("windows", "status"), ("index_pages", "status"),
                                  ("index_records", "detail_status"), ("url_targets", "fetch_status"),
                                  ("snapshots", "parse_status")):
                execute(f"UPDATE {table} SET {column}='pending' WHERE {column}='running'")
            execute("UPDATE executions SET ended_at=?,stop_reason='interrupted' WHERE ended_at IS NULL", (now(),))

    _hits = "FROM query_hits h JOIN windows w USING(window_id) WHERE w.plan_id=?1"
    # Legacy plain-text link sources have no plan restriction.
    _links = f"""WITH hits AS (SELECT h.* {_hits}), matched AS (
        SELECT index_pk,json_group_array(DISTINCT keyword) AS keywords,
               min(observed_detail_url) AS observed_detail_url FROM hits GROUP BY index_pk
    ), scoped AS (
        SELECT r.index_pk,r.target_id,m.keywords,
            CASE WHEN json_valid(r.link_source) THEN
                CASE json_type(r.link_source,'$.plans."' || ?1 || '"')
                    WHEN 'object' THEN json_extract(r.link_source,'$.plans."' || ?1 || '"')
                    WHEN 'text' THEN json_object('original_url',json_extract(r.link_source,'$.plans."' || ?1 || '"'))
                    ELSE CASE WHEN json_extract(r.link_source,'$.legacy') IS NOT NULL THEN '{{}}' END
                END
                ELSE '{{}}' END AS evidence
        FROM record_targets r JOIN matched m USING(index_pk)
    ), links AS (
        SELECT s.index_pk,s.target_id,s.evidence,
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
        WHERE evidence IS NOT NULL) """

    def quality_counts(self, plan_id: int):
        return dict(self.db.execute(self._links + """SELECT quality_status,count(*) FROM articles
            WHERE target_id IN (SELECT target_id FROM links) GROUP BY quality_status""", (plan_id,)))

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
                CASE WHEN r.index_pk IS NULL THEN coalesce(matched.observed_detail_url,i.detail_url) ELSE r.detail_url END AS detail_url,
                CASE WHEN json_extract(evidence,'$.source')='detail_url' THEN NULL
                     ELSE r.article_url END AS original_url,
                CASE WHEN r.article_url IS NOT NULL THEN 'succeeded'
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
                WHERE a.rn=1 ORDER BY a.article_id,m.index_pk""",
            "window_audit": "SELECT * FROM windows WHERE plan_id=? ORDER BY start_date DESC",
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
            queries["articles"] = self.scope + """, ranked AS (
                SELECT a.*,row_number() OVER (PARTITION BY target_id ORDER BY updated_at DESC,article_id DESC) rn
                FROM articles a WHERE quality_status='accepted' AND trim(content_raw)<>''
                AND target_id IN (SELECT target_id FROM targets))
                SELECT a.article_id,a.title,a.subtitle,a.intro_title,a.content_raw,a.paragraphs_json AS paragraphs,
                m.date_raw AS publication_date_index,a.published_at_raw AS publication_date_page,
                m.publisher_raw,a.source_raw AS original_source,a.source_id,a.carrier,
                coalesce(a.author_raw,i.author_raw) AS author,a.section,coalesce(a.edition,i.edition_raw) AS edition,
                m.article_url,m.detail_url,s.final_url,i.provider_id,m.keywords AS matched_keywords,
                s.fetched_at AS crawl_time,a.parser_name,a.parser_version,a.quality_status,a.relevance_status,
                s.raw_path AS raw_html_path FROM ranked a JOIN snapshots s USING(snapshot_id)
                JOIN links m ON m.target_id=a.target_id JOIN items i ON i.index_pk=m.index_pk
                WHERE a.rn=1 AND (?2 IS NULL OR a.carrier=?2) ORDER BY a.article_id,m.index_pk"""
            queries["crawl_failures"] = self.tasks + """SELECT * FROM tasks
                WHERE status NOT IN ('pending','running','succeeded') ORDER BY source_id,stage,ref_id"""
            queries["media_coverage"] = self.tasks + """, media(carrier) AS (
                VALUES('newspaper'),('website'),('unknown')
            ), totals AS (
                SELECT source_id,count(*) AS windows FROM windows WHERE plan_id=?1 GROUP BY source_id
            ), indexed AS (
                SELECT source_id,carrier,count(*) AS records FROM items GROUP BY source_id,carrier
            ), accepted AS (
                SELECT source_id,carrier,count(*) AS articles FROM (
                    SELECT t.source_id,a.carrier,row_number() OVER (
                        PARTITION BY t.source_id,target_id ORDER BY updated_at DESC,article_id DESC) rn
                    FROM targets t JOIN articles a USING(target_id)
                    WHERE quality_status='accepted' AND trim(content_raw)<>'') WHERE rn=1 GROUP BY source_id,carrier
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
        SELECT i.*,matched.observed_detail_url FROM index_records i JOIN matched USING(index_pk)
    ), targets AS (
        SELECT i.source_id,l.target_id,min(i.index_pk) AS index_pk
        FROM links l JOIN items i USING(index_pk) GROUP BY i.source_id,l.target_id
    ), details AS (
        SELECT i.*,coalesce(observed_detail_url,detail_url) AS scoped_url,
            CASE WHEN detail_status='succeeded' THEN 'pending' ELSE detail_status END AS scoped_status
        FROM items i WHERE coalesce(observed_detail_url,detail_url) IS NOT NULL
        AND NOT EXISTS (SELECT 1 FROM links l WHERE l.index_pk=i.index_pk)
    ) """

    # A successful RingData parse can still need newspaper-specific verification.
    _parse_tasks = scope + """, parse_tasks AS (
        SELECT t.source_id,t.index_pk,s.snapshot_id,a.source_id AS parsed_source,a.carrier AS parsed_carrier,
               CASE WHEN t.source_id!='ringdata' AND s.parse_status='succeeded'
                         AND NOT EXISTS (SELECT 1 FROM articles verified
                             WHERE verified.target_id=s.target_id AND verified.snapshot_id=s.snapshot_id
                             AND verified.source_id=t.source_id)
                    THEN 'pending' ELSE s.parse_status END AS status
        FROM targets t JOIN snapshots s USING(target_id)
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
        FROM targets t JOIN url_targets USING(target_id)
        UNION ALL SELECT t.source_id,'parse',snapshot_id,t.status,parse_profile,status_code
        FROM parse_tasks t JOIN snapshots USING(snapshot_id)
    ) """

    def retry(self, plan_id, sources, stage, reason):
        table, key, column, clear = {
            "index": ("windows", "window_id", "status", "error_msg=NULL"),
            "detail": ("index_records", "index_pk", "detail_status", "detail_error=NULL"),
            "fetch": ("url_targets", "target_id", "fetch_status", "last_error=NULL,next_retry_at=NULL"),
        }[stage]
        states = {"transient": ["failed", "retry_wait"], "waiting_auth": ["waiting_auth"],
                  "needs_review": ["needs_review"], "all": ["failed", "retry_wait", "waiting_auth", "needs_review"]}
        with self.transaction() as execute:
            execute(self.tasks + f"""UPDATE {table} SET {column}='pending',{clear} WHERE {key} IN (
                SELECT ref_id FROM tasks WHERE stage=?2 AND source_id IN (SELECT value FROM json_each(?3))
                AND status IN (SELECT value FROM json_each(?4)))""",
                    (plan_id, stage, json.dumps(sources), json.dumps(states[reason])))
            count = execute("SELECT changes()").fetchone()[0]
            if count:
                execute("UPDATE plans SET status='pending' WHERE plan_id=?", (plan_id,))
            return count

    def snapshots_for_parse(self, plan_id, source, pending=False):
        return self.db.execute(self._parse_tasks + """
            SELECT s.*,i.title_raw,i.carrier,i.publisher_raw,
                   CASE WHEN i.source_id='ringdata' THEN coalesce(t.parsed_source,i.source_id)
                        ELSE i.source_id END AS source_id,
                   CASE WHEN t.parsed_source!='ringdata' THEN nullif(t.parsed_carrier,'unknown') END AS verified
            FROM parse_tasks t JOIN items i USING(index_pk) JOIN snapshots s USING(snapshot_id)
            WHERE t.source_id=?2 AND (?3=0 OR t.status='pending')
            ORDER BY s.snapshot_id""", (plan_id, source, pending))

