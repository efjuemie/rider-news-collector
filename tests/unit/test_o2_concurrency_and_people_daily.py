"""Synthetic O2 workloads. No browser, external transport or timer-based latency."""
import asyncio
import json
import sqlite3
import threading
from collections import Counter, defaultdict
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from newscollector import archive, runner
from newscollector.archive import HtmlArchive
from newscollector.config import Scheduler
from newscollector.db.schema import migrate
from newscollector.fetch import downloader
from newscollector.index.base import IndexPageResult, IndexRecordInput
from newscollector.index.newspapers.base import DetailResult, SourceCapabilities
from newscollector.index.newspapers.people_daily import PeopleDailyAdapter
from newscollector.index.planner import full_range_window
from newscollector.parse.base import ParseResult

WORKER, PEOPLE = "workercn_grrb", "people_daily"
URL = "https://data.people.com.cn/rmrb/pd.html?position="
RAW = (Path(__file__).parents[1] / "fixtures/newspapers/people_detail_2026.html").read_text("utf-8")
TITLE = "路上的外卖骑手"


@pytest.fixture
def local(cfg, tmp_path):
    return replace(cfg, paths=replace(cfg.paths, html_dir=tmp_path / "html"),
                   fetch=replace(cfg.fetch, per_host_min_interval_seconds=0))


def window(cfg, source, word="word"):
    return full_range_window(word, cfg.search.start_date, cfg.search.end_date, source)


def public(n, host="a.test"):
    return IndexRecordInput(str(n), str(n), original_url=f"https://{host}/{n}")


def identified(ident):
    return f'<meta name="article-id" content="{ident}">' + RAW


def paper(n):
    return IndexRecordInput(str(n), TITLE, detail_url=URL + str(n), carrier="newspaper",
                            date_raw="2026-12-13", edition_raw="07版", publisher_raw="人民日报")


class Adapter:
    def parse_article_html(self, text, url, title):
        assert threading.current_thread() is not threading.main_thread()
        return ParseResult("synthetic", "1", title=title, body_text=text, quality_status="accepted")


def ok(request):
    return httpx.Response(200, text="<p>synthetic article</p>")


async def run(repo, cfg, handler, adapter=None, **kwargs):
    return await runner.run_plan(repo, cfg, 1, adapter_factory=lambda _: adapter or Adapter(),
                                 downloader_transport=httpx.MockTransport(handler), **kwargs)


@pytest.mark.parametrize("dual", [False, True])
async def test_limits_and_claims(repo, local, dual, monkeypatch):
    cfg = replace(local, fetch=replace(local.fetch, global_concurrency=3, per_host_concurrency=2,
                                       per_host_min_interval_seconds=0.5))
    windows = [window(cfg, WORKER), window(cfg, WORKER, "again")]
    if dual:
        windows.append(window(cfg, PEOPLE))
    repo.create_plan("limits", cfg, windows)
    records = [public(n) for n in range(10)]
    repo.commit_index_page(1, IndexPageResult(1, records, True))
    repo.commit_index_page(2, IndexPageResult(1, records, True))
    if dual:
        repo.commit_index_page(3, IndexPageResult(1, [public(n, "b.test") for n in range(10)] + [
            replace(records[0], provider_id="shared")], True))
        shared = repo.db.execute("""SELECT target_id FROM record_targets JOIN index_records USING(index_pk)
            GROUP BY target_id HAVING count(DISTINCT source_id)=2""").fetchall()
        assert [row[0] for row in shared] == [1]

    now = 0
    async def advance(seconds):
        nonlocal now
        now += seconds
        await asyncio.sleep(0)

    monkeypatch.setattr(downloader, "asyncio", SimpleNamespace(
        get_running_loop=lambda: SimpleNamespace(time=lambda: now), sleep=advance,
        Semaphore=asyncio.Semaphore, Lock=asyncio.Lock, to_thread=asyncio.to_thread))
    active, peak, starts, calls = Counter(), Counter(), defaultdict(list), Counter()
    ready = asyncio.Event()

    async def serve(request):
        assert not repo.db.in_transaction
        host = request.url.host
        calls[str(request.url)] += 1
        starts[host].append(now)
        for key in (host, "all"):
            active[key] += 1
            peak[key] = max(peak[key], active[key])
        if active["all"] == (3 if dual else 2):
            ready.set()
        await asyncio.wait_for(ready.wait(), 3)
        await asyncio.sleep(0)
        active[host] -= 1
        active["all"] -= 1
        return ok(request)

    result = await run(repo, cfg, serve)
    assert result["status"] == "succeeded"
    assert len(calls) == (20 if dual else 10) and set(calls.values()) == {1}
    assert peak["all"] == (3 if dual else 2)
    for host, times in starts.items():
        assert peak[host] <= 2
        assert all(b - a >= 0.5 for a, b in zip(times, times[1:]))


async def test_parse_does_not_block_next_download(repo, local, monkeypatch):
    repo.create_plan("threads", local, [window(local, WORKER)])
    repo.commit_index_page(1, IndexPageResult(1, [public(1), public(2)], True))
    loop = asyncio.get_running_loop()
    started, release = asyncio.Event(), threading.Event()
    threads = []
    repo.db.set_trace_callback(lambda _: threads.append(threading.get_ident()))
    write = HtmlArchive.write_bytes

    def checked(*args):
        assert threading.current_thread() is not threading.main_thread()
        return write(*args)

    monkeypatch.setattr(HtmlArchive, "write_bytes", checked)

    class Blocking(Adapter):
        def parse_article_html(self, text, url, title):
            if title == "1":
                loop.call_soon_threadsafe(started.set)
                assert release.wait(3)
            return super().parse_article_html(text, url, title)

    async def serve(request):
        if request.url.path == "/2":
            await asyncio.wait_for(started.wait(), 3)
            assert not repo.db.in_transaction
            release.set()
        return ok(request)

    result = await run(repo, local, serve, Blocking())
    assert result["sources"][WORKER]["accepted_total"] == 2
    assert set(threads) == {threading.get_ident()}


async def test_concurrent_budget_refund(repo, local):
    cfg = replace(local, scheduler=Scheduler({PEOPLE: 2}))
    repo.create_plan("budget", cfg, [window(cfg, PEOPLE)])
    repo.commit_index_page(1, IndexPageResult(1, [public(0)]))
    await run(repo, cfg, ok, max_pages=0)
    calls, downloads = [], []
    gate = asyncio.Event()

    class Pages(Adapter):
        def capabilities(self):
            return SourceCapabilities()

        async def fetch_page(self, *args):
            return IndexPageResult(2, [paper(n) for n in range(1, 8)], next_page_state={"page_no": 3})

        async def resolve_detail(self, record):
            calls.append(record.provider_id)
            if len(calls) == 2:
                gate.set()
            await asyncio.wait_for(gate.wait(), 3)
            n = int(record.provider_id)
            return DetailResult(record.detail_url, public(0 if n <= 2 else n).original_url)

    def serve(request):
        downloads.append(request.url.path)
        return ok(request)

    result = await run(repo, cfg, serve, Pages(), max_pages=1, max_articles=2)
    assert calls == ["1", "2", "3", "4"] and sorted(downloads) == ["/3", "/4"]
    assert result["sources"][PEOPLE]["articles"] == 2
    assert repo.db.execute("SELECT next_page_no FROM windows").fetchone()[0] == 3


async def test_stop_drains_bounded_pool(repo, local):
    repo.create_plan("stop", local, [window(local, WORKER)])
    repo.commit_index_page(1, IndexPageResult(1, [public(n) for n in range(7)], True))
    calls, stop = [], asyncio.Event()

    async def serve(request):
        calls.append(request.url.path)
        if len(calls) == 3:
            stop.set()
        await asyncio.wait_for(stop.wait(), 3)
        return ok(request)

    first = await run(repo, local, serve, stop_event=stop)
    assert first["stop_reason"] == "stopped" and first["sources"][WORKER]["accepted_total"] == 3
    second = await run(repo, local, serve, resume=True)
    assert second["sources"][WORKER]["accepted_total"] == len(set(calls)) == len(calls) == 7


async def test_cdp_scope(repo, local, monkeypatch):
    repo.create_plan("cdp", local, [window(local, PEOPLE), window(local, "gmw_gmrb")])
    options = {}

    def factory(source, config, **kwargs):
        options[source] = kwargs
        return Adapter()

    monkeypatch.setattr(runner, "get_adapter", factory)
    await runner.run_plan(repo, local, 1, max_pages=0, cdp_url="synthetic", downloader_transport=httpx.MockTransport(ok))
    assert options == {PEOPLE: {"cdp_url": "synthetic"}, "gmw_gmrb": {}}


def test_latest_valid_hit(repo, local):
    repo.create_plan("links", local, [window(local, PEOPLE, str(i)) for i in range(3)])
    for i in range(1, 4):
        repo.commit_index_page(i, IndexPageResult(1, [replace(paper(1), detail_url=URL + str(i))], True))
    repo.db.execute("UPDATE query_hits SET seen_at='2026-01-01'")
    repo.db.execute("UPDATE query_hits SET observed_detail_url=' ' WHERE window_id=3")
    def latest():
        return repo.db.execute(repo.scope + "SELECT scoped_url FROM details", (1,)).fetchone()[0]
    assert latest() == URL + "2"
    repo.db.execute("UPDATE query_hits SET seen_at='2026-01-02' WHERE window_id=1")
    assert latest() == URL + "1"
    repo.db.execute("UPDATE query_hits SET observed_detail_url=NULL")
    assert latest() == URL + "1"


async def test_auth_resume(repo, local):
    repo.create_plan("auth", local, [window(local, PEOPLE)])
    repo.commit_index_page(1, IndexPageResult(1, [paper(1), paper(2), paper(3)], True))
    calls = []
    def serve(request):
        calls.append(request.url.params["position"])
        return httpx.Response(401) if len(calls) == 2 else httpx.Response(200, text=identified(calls[-1]))

    def adapter():
        return PeopleDailyAdapter(config=local, transport=httpx.MockTransport(serve))

    first = await run(repo, local, ok, adapter())
    assert first["status"] == "waiting_auth" and calls == ["1", "2"]
    assert repo.retry(1, [PEOPLE], "detail", "waiting_auth") == 2
    second = await run(repo, local, ok, adapter(), resume=True)
    assert calls == ["1", "2", "2", "3"] and second["orphan_archives"] == []
    assert second["sources"][PEOPLE]["accepted_total"] == 3

@pytest.mark.parametrize("conflict", ["title", "date", "edition", "id", "publisher", "empty", "exception"])
async def test_failed_evidence_and_reparse(repo, local, conflict, monkeypatch):
    record = replace(paper(1), provider_id="rmrb:20261213/7/correct")
    repo.create_plan("evidence", local, [window(local, PEOPLE)])
    repo.commit_index_page(1, IndexPageResult(1, [record, paper(2)], True))
    bad = {
        "title": RAW.replace("路上的", "街上的"),
        "date": RAW.replace("12月13日", "12月12日"),
        "edition": RAW.replace(">7</span>", ">8</span>"),
        "id": '<link rel="canonical" href="/rmrb/20261213/7/wrong_page">' + RAW,
        "publisher": RAW.replace("【人民日报", "【人民日报海外版"),
        "empty": "<!-- synthetic --><div></div>",
        "exception": RAW.replace("路上的", "街上的"),
    }[conflict]
    adapter = PeopleDailyAdapter(config=local, transport=httpx.MockTransport(
        lambda req: httpx.Response(200, text=bad if req.url.params["position"] == "1" else identified(2))))
    if conflict == "exception":
        parse = adapter._parse
        def inject(root, item, *args):
            if item.provider_id == record.provider_id:
                raise ValueError("synthetic")
            return parse(root, item, *args)
        monkeypatch.setattr(adapter, "_parse", inject)
    result = await run(repo, local, ok, adapter)
    assert result["status"] == "needs_review" and result["sources"][PEOPLE]["accepted_total"] == 1
    row = repo.db.execute("""SELECT detail_status,detail_error,parse_status,raw_path FROM index_records
        JOIN record_targets USING(index_pk) JOIN snapshots USING(target_id) WHERE index_pk=1""").fetchone()
    assert row[0] == row[2] == "needs_review" and row[1]
    assert HtmlArchive(local.paths.html_dir).read_bytes(row[3]) == bad.encode()
    assert runner.reparse(repo, local, 1, PEOPLE) == 2
    exported, = dict(repo.export_queries(1, "newspaper"))["articles"].fetchall()
    assert exported["provider_id"] == "2"


async def test_preserve_accepted(repo, local):
    repo.create_plan("protect", local, [window(local, PEOPLE)])
    repo.commit_index_page(1, IndexPageResult(1, [paper(1)], True))
    adapter = PeopleDailyAdapter(config=local, transport=httpx.MockTransport(lambda _: httpx.Response(200, text=identified(1))))
    await run(repo, local, ok, adapter)
    original = repo.db.execute("SELECT * FROM articles").fetchone()
    rejected = ParseResult(original["parser_name"], original["parser_version"], body_text="wrong",
                           quality_status="low_quality", quality_warnings=["title_mismatch"])
    repo.commit_parse_result(original["snapshot_id"], rejected)
    url = paper(1).detail_url
    repo.commit_direct_detail(1, b"<!-- synthetic -->wrong", "identity", 200, url, url, rejected,
                              HtmlArchive(local.paths.html_dir), plan_id=1)
    assert repo.db.execute("SELECT * FROM articles").fetchall() == [original]
    assert [r[0] for r in repo.db.execute("SELECT parse_status FROM snapshots ORDER BY snapshot_id")] == [
        "succeeded", "needs_review"]

async def test_abort_before_publish(tmp_path, monkeypatch):
    store = HtmlArchive(tmp_path)
    fatal = threading.Event()
    monkeypatch.setattr(archive, "os", SimpleNamespace(fsync=lambda _: fatal.set()))
    token = archive.archive_abort_check.set(fatal.is_set)
    try:
        with pytest.raises(RuntimeError, match="storage failure"):
            await asyncio.to_thread(store.write_bytes, b"synthetic")
    finally:
        archive.archive_abort_check.reset(token)
    assert not list(tmp_path.rglob("*.gz"))


async def test_people_abort_before_archive(local):
    fatal = threading.Event()
    def serve(request):
        fatal.set()
        return httpx.Response(200, text=RAW)
    async with PeopleDailyAdapter(config=local, transport=httpx.MockTransport(serve),
                                  abort_check=fatal.is_set) as adapter:
        with pytest.raises(RuntimeError, match="aborted"):
            await adapter.resolve_detail(paper(1))
    assert not list(local.paths.html_dir.rglob("*.gz"))


def test_scheduler_settings():
    assert Scheduler().workers(PEOPLE) == Scheduler({WORKER: 3}).workers(PEOPLE) == 1
    assert Scheduler(2).workers(PEOPLE) == 2
    with pytest.raises(ValueError):
        Scheduler({PEOPLE: 0})


async def test_shared_target_three_rounds(repo, local):
    repo.create_plan("shared", local, [window(local, WORKER), window(local, PEOPLE)])
    for n in (1, 2):
        repo.commit_index_page(n, IndexPageResult(1, [replace(public(1), provider_id=str(n))], True))
    calls = Counter()

    class Shared(Adapter):
        def parse_article_html(self, *args):
            calls["parse"] += 1
            return super().parse_article_html(*args)

    def serve(request):
        calls["get"] += 1
        return ok(request)

    for n in range(3):
        result = await run(repo, local, serve, Shared(), resume=bool(n))
        assert result["status"] == "succeeded"
        assert calls == {"parse": 2, "get": 1}
        rows = dict(repo.export_queries(1))["articles"].fetchall()
        assert [(r["source_id"], r["provider_id"]) for r in rows] == [(WORKER, "1"), (PEOPLE, "2")]
        assert repo.db.execute("SELECT count(*) FROM articles").fetchone()[0] == 1
        assert not repo.snapshots_for_parse(1, PEOPLE, True).fetchall()
        assert not repo.snapshots_for_parse(1, WORKER, True).fetchall()


async def test_redirect_cooldown_budget(repo, local):
    cfg = replace(local, fetch=replace(local.fetch, per_host_concurrency=1),
                  retry=replace(local.retry, max_idle_wait_seconds=0))
    repo.create_plan("redirect", cfg, [window(cfg, WORKER)])
    repo.commit_index_page(1, IndexPageResult(1, [public(n) for n in range(5)], True))
    calls = Counter()

    def serve(req):
        calls[req.url.host] += 1
        if req.url.host == "a.test":
            return httpx.Response(302, headers={"Location": "https://b.test/story"})
        return httpx.Response(429, headers={"Retry-After": "600"})

    result = await run(repo, cfg, serve, max_articles=2)
    assert calls == {"a.test": 2, "b.test": 1}
    assert sum(r[0] for r in repo.db.execute("SELECT attempts FROM url_targets")) == 3
    assert result["sources"][WORKER]["articles"] == 2


@pytest.mark.parametrize("body", [
    RAW + '<script>window.state={"access_token":"synthetic"}</script>',
    RAW + '<script type="application/json">{"refresh_token":"synthetic"}</script>',
    RAW + "<script>const obj={ticket:'synthetic'}</script>",
    *(RAW + f'<input value="synthetic" name="{name}" type="hidden">'
      for name in ("access_token", "refresh_token", "ticket", "auth_token")),
    RAW + '<script>document.cookie = "synthetic=1"</script>',
    '<div id="FontZoom">您尚未登录，请先登录后查看全文。<a href="/login">立即登录</a></div>',
    '<div class="detail_con">请先登录<button>点击登录</button></div>',
    RAW + '<script>const f = () => { location.href="/login"; }; f()</script>',
    '<div id="FontZoom">您尚未登录，请先登录后查看全文。</div>',
    '<script>function noaccess(){location.href="/login"} noaccess()</script>',
    '<script>function check(){location.href="/login"} check()</script>',
    '{"ok":true,"access_token":"synthetic"}', '[{"data":{"refresh_token":"synthetic"}}]',
    '{"data":[{"ticket":"synthetic"}]}', '{"ok":true,"token":"synthetic"}',
    '<script>window.location.href="/login"</script>', "<script>location.replace('/login')</script>",
    '<form action="/Login"><input type="PASSWORD"></form>',
    '<div id="FontZoom">请先登录</div>', '<div id="FontZoom">登录后查看全文</div>',
    '<script>noaccess()</script>', '<a href="/rmrb/pd.html?position=1&amp;token=synthetic">link</a>',
])
async def test_no_auth_archives(repo, local, body):
    repo.create_plan("auth", local, [window(local, PEOPLE)])
    repo.commit_index_page(1, IndexPageResult(1, [paper(1)], True))
    adapter = PeopleDailyAdapter(config=local, transport=httpx.MockTransport(lambda _: httpx.Response(200, text=body)))
    result = await run(repo, local, ok, adapter)
    assert result["status"] == "waiting_auth"
    assert not list(local.paths.html_dir.rglob("*.gz"))
    assert not repo.db.execute("SELECT * FROM snapshots").fetchall()
    assert "synthetic" not in "".join(repo.db.iterdump())


@pytest.mark.parametrize("key", ["access_token", "refresh_token", "ToKeN", "ticket", "sessionid",
                                 "auth", "cookie", "%74oken", "password", "secret", "userinfo"])
def test_sensitive_links(repo, local, key):
    repo.create_plan("links", local, [window(local, PEOPLE)])
    link = URL + "1&" + key + "=synthetic"
    if key == "userinfo":
        link = URL.replace("https://", "https://user:synthetic@") + "1"
    for field in ("detail_url", "original_url"):
        with pytest.raises(ValueError, match="URL") as err:
            repo.commit_index_page(1, IndexPageResult(1, [replace(paper(1), **{field: link})], True))
        assert "synthetic" not in str(err.value)
    repo.commit_index_page(1, IndexPageResult(1, [paper(1)], True))
    with pytest.raises(ValueError):
        repo.commit_resolved_url(1, 1, paper(1), link)
    with pytest.raises(ValueError):
        repo.commit_direct_detail(1, RAW.encode(), "identity", 200, link, URL + "1",
                                  ParseResult("test", "1"), HtmlArchive(local.paths.html_dir))
    assert "synthetic" not in "".join(repo.db.iterdump())
    assert not list(local.paths.html_dir.rglob("*.gz"))


@pytest.mark.parametrize("expected,actual", [("（上）", "（下）"), ("（一）", "（二）"), ("", "（修订版）")])
def test_distinct_titles(local, expected, actual):
    record = replace(paper(1), title_raw=TITLE + expected)
    parsed = PeopleDailyAdapter(config=local).parse_article_html(
        RAW.replace("（人文茶座）", actual), record.detail_url, record=record)
    assert parsed.quality_status == "needs_review" and "title_mismatch" in parsed.quality_warnings


@pytest.mark.parametrize("change,reason", [
    (lambda s: s, "title_mismatch"),
    (lambda s: '<link rel="Canonical" href="/rmrb/pd.html?id=wrong">' + s, "id_mismatch"),
    (lambda s: s.replace("第<span>7</span>版", "第八版"), "edition_mismatch"),
    (lambda s: s.replace("第<span>7</span>版", "第未知版"), "edition_mismatch"),
    (lambda s: s + '<script>function noaccess(){window.location.href="/login"}</script>', None),
    (lambda s: s + '<script>/* noaccess() */ function noaccess(){if(x){window.location.href="/login";}}</script>', None),
    (lambda s: s.replace("<span>2026年12月13日</span> 第<span>7</span>版 <span>人文</span>",
                         "2026年12月12日 08版 人文"), "date_mismatch"),
    (lambda s: s.replace("人文</span>】", "人文</span> 海外版】"), "publisher_mismatch"),
    (lambda s: '<link rel="canonical" href="/rmrb/pd.html?docId=wrong">' + s, "id_mismatch"),
    *((lambda s, k=k: f'<link rel="canonical" href="/rmrb/pd.html?{k}=wrong">' + s, "id_mismatch")
      for k in ("article_id", "Doc_Id", "content_id", "news_id")),
    (lambda s: s + '<script>const f = () => { window.location.href="/login"; }</script>', None),
    (lambda s: s + '<script>let f = x => { location.replace("/login"); }</script>', None),
    (lambda s: s.replace('class="div_detail', 'data-article-id="wrong" class="div_detail'), "id_mismatch"),
    (lambda s: s + '<a href="/rmrb/20261213/7/other_page">上一篇</a>', None),
    (lambda s: s.replace("2026年12月13日", "2026年 12月 13日"), None),
    (lambda s: s.replace("路口", "登录后到路口") + "<script>function noaccess(){}</script>", None),
])
def test_detail_metadata(local, change, reason):
    record = replace(paper(1), provider_id="rmrb:20261213/7/correct", detail_url=URL + "1&id=correct",
                     title_raw="" if reason == "title_mismatch" else TITLE)
    parsed = PeopleDailyAdapter(config=local).parse_article_html(change(identified("correct")), record.detail_url, record=record)
    if reason:
        assert parsed.quality_status == "needs_review" and reason in parsed.quality_warnings
        if reason == "date_mismatch":
            assert "edition_mismatch" in parsed.quality_warnings
    else:
        assert parsed.quality_status == "accepted"


@pytest.mark.parametrize("bad_id", ["wrong", "correct"])
def test_offline_protect_rejected(repo, local, bad_id):
    record = replace(paper(1), detail_url=URL + "1&id=correct")
    repo.create_plan("offline", local, [window(local, PEOPLE)])
    repo.commit_index_page(1, IndexPageResult(1, [record], True))
    adapter = PeopleDailyAdapter(config=local)
    for n, ident in enumerate(("correct", bad_id)):
        body = f'<link rel="canonical" href="/rmrb/pd.html?id={ident}">' + RAW.replace("路口", f"路口{n}")
        parsed = adapter.parse_article_html(body, URL + "1", record=record)
        if n and ident == "correct":
            parsed.quality_status = "low_quality"
        repo.commit_direct_detail(1, body.encode(), "identity", 200, URL + "1", record.detail_url,
                                  parsed, HtmlArchive(local.paths.html_dir), plan_id=1)
    original = repo.db.execute("SELECT article_id,snapshot_id,content_raw FROM articles").fetchall()
    assert len(original) == 1 and original[0][1] == 1
    for _ in range(2):
        assert runner.reparse(repo, local, 1) == 2
        assert repo.db.execute("SELECT article_id,snapshot_id,content_raw FROM articles").fetchall() == original
        exported, = dict(repo.export_queries(1))["articles"].fetchall()
        assert exported["content_raw"] == original[0][2]
        assert repo.db.execute("SELECT parse_status FROM snapshots WHERE snapshot_id=2").fetchone()[0] == "needs_review"


@pytest.mark.parametrize("url", [URL + "0", URL + "not-a-number", URL + "-1", URL + "0&pageNo=0",
                                 "https://wrong.test/rmrb/pd.html?position=0"])
async def test_detail_position_boundary(repo, local, url):
    repo.create_plan("position", local, [window(local, PEOPLE, str(i)) for i in range(2)])
    for i, value in enumerate([URL + "1", url] if url == URL + "0" else [url], 1):
        repo.commit_index_page(i, IndexPageResult(1, [replace(paper(1), detail_url=value)], True))
    calls = []
    def serve(request):
        calls.append(str(request.url))
        return httpx.Response(200, text=identified(1))

    await run(repo, local, ok, PeopleDailyAdapter(config=local, transport=httpx.MockTransport(serve)), max_pages=0)
    expected = [url] if url == URL + "0" else []
    assert calls == expected
    exports = dict(repo.export_queries(1))
    assert [r["detail_url"] for r in exports["articles"]] == expected
    assert exports["index_records"].fetchone()["detail_url"] == (URL + "0" if expected else None)


def test_invalid_legacy_direct_link_not_exported(repo, local):
    repo.create_plan("legacy invalid", local, [window(local, PEOPLE)])
    url = URL + "not-a-number"
    repo.commit_index_page(1, IndexPageResult(1, [replace(paper(1), detail_url=url)], True))
    parsed = ParseResult("synthetic", "1", body_text=TITLE, quality_status="accepted")
    repo.commit_direct_detail(1, RAW.encode(), "identity", 200, url, url, parsed,
                              HtmlArchive(local.paths.html_dir), PEOPLE, "newspaper", plan_id=1)
    exports = dict(repo.export_queries(1))
    assert not exports["articles"].fetchall()
    assert exports["index_records"].fetchone()["detail_url"] is None


async def test_latest_usable_and_export(repo, local):
    links = [URL + "1", URL + "2", "/relative", "https://wrong.test/rmrb/pd.html",
             URL + "not-a-number", URL + "3&pageNo=0", URL + "4&position="]
    repo.create_plan("links", local, [window(local, PEOPLE, str(i)) for i in range(len(links))])
    for i, url in enumerate(links, 1):
        repo.commit_index_page(i, IndexPageResult(1, [replace(paper(1), detail_url=url)], True))
    adapter = PeopleDailyAdapter(config=local, transport=httpx.MockTransport(lambda _: httpx.Response(200, text=identified(1))))
    await run(repo, local, ok, adapter)
    row, = dict(repo.export_queries(1))["articles"].fetchall()
    assert row["article_url"] == row["detail_url"] == row["final_url"] == URL + "2"
    assert repo.db.execute("SELECT original_url FROM url_targets").fetchone()[0] == URL + "2"
    assert [r[0] for r in repo.db.execute("SELECT observed_detail_url FROM query_hits ORDER BY window_id")] == links


async def test_failed_cookie_generation(local, monkeypatch):
    calls = []

    async def fail():
        calls.append(1)
        await asyncio.sleep(0)
        raise runner.AuthRequiredError()

    async with PeopleDailyAdapter(config=local, cdp_url="synthetic", transport=httpx.MockTransport(ok)) as adapter:
        monkeypatch.setattr(adapter, "_sync_cookies", fail)
        errors = await asyncio.gather(*(adapter.resolve_detail(paper(i)) for i in range(6)), return_exceptions=True)
        assert all(isinstance(e, runner.AuthRequiredError) for e in errors)
        assert len(calls) == 1


async def test_reparse_isolation(repo, local, monkeypatch):
    repo.create_plan("date", local, [window(local, PEOPLE)])
    repo.commit_index_page(1, IndexPageResult(1, [paper(1), paper(2)], True))
    adapter = PeopleDailyAdapter(config=local, transport=httpx.MockTransport(lambda req: httpx.Response(
        200, text=RAW.replace("12月13日", "12月32日") if req.url.params["position"] == "1" else identified(2))))
    await run(repo, local, ok, adapter)
    repo.db.execute("DELETE FROM articles WHERE snapshot_id=2")
    assert runner.reparse(repo, local, 1) == 2
    assert repo.db.execute("SELECT parse_status FROM snapshots WHERE snapshot_id=1").fetchone()[0] == "needs_review"
    assert repo.db.execute("SELECT quality_status FROM articles WHERE snapshot_id=2").fetchone()[0] == "accepted"

    def fatal(*args):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(runner, "_parse", fatal)
    with pytest.raises(sqlite3.OperationalError):
        runner.reparse(repo, local, 1)


@pytest.mark.parametrize("maximum,count", [(1, 3), (1, 1), (0, 0)])
def test_lower_limit_on_recovery(repo, local, maximum, count):
    repo.create_plan("resume", local, [window(local, WORKER)])
    repo.commit_index_page(1, IndexPageResult(1, [public(1), public(2)], True))
    repo.db.execute("UPDATE url_targets SET fetch_status='running',attempts=4,retry_count=? WHERE target_id=1",
                    (count,))
    repo.db.execute("UPDATE url_targets SET fetch_status='running' WHERE target_id=2")
    repo.recover_interrupted_runs()
    repo.enforce_retry_limit(1, WORKER, maximum)
    assert [r[0] for r in repo.db.execute("SELECT fetch_status FROM url_targets ORDER BY target_id")] == [
        "failed", "pending"]
    assert repo.retry(1, [WORKER], "fetch", "transient") == 1
    repo.enforce_retry_limit(1, WORKER, maximum)
    assert repo.db.execute("SELECT fetch_status FROM url_targets WHERE target_id=1").fetchone()[0] == "pending"


async def test_http_failure_linked(repo, local):
    cfg = replace(local, retry=replace(local.retry, max_idle_wait_seconds=0))
    repo.create_plan("503", cfg, [window(cfg, PEOPLE)])
    repo.commit_index_page(1, IndexPageResult(1, [paper(1)], True))
    adapter = PeopleDailyAdapter(config=cfg, transport=httpx.MockTransport(lambda _: httpx.Response(503, text="busy")))
    await run(repo, cfg, ok, adapter)
    row, = repo.db.execute("""SELECT s.raw_path,s.status_code,s.parse_status,i.detail_status
        FROM snapshots s JOIN record_targets USING(target_id) JOIN index_records i USING(index_pk)""").fetchall()
    assert tuple(row)[1:] == (503, "unavailable", "retry_wait")
    archive = HtmlArchive(cfg.paths.html_dir)
    assert archive.read_bytes(row[0]) == b"busy" and not archive.find_orphan_files([row[0]])
    assert repo.db.execute("SELECT count(*) FROM attempts WHERE stage='detail' AND status_code=503").fetchone()[0] == 1


async def test_position_change_keeps_stable_index_id(repo, local):
    repo.create_plan("stable", local, [window(local, PEOPLE, str(i)) for i in range(2)])
    for i, link in enumerate([URL + "1&id=correct", URL + "2"], 1):
        repo.commit_index_page(i, IndexPageResult(1, [replace(paper(1), detail_url=link)], True))
    body = '<link rel="canonical" href="/rmrb/pd.html?articleId=wrong">' + RAW
    adapter = PeopleDailyAdapter(config=local, transport=httpx.MockTransport(lambda _: httpx.Response(200, text=body)))
    result = await run(repo, local, ok, adapter)
    assert result["status"] == "needs_review"
    row, = repo.snapshots_for_parse(1, PEOPLE)
    assert row["detail_url"] == URL + "1&id=correct" and row["observed_detail_url"] == URL + "2"
    assert runner.reparse(repo, local, 1) == 1
    assert not dict(repo.export_queries(1))["articles"].fetchall()


async def test_redirect_sensitive_link_not_followed(repo, local):
    repo.create_plan("secret", local, [window(local, WORKER)])
    repo.commit_index_page(1, IndexPageResult(1, [public(1)], True))
    calls = []

    def serve(request):
        calls.append(request.url.host)
        return httpx.Response(302, headers={"Location": "https://b.test/article?auth=synthetic"})

    result = await run(repo, local, serve)
    assert result["status"] == "waiting_auth" and calls == ["a.test"]
    assert "synthetic" not in "".join(repo.db.iterdump())
    assert not list(local.paths.html_dir.rglob("*.gz"))


@pytest.mark.parametrize("label,number", [("第一版", 1), ("八版", 8), ("第十二版", 12), ("第二十版", 20)])
def test_chinese_edition(local, label, number):
    record = replace(paper(1), edition_raw=f"{number:02d}版")
    body = identified(1).replace("第<span>7</span>版", label)
    parsed = PeopleDailyAdapter(config=local).parse_article_html(body, record.detail_url, record=record)
    assert parsed.quality_status == "accepted" and parsed.edition == record.edition_raw


def test_empty_title_rejected_even_with_independent_id(local):
    record = replace(paper(1), title_raw="", detail_url=URL + "1&id=correct")
    adapter = PeopleDailyAdapter(config=local)
    body = '<link rel="canonical" href="/rmrb/pd.html?articleId=correct">' + RAW
    assert "title_mismatch" in adapter.parse_article_html(body, record.detail_url, record=record).quality_warnings
    incomplete = replace(record, edition_raw=None)
    assert adapter.parse_article_html(body, record.detail_url, record=incomplete).quality_status == "needs_review"


@pytest.mark.parametrize("body", ['{"data":{"token":"synthetic"}}', '<div id="FontZoom">请先登录</div>'])
async def test_public_people_response_guard(repo, local, body):
    repo.create_plan("public", local, [window(local, PEOPLE)])
    record = replace(paper(1), original_url=URL + "1")
    repo.commit_index_page(1, IndexPageResult(1, [record], True))
    result = await run(repo, local, lambda _: httpx.Response(200, text=body))
    assert result["status"] == "waiting_auth"
    assert not list(local.paths.html_dir.rglob("*.gz"))
    assert not repo.db.execute("SELECT * FROM snapshots").fetchall()


async def test_shared_pending_snapshot_claim(repo, local):
    repo.create_plan("recover", local, [window(local, WORKER), window(local, PEOPLE)])
    for n in (1, 2):
        repo.commit_index_page(n, IndexPageResult(1, [replace(public(1), provider_id=str(n))], True))
    async with downloader.AsyncDownloader(local.fetch, HtmlArchive(local.paths.html_dir),
                                           httpx.MockTransport(ok)) as client:
        repo.commit_fetch_result(1, await client.download(public(1).original_url))
    result = await run(repo, local, lambda _: pytest.fail("duplicate request"), resume=True)
    assert result["status"] == "succeeded"
    assert sum(source["articles"] for source in result["sources"].values()) == 2


def test_direct_commit_checks_before_archive(repo, local):
    repo.create_plan("guard", local, [window(local, PEOPLE)])
    repo.commit_index_page(1, IndexPageResult(1, [paper(1)], True))
    url = paper(1).detail_url
    with pytest.raises(runner.AuthRequiredError):
        repo.commit_direct_detail(1, b'{"ok":true,"token":"synthetic"}', "identity", 200, url, url,
                                  ParseResult("test", "1"), HtmlArchive(local.paths.html_dir))
    assert not list(local.paths.html_dir.rglob("*.gz"))
    assert not repo.db.execute("SELECT * FROM snapshots").fetchall()


def test_archive_rejects_embedded_sensitive_url(local):
    archive = HtmlArchive(local.paths.html_dir)
    with pytest.raises(ValueError, match="URL"):
        archive.write_bytes(b'{"url":"https://a.test/?access_token=synthetic"}')
    assert not list(local.paths.html_dir.rglob("*.gz"))


async def test_legacy_snapshot_migration(repo, local):
    repo.create_plan("legacy", local, [window(local, PEOPLE)])
    repo.commit_index_page(1, IndexPageResult(1, [paper(1)], True))
    adapter = PeopleDailyAdapter(config=local, transport=httpx.MockTransport(lambda _: httpx.Response(200, text=identified(1))))
    await run(repo, local, ok, adapter)
    repo.db.execute("ALTER TABLE snapshots DROP COLUMN identity_json")
    for column in ("verified_snapshot_id", "verify_status", "verify_carrier", "verify_warnings_json"):
        repo.db.execute(f"ALTER TABLE record_targets DROP COLUMN {column}")
    migrate(repo.db)
    migrate(repo.db)
    assert repo.db.execute("SELECT identity_json FROM snapshots").fetchone()[0] is None
    assert len(dict(repo.export_queries(1))["articles"].fetchall()) == 1
    assert runner.reparse(repo, local, 1) == 1
    assert tuple(repo.db.execute("SELECT verified_snapshot_id,verify_status FROM record_targets").fetchone()) == (
        1, "accepted")


@pytest.mark.parametrize("mode", ["offline", "retry", "legacy_error", "legacy_warning", "legacy_unknown",
                                  "legacy_retry"])
async def test_snapshot_keeps_second_hit(repo, local, mode):
    repo.create_plan("identity", local, [window(local, PEOPLE, str(i)) for i in range(3)])
    for i, link in enumerate([URL + "1", URL + "2&id=correct"], 1):
        repo.commit_index_page(i, IndexPageResult(1, [replace(paper(1), detail_url=link)], True))
    body = '<link rel="canonical" href="/rmrb/pd.html?id=wrong">' + RAW
    adapter = PeopleDailyAdapter(config=local, transport=httpx.MockTransport(lambda _: httpx.Response(200, text=body)))
    await run(repo, local, ok, adapter, max_pages=0)
    assert repo.db.execute("SELECT verify_status FROM record_targets").fetchone()[0] == "needs_review"
    assert not dict(repo.export_queries(1))["articles"].fetchall()
    repo.commit_index_page(3, IndexPageResult(1, [replace(paper(1), detail_url=URL + "3")], True))
    if mode.startswith("legacy"):
        repo.db.execute("ALTER TABLE snapshots DROP COLUMN identity_json")
        repo.db.execute("UPDATE snapshots SET final_url=?", (URL + "2",))
        repo.db.execute("UPDATE record_targets SET verify_warnings_json=NULL,verify_status=NULL")
        if mode != "legacy_warning":
            repo.db.execute("UPDATE articles SET warnings_json='[]'")
        if mode != "legacy_error":
            repo.db.execute("UPDATE index_records SET detail_error=NULL")
        if mode in ("legacy_error", "legacy_warning"):
            repo.db.execute("UPDATE snapshots SET parse_status='pending'")
        migrate(repo.db)
    if mode.endswith("retry"):
        repo.db.execute("UPDATE index_records SET detail_status='pending'")
        await run(repo, local, ok, adapter, resume=True)
        assert repo.db.execute("SELECT detail_attempts FROM index_records").fetchone()[0] == 2
        assert repo.db.execute("SELECT verify_status FROM record_targets").fetchone()[0] == "needs_review"
        assert not dict(repo.export_queries(1))["articles"].fetchall()
    assert runner.reparse(repo, local, 1) == 1
    assert not dict(repo.export_queries(1))["articles"].fetchall()
    row, = repo.db.execute("SELECT identity_json,parse_status FROM snapshots")
    if mode.startswith("legacy"):
        assert row[1] == "needs_review"
        assert repo.db.execute("SELECT verify_status FROM record_targets").fetchone()[0] == "needs_review"
        if mode in ("legacy_error", "legacy_warning"):
            assert "id_mismatch" in json.loads(repo.db.execute("SELECT warnings_json FROM articles").fetchone()[0])
        return
    identity = json.loads(row[0])
    assert identity["observed_detail_url"] == URL + "2&id=correct"
    assert identity["detail_url"] == URL + "1"
    for field in ("title_raw", "date_raw", "edition_raw", "publisher_raw", "provider_id"):
        assert identity[field] == getattr(paper(1), field)
    assert row[1] == "needs_review"
    assert repo.db.execute("SELECT quality_status FROM articles").fetchone()[0] == "needs_review"


async def test_migrated_shared_target_requires_verification(repo, local):
    repo.create_plan("legacy shared", local, [window(local, WORKER), window(local, PEOPLE)])
    for i in (1, 2):
        repo.commit_index_page(i, IndexPageResult(1, [replace(paper(i), original_url=URL + "1")], True))
    await run(repo, local, ok, sources=[WORKER])
    repo.db.execute("ALTER TABLE record_targets DROP COLUMN verify_status")
    migrate(repo.db)
    exports = dict(repo.export_queries(1))
    assert [r["source_id"] for r in exports["articles"]] == [WORKER]
    assert not sum(r["accepted_articles"] for r in exports["media_coverage"] if r["source_id"] == PEOPLE)


@pytest.mark.parametrize("order", [(WORKER, PEOPLE), (PEOPLE, WORKER)])
async def test_shared_opposite_verdicts(repo, local, order):
    repo.create_plan("shared", local, [window(local, WORKER), window(local, PEOPLE)])
    for i in (1, 2):
        rec = replace(paper(i), original_url=URL + "1", detail_url=URL + str(i) + "&id=correct")
        repo.commit_index_page(i, IndexPageResult(1, [rec], True))
    calls = []
    def serve(request):
        calls.append(request.url)
        return httpx.Response(200, text='<link rel="Canonical" href="/rmrb/pd.html?id=wrong">' + RAW)

    for n in range(3):
        result = await runner.run_plan(repo, local, 1, resume=bool(n), sources=order,
            adapter_factory=lambda source: runner.get_adapter(source, config=local, transport=httpx.MockTransport(serve)),
            downloader_transport=httpx.MockTransport(serve))
        assert len(calls) == 1
        assert sum(s["articles"] for s in result["sources"].values()) == (0 if n else 2)
        exported, = dict(repo.export_queries(1))["articles"].fetchall()
        assert exported["source_id"] == WORKER
        assert result["sources"][PEOPLE]["accepted_total"] == 0
        assert result["sources"][WORKER]["accepted_total"] == 1
        coverage = dict(repo.export_queries(1))["media_coverage"].fetchall()
        assert sum(r["accepted_articles"] for r in coverage if r["source_id"] == PEOPLE) == 0
        a, b = repo.db.execute("SELECT * FROM record_targets ORDER BY index_pk")
        assert a["target_id"] == b["target_id"]
        assert a["verified_snapshot_id"] == b["verified_snapshot_id"] == 1
        assert a["verify_status"] == "accepted" and b["verify_status"] == "needs_review"
        assert "id_mismatch" in json.loads(b["verify_warnings_json"])
        assert repo.db.execute("SELECT source_id FROM articles WHERE quality_status='accepted'").fetchone()[0] == WORKER
    assert runner.reparse(repo, local, 1) == 2
    exported, = dict(repo.export_queries(1))["articles"].fetchall()
    assert exported["source_id"] == WORKER


async def test_bad_gzip_isolated(repo, local):
    repo.create_plan("gzip", local, [window(local, PEOPLE)])
    repo.commit_index_page(1, IndexPageResult(1, [paper(1), paper(2)], True))
    adapter = PeopleDailyAdapter(config=local, transport=httpx.MockTransport(
        lambda req: httpx.Response(200, text=identified(req.url.params["position"]))))
    await run(repo, local, ok, adapter)
    path = repo.db.execute("SELECT raw_path FROM snapshots WHERE snapshot_id=1").fetchone()[0]
    (local.paths.html_dir / path).write_bytes(b"broken")
    repo.db.execute("DELETE FROM articles WHERE snapshot_id=2")
    assert runner.reparse(repo, local, 1) == 2
    assert [r[0] for r in repo.db.execute("SELECT parse_status FROM snapshots ORDER BY snapshot_id")] == [
        "needs_review", "succeeded"]
    assert repo.db.execute("SELECT count(*) FROM articles WHERE quality_status='accepted'").fetchone()[0] == 2


@pytest.mark.parametrize("count", [0, 3])
async def test_disabled_recovery(repo, local, count):
    cfg = replace(local, retry=replace(local.retry, auto_enabled=False, max_auto_retries=1))
    repo.create_plan("disabled", cfg, [window(cfg, WORKER)])
    repo.commit_index_page(1, IndexPageResult(1, [public(1)], True))
    repo.db.execute("UPDATE url_targets SET fetch_status='running',attempts=4,retry_count=?", (count,))
    await run(repo, cfg, lambda _: pytest.fail("unexpected retry"), resume=True)
    assert repo.db.execute("SELECT fetch_status FROM url_targets").fetchone()[0] == "failed"
    assert repo.retry(1, [WORKER], "fetch", "transient") == 1
    assert (await run(repo, cfg, ok))["status"] == "succeeded"
