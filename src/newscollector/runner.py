import asyncio
import errno
import hashlib
import json
import random
import re
import signal
import socket
import sqlite3
from contextlib import AsyncExitStack, contextmanager
from dataclasses import fields, replace
from datetime import date, timedelta
from threading import current_thread, main_thread
from urllib.parse import urlsplit

import httpx

from .archive import HtmlArchive, archive_abort_check, decompress_http_body
from .db.repository import now
from .db.schema import as_utc, utc_stamp
from .fetch.classifier import missing_article_prompt
from .fetch.downloader import AsyncDownloader, Snapshot, utc_now
from .fetch.encoding import decode_archived, is_blocking_encoding_warning
from .index.base import IndexRecordInput, PaginationDrift
from .index.importer import has_credentials, safe_diagnostic, safe_inspect_url, valid_url
from .index.newspapers import get_adapter, is_website_source
from .index.newspapers.chinanews import ChinaNewsAdapter
from .index.newspapers.web_common import WebNewsAdapter, WebPage
from .index.newspapers.gmw import GmwAdapter
from .index.newspapers.people_daily import PeopleDailyAdapter
from .index.planner import Window, decide_window_plan
from .index.ringdata_cdp import AuthRequiredError
from .monitor import collection_status, source_metrics
from .parse.base import ParseResult
from .parse.pipeline import check_replacement_chars, parse_html


def _parse(cfg, adapter, row, decoded, url):
    source = row["source_id"]
    identity_url = row["observed_detail_url"] or row["detail_url"] or url
    if adapter is None:
        parsed = parse_html(decoded.text, url, row["title_raw"], cfg.templates)
    elif isinstance(adapter, WebNewsAdapter):
        record = IndexRecordInput(row["provider_id"], row["title_raw"], provider=source, source_id=source,
                                  original_url=row["original_url"] if "original_url" in row.keys() else identity_url,
                                  detail_url=row["detail_url"], publisher_raw=row["publisher_raw"],
                                  date_raw=row["date_raw"], summary_raw=row["summary_raw"],
                                  edition_raw=row["edition_raw"], carrier=row["carrier"])
        parsed = adapter.parse_article_html(decoded.text, url, row["title_raw"], record=record)
    elif isinstance(adapter, PeopleDailyAdapter) and urlsplit(identity_url).path == "/rmrb/pd.html":
        record = IndexRecordInput(row["provider_id"], row["title_raw"], detail_url=identity_url,
                                  publisher_raw=row["publisher_raw"], date_raw=row["date_raw"],
                                  edition_raw=row["edition_raw"], carrier=row["carrier"], summary_raw=row["summary_raw"])
        parsed = adapter.parse_article_html(decoded.text, url, record=record, index_url=row["detail_url"])
    else:
        parsed = adapter.parse_article_html(decoded.text, url, row["title_raw"])
    if parsed is None:
        raise ValueError("Missing parse result")
    if "legacy_conflicts" in row.keys():
        parsed.quality_status = "needs_review"
        parsed.quality_warnings.extend(w for w in row["legacy_conflicts"] if w not in parsed.quality_warnings)
    parsed.quality_warnings.extend(decoded.warnings)
    if not (parsed.body_text or "").strip() or any(is_blocking_encoding_warning(w) for w in decoded.warnings):
        parsed.quality_status = "needs_review"
    check_replacement_chars(parsed)
    if isinstance(adapter, WebNewsAdapter):
        return parsed, parsed.carrier
    carrier = row["verified"] or row["carrier"]
    if carrier != "website":
        if parsed.carrier == "website":
            carrier = "website"
        elif adapter and hasattr(adapter, "validate_carrier"):
            evidence = IndexRecordInput("", row["title_raw"], original_url=url,
                                        publisher_raw=parsed.source_raw or row["publisher_raw"])
            carrier = adapter.validate_carrier(evidence)
            if source == "workercn_grrb" and parsed.source_raw and "工人日报" not in parsed.source_raw:
                carrier = "website" if "工人网" in parsed.source_raw or "中工网" in parsed.source_raw else "unknown"
        else:
            carrier = parsed.carrier or carrier
    return parsed, carrier


def reparse(repo, cfg, plan_id=None, source=None):
    archive = HtmlArchive(cfg.paths.html_dir)
    seen = set()
    auth_pages = {}
    adapters = {"ringdata": None}
    plans = [plan_id] if plan_id is not None else [r[0] for r in repo.db.execute("SELECT plan_id FROM plans")]
    for pid in plans:
        for sid in repo.plan_sources(pid):
            if source and sid != source:
                continue
            for row in repo.snapshots_for_parse(pid, sid):
                key = (row["snapshot_id"], row["index_pk"])
                if key in seen:
                    continue
                provenance = sid
                if provenance not in adapters:
                    adapters[provenance] = get_adapter(provenance, config=cfg)
                adapter = adapters[provenance]
                try:
                    decoded = archive.read_decoded(row["raw_path"], row["encoding"])
                    url = row["final_url"]
                    if provenance == "workercn_grrb" and missing_article_prompt(decoded.text):
                        repo.mark_not_found(row["snapshot_id"])
                        seen.add(key)
                        continue
                    parsed, carrier = _parse(cfg, adapter, repo.snapshot_identity(row), decoded, url)
                except AuthRequiredError:
                    auth_pages.setdefault((row["target_id"], row["index_pk"]), []).append(
                        (row["fetched_at"], row["snapshot_id"]))
                    seen.add(key)
                    continue
                except (sqlite3.Error, MemoryError):
                    raise
                except Exception as exc:
                    if _storage_error(exc):
                        raise
                    with repo.transaction() as execute:
                        execute("UPDATE snapshots SET parse_status='needs_review' WHERE snapshot_id=?",
                                (row["snapshot_id"],))
                        repo.record_attempt("parse", row["snapshot_id"], None, "ParseError", type(exc).__name__)
                    seen.add(key)
                    continue
                repo.commit_parse_result(row["snapshot_id"], parsed, source_id=provenance, carrier=carrier,
                                         index_pk=row["index_pk"])
                seen.add(key)
    for (_, index_pk), pages in auth_pages.items():
        latest = max(pages)[1]
        repo.mark_auth_snapshot(latest, index_pk, [sid for _, sid in pages if sid != latest])
    return len(seen)


def _storage_error(exc):
    if isinstance(exc, sqlite3.DatabaseError):
        if isinstance(exc, (sqlite3.IntegrityError, sqlite3.ProgrammingError)):
            return False
        code = getattr(exc, "sqlite_errorcode", None)
        if code is not None:
            return (code & 0xff) in (sqlite3.SQLITE_IOERR, sqlite3.SQLITE_FULL, sqlite3.SQLITE_CORRUPT,
                                     sqlite3.SQLITE_NOTADB, sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_READONLY)
        return any(msg in str(exc).lower() for msg in (
            "disk i/o", "disk is full", "database is full", "corrupt", "malformed",
            "not a database", "cantopen", "unable to open database file", "readonly", "read-only"))
    return isinstance(exc, OSError) and (
        exc.errno in (errno.ENOSPC, errno.EIO) or getattr(exc, "winerror", None) == 112)


def _endpoint(url):
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    port = parts.port
    if (scheme, port) in (("https", 443), ("http", 80)):
        port = None
    return scheme, (parts.hostname or "").lower(), port, parts.path or "/"


def auth_commands(plan, config, cdp_url):
    def quote(value):
        return "'" + safe_diagnostic(str(value)).replace("'", "''") + "'"

    common = f" --plan {quote(plan)} --source people_daily"
    if config:
        common += " --config " + quote(config)
    browser = common
    if cdp_url and not has_credentials(cdp_url):
        try:
            parts = urlsplit(cdp_url)
            host, port = parts.hostname, parts.port
        except ValueError:
            host = None
        if host and parts.scheme in ("http", "https", "ws", "wss"):
            host = f"[{host}]" if ":" in host else host
            authority = host if port is None else f"{host}:{port}"
            if valid_url("http://" + authority):
                browser += " --cdp-url " + quote(f"{parts.scheme}://{authority}")
    prefix = "python -m newscollector "
    retries = [prefix + "retry" + common + f" --stage {stage} --reason waiting_auth"
               for stage in ("detail", "index")]
    return dict(check_command=prefix + "auth-check" + browser,
                resume_commands=[*retries, prefix + "resume" + browser])


def auth_diagnostic(exc, stage, title, url, commands):
    inspect = None if exc.inspect_url_rejected else safe_inspect_url(exc.inspect_url or url)
    return dict(source="people_daily", stage=stage, auth_reason=exc.reason, status_code=exc.status_code,
                article_title=safe_diagnostic(title or exc.article_title),
                inspect_url=inspect,
                detail=safe_diagnostic(str(exc))[:500], **commands)


def _web_auth_diagnostic(repo, pid, source, search_url, config, cdp_url=None):
    row = repo.db.execute(repo.tasks + """
        SELECT p.name,t.stage,w.window_id,w.next_page_no,coalesce(w.keyword,i.title_raw) AS title,
            coalesce(u.original_url,d.scoped_url) AS url,coalesce(t.error_msg,a.error_msg) AS error,
            coalesce(t.status_code,a.status_code) AS code
        FROM tasks t JOIN plans p ON p.plan_id=?1
        LEFT JOIN windows w ON t.stage='index' AND w.window_id=t.ref_id
        LEFT JOIN details d ON t.stage='detail' AND d.index_pk=t.ref_id
        LEFT JOIN url_targets u ON t.stage='fetch' AND u.target_id=t.ref_id
        LEFT JOIN targets f ON f.target_id=u.target_id AND f.source_id=t.source_id
        LEFT JOIN items i ON i.index_pk=coalesce(d.index_pk,f.index_pk)
        LEFT JOIN attempts a ON a.attempt_id=(SELECT max(attempt_id) FROM attempts
            WHERE stage=t.stage AND ref_id=t.ref_id)
        WHERE t.source_id=?2 AND t.status='waiting_auth' AND t.stage IN ('index','detail','fetch')
        ORDER BY a.attempt_id DESC,t.ref_id LIMIT 1""", (pid, source)).fetchone()
    if not row:
        return

    stage = row["stage"]
    url = search_url if stage == "index" else row["url"]
    inspect = None
    if valid_url(url) and not has_credentials(url):
        inspect = urlsplit(url)._replace(query="", fragment="").geturl()
    error = row["error"] or "waiting_auth"
    code = row["code"]
    if not code and (match := re.search(r"\bHTTP\s+([1-5]\d\d)\b", error)):
        code = int(match[1])
    reason = error.partition(":")[0]
    if reason not in ("captcha_required", "login_expired", "access_denied", "cdp_connect_failed"):
        if re.search(r"captcha|验证码|人机验证", error, re.I):
            reason = "captcha_required"
        elif code == 401 or re.search(r"login|登录", error, re.I):
            reason = "login_expired"
        else:
            reason = "access_denied" if code == 403 else "waiting_auth"

    def clean(value):
        if value and re.search(r"(?:\d{1,3}\.){3}\d{1,3}|(?:[a-f0-9]{0,4}:){2,}|cookie|token|bearer", value, re.I):
            return "Sensitive diagnostic omitted"
        return safe_diagnostic(value)

    def quote(value):
        return "'" + safe_diagnostic(str(value)).replace("'", "''") + "'"

    common = f" --plan {quote(row['name'])} --source {source}"
    suffix = " --config " + quote(config) if config else ""
    browser = ""
    if cdp_url and not has_credentials(cdp_url):
        try:
            parts = urlsplit(cdp_url)
            host, port = parts.hostname, parts.port
        except ValueError:
            host = None
        if host and parts.scheme in ("http", "https", "ws", "wss"):
            host = f"[{host}]" if ":" in host else host
            authority = host if port is None else f"{host}:{port}"
            if valid_url("http://" + authority):
                browser = " --cdp-url " + quote(f"{parts.scheme}://{authority}")
    commands = [f"python -m newscollector retry{common} --stage {stage} --reason waiting_auth{suffix}",
                f"python -m newscollector resume{common}{suffix}{browser}"]
    return dict(source=source, stage=stage, auth_reason=reason, status_code=code,
                article_title=clean(row["title"]), detail=clean(error)[:500],
                inspect_url=inspect, window_id=row["window_id"], page_no=row["next_page_no"],
                check_command=None, resume_commands=commands)


def _waiting_diagnostic(repo, pid, search_url, commands):
    row = repo.db.execute(repo.tasks + """
        SELECT t.stage,t.ref_id,coalesce(i.title_raw,w.keyword) AS title,
            coalesce(i.scoped_url,u.original_url) AS url,a.error_msg,a.status_code
        FROM tasks t
        LEFT JOIN details i ON t.stage='detail' AND i.index_pk=t.ref_id
        LEFT JOIN windows w ON t.stage='index' AND w.window_id=t.ref_id
        LEFT JOIN url_targets u ON t.stage='fetch' AND u.target_id=t.ref_id
        LEFT JOIN attempts a ON a.attempt_id=(SELECT max(attempt_id) FROM attempts
            WHERE stage=t.stage AND ref_id=t.ref_id)
        WHERE t.source_id='people_daily' AND t.status='waiting_auth'
        ORDER BY CASE t.stage WHEN 'detail' THEN 0 WHEN 'index' THEN 1 ELSE 2 END,t.ref_id LIMIT 1""",
        (pid,)).fetchone()
    if row:
        reason = (row["error_msg"] or "").partition(":")[0]
        if reason not in ("captcha_required", "login_expired", "access_denied", "cdp_connect_failed"):
            reason = "waiting_auth"
        exc = AuthRequiredError("已有任务等待人工复核", reason=reason, status_code=row["status_code"])
        url = search_url if row["stage"] == "index" else row["url"]
        return auth_diagnostic(exc, row["stage"], row["title"], url, commands)


def detail_record(row):
    record = IndexRecordInput(**{f.name: row[f.name] for f in fields(IndexRecordInput) if f.name in row.keys()})
    return replace(record, original_url=None, detail_url=row["scoped_url"])


class _Retries:
    def __init__(self, repo, execution, config, downloader, blocks, fatal, mark_storage_error):
        self.repo = repo
        self.execution = execution
        self.config = config
        self.downloader = downloader
        self.clock = downloader.clock
        self.fatal = fatal
        self.mark_storage_error = mark_storage_error
        self.auto = config.auto_enabled
        self.auth_commands = None
        self.auth_endpoints = {(stage, _endpoint(url) if url else None) for stage, url in blocks}

    def ready(self, pid, source, stage):
        return self.repo.ready_tasks(pid, source, stage, self.auto, self.clock())

    def delay(self, count):
        steps = self.config.backoff_seconds
        jitter = self.config.jitter_ratio
        return steps[min(count, len(steps) - 1)] * (1 + random.uniform(-jitter, jitter))

    def schedule(self, count, deadline=None):
        # Count scheduled retries separately from HTTP attempts. The initial request is free.
        if count >= self.config.max_auto_retries:
            return "failed", count, None
        if deadline is None:
            deadline = utc_stamp(self.clock() + timedelta(seconds=self.delay(count)))
        return "retry_wait", count + 1, deadline

    def failure(self, stage, key, exc, count=0, state=None, cursor=None, url=None, header="", detail_failure=None):
        if _storage_error(exc):
            raise exc
        if self.fatal():
            return
        cursor = getattr(exc, "pagination_state", cursor)
        response = exc.response if isinstance(exc, httpx.HTTPStatusError) else None
        code = response.status_code if response is not None else None
        if response is not None:
            header = response.headers.get("Retry-After", "")
        deadline = None
        if isinstance(exc, AuthRequiredError) or code == 401:
            state = "waiting_auth"
        elif stage == "parse" or isinstance(exc, PaginationDrift):
            state = "needs_review"
        elif code in (404, 410):
            state = "unavailable"
        elif code == 429 or state == "retry_wait" or (header and code and (code in (408, 418) or code >= 500)):
            fallback = self.delay(count) if code == 429 or state == "retry_wait" else None
            state = "retry_wait"
            endpoint = str(exc.request.url) if response is not None else url
            if endpoint:
                deadline = self.downloader.cool(endpoint, header, fallback)
        elif (isinstance(exc, (httpx.RequestError, ConnectionError, TimeoutError, socket.gaierror))
              or code in (408, 418) or (code and code >= 500)):
            state = "retry_wait"
        state = state or ("needs_review" if stage in ("detail", "parse", "index") else "failed")
        if state == "retry_wait":
            state, count, deadline = self.schedule(count, deadline)
        if state == "waiting_auth" and stage == "index":
            self.auth_endpoints.add(("index", None))
        elif state == "waiting_auth" and stage == "detail" and url:
            self.auth_endpoints.add((stage, _endpoint(url)))
        message = f"HTTP {code}" if code else str(exc)[:500] or type(exc).__name__
        message = type(exc).__name__ if isinstance(exc, httpx.RequestError) else safe_diagnostic(message)
        if isinstance(exc, AuthRequiredError) and self.auth_commands and stage in ("index", "detail"):
            code = exc.status_code
            message = f"{exc.reason}: {safe_diagnostic(str(exc))[:500]}"
        with self.repo.transaction() as execute:
            self.repo.record_attempt(stage, key, self.execution, type(exc).__name__, message, code)
            if stage == "index":
                execute("""UPDATE windows SET status=?,error_msg=?,updated_at=?,retry_count=?,next_retry_at=?,
                    pagination_state_json=coalesce(?,pagination_state_json) WHERE window_id=? AND status='running'""",
                        (state, message, now(), count, deadline, json.dumps(cursor, ensure_ascii=False) if cursor else None, key))
            elif stage == "detail":
                if detail_failure:
                    pid, snapshot = detail_failure
                    self.repo.record_detail_failure(key, pid, url, snapshot, state, message,
                                                    self.execution, deadline, count)
                execute("""UPDATE index_records SET detail_status=?,detail_attempts=detail_attempts+1,
                    detail_error=?,detail_retry_count=?,next_retry_at=? WHERE index_pk=? AND detail_status='running'""",
                        (state, message, count, deadline, key))
            elif stage == "fetch":
                execute("""UPDATE url_targets SET fetch_status=?,attempts=attempts+1,last_error=?,
                    updated_at=?,retry_count=?,next_retry_at=?,last_status_code=? WHERE target_id=? AND fetch_status='running'""",
                        (state, message, now(), count, deadline, code, key))
            else:
                execute("UPDATE snapshots SET parse_status=? WHERE snapshot_id=?", (state, key))


async def _wait(stop, sleep, seconds):
    if stop.is_set():
        return
    if seconds <= 0:
        await asyncio.sleep(0)
        return
    timer = asyncio.create_task(sleep(seconds))
    stopped = asyncio.create_task(stop.wait())
    try:
        await asyncio.wait((timer, stopped), return_when=asyncio.FIRST_COMPLETED)
        if timer.done():
            timer.result()
    finally:
        timer.cancel()
        stopped.cancel()
        await asyncio.gather(timer, stopped, return_exceptions=True)


async def _index(repo, pid, source, adapter, stop, stats, delay, retries, search_url):
    rows = retries.ready(pid, source, "index")
    if not rows:
        return False
    row = rows[0]
    key, number = row["window_id"], row["next_page_no"]
    if search_url and (deadline := retries.downloader.cooling_until(search_url)):
        repo.db.execute("UPDATE windows SET status='retry_wait',next_retry_at=? WHERE window_id=?",
                        (utc_stamp(deadline), key))
        return True
    if stats["pages"] and delay:
        await _wait(stop, asyncio.sleep, random.uniform(*delay))
        if stop.is_set():
            return False
    window = Window(row["keyword"], date.fromisoformat(row["start_date"]),
                    date.fromisoformat(row["end_exclusive"]), row["sort_order"], source)
    stats["pages"] += 1
    if not repo.db.execute("""UPDATE windows SET status='running',updated_at=?
            WHERE window_id=? AND status=?""", (now(), key, row["status"])).rowcount:
        stats["pages"] -= 1
        return False
    try:
        state = json.loads(row["pagination_state_json"]) if row["pagination_state_json"] else None
        if state is None and number > 1:
            state = {"page_no": number}
        if source == "gmw_gmrb" and state is not None and row["page_size"] is not None:
            state.setdefault("raw_page_size", row["page_size"])
        options = {"stop_event": stop, "abort_check": retries.fatal} if isinstance(adapter, GmwAdapter) else {}
        page = await adapter.fetch_page(window.keyword, window, state, **options)
        if retries.fatal():
            return False
        status = getattr(page, "status", "succeeded")
        if page.page_no != number:
            raise PaginationDrift("Unexpected page number")
        if status == "scan_continue":
            cursor = page.next_page_state
            if not cursor or (not stop.is_set() and cursor["raw_page"] <= (state or {}).get("raw_page", 1)):
                raise PaginationDrift("Non-advancing scan")
            repo.db.execute("""UPDATE windows SET status='pending',pagination_state_json=?,updated_at=?,
                error_msg=NULL,next_retry_at=NULL,retry_count=0 WHERE window_id=?""",
                            (json.dumps(cursor), now(), key))
            return True
        reverse_scan = source in ("xinhua_net", "cctv_web")
        if status == "partial_capacity" and not reverse_scan:
            repo.db.execute("""UPDATE windows SET status='partial_capacity',reported_hits=coalesce(?,reported_hits),
                error_msg=?,updated_at=? WHERE window_id=?""",
                            (page.reported_hits, getattr(page, "error_msg", None), now(), key))
            return True
        if status not in ("succeeded", "partial_capacity"):
            error = getattr(page, "error_msg", None) or status
            retries.failure("index", key, ValueError(error), row["retry_count"], status,
                            getattr(page, "next_page_state", None), getattr(page, "response_url", None) or search_url,
                            (getattr(page, "headers", None) or {}).get("Retry-After", ""))
            return True
        # Reverse scans use raw page boundaries, not the planner's split threshold.
        if number == 1 and state is None and not reverse_scan:
            search = json.loads(repo.db.execute("SELECT config_json FROM plans WHERE plan_id=?", (pid,)).fetchone()[0])["search"]
            caps = adapter.capabilities()
            if isinstance(page, WebPage) and page.observed_cap:
                caps = replace(caps, display_cap=min(caps.display_cap or page.observed_cap, page.observed_cap))
            if not caps.page_size and page.page_size:
                caps = replace(caps, page_size=page.page_size)
            hits = page.reported_hits
            if hits is None and source == "cyol_zgqnb":
                hits = getattr(page, "raw_total", None)
            threshold = min(search["split_threshold"], search["reported_display_cap"])
            # A planning threshold alone is not evidence of a China News result cap.
            if source == "chinanews" and (window.end_exclusive - window.start_date).days == 1:
                threshold = None
            decision = decide_window_plan(window, hits, caps, threshold)
            if decision == "partial_capacity" and not isinstance(page, WebPage):
                repo.db.execute("""UPDATE windows SET status='partial_capacity',reported_hits=?,
                    updated_at=? WHERE window_id=?""", (hits, now(), key))
                return True
            if len(decision) == 2:
                repo.split_window(key, hits)
                return True
            if decision == "partial_capacity" and not page.observed_cap:
                page = replace(page, status="partial_capacity", next_page_state=None)
        if isinstance(page, WebPage) and page.observed_cap and not page.next_page_state:
            page = replace(page, status="partial_capacity")
        if source in ("workercn_grrb", "gmw_gmrb"):
            invalid = getattr(page, "invalid_dates", ())
            page = replace(page, records=[r if pos in invalid else replace(r, original_url=r.original_url or r.detail_url)
                                          for pos, r in enumerate(page.records, 1)])
        repo.commit_index_page(key, page, execution_id=retries.execution)
    except Exception as exc:
        if isinstance(exc, AuthRequiredError) and retries.auth_commands:
            stats["auth_diagnostic"] = auth_diagnostic(exc, "index", window.keyword, search_url, retries.auth_commands)
        retries.failure("index", key, exc, row["retry_count"], url=search_url)
    else:
        repo.db.execute("UPDATE windows SET status='pending' WHERE window_id=? AND status='running'", (key,))
    return True


async def verify_detail_history(repo, cfg, adapter, record, row, result, snapshot=None):
    digest = snapshot.raw_path.name.split(".")[0] if snapshot else hashlib.sha256(result.raw_bytes).hexdigest()
    prior = repo.prior_detail_identity(record, row, digest)
    if not prior:
        return result.parse_result
    decoded = snapshot.decoded if snapshot else decode_archived(
        decompress_http_body(result.raw_bytes, result.content_encoding), None)
    parsed, _ = await asyncio.to_thread(_parse, cfg, adapter, prior, decoded, prior["final_url"])
    return parsed


def _direct_snapshot(archive, result, fatal):
    if fatal():
        return None
    if not valid_url(result.final_url):
        raise ValueError("Invalid response URL")
    path = archive.write_bytes(result.raw_bytes, result.content_encoding or "identity")
    return Snapshot(path, archive.read_decoded(path), result.status_code, result.final_url,
                    "http_error" if result.status_code >= 400 else "article", False)


async def _articles(repo, pid, source, adapter, execution, stop, limit, stats, delay, cfg, archive, retries, *, verify_only=False):
    downloader = retries.downloader
    resolved = 0

    async def pool(stage, rows, size, process):
        # Reserve and claim synchronously on the event loop. Only the fixed workers are tasks.
        candidates = enumerate(rows)
        paused = set()

        def pause_details():
            nonlocal candidates
            endpoints = {url for name, url in retries.auth_endpoints if name == "detail"}
            if not endpoints - paused:
                return
            paused.update(endpoints)
            pending, blocked = [], []
            for number, task in candidates:
                if _endpoint(task["scoped_url"]) in paused:
                    blocked.append(task["index_pk"])
                else:
                    pending.append((number, task))
            candidates = iter(pending)
            if blocked:
                repo.db.execute("""UPDATE index_records SET detail_status='waiting_auth',next_retry_at=NULL
                    WHERE index_pk IN (SELECT value FROM json_each(?))
                    AND detail_status IN ('pending','retry_wait','succeeded')""", (json.dumps(blocked),))

        if stage == "detail" and retries.auth_endpoints:
            pause_details()

        async def worker():
            try:
                while not stop.is_set() and (limit is None or stats["articles"] + resolved < limit):
                    item = next(candidates, None)
                    if item is None:
                        return
                    n, row = item
                    stats["articles"] += 1
                    claimed = repo.claim_article(stage, row, retries.auto, retries.clock(),
                                                 retries.config.max_auto_retries)
                    if claimed is None:
                        stats["articles"] -= 1
                        continue
                    consumed = await process(row, claimed[0], n)
                    if stage == "detail" and retries.auth_endpoints:
                        pause_details()
                        if "auth_diagnostic" in stats:
                            return
                    if not consumed:
                        stats["articles"] -= 1
            except Exception as exc:
                retries.mark_storage_error(exc, stats)
                raise

        results = await asyncio.gather(*(worker() for _ in range(min(size, len(rows)))), return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                raise result
        return next(candidates, None) is not None

    async def detail(row, count, n):
        nonlocal resolved
        key = row["index_pk"]
        record = detail_record(row)
        url = record.detail_url
        attempted = False
        try:
            if not valid_url(url):
                raise ValueError("Invalid detail URL")
            public = source == "people_daily" and record.carrier == "website"
            if public:
                host = urlsplit(url).hostname
                if not host.endswith(".people.com.cn") or host == "data.people.com.cn":
                    retries.failure("detail", key, ValueError("Unsupported non-paper database detail"),
                                    state="unavailable")
                    return False
            else:
                endpoint = ("detail", _endpoint(url))
                if n and delay and endpoint not in retries.auth_endpoints:
                    await _wait(stop, asyncio.sleep, random.uniform(*delay))
                    if retries.fatal():
                        return False
                    if stop.is_set():
                        repo.db.execute("UPDATE index_records SET detail_status=? WHERE index_pk=?",
                                        (row["detail_status"], key))
                        return False
                if endpoint in retries.auth_endpoints:
                    repo.db.execute("UPDATE index_records SET detail_status='waiting_auth',next_retry_at=NULL "
                                    "WHERE index_pk=?", (key,))
                    return False
                if deadline := downloader.cooling_until(url):
                    repo.db.execute("UPDATE index_records SET detail_status='retry_wait',next_retry_at=? WHERE index_pk=?",
                                    (utc_stamp(deadline), key))
                    return False
                attempted = True
                if isinstance(adapter, PeopleDailyAdapter):
                    async def verify_before_archive(detail):
                        return await verify_detail_history(repo, cfg, adapter, record, row, detail)

                    result = await adapter.resolve_detail(record, index_url=row["detail_url"],
                                                          verify_history=verify_before_archive)
                else:
                    result = await adapter.resolve_detail(record)
                if retries.fatal():
                    return True
                if (result.status_code or 0) >= 400:
                    raise httpx.HTTPStatusError("Detail HTTP error", request=httpx.Request("GET", url),
                                                response=httpx.Response(result.status_code))
                if result.parse_result is not None or not result.original_url:
                    if result.raw_bytes is None or result.detail_url != record.detail_url:
                        raise ValueError("Missing or inconsistent detail response")
                    parsed = result.parse_result or ParseResult("detail", "1", quality_warnings=["missing_parse"])
                    snapshot = await asyncio.to_thread(_direct_snapshot, archive, result, retries.fatal)
                    if snapshot and isinstance(adapter, PeopleDailyAdapter) and parsed.quality_status == "accepted":
                        parsed = await verify_detail_history(repo, cfg, adapter, record, row, result, snapshot)
                    if not retries.fatal():
                        repo.commit_direct_detail(key, result.raw_bytes, result.content_encoding, result.status_code,
                                                  result.final_url, url, parsed, archive, source,
                                                  parsed.carrier or record.carrier, plan_id=pid, snapshot=snapshot,
                                                  execution_id=execution)
                    return True
                url = result.original_url
            repo.commit_resolved_url(pid, key, record, url)
            resolved += 1
            return False
        except Exception as exc:
            if isinstance(exc, AuthRequiredError) and retries.auth_commands:
                stats["auth_diagnostic"] = auth_diagnostic(exc, "detail", record.title_raw, record.detail_url,
                                                          retries.auth_commands)
            failure = None
            if isinstance(exc, httpx.HTTPStatusError) and not retries.fatal():
                evidence = exc.response.extensions.get("detail_result")
                if evidence:
                    snapshot = await asyncio.to_thread(_direct_snapshot, archive, evidence, retries.fatal)
                    failure = (pid, snapshot)
            retries.failure("detail", key, exc, count, url=record.detail_url, detail_failure=failure)
            return attempted

    async def parse(row, snapshot, decoded=None, url=None):
        try:
            if decoded is None:
                row = repo.snapshot_identity(row)
                decoded = await asyncio.to_thread(archive.read_decoded, row["raw_path"], row["encoding"])
                url = row["final_url"]
            elif isinstance(adapter, PeopleDailyAdapter):
                stored = repo.db.execute("SELECT * FROM snapshots WHERE snapshot_id=?", (snapshot,)).fetchone()
                row = repo.snapshot_identity({**row, **stored})
                url = row["final_url"]
            if retries.fatal():
                return
            parsed, carrier = await asyncio.to_thread(_parse, cfg, adapter, dict(row), decoded, url)
            if not retries.fatal():
                repo.commit_parse_result(snapshot, parsed, source_id=row["source_id"], carrier=carrier,
                                         index_pk=row["index_pk"])
        except Exception as exc:
            retries.failure("parse", snapshot, exc)
            if not retries.fatal():
                repo.db.execute("""UPDATE record_targets SET verified_snapshot_id=?,verify_status='needs_review',
                    verify_warnings_json=? WHERE index_pk=? AND target_id=?""",
                    (snapshot, json.dumps([type(exc).__name__]), row["index_pk"], row["target_id"]))

    async def fetch(row, count, n):
        key, url = row["target_id"], row["original_url"]
        endpoint = ("fetch", _endpoint(url))
        if endpoint in retries.auth_endpoints:
            repo.db.execute("UPDATE url_targets SET fetch_status='waiting_auth',next_retry_at=NULL WHERE target_id=?",
                            (key,))
            return False
        if deadline := downloader.cooling_until(url):
            repo.db.execute("UPDATE url_targets SET fetch_status='retry_wait',next_retry_at=? WHERE target_id=?",
                            (utc_stamp(deadline), key))
            return False
        try:
            options = {"allowed_url": adapter.allowed_url} if isinstance(adapter, WebNewsAdapter) else {}
            fetched = await downloader.download(url, fallback=retries.delay(count), defer=True, **options)
            if isinstance(adapter, ChinaNewsAdapter) and fetched.fetch_status == "succeeded":
                await adapter.complete_article(fetched, downloader, archive)
            if retries.fatal():
                return True
            if fetched.fetch_status == "waiting_auth":
                retries.auth_endpoints.add(endpoint)
            if fetched.fetch_status == "retry_wait" and fetched.attempts:
                fetched.fetch_status, count, fetched.next_retry_at = retries.schedule(count, fetched.next_retry_at)
            snapshot = repo.commit_fetch_result(key, fetched, execution, retry_count=count, record=row)
        except Exception as exc:
            retries.failure("fetch", key, exc, count)
            return True
        if fetched.fetch_status == "succeeded":
            repo.db.execute("UPDATE snapshots SET parse_status='running' WHERE snapshot_id=? AND parse_status='pending'",
                            (snapshot,))
            await parse(row, snapshot, fetched.latest.decoded, fetched.latest.final_url)
        return bool(fetched.requests_sent)

    if not verify_only:
        workers = 1 if isinstance(adapter, PeopleDailyAdapter) else cfg.scheduler.workers(source)
        more = await pool("detail", retries.ready(pid, source, "detail"), workers, detail)
    if stop.is_set() or (source == "people_daily" and "auth_diagnostic" in stats):
        return
    # Resolutions reserve capacity only until the deduplicated fetch queue is ready.
    resolved = 0
    for row in repo.snapshots_for_parse(pid, source, pending=True).fetchall():
        if stop.is_set() or (limit is not None and stats["articles"] >= limit):
            return
        # Each source has one collector. Verification belongs to its link, not the shared download.
        if not row["already_counted"]:
            stats["articles"] += 1
        await parse(row, row["snapshot_id"])
    if verify_only or stop.is_set():
        return
    await pool("fetch", retries.ready(pid, source, "fetch"), cfg.fetch.per_host_concurrency, fetch)
    return more and limit is not None and stats["articles"] < limit


async def run_plan(repo, cfg, plan_id, *, sources=None, resume=False, stop_event=None,
                   max_pages=None, max_articles=None, cdp_url=None, adapter_factory=None,
                   downloader_transport=None, clock=utc_now, sleep=asyncio.sleep, config_path=None, human_waiter=None):
    """Run under the caller's SingleInstanceLock, including recovery and execution audit."""
    selected = repo.plan_sources(plan_id, sources)
    if not selected or "ringdata" in selected:
        raise ValueError("Select newspaper sources for run/resume")
    archive = HtmlArchive(cfg.paths.html_dir)
    orphans = []
    if resume:
        repo.recover_interrupted_runs()
        archive.cleanup_temp_files()
        HtmlArchive(cfg.paths.html_dir / "index").cleanup_temp_files()
        known = (row[0] for row in repo.db.execute("SELECT raw_path FROM snapshots"))
        orphans = [path.as_posix() for path in archive.find_orphan_files(known)]
    stop = stop_event or asyncio.Event()
    execution = repo.create_execution(plan_id)
    stats = {s: dict(pages=0, articles=0) for s in selected}
    previous = None
    status = reason = "failed"

    storage_error = None

    def mark_storage_error(exc, counts):
        nonlocal storage_error
        if storage_error is None and _storage_error(exc):
            storage_error = exc
            counts["storage_error"] = type(exc).__name__
            stop.set()

    @contextmanager
    def guard_storage(counts):
        # Runs before the adapter exits, even if cleanup later raises.
        try:
            yield
        except Exception as exc:
            mark_storage_error(exc, counts)
            raise

    # Keep adapters open until every source has had a chance to publish shared downloads.
    collecting = set(selected)
    published = asyncio.Event()

    def finished(source):
        collecting.discard(source)
        if not collecting:
            published.set()

    async def collect(source):
        counts = stats[source]
        try:
            if stop.is_set():
                return
            repo.enforce_retry_limit(plan_id, source, cfg.retry.max_auto_retries, cfg.retry.auto_enabled)
            blocks = repo.auth_blocks(plan_id, source)
            retries = _Retries(repo, execution, cfg.retry, downloader, blocks, lambda: storage_error, mark_storage_error)
            if source == "people_daily":
                name = repo.db.execute("SELECT name FROM plans WHERE plan_id=?", (plan_id,)).fetchone()[0]
                retries.auth_commands = auth_commands(name, config_path, cdp_url)
            search_url = cfg.newspapers.get(source, {}).get("search_url")
            async with AsyncExitStack() as stack:
                options = {"cdp_url": cdp_url} if source == "people_daily" else {}
                if is_website_source(source):
                    options["cdp_url"] = cdp_url or cfg.newspapers[source].get("cdp_url")
                if source == "gmw_gmrb" and cfg.newspapers.get(source, {}).get("cdp_url"):
                    options["cdp_url"] = cfg.newspapers[source]["cdp_url"]
                adapter = (adapter_factory(source) if adapter_factory else
                           get_adapter(source, config=cfg, **options))
                if isinstance(adapter, WebNewsAdapter):
                    adapter.stop_event = stop
                    adapter.abort_check = retries.fatal
                if isinstance(adapter, PeopleDailyAdapter):
                    adapter.abort_check = retries.fatal
                    adapter.defer_detail_archive = True
                    if human_waiter is not None:
                        adapter.human_waiter = human_waiter
                    adapter.stop_event = stop
                if hasattr(adapter, "__aenter__"):
                    adapter = await stack.enter_async_context(adapter)
                elif hasattr(adapter, "aclose"):
                    stack.push_async_callback(adapter.aclose)
                stack.enter_context(guard_storage(counts))
                while not stop.is_set() and "auth_diagnostic" not in counts:
                    articles_left = max_articles is None or counts["articles"] < max_articles
                    if articles_left:
                        more = await _articles(repo, plan_id, source, adapter, execution, stop, max_articles, counts,
                                               None if adapter_factory else cfg.index.detail_delay_seconds,
                                               cfg, archive, retries)
                        if more:
                            continue
                    if stop.is_set() or (source == "people_daily" and any(
                            stage == "detail" for stage, _ in retries.auth_endpoints)):
                        break
                    pages_left = ("index", None) not in retries.auth_endpoints and (
                        max_pages is None or counts["pages"] < max_pages)
                    if pages_left and await _index(repo, plan_id, source, adapter, stop, counts,
                                                   None if adapter_factory else cfg.index.page_delay_seconds,
                                                   retries, search_url):
                        continue
                    if stop.is_set():
                        break
                    deadlines = repo.retry_deadlines(plan_id, source)
                    if not deadlines:
                        break
                    current = as_utc(clock())
                    articles_left = max_articles is None or counts["articles"] < max_articles
                    due = [as_utc(stamp) if stamp else current for stage, stamp in deadlines
                           if (pages_left if stage == "index" else articles_left)]
                    if not due or not retries.auto:
                        break
                    delay = (min(due) - current).total_seconds()
                    if delay > cfg.retry.max_idle_wait_seconds:
                        break
                    if delay <= 0:
                        # A deadline can expire during the preceding batch.
                        repo.enforce_retry_limit(plan_id, source, cfg.retry.max_auto_retries)
                        if not any(retries.ready(plan_id, source, stage) for stage, _ in deadlines
                                   if (pages_left if stage == "index" else articles_left)):
                            break
                        continue
                    await _wait(stop, sleep, delay)
                if source == "people_daily" and blocks and "auth_diagnostic" not in counts:
                    info = _waiting_diagnostic(repo, plan_id, search_url, retries.auth_commands)
                    if info:
                        counts["auth_diagnostic"] = info
                elif source != "people_daily" and retries.auth_endpoints:
                    info = _web_auth_diagnostic(repo, plan_id, source, search_url, config_path,
                                                options.get("cdp_url"))
                    if info:
                        counts["auth_diagnostic"] = info
                if len(selected) > 1:
                    finished(source)
                    await published.wait()
                    await _articles(repo, plan_id, source, adapter, execution, stop, max_articles, counts,
                                    None, cfg, archive, retries, verify_only=True)
        except Exception as exc:
            mark_storage_error(exc, counts)
            counts.update(paused="failed", error=counts.get("storage_error", type(exc).__name__))
        finally:
            finished(source)

    next_retry_at = None
    resume_command = None
    plan_status = "failed"
    try:
        if current_thread() is main_thread():
            previous = signal.signal(signal.SIGINT, lambda *_: stop.set())
        async with AsyncDownloader(cfg.fetch, archive, downloader_transport, clock=clock,
                                   abort_check=lambda: storage_error is not None) as downloader:
            token = archive_abort_check.set(lambda: storage_error is not None)
            try:
                await asyncio.gather(*(collect(source) for source in selected))
            finally:
                archive_abort_check.reset(token)
        if storage_error is not None:
            status, reason = "failed", "storage_error"
            return dict(execution_id=execution, status=status, selected_status=status, plan_status=plan_status,
                        stop_reason=reason, sources=stats, orphan_archives=orphans, next_retry_at=None,
                        resume_command=None)
        metrics = source_metrics(repo, plan_id)
        deadlines = []
        for source in selected:
            stats[source]["accepted_total"] = metrics[source]["accepted"]
            if metrics[source]["retry_wait"]:
                deadline = metrics[source]["next_retry_at"] or utc_stamp(clock())
                stats[source]["next_retry_at"] = deadline
                deadlines.append(deadline)
        next_retry_at = min(deadlines, default=None)
        plan_status = collection_status(metrics, metrics, stats)
        if stop.is_set():
            status, reason = "pending", "stopped"
        elif next_retry_at:
            status = reason = "retry_wait"
            name = repo.db.execute("SELECT name FROM plans WHERE plan_id=?", (plan_id,)).fetchone()[0]
            resume_command = "python -m newscollector resume --plan '" + safe_diagnostic(name).replace("'", "''") + "'"
            if sources:
                resume_command += "".join(f" --source {source}" for source in selected)
        else:
            status = collection_status(metrics, selected, stats)
            reason = "completed" if status == "succeeded" else status
            if status == "pending" and max_articles is not None and any(
                counts["articles"] >= max_articles and
                any(metrics[source]["stages"].get(stage, {}).get("pending", 0)
                    for stage in ("detail", "fetch", "parse"))
                for source, counts in stats.items()
            ):
                reason = "budget_reached"
    except Exception as exc:
        if storage_error is None and not _storage_error(exc):
            raise
        storage_error = storage_error or exc
        stop.set()
        status, reason = "failed", "storage_error"
    finally:
        if previous is not None:
            signal.signal(signal.SIGINT, previous)
        if storage_error is None:
            try:
                repo.finish_execution(execution, reason, dict(stats, orphan_archives=orphans,
                                                              selected_status=status), plan_status)
            except Exception as exc:
                if not _storage_error(exc):
                    raise
                storage_error = exc
                stop.set()
                status, reason = "failed", "storage_error"
    return dict(execution_id=execution, status=status, selected_status=status,
                plan_status="failed" if storage_error else plan_status,
                stop_reason=reason, sources=stats, orphan_archives=orphans,
                next_retry_at=next_retry_at, resume_command=resume_command,
                auth_diagnostics=[s["auth_diagnostic"] for s in stats.values() if "auth_diagnostic" in s])

