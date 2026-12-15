"""Synthetic, offline O1 scheduling scenarios."""
import asyncio
import json
import shutil
import sqlite3
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from email.utils import format_datetime
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import yaml

from newscollector.config import Retry, load_config
from newscollector.db.schema import migrate
from newscollector.index.base import IndexPageResult, IndexRecordInput, PaginationDrift
from newscollector.index.newspapers.base import DetailResult, SourceCapabilities
from newscollector.index.newspapers.gmw import GmwAdapter
from newscollector.index.planner import full_range_window
from newscollector.index.ringdata_cdp import AuthRequiredError
from newscollector.parse.base import ParseResult
from newscollector.runner import run_plan

SOURCE = "workercn_grrb"
PEOPLE_DETAIL = "https://data.people.com.cn/rmrb/pd.html"
WINDOW = full_range_window("word", date(2025, 1, 1), date(2025, 12, 31), SOURCE)
START = datetime(2026, 1, 1, tzinfo=timezone.utc)


def record(n, host="a.test"):
    return IndexRecordInput(str(n), str(n), original_url=f"https://{host}/{n}")


class Adapter:
    def capabilities(self):
        return SourceCapabilities()

    def parse_article_html(self, text, url, title):
        return ParseResult("synthetic", "1", title=title, body_text=text, quality_status="accepted")


@pytest.fixture
def local(cfg, tmp_path):
    return replace(cfg, paths=replace(cfg.paths, html_dir=tmp_path / "html"),
                   fetch=replace(cfg.fetch, per_host_min_interval_seconds=0),
                   retry=replace(cfg.retry, jitter_ratio=0, max_idle_wait_seconds=0))


class Clock:
    current = START

    def __init__(self):
        self.waits = []

    async def sleep(self, seconds):
        self.waits.append(seconds)
        self.current += timedelta(seconds=seconds)


async def run(repo, cfg, serve, adapter=None, clock=None, **kwargs):
    clock = clock or Clock()
    return await run_plan(repo, cfg, 1, adapter_factory=lambda _: adapter or Adapter(),
                          downloader_transport=httpx.MockTransport(serve),
                          clock=lambda: clock.current, sleep=clock.sleep, **kwargs)


def seed(repo, cfg, *records):
    repo.create_plan("plan", cfg, [WINDOW])
    repo.commit_index_page(1, IndexPageResult(1, list(records), True))


def ok(request):
    return httpx.Response(200, text="<p>synthetic</p>")


@pytest.mark.parametrize("error,state", [(AuthRequiredError, "waiting_auth"), (TimeoutError, "retry_wait"),
                                          (PaginationDrift, "needs_review")])
async def test_page_two(repo, local, error, state):
    repo.create_plan("plan", local, [WINDOW, replace(WINDOW, keyword="other")])
    events = []

    class Pages(Adapter):
        async def fetch_page(self, keyword, window, cursor):
            events.append(keyword)
            if keyword == "other":
                return IndexPageResult(1, [record(2)], True)
            if cursor:
                raise error()
            return IndexPageResult(1, [record(1)], next_page_state={"page_no": 2})

    def serve(request):
        events.append(request.url.path)
        return ok(request)

    result = await run(repo, local, serve, Pages())
    assert events.index("/1") < events.index("word", events.index("word") + 1)
    assert result["sources"][SOURCE]["accepted_total"] == 2
    assert repo.db.execute("SELECT status FROM windows WHERE keyword='word'").fetchone()[0] == state


@pytest.mark.parametrize("code", [None, 503, 408, 418])
async def test_retry_one_of_nine(repo, local, code):
    seed(repo, local, *map(record, range(1, 10)))
    clock = Clock()

    def serve(request):
        if request.url.path == "/2":
            if code is None:
                raise httpx.ReadTimeout("timeout")
            return httpx.Response(code)
        return ok(request)

    result = await run(repo, local, serve, clock=clock)
    assert result["sources"][SOURCE]["accepted_total"] == 8
    assert not clock.waits and result["stop_reason"] == "retry_wait"
    assert result["next_retry_at"] == (START + timedelta(seconds=15)).isoformat(timespec="microseconds")
    assert tuple(repo.db.execute("SELECT fetch_status,attempts,retry_count,next_retry_at FROM url_targets "
                                 "WHERE target_id=2").fetchone()) == ("retry_wait", 2, 1, result["next_retry_at"])
    cfg = replace(local, retry=replace(local.retry, max_idle_wait_seconds=15))
    result = await run(repo, cfg, ok, clock=clock, resume=True)
    assert clock.waits == [15] and result["sources"][SOURCE]["accepted_total"] == 9
    assert result["status"] == "succeeded"


@pytest.mark.parametrize("code", [404, 410])
async def test_dead(repo, local, code):
    seed(repo, local, record(1), record(2))
    await run(repo, local, lambda r: httpx.Response(code) if r.url.path == "/1" else ok(r))
    await run(repo, local, ok, resume=True)
    assert [tuple(r) for r in repo.db.execute("SELECT fetch_status,attempts FROM url_targets ORDER BY target_id")] == [
        ("unavailable", 1), ("succeeded", 1)]


@pytest.mark.parametrize("header", ["7", format_datetime(START + timedelta(seconds=7), usegmt=True)])
async def test_host_cooldown(repo, local, header):
    seed(repo, local, record(1), record(2), record(3, "b.test"))
    clock, events = Clock(), []

    def serve(request):
        events.append((request.url.path, clock.current))
        if len(events) == 1:
            return httpx.Response(429, headers={"Retry-After": header})
        return ok(request)

    result = await run(repo, replace(local, retry=replace(local.retry, max_idle_wait_seconds=10)), serve, clock=clock)
    assert events[:2] == [("/1", START), ("/3", START)]
    assert clock.waits == [7] and all(t == START + timedelta(seconds=7) for _, t in events[2:])
    assert result["status"] == "succeeded"


async def test_exhaust(repo, local):
    seed(repo, local, record(1))
    clock = Clock()
    cfg = replace(local, retry=replace(local.retry, max_idle_wait_seconds=180))
    result = await run(repo, cfg, lambda _: httpx.Response(503), clock=clock)
    assert clock.waits == [15, 60, 180] and result["status"] == "failed"
    assert tuple(repo.db.execute("SELECT fetch_status,attempts,retry_count,next_retry_at FROM url_targets").fetchone()
                 ) == ("failed", 8, 3, None)


async def test_existing_auth(repo, local):
    seed(repo, local, record(1), record(2))
    repo.db.execute("UPDATE windows SET status='waiting_auth'")
    result = await run(repo, local, lambda r: httpx.Response(401) if r.url.path == "/1" else ok(r))
    assert result["status"] == "waiting_auth" and result["sources"][SOURCE]["accepted_total"] == 1
    assert tuple(repo.db.execute("SELECT fetch_status,retry_count FROM url_targets WHERE target_id=1").fetchone()
                 ) == ("waiting_auth", 0)


async def test_disk_stop(repo, local, monkeypatch):
    seed(repo, local, *map(record, range(1, 5)))
    stop = asyncio.Event()

    def fail(*args, **kwargs):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(repo, "commit_fetch_result", fail)
    result = await run(repo, local, ok, stop_event=stop)
    assert stop.is_set() and result["status"] == "failed"
    # Three bounded claims are already in flight. Fatal storage errors forbid any further writes.
    assert [r[0] for r in repo.db.execute("SELECT fetch_status FROM url_targets ORDER BY target_id")] == [
        "running", "running", "running", "pending"]
    assert repo.db.execute("SELECT count(*) FROM query_hits").fetchone()[0] == 4


async def test_gmw_scan(repo, local):
    repo.create_plan("plan", local, [replace(WINDOW, source_id="gmw_gmrb")])
    calls = []

    async def search(word, n):
        calls.append(n)
        dates = ["2026-01-01"] * 2 if n <= 30 else ["2024-01-01", "2025-01-01"]
        items = [dict(pubtime=d, title="synthetic", url=f"https://a.test/{n}/{d}") for d in dates]
        return dict(page=dict(totalCount=64, numPerPage=2, pageCount=32, currentPage=n), result=dict(list=items))

    adapter = GmwAdapter(search)
    adapter.parse_article_html = Adapter().parse_article_html
    await run(repo, local, ok, adapter, max_pages=1)
    row = repo.db.execute("SELECT * FROM windows").fetchone()
    assert row["status"] == "pending" and json.loads(row["pagination_state_json"])["raw_page"] == 31
    result = await run(repo, local, ok, adapter, resume=True)
    assert calls == list(range(1, 33)) and result["status"] == "succeeded"
    assert result["sources"]["gmw_gmrb"]["accepted_total"] == 2
    assert not repo.db.execute("SELECT 1 FROM attempts").fetchone()


def test_migration(repo, cfg):
    seed(repo, cfg, record(1))
    for table, count in [("windows", "retry_count"), ("index_records", "detail_retry_count"),
                         ("url_targets", "retry_count")]:
        repo.db.execute(f"ALTER TABLE {table} DROP COLUMN {count}")
        if table != "url_targets":
            repo.db.execute(f"ALTER TABLE {table} DROP COLUMN next_retry_at")
    migrate(repo.db)
    migrate(repo.db)
    assert repo.db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert not repo.db.execute("PRAGMA foreign_key_check").fetchall()
    assert tuple(repo.db.execute("""SELECT keyword,title_raw,u.original_url,w.retry_count,i.detail_retry_count,
        u.retry_count FROM windows w JOIN query_hits h USING(window_id,keyword) JOIN index_records i USING(index_pk)
        JOIN record_targets USING(index_pk) JOIN url_targets u USING(target_id)""").fetchone()) == (
        "word", "1", "https://a.test/1", 0, 0, 0)


async def test_retry_index_and_detail(repo, local):
    repo.create_plan("plan", local, [replace(WINDOW, source_id="people_daily")])
    clock = Clock()
    events = []

    class Details(Adapter):
        async def fetch_page(self, keyword, window, cursor):
            events.append("index")
            if events.count("index") == 1:
                raise ConnectionResetError()
            return IndexPageResult(1, [IndexRecordInput("1", "title", detail_url=PEOPLE_DETAIL)], True)

        async def resolve_detail(self, item):
            events.append("detail")
            if events.count("detail") == 1:
                httpx.Response(429, headers={"Retry-After": "5"},
                               request=httpx.Request("GET", item.detail_url)).raise_for_status()
            return DetailResult(item.detail_url, "https://b.test/1")

    cfg = replace(local, retry=replace(local.retry, max_idle_wait_seconds=15))
    result = await run(repo, cfg, ok, Details(), clock)
    assert result["status"] == "succeeded"
    assert events == ["index", "index", "detail", "detail"] and clock.waits == [15, 5]
    assert repo.db.execute("SELECT next_retry_at FROM index_records").fetchone()[0] is None


async def test_disable_then_interrupt_wait(repo, local):
    seed(repo, local, record(1))
    cfg = replace(local, retry=replace(local.retry, auto_enabled=False))
    clock = Clock()
    result = await run(repo, cfg, lambda r: httpx.Response(429, headers={"Retry-After": "8"}), clock=clock)
    due = (START + timedelta(seconds=8)).isoformat(timespec="microseconds")
    assert result["next_retry_at"] == due and not clock.waits
    assert repo.db.execute("SELECT next_retry_at FROM url_targets").fetchone()[0] == due
    stop = asyncio.Event()

    async def interrupt(seconds):
        clock.waits.append(seconds)
        stop.set()
        await asyncio.Event().wait()

    clock.sleep = interrupt
    cfg = replace(local, retry=replace(local.retry, max_idle_wait_seconds=10))
    result = await run(repo, cfg, ok, clock=clock, stop_event=stop)
    assert result["stop_reason"] == "stopped" and clock.waits == [8]
    assert result["next_retry_at"] == due


async def test_null_deadline_and_disabled(repo, local):
    seed(repo, local, record(1), record(2))
    repo.db.execute("UPDATE url_targets SET fetch_status='retry_wait' WHERE target_id=1")
    disabled = replace(local, retry=replace(local.retry, auto_enabled=False))
    result = await run(repo, disabled, ok)
    assert result["status"] == "retry_wait" and result["sources"][SOURCE]["accepted_total"] == 1
    assert (await run(repo, local, ok))["status"] == "succeeded"


async def test_parse_review_keeps_snapshot(repo, local):
    seed(repo, local, record(1), record(2), record(3), record(4))

    class Parser(Adapter):
        def parse_article_html(self, text, url, title):
            if title == "1":
                raise ValueError("synthetic parse error")
            parsed = super().parse_article_html(text, url, title)
            if title == "2":
                parsed.quality_status = "low_quality"
            return parsed

    def serve(request):
        return httpx.Response(200, text="<p>���</p>") if request.url.path == "/3" else ok(request)

    result = await run(repo, local, serve, Parser())
    assert result["status"] == "needs_review" and result["sources"][SOURCE]["accepted_total"] == 1
    rows = repo.db.execute("SELECT parse_status,raw_path FROM snapshots ORDER BY target_id").fetchall()
    assert [r[0] for r in rows] == ["needs_review"] * 3 + ["succeeded"]
    assert all((local.paths.html_dir / r[1]).is_file() for r in rows)


async def test_gmw_block_then_continue(repo, local):
    repo.create_plan("plan", local, [replace(WINDOW, source_id="gmw_gmrb")])
    calls = []

    async def search(word, n):
        calls.append(n)
        if len(calls) == 2:
            return {"token": "wait"}
        day = "2026-01-01" if n == 1 else "2025-01-01"
        return dict(page=dict(totalCount=2, numPerPage=1, pageCount=2, currentPage=n),
                    result=dict(list=[dict(title="synthetic", pubtime=day, url="https://a.test/1")]))

    adapter = GmwAdapter(search)
    adapter.max_scan_pages = 1
    adapter.parse_article_html = Adapter().parse_article_html
    result = await run(repo, local, ok, adapter)
    assert result["status"] == "retry_wait" and calls == [1, 2]
    row = repo.db.execute("SELECT retry_count,pagination_state_json FROM windows").fetchone()
    assert row[0] == 1 and json.loads(row[1])["raw_page"] == 2
    clock = Clock()
    clock.current += timedelta(seconds=15)
    result = await run(repo, local, ok, adapter, clock, resume=True)
    assert calls == [1, 2, 2] and result["status"] == "succeeded"


async def test_lowered_retry_limit(repo, local):
    seed(repo, local, record(1))
    repo.db.execute("UPDATE url_targets SET fetch_status='retry_wait',retry_count=3")
    cfg = replace(local, retry=replace(local.retry, max_auto_retries=2))
    result = await run(repo, cfg, ok, resume=True)
    assert result["status"] == "failed"
    assert tuple(repo.db.execute("SELECT fetch_status,attempts FROM url_targets").fetchone()) == ("failed", 0)


async def test_auth_endpoint_and_public_tasks(repo, local):
    window = replace(WINDOW, source_id="people_daily")
    repo.create_plan("plan", local, [window])
    records = [IndexRecordInput(str(n), str(n), detail_url=f"{PEOPLE_DETAIL}?id={n}") for n in (1, 2)]
    repo.commit_index_page(1, IndexPageResult(1, records + [record(3)], True))
    calls = []

    class Locked(Adapter):
        async def resolve_detail(self, item):
            calls.append(item.provider_id)
            raise AuthRequiredError()

    result = await run(repo, local, ok, Locked())
    assert calls == ["1"] and result["sources"]["people_daily"]["accepted_total"] == 0
    assert repo.db.execute("SELECT fetch_status FROM url_targets").fetchone()[0] == "pending"
    assert repo.db.execute("SELECT count(*) FROM index_records WHERE detail_status='waiting_auth' "
                           "AND detail_retry_count=0").fetchone()[0] == 2


@pytest.mark.parametrize("wall,status", [("<script>noaccess()</script>", "waiting_auth"),
                                         ("系统繁忙，请稍后再试", "retry_wait")])
async def test_site_prompts(repo, local, wall, status):
    seed(repo, local, record(1), record(2, "b.test"))
    result = await run(repo, local, lambda r: httpx.Response(200, text=wall) if r.url.path == "/1" else ok(r))
    assert result["status"] == status and result["sources"][SOURCE]["accepted_total"] == 1
    assert repo.db.execute("SELECT fetch_status FROM url_targets WHERE target_id=1").fetchone()[0] == status


def test_legacy_config(tmp_path):
    folder = tmp_path / "config"
    shutil.copytree("config", folder)
    file = folder / "default.yaml"
    raw = yaml.safe_load(file.read_text("utf-8"))
    del raw["retry"]
    file.write_text(yaml.safe_dump(raw), encoding="utf-8")
    cfg = load_config(file)
    assert cfg.retry == Retry() and cfg.fetch.max_attempts == 2


async def test_global_stop_before_next_source(repo, local):
    sources = ["people_daily", "cyol_zgqnb", "gmw_gmrb", SOURCE]
    repo.create_plan("plan", local, [replace(WINDOW, source_id=s) for s in sources])
    calls = []

    class Corrupt(Adapter):
        async def fetch_page(self, keyword, window, cursor):
            calls.append(window.source_id)
            raise sqlite3.DatabaseError("database disk image is malformed")

    result = await run(repo, local, ok, Corrupt())
    assert result["stop_reason"] == "storage_error" and len(calls) == 1
    assert repo.window_stats(1) == {"running": 1, "pending": 3}
    repo.recover_interrupted_runs()
    assert repo.window_stats(1) == {"pending": 4}


def raw_page(n, days):
    return dict(page=dict(totalCount=len(days), numPerPage=1, pageCount=len(days), currentPage=n),
                result=dict(list=[dict(title="synthetic", pubtime=days[n-1], url=f"https://a.test/{n}")]))


@pytest.mark.parametrize("disordered", [True, False])
async def test_gmw_date_trend(repo, local, disordered):
    repo.create_plan("plan", local, [replace(WINDOW, source_id="gmw_gmrb")])
    days = ["2025-01-10", "2024-12-31", "2024-12-30", "2025-01-02" if disordered else "2024-12-29"]
    calls = []

    async def search(word, n):
        calls.append(n)
        return raw_page(n, days)

    adapter = GmwAdapter(search)
    adapter.max_scan_pages = 1
    await run(repo, local, ok, adapter, max_articles=0, max_pages=2)
    cursor = json.loads(repo.db.execute("SELECT pagination_state_json FROM windows").fetchone()[0])
    assert cursor["raw_page"] == 3
    await run(repo, local, ok, adapter, max_articles=0, resume=True)
    assert calls == [1, 2, 3, 4]
    assert [r[0] for r in repo.db.execute("SELECT date_raw FROM index_records ORDER BY index_pk")] == (
        [days[0], days[3]] if disordered else days[:1])


async def test_gmw_legacy_cursor_size_drift(repo, local):
    repo.create_plan("plan", local, [replace(WINDOW, source_id="gmw_gmrb")])
    cursor = dict(page_no=2, raw_page=2, raw_total=4, page_count=2)
    repo.db.execute("UPDATE windows SET next_page_no=2,page_size=2,pagination_state_json=?",
                    (json.dumps(cursor),))
    data = raw_page(2, ["2025-01-01"] * 4)
    data["page"].update(numPerPage=3, pageCount=2)
    result = await run(repo, local, ok, GmwAdapter(AsyncMock(return_value=data)), resume=True, max_articles=0)
    assert result["stop_reason"] == "needs_review"
    assert "size drifted" in repo.db.execute("SELECT error_msg FROM windows").fetchone()[0]
    assert not repo.db.execute("SELECT 1 FROM index_pages").fetchall()


@pytest.mark.parametrize("mode", ["stop", "timeout", "429", "json", "date"])
async def test_scan_checkpoint(repo, local, mode):
    repo.create_plan("plan", local, [replace(WINDOW, source_id="gmw_gmrb")])
    calls, stop = [], asyncio.Event()

    async def search(word, n):
        calls.append(n)
        if mode == "stop":
            stop.set()
        elif n == 3:
            if mode == "json":
                return '{"synthetic":'
            if mode == "date":
                return raw_page(n, ["invalid"] * 40)
            if mode == "timeout":
                raise httpx.ReadTimeout("synthetic")
            httpx.Response(429, request=httpx.Request("GET", "https://a.test")).raise_for_status()
        return raw_page(n, ["2026-01-01"] * 40)

    archive = MagicMock()
    result = await run(repo, local, ok, GmwAdapter(search, archive=archive), stop_event=stop)
    if mode == "stop":
        archive.write_bytes.assert_called_once()
    if mode == "date":
        assert calls == list(range(1, 41))
        assert repo.window_stats(1) == {"succeeded": 1}
        row, = repo.db.execute("SELECT date_raw,detail_status,detail_error FROM index_records")
        assert tuple(row) == ("invalid", "needs_review", "invalid_date: 'invalid'")
        assert not repo.db.execute("SELECT 1 FROM url_targets").fetchall()
        return
    assert calls == ([1] if mode == "stop" else [1, 2, 3])
    expected = {"stop": "stopped", "json": "needs_review"}
    assert result["stop_reason"] == expected.get(mode, "retry_wait")
    cursor = json.loads(repo.db.execute("SELECT pagination_state_json FROM windows").fetchone()[0])
    assert cursor["raw_page"] == (2 if mode == "stop" else 3)


@pytest.mark.parametrize("bad", ["/relative", "https://:80/a", "http://bad..host/"])
async def test_invalid_target_isolation(repo, local, bad):
    repo.create_plan("plan", local, [WINDOW, replace(WINDOW, keyword="other")])

    class Pages(Adapter):
        async def fetch_page(self, keyword, window, cursor):
            item = replace(record(1), original_url=bad) if keyword == "word" else record(2)
            return IndexPageResult(1, [item], True)

    result = await run(repo, local, ok, Pages())
    assert result["status"] == "needs_review"
    assert result["sources"][SOURCE]["accepted_total"] == 1
    assert [r[0] for r in repo.db.execute("SELECT original_url FROM url_targets")] == ["https://a.test/2"]


@pytest.mark.parametrize("total", [2, 4])
def test_total_drift(repo, local, total):
    repo.create_plan("plan", local, [WINDOW])
    repo.commit_index_page(1, IndexPageResult(1, [record(1)], False, 3, 1, next_page_state={"page_no": 2}))
    with pytest.raises(PaginationDrift):
        repo.commit_index_page(1, IndexPageResult(2, [record(2)], total == 2, total, 1))
    assert tuple(repo.db.execute("SELECT status,reported_hits,next_page_no,pagination_state_json FROM windows")
                 .fetchone()) == ("needs_review", 3, 2, json.dumps({"page_no": 2}))
    assert repo.db.execute("SELECT count(*) FROM index_pages").fetchone()[0] == 1


async def test_sqlite_full_and_cleanup(repo, local):
    repo.create_plan("plan", local, [WINDOW])
    pages = repo.db.execute("PRAGMA page_count").fetchone()[0]
    repo.db.execute(f"PRAGMA max_page_count={pages}")
    trace = []

    class Full(Adapter):
        async def fetch_page(self, *args):
            repo.db.set_trace_callback(trace.append)
            return IndexPageResult(1, [replace(record(1), title_raw="x" * 1000000)], True)

        async def aclose(self):
            raise RuntimeError("cleanup")

    result = await run(repo, local, ok, Full())
    repo.db.set_trace_callback(None)
    assert result["stop_reason"] == "storage_error"
    assert result["sources"][SOURCE]["storage_error"] == "OperationalError"
    assert any("INSERT INTO index_records" in sql for sql in trace)
    assert not any("UPDATE windows" in sql or "UPDATE executions" in sql for sql in trace)
    assert repo.window_stats(1) == {"running": 1}
    assert repo.db.execute("SELECT ended_at FROM executions").fetchone()[0] is None
    repo.db.execute("PRAGMA max_page_count=100000")
    await run(repo, local, ok, resume=True, max_pages=0)
    assert repo.window_stats(1) == {"pending": 1}
    assert repo.db.execute("SELECT stop_reason FROM executions WHERE execution_id=1").fetchone()[0] == "interrupted"


async def test_503_header(repo, local):
    seed(repo, local, record(1), record(2))
    calls = []

    def serve(request):
        calls.append(request.url.path)
        return httpx.Response(503, headers={"Retry-After": "600"})

    result = await run(repo, local, serve)
    assert calls == ["/1"]
    due = (START + timedelta(seconds=600)).isoformat(timespec="microseconds")
    assert result["next_retry_at"] == due
    assert [r[0] for r in repo.db.execute("SELECT next_retry_at FROM url_targets")] == [due, due]


async def test_offset_wait_is_positive(repo, local):
    seed(repo, local, record(1))
    repo.db.execute("""UPDATE url_targets SET fetch_status='retry_wait',
                       next_retry_at='2026-01-01T08:00:03.125+08:00'""")
    clock = Clock()
    cfg = replace(local, retry=replace(local.retry, max_idle_wait_seconds=5))
    result = await run(repo, cfg, ok, clock=clock)
    assert result["status"] == "succeeded" and clock.waits == [3.125]


async def test_offsets(repo, local, monkeypatch):
    seed(repo, local, record(1), record(2), record(3))
    stamps = ["2026-01-01T08:00:00+08:00", "2025-12-31T19:02:00-05:00", "2026-01-01T00:01:00Z"]
    repo.db.executemany("UPDATE url_targets SET fetch_status='retry_wait',next_retry_at=? WHERE target_id=?",
                        [(stamp, n) for n, stamp in enumerate(stamps, 1)])
    calls = []
    original = repo.ready_tasks

    def bounded(*args):
        calls.append(args[2])
        assert len(calls) < 10, "busy loop"
        return original(*args)

    monkeypatch.setattr(repo, "ready_tasks", bounded)
    clock = Clock()
    result = await run(repo, local, ok, clock=clock)
    assert not clock.waits and result["sources"][SOURCE]["accepted_total"] == 1
    assert result["next_retry_at"] == "2026-01-01T00:01:00.000000+00:00"
    migrate(repo.db)
    assert [r[0] for r in repo.db.execute("SELECT next_retry_at FROM url_targets ORDER BY target_id")] == [
        None, "2026-01-01T00:02:00.000000+00:00", result["next_retry_at"]]


async def test_legacy_attempts_zero_budget(repo, local):
    seed(repo, local, record(1), record(2))
    repo.db.execute("UPDATE url_targets SET attempts=CASE target_id WHEN 1 THEN 2 ELSE 0 END,fetch_status='retry_wait'")
    repo.db.execute("ALTER TABLE url_targets DROP COLUMN retry_count")
    repo.db.execute("ALTER TABLE index_records DROP COLUMN detail_retry_count")
    repo.db.execute("UPDATE index_records SET detail_attempts=1,detail_status='retry_wait'")
    migrate(repo.db)
    assert [r[0] for r in repo.db.execute("SELECT retry_count FROM url_targets ORDER BY target_id")] == [1, 0]
    assert repo.db.execute("SELECT min(detail_retry_count) FROM index_records").fetchone()[0] == 1
    await run(repo, replace(local, retry=replace(local.retry, max_auto_retries=0)), ok, resume=True)
    assert [r[0] for r in repo.db.execute("SELECT attempts FROM url_targets ORDER BY target_id")] == [2, 0]


def test_integrity_check_rollback(repo):
    db = repo.db
    db.execute("ALTER TABLE url_targets DROP COLUMN retry_count")
    db.create_function("synthetic_valid", 1, lambda value: True)
    db.execute("CREATE TABLE synthetic(value INTEGER CHECK(synthetic_valid(value)))")
    db.execute("INSERT INTO synthetic VALUES(1)")
    db.create_function("synthetic_valid", 1, lambda value: False)
    with pytest.raises(sqlite3.IntegrityError, match="Integrity check"):
        migrate(db)
    assert not db.in_transaction
    assert "retry_count" not in [r[1] for r in db.execute("PRAGMA table_info(url_targets)")]


def test_incremental_checks_rollback(repo, local):
    seed(repo, local, record(1))
    repo.db.execute("ALTER TABLE url_targets DROP COLUMN retry_count")
    repo.db.execute("PRAGMA foreign_keys=OFF")
    repo.db.execute("UPDATE record_targets SET target_id=999")
    repo.db.execute("PRAGMA foreign_keys=ON")
    trace = []
    repo.db.set_trace_callback(trace.append)
    with pytest.raises(sqlite3.IntegrityError):
        migrate(repo.db)
    repo.db.set_trace_callback(None)
    assert {"PRAGMA integrity_check", "PRAGMA foreign_key_check"} <= set(trace)
    assert "retry_count" not in [r[1] for r in repo.db.execute("PRAGMA table_info(url_targets)")]


@pytest.mark.parametrize("locked", [True, False])
async def test_resume_detail_budget(repo, local, locked):
    source = "people_daily"
    repo.create_plan("plan", local, [replace(WINDOW, source_id=source)])
    repo.commit_index_page(1, IndexPageResult(1, [record(1)]))
    await run(repo, local, ok, max_pages=0)
    details = [IndexRecordInput(str(n), str(n), detail_url=f"{PEOPLE_DETAIL}?id={n}") for n in (2, 3)]
    repo.commit_index_page(1, IndexPageResult(2, details + ([record(4)] if locked else []), True))
    calls = []

    class Resolve(Adapter):
        async def resolve_detail(self, item):
            calls.append(item.provider_id)
            if locked:
                raise AuthRequiredError()
            return DetailResult(item.detail_url, record(1 if item.provider_id == "2" else 3).original_url)

    if locked:
        await run(repo, local, ok, Resolve(), max_articles=1)
        repo.db.execute("DELETE FROM articles")
        repo.db.execute("UPDATE snapshots SET parse_status='pending'")
    result = await run(repo, local, ok, Resolve(), max_articles=None if locked else 1, resume=True)
    assert calls == (["2"] if locked else ["2", "3"])
    assert result["sources"][source]["accepted_total"] == 2
    if locked:
        assert repo.retry(1, [source], "detail", "waiting_auth") == 2
        await run(repo, local, ok, Resolve(), resume=True)
        assert calls == ["2", "2"]


async def test_wal_ioerr_during_commit_stops_inflight(repo, local, tmp_path, monkeypatch):
    # Windows mandatory byte-range locks force SQLite itself to return SQLITE_IOERR_READ.
    msvcrt = pytest.importorskip("msvcrt")
    other = replace(WINDOW, source_id="people_daily")
    repo.create_plan("plan", local, [WINDOW, other])
    entered, stop = asyncio.Event(), asyncio.Event()
    trace, errors = [], []
    commit = repo.commit_index_page

    def observe(*args, **kwargs):
        try:
            commit(*args, **kwargs)
        except sqlite3.Error as exc:
            errors.append(exc.sqlite_errorcode)
            raise

    monkeypatch.setattr(repo, "commit_index_page", observe)

    class Concurrent(Adapter):
        async def fetch_page(self, keyword, window, cursor):
            if window.source_id == other.source_id:
                entered.set()
                await asyncio.wait_for(stop.wait(), 3)
                return IndexPageResult(1, [record(2)], True)
            await entered.wait()
            db = repo.db
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            db.execute("PRAGMA shrink_memory")
            size = db.execute("PRAGMA page_size").fetchone()[0]
            root = db.execute("SELECT rootpage FROM sqlite_master WHERE name='index_records'").fetchone()[0]
            handle.seek((root - 1) * size)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, size)
            db.set_trace_callback(trace.append)
            return IndexPageResult(1, [record(1)], True)

        async def aclose(self):
            raise RuntimeError("cleanup")

    with (tmp_path / "db.sqlite").open("r+b") as handle:
        result = await run(repo, local, ok, Concurrent(), stop_event=stop)
    repo.db.set_trace_callback(None)
    assert errors == [sqlite3.SQLITE_IOERR_READ]
    assert result["stop_reason"] == "storage_error" and stop.is_set()
    assert result["sources"][SOURCE]["error"] == "OperationalError"
    assert trace.count("BEGIN IMMEDIATE") == 1
    assert not any(sql.strip().startswith("UPDATE") for sql in trace)
    assert repo.window_stats(1) == {"running": 2}
    assert not repo.db.execute("SELECT 1 FROM index_pages").fetchall()


@pytest.mark.parametrize("body", ['{"token":"wait"}', '{"isBlock":true}'])
async def test_browser_block_header_and_cooldown(repo, local, body):
    window = replace(WINDOW, source_id="gmw_gmrb")
    repo.create_plan("plan", local, [window, replace(window, keyword="second")])
    adapter = GmwAdapter(config=local)
    page = MagicMock()
    adapter.page = page
    adapter.keyword = None

    async def goto(*args, **kwargs):
        response = MagicMock(url="https://zhonghua.gmw.cn/service/getToken.do", ok=True,
                             headers={"retry-after": "300"})
        response.body = AsyncMock(return_value=body.encode())
        page.on.call_args.args[1](response)

    page.goto = AsyncMock(side_effect=goto)
    result = await run(repo, local, ok, adapter)
    page.goto.assert_awaited_once()
    assert result["next_retry_at"] == "2026-01-01T00:05:00.000000+00:00"
    assert [r[0] for r in repo.db.execute("SELECT next_retry_at FROM windows")] == [result["next_retry_at"]] * 2


async def test_gmw_navigation_429(repo, local):
    repo.create_plan("plan", local, [replace(WINDOW, source_id="gmw_gmrb")])
    adapter = GmwAdapter(config=local)
    page = adapter.page = MagicMock()
    adapter.keyword = None
    page.goto = AsyncMock(return_value=MagicMock(ok=False, status=429, headers={"Retry-After": "600"},
                                                url=adapter.settings["search_url"]))
    result = await asyncio.wait_for(run(repo, local, ok, adapter), 3)
    assert result["next_retry_at"] == "2026-01-01T00:10:00.000000+00:00"
    assert repo.db.execute("SELECT status_code FROM attempts").fetchone()[0] == 429
    page.remove_listener.assert_called_once()


async def test_new_index_auth_stops_only_search(repo, local):
    repo.create_plan("plan", local, [replace(WINDOW, keyword=str(n)) for n in range(4)])
    repo.commit_index_page(1, IndexPageResult(1, [record(1), record(2)], True))
    await run(repo, local, ok, max_pages=0, max_articles=1)
    repo.db.execute("DELETE FROM articles")
    repo.db.execute("UPDATE snapshots SET parse_status='pending'")
    repo.db.execute("UPDATE url_targets SET fetch_status='retry_wait',next_retry_at=? WHERE target_id=2",
                    ((START + timedelta(seconds=1)).isoformat(),))
    clock = Clock()
    adapter = Adapter()
    adapter.fetch_page = AsyncMock(side_effect=AuthRequiredError())
    cfg = replace(local, retry=replace(local.retry, max_idle_wait_seconds=2))
    result = await run(repo, cfg, ok, adapter, clock)
    adapter.fetch_page.assert_awaited_once()
    assert result["sources"][SOURCE]["accepted_total"] == 2
    assert repo.window_stats(1) == {"succeeded": 1, "waiting_auth": 1, "pending": 2}


@pytest.mark.parametrize("code,expected", [(200, "succeeded"), (410, "unavailable"), (429, "retry_wait")])
async def test_stale_auth_list_preserves_shared_target(repo, local, monkeypatch, code, expected):
    repo.create_plan("plan", local, [WINDOW, replace(WINDOW, source_id="people_daily")])
    shared = replace(record(2), original_url="https://a.test/story?id=2")
    locked = replace(record(1), original_url="https://a.test/story?id=1")
    repo.commit_index_page(1, IndexPageResult(1, [locked, shared], True))
    repo.commit_index_page(2, IndexPageResult(1, [shared], True))
    done = asyncio.Event()
    commit = repo.commit_fetch_result

    def observe(key, *args, **kwargs):
        result = commit(key, *args, **kwargs)
        if key == 2:
            done.set()
        return result

    async def serve(request):
        if request.url.params["id"] == "1":
            await asyncio.wait_for(done.wait(), 3)
            return httpx.Response(401)
        return httpx.Response(code, text="<p>synthetic</p>", headers={"Retry-After": "600"} if code == 429 else {})

    cfg = replace(local, fetch=replace(local.fetch, per_host_concurrency=2, global_concurrency=2))
    monkeypatch.setattr(repo, "commit_fetch_result", observe)
    await run(repo, cfg, serve, sources=[SOURCE, "people_daily"])
    assert [tuple(r) for r in repo.db.execute(
        "SELECT fetch_status,last_status_code FROM url_targets ORDER BY target_id")] == [
            ("waiting_auth", 401), (expected, code)]
    if code == 200:
        assert repo.db.execute("SELECT quality_status FROM articles").fetchone()[0] == "accepted"
    if code == 429:
        assert repo.db.execute("SELECT next_retry_at FROM url_targets WHERE target_id=2").fetchone()[0] == (
            "2026-01-01T00:10:00.000000+00:00")


@pytest.mark.parametrize("status,seconds,count,expected_calls", [
    ("retry_wait", 60, 1, 0), ("retry_wait", 0, 3, 0), ("retry_wait", 0, 1, 1), ("pending", 0, 3, 0)])
async def test_stale_fetch_batch(repo, local, monkeypatch, status, seconds, count, expected_calls):
    seed(repo, local, record(1))
    repo.db.execute("UPDATE url_targets SET fetch_status=?", (status,))
    ready = repo.ready_tasks
    deadline = (START + timedelta(seconds=seconds)).isoformat()

    def interleave(pid, source, stage, auto, stamp):
        rows = ready(pid, source, stage, auto, stamp)
        if stage == "fetch" and rows:
            # Another source finishes its attempt after this batch was selected.
            repo.db.execute("UPDATE url_targets SET retry_count=?,next_retry_at=?", (count, deadline))
        return rows

    monkeypatch.setattr(repo, "ready_tasks", interleave)
    serve = MagicMock(return_value=httpx.Response(429, headers={"Retry-After": "60"}))
    cfg = replace(local, retry=replace(local.retry, max_auto_retries=2))
    await run(repo, cfg, serve, max_articles=1)
    assert serve.call_count == expected_calls
    row = repo.db.execute("SELECT retry_count,next_retry_at FROM url_targets").fetchone()
    assert row[0] == count + expected_calls
    if seconds:
        assert row[1] == deadline


@pytest.mark.parametrize("browser", [False, True])
async def test_gmw_storage_abort_before_archive(repo, local, browser):
    repo.create_plan("plan", local, [WINDOW, replace(WINDOW, source_id="gmw_gmrb")])
    entered, stop = asyncio.Event(), asyncio.Event()

    class Full(Adapter):
        async def fetch_page(self, *args):
            await entered.wait()
            raise sqlite3.OperationalError("database or disk is full")

    async def search(*args):
        entered.set()
        await stop.wait()
        return raw_page(1, ["2025-01-01"])

    archive = MagicMock()
    adapter = GmwAdapter(None if browser else search, archive=archive)
    if browser:
        page = adapter.page = MagicMock()
        adapter.keyword = None

        async def body():
            return json.dumps(await search()).encode()

        async def goto(*args, **kwargs):
            page.on.call_args.args[1](MagicMock(url="https://zhonghua.gmw.cn/service/search.do?cp=1&q=word",
                                                ok=True, body=body))

        page.goto = goto
    result = await asyncio.wait_for(run_plan(repo, local, 1, stop_event=stop,
        adapter_factory=lambda source: Full() if source == SOURCE else adapter,
        downloader_transport=httpx.MockTransport(ok)), 3)
    assert result["stop_reason"] == "storage_error"
    archive.write_bytes.assert_not_called()


@pytest.mark.parametrize("response", ["timeout", "redirect", "body"])
async def test_storage_abort_inside_downloader(repo, local, monkeypatch, response):
    repo.create_plan("plan", local, [WINDOW, replace(WINDOW, source_id="people_daily")])
    repo.commit_index_page(1, IndexPageResult(1, [record(1)], True))
    entered, stop = asyncio.Event(), asyncio.Event()
    writes = MagicMock()
    monkeypatch.setattr("newscollector.archive.HtmlArchive.write_bytes", writes)
    calls = []

    class Full(Adapter):
        async def fetch_page(self, *args):
            await entered.wait()
            raise sqlite3.OperationalError("database or disk is full")

    async def serve(request):
        calls.append(request.url.path)
        entered.set()
        await stop.wait()
        if len(calls) == 1:
            if response == "timeout":
                raise httpx.ReadTimeout("synthetic")
            if response == "redirect":
                return httpx.Response(302, headers={"Location": "/2"})
        return ok(request)

    result = await asyncio.wait_for(run(repo, local, serve, Full(), stop_event=stop), 3)
    assert result["stop_reason"] == "storage_error"
    assert calls == ["/1"]
    writes.assert_not_called()


@pytest.mark.parametrize("idle", [0, 10])
async def test_zero_budget_first_request_after_cooling(repo, local, idle):
    seed(repo, local, record(1), record(2), record(3), record(4))
    repo.db.execute("""UPDATE url_targets SET fetch_status='retry_wait',attempts=(target_id=3),
        retry_count=(target_id=4),next_retry_at=? WHERE target_id IN (3,4)""", (START.isoformat(),))
    cfg = replace(local, retry=replace(local.retry, max_auto_retries=0, max_idle_wait_seconds=idle))
    clock, calls = Clock(), []

    def serve(request):
        calls.append((request.url.path, clock.current))
        if request.url.path == "/1":
            return httpx.Response(429, headers={"Retry-After": "7"})
        return ok(request)

    await run(repo, cfg, serve, clock=clock)
    if not idle:
        assert calls == [("/1", START)]
        clock.current += timedelta(seconds=7)
        await run(repo, cfg, serve, clock=clock, resume=True)
    assert calls == [("/1", START), ("/2", START + timedelta(seconds=7))]
    assert repo.db.execute("SELECT fetch_status FROM url_targets WHERE target_id=2").fetchone()[0] == "succeeded"


async def test_resume_blocked_search(repo, local):
    repo.create_plan("plan", local, [WINDOW, replace(WINDOW, keyword="second")])
    repo.db.execute("UPDATE windows SET status='waiting_auth' WHERE window_id=1")
    calls = []

    class Pages(Adapter):
        async def fetch_page(self, *args):
            calls.append(args[0])
            return IndexPageResult(1, [record(1)], True)

    assert (await run(repo, local, ok, Pages(), resume=True))["status"] == "waiting_auth"
    assert not calls
    assert repo.retry(1, [SOURCE], "index", "waiting_auth") == 1
    await run(repo, local, ok, Pages(), resume=True)
    assert sorted(calls) == ["second", "word"]


async def test_sqlite_constraint_is_not_storage_failure(repo, local):
    repo.create_plan("plan", local, [WINDOW, replace(WINDOW, keyword="second")])
    repo.db.execute("""CREATE TRIGGER synthetic BEFORE INSERT ON index_records WHEN NEW.provider_id='1'
                       BEGIN SELECT RAISE(ABORT,'synthetic constraint'); END""")

    class Pages(Adapter):
        async def fetch_page(self, keyword, *args):
            return IndexPageResult(1, [record(1 if keyword == "word" else 2)], True)

    result = await run(repo, local, ok, Pages())
    assert result["status"] == "needs_review" and result["sources"][SOURCE]["accepted_total"] == 1
    assert repo.db.execute("SELECT error_type FROM attempts WHERE stage='index'").fetchone()[0] == "IntegrityError"


async def test_invalid_detail_links(repo, local):
    repo.create_plan("plan", local, [replace(WINDOW, source_id="people_daily")])
    items = [IndexRecordInput("1", "synthetic", detail_url="/relative"),
             IndexRecordInput("2", "synthetic", detail_url=PEOPLE_DETAIL), record(3)]
    repo.commit_index_page(1, IndexPageResult(1, items, True))
    calls = []

    class Details(Adapter):
        async def resolve_detail(self, item):
            calls.append(item.provider_id)
            return DetailResult(item.detail_url, "/relative")

    result = await run(repo, local, ok, Details())
    assert calls == ["2"] and result["status"] == "needs_review"
    assert [r[0] for r in repo.db.execute("SELECT original_url FROM url_targets")] == ["https://a.test/3"]
