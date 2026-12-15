import asyncio
import json
import random
import signal
from contextlib import AsyncExitStack
from dataclasses import fields, replace
from datetime import date
from threading import current_thread, main_thread
from urllib.parse import urlsplit

import httpx

from .archive import HtmlArchive
from .db.repository import now
from .fetch.downloader import AsyncDownloader
from .index.base import IndexRecordInput, PaginationDrift
from .index.importer import valid_url
from .index.newspapers import get_adapter
from .index.planner import Window, decide_window_plan
from .index.ringdata_cdp import AuthRequiredError
from .monitor import plan_status_summary
from .parse.pipeline import parse_html


def _parse(repo, cfg, adapter, row, snapshot_id, decoded, url):
    source = row["source_id"]
    if adapter is None:
        parsed = parse_html(decoded.text, url, row["title_raw"], cfg.templates)
    else:
        parsed = adapter.parse_article_html(decoded.text, url, row["title_raw"])
    if parsed is None:
        raise ValueError("Missing parse result")
    parsed.quality_warnings.extend(decoded.warnings)
    if {"encoding_ambiguous", "high_mojibake", "high_replacement_rate"}.intersection(decoded.warnings):
        parsed.quality_status = "needs_review"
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
    repo.commit_parse_result(snapshot_id, parsed, source_id=source, carrier=carrier)


def reparse(repo, cfg, plan_id=None, source=None):
    archive = HtmlArchive(cfg.paths.html_dir)
    seen = set()
    adapters = {"ringdata": None}
    plans = [plan_id] if plan_id is not None else [r[0] for r in repo.db.execute("SELECT plan_id FROM plans")]
    for pid in plans:
        for sid in repo.plan_sources(pid):
            if source and sid != source:
                continue
            for row in repo.snapshots_for_parse(pid, sid):
                key = (row["snapshot_id"], row["source_id"])
                if key in seen:
                    continue
                provenance = row["source_id"]
                if provenance not in adapters:
                    adapters[provenance] = get_adapter(provenance, config=cfg)
                adapter = adapters[provenance]
                decoded = archive.read_decoded(row["raw_path"], row["encoding"])
                _parse(repo, cfg, adapter, row, row["snapshot_id"], decoded, row["final_url"])
                seen.add(key)
    return len(seen)


def _failure(repo, execution, stage, key, exc, state=None, cursor=None):
    code = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
    if isinstance(exc, AuthRequiredError):
        state = "waiting_auth"
    elif isinstance(exc, PaginationDrift):
        state = "needs_review"
    elif isinstance(exc, (httpx.RequestError, TimeoutError)) or code == 429 or (code and code >= 500):
        state = "retry_wait"
    state = state or "failed"
    message = str(exc)[:500] or type(exc).__name__
    repo.record_attempt(stage, key, execution, type(exc).__name__, message, code)
    if stage == "index":
        repo.db.execute("""UPDATE windows SET status=?,error_msg=?,updated_at=?,
            pagination_state_json=coalesce(?,pagination_state_json) WHERE window_id=?""",
                        (state, message, now(), json.dumps(cursor, ensure_ascii=False) if cursor else None, key))
    elif stage == "detail":
        repo.db.execute("""UPDATE index_records SET detail_status=?,detail_attempts=detail_attempts+1,
            detail_error=? WHERE index_pk=?""", (state, message, key))
    elif stage == "fetch":
        repo.db.execute("""UPDATE url_targets SET fetch_status=?,attempts=attempts+1,last_error=?,
            updated_at=? WHERE target_id=?""", (state, message, now(), key))
    else:
        repo.db.execute("UPDATE snapshots SET parse_status=? WHERE snapshot_id=?", (state, key))
    return state


async def _index(repo, pid, source, adapter, execution, stop, limit, stats, delay):
    drift = 0
    search = json.loads(repo.db.execute("SELECT config_json FROM plans WHERE plan_id=?", (pid,)).fetchone()[0])["search"]
    while not stop.is_set() and (limit is None or stats["pages"] < limit):
        rows = repo.list_pending_windows(pid, source)
        if not rows:
            break
        if stats["pages"] and delay:
            await asyncio.sleep(random.uniform(*delay))
            if stop.is_set():
                break
        row = rows[0]
        key, number = row["window_id"], row["next_page_no"]
        window = Window(row["keyword"], date.fromisoformat(row["start_date"]),
                        date.fromisoformat(row["end_exclusive"]), row["sort_order"], source)
        repo.db.execute("UPDATE windows SET status='running',updated_at=? WHERE window_id=?", (now(), key))
        try:
            state = json.loads(row["pagination_state_json"]) if row["pagination_state_json"] else None
            if state is None and number > 1:
                state = {"page_no": number}
            stats["pages"] += 1
            with repo.pagination_guard(key):
                page = await adapter.fetch_page(window.keyword, window, state)
                status = getattr(page, "status", "succeeded")
                if status != "succeeded":
                    return _failure(repo, execution, "index", key, ValueError(status), status,
                                    getattr(page, "next_page_state", None))
                if page.page_no != number:
                    raise PaginationDrift("Unexpected page number")
            if number == 1 and state is None:
                caps = adapter.capabilities()
                if not caps.page_size and page.page_size:
                    caps = replace(caps, page_size=page.page_size)
                hits = page.reported_hits
                if hits is None and source == "cyol_zgqnb":
                    hits = getattr(page, "raw_total", None)
                decision = decide_window_plan(window, hits, caps, min(search["split_threshold"],
                                                                      search["reported_display_cap"]))
                if decision == "partial_capacity":
                    repo.db.execute("""UPDATE windows SET status='partial_capacity',reported_hits=?,
                        updated_at=? WHERE window_id=?""", (hits, now(), key))
                    continue
                if len(decision) == 2:
                    repo.split_window(key, hits)
                    continue
            # These M3 adapters expose public paper URLs as detail links.
            if source in ("workercn_grrb", "gmw_gmrb"):
                page = replace(page, records=[replace(r, original_url=r.original_url or r.detail_url)
                                              for r in page.records])
            repo.commit_index_page(key, page)
            drift = 0
        except PaginationDrift as exc:
            _failure(repo, execution, "index", key, exc)
            drift += 1
            if drift >= 2:
                return "needs_review"
        except Exception as exc:
            return _failure(repo, execution, "index", key, exc)
        finally:
            repo.db.execute("UPDATE windows SET status='pending' WHERE window_id=? AND status='running'", (key,))


async def _articles(repo, pid, source, adapter, execution, stop, limit, stats, delay, cfg, archive, downloader):
    details = repo.db.execute(repo.scope + """
        SELECT * FROM details WHERE source_id=?2 AND scoped_status='pending' ORDER BY index_pk LIMIT ?3""",
                              (pid, source, -1 if limit is None else limit)).fetchall()
    for n, row in enumerate(details):
        if stop.is_set():
            return
        if n and delay:
            await asyncio.sleep(random.uniform(*delay))
            if stop.is_set():
                return
        key = row["index_pk"]
        record = IndexRecordInput(**{f.name: row[f.name] for f in fields(IndexRecordInput) if f.name in row.keys()})
        record = replace(record, original_url=None, detail_url=row["scoped_url"])
        repo.db.execute("UPDATE index_records SET detail_status='running' WHERE index_pk=?", (key,))
        try:
            if source == "people_daily" and record.carrier == "website":
                url = record.detail_url
                host = urlsplit(url).hostname if valid_url(url) else ""
                if host.endswith(".people.com.cn") and host != "data.people.com.cn":
                    repo.commit_resolved_url(pid, key, record, url)
                else:
                    _failure(repo, execution, "detail", key, ValueError("Unsupported non-paper database detail"),
                             "unavailable")
                continue
            result = await adapter.resolve_detail(record)
            if result.status_code == 429 or (result.status_code or 0) >= 500:
                raise httpx.HTTPStatusError("Detail HTTP error", request=httpx.Request("GET", result.detail_url),
                                            response=httpx.Response(result.status_code))
            parsed = result.parse_result
            if parsed is None and result.original_url:
                repo.commit_resolved_url(pid, key, record, result.original_url)
                continue
            stats["articles"] += 1
            if not parsed or parsed.quality_status != "accepted" or not parsed.body_text.strip():
                raise ValueError("Detail parse failed")
            repo.commit_direct_detail(key, result.raw_bytes, result.content_encoding, result.status_code,
                                      result.final_url, result.detail_url, parsed, archive, source,
                                      "website" if record.carrier == "website" else parsed.carrier or record.carrier,
                                      plan_id=pid)
        except Exception as exc:
            return _failure(repo, execution, "detail", key, exc)

    # Include newly resolved links to previously archived RingData articles.
    for row in repo.snapshots_for_parse(pid, source, pending=True).fetchall():
        if stop.is_set() or (limit is not None and stats["articles"] >= limit):
            return
        stats["articles"] += 1
        try:
            decoded = archive.read_decoded(row["raw_path"], row["encoding"])
            _parse(repo, cfg, adapter, row, row["snapshot_id"], decoded, row["final_url"])
        except Exception as exc:
            return _failure(repo, execution, "parse", row["snapshot_id"], exc)

    targets = repo.db.execute(repo.scope + """
        SELECT t.target_id,u.original_url,i.title_raw,i.source_id,i.carrier,i.publisher_raw,NULL AS verified
        FROM targets t JOIN items i USING(index_pk) JOIN url_targets u USING(target_id)
        WHERE t.source_id=?2 AND u.fetch_status='pending' ORDER BY t.target_id""", (pid, source)).fetchall()
    for row in targets:
        if stop.is_set() or (limit is not None and stats["articles"] >= limit):
            return
        key = row["target_id"]
        if not repo.db.execute("""UPDATE url_targets SET fetch_status='running'
                WHERE target_id=? AND fetch_status='pending'""", (key,)).rowcount:
            continue
        stats["articles"] += 1
        try:
            fetched = await downloader.download(row["original_url"])
            snapshot = repo.commit_fetch_result(key, fetched, execution)
        except Exception as exc:
            return _failure(repo, execution, "fetch", key, exc)
        if fetched.fetch_status in ("failed", "retry_wait", "waiting_auth"):
            return fetched.fetch_status
        if fetched.fetch_status == "succeeded":
            try:
                _parse(repo, cfg, adapter, row, snapshot, fetched.latest.decoded, fetched.latest.final_url)
            except Exception as exc:
                return _failure(repo, execution, "parse", snapshot, exc)


async def run_plan(repo, cfg, plan_id, *, sources=None, resume=False, stop_event=None,
                   max_pages=None, max_articles=None, cdp_url=None, adapter_factory=None,
                   downloader_transport=None):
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

    async def collect(source):
        counts = stats[source]
        try:
            if repo.db.execute(repo.tasks + """
                    SELECT 1 FROM tasks WHERE source_id=?2 AND status='waiting_auth' LIMIT 1""",
                               (plan_id, source)).fetchone():
                counts["paused"] = "waiting_auth"
                return
            async with AsyncExitStack() as stack:
                options = {"cdp_url": cdp_url} if source in ("people_daily", "gmw_gmrb") else {}
                adapter = (adapter_factory(source) if adapter_factory else
                           get_adapter(source, config=cfg, **options))
                if hasattr(adapter, "__aenter__"):
                    adapter = await stack.enter_async_context(adapter)
                elif hasattr(adapter, "aclose"):
                    stack.push_async_callback(adapter.aclose)
                pause = await _index(repo, plan_id, source, adapter, execution, stop, max_pages, counts,
                                     None if adapter_factory else cfg.index.page_delay_seconds)
                if not pause and not stop.is_set():
                    pause = await _articles(repo, plan_id, source, adapter, execution, stop, max_articles, counts,
                                            None if adapter_factory else cfg.index.detail_delay_seconds,
                                            cfg, archive, downloader)
                if pause:
                    counts["paused"] = pause
        except Exception as exc:
            counts.update(paused="failed", error=type(exc).__name__)

    try:
        if current_thread() is main_thread():
            previous = signal.signal(signal.SIGINT, lambda *_: stop.set())
        async with AsyncDownloader(cfg.fetch, archive, downloader_transport) as downloader:
            await asyncio.gather(*(collect(source) for source in selected), return_exceptions=False)
        metrics = plan_status_summary(repo, plan_id)["sources"]
        for source, summary in metrics.items():
            if source in stats:
                stats[source]["accepted_total"] = summary["accepted"]
        if stop.is_set():
            status, reason = "pending", "stopped"
        else:
            status = next((key for key in ("waiting_auth", "needs_review", "failed", "blocked", "pending")
                           if any(m[key] for m in metrics.values()) or
                           any(v.get("paused") == key for v in stats.values())), "succeeded")
            if status == "blocked":
                status = "failed"
            reason = "completed" if status == "succeeded" else status
            if status == "pending" and max_articles is not None and any(
                counts["articles"] >= max_articles and
                any(metrics[source]["stages"].get(stage, {}).get("pending", 0)
                    for stage in ("detail", "fetch", "parse"))
                for source, counts in stats.items()
            ):
                reason = "budget_reached"
    finally:
        if previous is not None:
            signal.signal(signal.SIGINT, previous)
        repo.finish_execution(execution, reason, dict(stats, orphan_archives=orphans), status)
    return dict(execution_id=execution, status=status, stop_reason=reason, sources=stats, orphan_archives=orphans)

