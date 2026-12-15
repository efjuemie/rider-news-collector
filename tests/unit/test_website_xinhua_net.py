"""Offline Xinhua search and article checks with synthetic responses."""
import asyncio
import json
import shutil
from contextlib import asynccontextmanager, closing
from dataclasses import replace
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call
from urllib.parse import quote

import httpx
import pytest
from typer.testing import CliRunner

from newscollector import cli
from newscollector.config import load_config
from newscollector.db.repository import Repository
from newscollector.index.base import PaginationDrift
from newscollector.index.newspapers import get_adapter, list_sources, list_website_sources, xinhua_net
from newscollector.index.newspapers.xinhua_net import XinhuaNetAdapter, classify_xinhua_provenance
from newscollector.index.planner import Window
from newscollector.parse.template_engine import extract
from newscollector.runner import run_plan

SITE = "xinhua_net"
WINDOW = Window("外卖骑手", date(2020, 1, 1), date(2027, 1, 1), source_id=SITE)
CDP = "http://127.0.0.1:9232"


def fixture(name):
    return (Path(__file__).parents[1] / "fixtures/websites" / f"xinhua_net_{name}").read_text("utf8")


def search(page="p1"):
    return json.loads(fixture(f"search_{page}.json"))


MODERN = fixture("article_2026_modern.html")
LEGACY = fixture("article_2020_legacy.html")
FIRST = search()["content"]["results"][0]
FULL_ID = search("suffixed")["contentId"]


@pytest.fixture
def cfg(tmp_path):
    shutil.copytree("config", tmp_path / "config")
    config = load_config(tmp_path / "config/rider_four_websites.yaml")
    return replace(config, fetch=replace(config.fetch, per_host_min_interval_seconds=0))


@pytest.fixture
def db(cfg):
    with closing(Repository(cfg.paths.db_path)) as repo:
        yield repo


def offline(cfg, handler):
    transport = httpx.MockTransport(handler)
    return dict(adapter_factory=lambda source: get_adapter(source, config=cfg, transport=transport),
                downloader_transport=transport)


async def fetch(cfg, payload, window=WINDOW, state=None):
    transport = httpx.MockTransport(lambda req: httpx.Response(200, json=payload))
    async with XinhuaNetAdapter(config=cfg, transport=transport) as adapter:
        return await adapter.fetch_page(window.keyword, window, state)


def test_registry(cfg):
    assert len(list_sources()) == 4 and SITE in list_website_sources()
    adapter = get_adapter(SITE, config=cfg)
    caps = adapter.capabilities()
    assert caps.requires_browser and caps.supports_sort and not caps.supports_date_filter
    assert caps.page_size == 10 and caps.pagination_type == "page" and caps.max_pages is None
    assert extract(MODERN, FIRST["url"], cfg.templates) is None
    for host in ("evilnews.cn", "news.cn.invalid", "user@www.news.cn", "fakexinhuanet.com"):
        assert not adapter.allowed_url(f"https://{host}/c.html")


async def test_api(cfg):
    def handler(req):
        assert req.method == "GET" and str(req.url).split("?")[0] == "https://so.news.cn/getNews"
        assert dict(req.url.params) == dict(lang="cn", curPage="1", searchFields="0", sortField="0",
                                           keyword=WINDOW.keyword)
        return httpx.Response(200, json=search())

    async with XinhuaNetAdapter(config=cfg, cdp_url=CDP, transport=httpx.MockTransport(handler)) as adapter:
        page = await adapter.fetch_page(WINDOW.keyword, WINDOW)
    assert len(page.records) == 10 and page.reported_hits == 11
    assert page.records[0].provider_id == FIRST["contentId"][8:]
    assert page.records[1].provider_id == "1" * 32
    assert page.records[0].summary_raw == FIRST["des"]
    empty = await fetch(cfg, search("empty"))
    assert empty.empty_confirmed and empty.is_last and empty.status == "succeeded"


@pytest.mark.parametrize("code,text,status", [
    (403, "Forbidden", "waiting_auth"), (429, "", "retry_wait"), (503, "", "retry_wait"),
    (200, "", "needs_review"), (200, '<div id="app"></div>', "needs_review"),
    (200, "WAF captcha", "waiting_auth"), (200, "too many requests", "retry_wait"),
    (200, json.dumps(dict(search("empty"), message="当前用户较多，请稍后重试")), "retry_wait"),
    (200, json.dumps(dict(search("empty"), message="请输入验证码")), "waiting_auth"),
])
async def test_restriction(cfg, code, text, status):
    await check_restriction(cfg, code, text, status)


async def check_restriction(cfg, code, text, status):
    transport = httpx.MockTransport(lambda req: httpx.Response(code, text=text))
    async with XinhuaNetAdapter(config=cfg, transport=transport) as adapter:
        page = await adapter.fetch_page(WINDOW.keyword, WINDOW)
    assert page.status == status and not page.empty_confirmed and not page.records


async def test_cdp(cfg, monkeypatch):
    verify = Mock()
    monkeypatch.setattr(xinhua_net, "verify_cdp", verify)
    url = f"https://so.news.cn/getNews?lang=cn&curPage=1&keyword={quote(WINDOW.keyword)}&sortField=0&searchFields=0"
    response = SimpleNamespace(url=url, request=SimpleNamespace(method="GET"), status=200,
                               headers={}, body=AsyncMock(return_value=json.dumps(search()).encode()))
    goto = AsyncMock()

    @asynccontextmanager
    async def expect_response(predicate):
        assert not goto.called
        assert predicate(response)
        assert not predicate(SimpleNamespace(url=url, request=None))
        assert not predicate(SimpleNamespace(url=url))
        assert not predicate(SimpleNamespace(url=url, request=SimpleNamespace(method="POST")))
        for wrong in (url.replace("curPage=1", "curPage=2"), url.replace("so.news.cn", "other.news.cn"),
                      url.replace("getNews", "other"), url + "junk"):
            assert not predicate(SimpleNamespace(url=wrong, request=response.request))
        yield SimpleNamespace(value=AsyncMock(return_value=response)())

    page = SimpleNamespace(expect_response=expect_response, goto=goto, close=AsyncMock())
    browser = SimpleNamespace(contexts=[SimpleNamespace(new_page=AsyncMock(return_value=page))])
    async with XinhuaNetAdapter(config=cfg, cdp_url=CDP, browser=browser) as adapter:
        assert len((await adapter.fetch_page(WINDOW.keyword, WINDOW)).records) == 10
    verify.assert_called_once_with(CDP, profile=cfg.paths.chrome_profile_dir)
    goto.assert_awaited_once_with(f"https://so.news.cn/#search/0/{quote(WINDOW.keyword)}/1/0",
                                  wait_until="domcontentloaded")
    page.close.assert_awaited_once()


async def test_resume_cdp_url(cfg, db):
    pid = db.create_plan("cdp", cfg, [WINDOW])
    result = await run_plan(db, cfg, pid, cdp_url=CDP + "/path?jwt=synthetic",
                            **offline(cfg, lambda _: httpx.Response(403)))
    info, = result["auth_diagnostics"]
    assert info["resume_commands"][-1].endswith(f" --cdp-url '{CDP}'")


async def test_cdp_pagination(cfg, monkeypatch):
    monkeypatch.setattr(xinhua_net, "verify_cdp", Mock())
    route = f"https://so.news.cn/#search/0/{quote(WINDOW.keyword)}"
    page = SimpleNamespace(url="https://so.news.cn.example.org/", goto=AsyncMock())

    @asynccontextmanager
    async def expect_response(predicate):
        if page.url.startswith(route):
            page.goto.assert_awaited_once_with("about:blank")
        response = SimpleNamespace(status=200, headers={}, body=AsyncMock(return_value=b"{}"))
        yield SimpleNamespace(value=AsyncMock(return_value=response)())

    page.expect_response = expect_response
    async with XinhuaNetAdapter(config=cfg, cdp_url=CDP, page=page) as adapter:
        for number in ("1", "2"):
            await adapter._capture(dict(keyword=WINDOW.keyword, curPage=number), probe=True)
            page.url = f"{route}/{number}/0"
            expected = [call("about:blank")] if number == "2" else []
            assert page.goto.await_args_list == [*expected, call(page.url, wait_until="domcontentloaded")]
            page.goto.reset_mock()


@pytest.mark.parametrize("bad", [dict(url=" "), dict(pubtime="2026-02-30"), dict(title=""), dict(contentId=0)])
async def test_atomic_rejection(cfg, db, bad):
    data = search()
    rows = data["content"]["results"]
    rows[0]["contentId"] = 0
    rows[-1].update(bad)
    pid = db.create_plan("invalid", cfg, [WINDOW])
    await run_plan(db, cfg, pid, max_articles=0, **offline(cfg, lambda req: httpx.Response(200, json=data)))
    assert tuple(db.db.execute("SELECT status,next_page_no FROM windows").fetchone()) == ("needs_review", 1)
    assert not db.db.execute("SELECT 1 FROM index_records").fetchone()


def test_volatile_id(cfg):
    item = dict(FIRST, url="https://news.cn/article?id=7&t=3&utm_source=x#foo")
    del item["contentId"]
    adapter = get_adapter(SITE, config=cfg)
    key = adapter._record(item)[1].provider_id
    assert key.startswith(SITE + ":")
    assert key == adapter._record(dict(item, url="https://news.cn/article?id=7&timestamp=2"))[1].provider_id
    assert adapter._record(dict(item, contentId=0))[1].provider_id == "0"


async def test_scan_resume(cfg, db):
    window = replace(WINDOW, end_exclusive=date(2026, 12, 15))
    page = await fetch(cfg, search(), window)
    assert page.status == "scan_continue" and not page.records
    assert page.next_page_state["raw_page"] == 2 and page.next_page_state["page_no"] == 1
    calls = []

    def handler(req):
        calls.append(req.url.params["curPage"])
        return httpx.Response(200, json=search("p" + calls[-1]))

    pid = db.create_plan("scan", cfg, [window])
    options = offline(cfg, handler)
    await run_plan(db, cfg, pid, max_pages=1, max_articles=0, **options)
    await run_plan(db, cfg, pid, resume=True, max_articles=0, **options)
    assert calls == ["1", "2"] and db.window_stats(pid) == {"succeeded": 1}
    assert [r[0] for r in db.db.execute("SELECT provider_id FROM index_records")] == ["1123456789"]


async def test_order_and_repetition(cfg):
    data = search()
    rows = data["content"]["results"]
    rows[-1]["pubtime"] = "2019-12-31"
    page = await fetch(cfg, data)
    assert not page.is_last and len(page.records) == 9
    rows[-2]["pubtime"] = "2019-12-31"
    assert (await fetch(cfg, data)).is_last
    rows[0]["pubtime"] = "2018-01-01"
    assert not (await fetch(cfg, data)).is_last
    data["content"].update(resultCount=20)
    page = await fetch(cfg, data)
    with pytest.raises(PaginationDrift):
        await fetch(cfg, data, state=page.next_page_state)


async def test_repeat_retry_and_capped_tail(cfg, db):
    cfg.newspapers[SITE]["page_size"] = 2
    calls = []

    def handler(req):
        calls.append(req.url.params["curPage"])
        data = search()
        start = 2 if len(calls) == 3 else 0
        data["content"].update(resultCount=5, results=data["content"]["results"][start:start + 2])
        return httpx.Response(200, json=data)

    pid = db.create_plan("retry", cfg, [WINDOW])
    options = offline(cfg, handler)
    await run_plan(db, cfg, pid, max_articles=0, **options)
    assert tuple(db.db.execute("SELECT next_page_no,status FROM windows").fetchone()) == (2, "needs_review")
    assert db.db.execute("SELECT count(*) FROM query_hits").fetchone()[0] == 2
    assert db.retry(pid, [SITE], "index", "needs_review") == 1
    await run_plan(db, cfg, pid, max_articles=0, resume=True, **options)
    assert calls == ["1", "2", "2"] and db.window_stats(pid) == {"partial_capacity": 1}
    assert db.db.execute("SELECT count(*) FROM query_hits").fetchone()[0] == 4


@pytest.mark.parametrize("configured", [False, True])
async def test_capacity(cfg, db, configured):
    data = search()
    if configured:
        cfg.newspapers[SITE]["max_pages"] = 1
    else:
        data["content"]["pageCount"] = 1
    page = await fetch(cfg, data)
    assert page.status == "partial_capacity" and not page.is_last
    pid = db.create_plan("cap", cfg, [WINDOW])
    await run_plan(db, cfg, pid, max_articles=0, **offline(cfg, lambda req: httpx.Response(200, json=data)))
    assert db.window_stats(pid) == {"partial_capacity": 1}
    assert "2026-12-15" in db.db.execute("SELECT error_msg FROM windows").fetchone()[0]
    assert db.db.execute("SELECT count(*) FROM query_hits").fetchone()[0] == 10


@pytest.mark.parametrize("publisher,source,kind", [
    ("新华网", "来源：新华社", "xinhua_agency"), ("新华网", None, "xinhua_net"),
    ("新华网", "来源：工人日报", "external_repost"), (None, "未知", "unknown_source"),
])
def test_provenance(publisher, source, kind):
    assert classify_xinhua_provenance(publisher, source) == kind


@pytest.mark.parametrize("item,body,source", [
    (FIRST, MODERN, "来源：新华社"), (search("p2")["content"]["results"][0], LEGACY, "来源：工人日报"),
])
def test_articles(cfg, item, body, source):
    adapter = get_adapter(SITE, config=cfg)
    record = adapter._record(item)[1]
    parsed = adapter.parse_article_html(body, record.original_url, record=record)
    assert parsed.quality_status == "accepted"
    assert parsed.template_id == ("xinhua_net_modern" if body == MODERN else None)
    assert parsed.parser_version.endswith("+xinhua_net") and parsed.source_raw == source
    assert parsed.published_at_raw.startswith(record.date_raw)
    assert len(parsed.paragraphs) == 2 and parsed.paragraphs[0].startswith("“他说：‘下雨天，")


def test_suffixed_content_id(cfg):
    adapter = get_adapter(SITE, config=cfg)
    record = adapter._record(dict(FIRST, contentId=FULL_ID))[1]
    assert record.provider_id == FULL_ID
    for meta in (FIRST["contentId"], FULL_ID.upper(), f"  {FULL_ID}  "):
        body = MODERN.replace(FIRST["contentId"], meta)
        assert adapter.parse_article_html(body, record.original_url, record=record).quality_status == "accepted"
    for bad in (FULL_ID.replace(FIRST["contentId"][8:], "a" * 32), FIRST["contentId"] + "_abc", FULL_ID + "_extra"):
        parsed = adapter.parse_article_html(MODERN, record.original_url, record=replace(record, provider_id=bad))
        assert parsed.quality_status == "needs_review" and "article_id_mismatch" in parsed.quality_warnings
    legacy = adapter._record(search("p2")["content"]["results"][0])[1]
    parsed = adapter.parse_article_html(LEGACY, legacy.original_url.replace("1123456789", "222"), record=legacy)
    assert "article_id_mismatch" in parsed.quality_warnings


def test_syndicated_content_id(cfg):
    adapter = get_adapter(SITE, config=cfg)
    slot = "2026121545b8269ffe5c47c4beabc1615bd17188_c4184bb15b3b467fb64fc2be4bdbb556"
    record = adapter._record(dict(FIRST, contentId=slot + "_1"))[1]
    assert record.provider_id == slot + "_1"
    url = record.original_url
    assert adapter.parse_article_html(MODERN, url, record=record).quality_status == "accepted"
    other = url.replace(FIRST["contentId"][8:], "a" * 32)
    missing = "https://www.news.cn/other.html"
    legacy_url = "https://www.news.cn/c_" + "1" * 32 + ".htm"
    for item, link, body in [
        (replace(record, original_url=legacy_url), legacy_url, MODERN.replace(FIRST["contentId"], "1" * 32)),
        (replace(record, provider_id="20269999" + slot[8:] + "_1"), url, MODERN),
        (replace(record, provider_id="20261130" + slot[8:] + "_1"), url, MODERN),
        (replace(record, original_url="https://www.news.cn/c_12345.htm"),
         "https://www.news.cn/c_12345.htm", MODERN.replace(FIRST["contentId"], "12345")),
        (record, url, MODERN.replace('name="contentid"', 'name="other"')),
        (record, url, MODERN.replace(FIRST["contentId"], "a" * 32)),
        (replace(record, original_url=other), url, MODERN),
        (replace(record, original_url=missing), url, MODERN),
        (replace(record, original_url=None, detail_url=url), url, MODERN),
        (record, other, MODERN),
        (record, missing, MODERN),
        (replace(record, provider_id=slot + "_0"), url, MODERN),
        (replace(record, provider_id=slot + "_extra"), url, MODERN),
        (replace(record, provider_id=slot + "_abc"), url, MODERN),
    ]:
        parsed = adapter.parse_article_html(body, link, record=item)
        assert parsed.quality_status == "needs_review" and "article_id_mismatch" in parsed.quality_warnings


def test_syndicated_id_date_disagrees_with_index_and_publication(cfg):
    adapter = get_adapter(SITE, config=cfg)
    slot = "2026112945b8269ffe5c47c4beabc1615bd17188_c4184bb15b3b467fb64fc2be4bdbb556_1"
    record = adapter._record(dict(FIRST, contentId=slot))[1]
    url = record.original_url.replace("/20261215/", "/20261129/")
    record = replace(record, original_url=url, date_raw="2026-11-30")
    body = MODERN.replace("20261215", "20261129").replace("2026-12-15", "2026-11-30")
    body = body.replace("2026 12/15", "2026 11/30")
    parsed = adapter.parse_article_html(body, url, record=record)
    assert parsed.quality_status == "needs_review"
    assert "article_id_mismatch" in parsed.quality_warnings


async def test_reparse_suffixed_content_id(cfg, db, monkeypatch):
    data = search()
    data["content"].update(resultCount=1, pageCount=1, results=[dict(FIRST, contentId=FULL_ID)])

    def handler(req):
        return httpx.Response(200, json=data) if req.url.host == "so.news.cn" else httpx.Response(200, text=MODERN)

    pid = db.create_plan("historical", cfg, [WINDOW])
    with monkeypatch.context() as old:
        old.setattr(xinhua_net, "_comparable_id", xinhua_net._native_id)
        await run_plan(db, cfg, pid, **offline(cfg, handler))
    query = """SELECT article_id,parser_version,provider_id,quality_status,verify_status
               FROM articles JOIN record_targets USING(target_id) JOIN index_records USING(index_pk)"""
    before, = db.db.execute(query)
    assert tuple(before[2:]) == (FULL_ID, "needs_review", "needs_review")
    monkeypatch.setattr(cli, "load_config", lambda path: cfg)
    for _ in range(2):
        result = CliRunner().invoke(cli.app, ["reparse", "--source", SITE])
        assert result.exit_code == 0, result.exception
        after, = db.db.execute(query)
        assert after[:] == (*before[:3], "accepted", "accepted")
        assert db.db.execute("SELECT count(*) FROM query_hits").fetchone()[0] == 1


def test_identity(cfg):
    adapter = get_adapter(SITE, config=cfg)
    record = adapter._record(FIRST)[1]
    url = record.original_url
    article = adapter.parse_article_html(MODERN, url, record=record)
    for link, body, item, reason in [
        (url.replace("www.news.cn", "evilnews.cn"), MODERN, record, "external_host_redirect"),
        (url.replace(FIRST["contentId"][8:], "a" * 32), MODERN, record, "article_id_mismatch"),
        (url, MODERN.replace("100名", "101名"), record, "title_mismatch"),
        (url, MODERN, replace(record, date_raw="2020-01-01"), "date_mismatch"),
        (url, MODERN, replace(record, date_raw="2026-12-14"), "date_mismatch"),
        (url, MODERN.replace("12/15", "12/14"), record, "date_mismatch"),
        (url, MODERN.replace("publishdate", "other").replace("header-time", "other"), record, "missing_publish_date"),
        (url, MODERN, replace(record, summary_raw=article.body_text), "summary_only"),
    ]:
        parsed = adapter.parse_article_html(body, link, record=item)
        assert parsed.quality_status == "needs_review" and reason in parsed.quality_warnings
    body = MODERN.replace('name="source"', 'name="other"').replace('class="source"', 'class="other"')
    body = body.replace("<p>", '<p><span class="source">来源：新华社</span>')
    assert not adapter.parse_article_html(body, url).source_raw


@pytest.mark.parametrize("path,marker,reason", [
    ("photo", "", "image_only"), ("video", "", "video_only"), ("shipin", "", "video_only"),
    ("politics", "gallery", "image_only"), ("politics", "poster", "image_only"),
    ("politics", "video-player", "video_only"),
])
def test_media(cfg, path, marker, reason):
    body = fixture("article_photo_video.html").replace("gallery", marker)
    parsed = get_adapter(SITE, config=cfg).parse_article_html(body, FIRST["url"].replace("politics", path))
    assert parsed.quality_status == "needs_review" and reason in parsed.quality_warnings


async def test_dedup(cfg, db):
    data = search()
    data["content"].update(resultCount=2, pageCount=1, results=data["content"]["results"][:2])
    downloads = []

    def handler(req):
        if req.url.host == "so.news.cn":
            return httpx.Response(200, json=data)
        downloads.append(str(req.url))
        return httpx.Response(200, text=MODERN.replace(FIRST["contentId"][8:], req.url.path.split("/")[-2]))

    pid = db.create_plan("dedup", cfg, [WINDOW, replace(WINDOW, keyword="外卖员")])
    await run_plan(db, cfg, pid, **offline(cfg, handler))
    assert len(downloads) == len(set(downloads)) == 2
    assert db.db.execute("SELECT count(*) FROM query_hits").fetchone()[0] == 4
    assert tuple(db.db.execute("SELECT count(*),count(DISTINCT body_hash) FROM articles WHERE quality_status='accepted'").fetchone()) == (2, 1)


@pytest.mark.parametrize("profile,port", [("Chrome-Profile", 9232), ("chrome-profile/sub", 9232),
                                          ("isolated", 9222)])
async def test_isolation(cfg, tmp_path, monkeypatch, profile, port):
    verify = Mock()
    monkeypatch.setattr(xinhua_net, "verify_cdp", verify)
    cfg = replace(cfg, paths=replace(cfg.paths, chrome_profile_dir=tmp_path / ".local" / profile))
    async with XinhuaNetAdapter(config=cfg, cdp_url=f"http://127.0.0.1:{port}", page=object()) as adapter:
        with pytest.raises(ValueError, match="isolated"):
            await adapter.fetch_page(WINDOW.keyword, WINDOW)
    verify.assert_not_called()


@pytest.mark.parametrize("failure", [RuntimeError, asyncio.CancelledError])
async def test_cdp_cleanup(cfg, monkeypatch, failure):
    monkeypatch.setattr(xinhua_net, "verify_cdp", Mock())
    events = []

    @asynccontextmanager
    async def expect_response(predicate):
        try:
            yield
        finally:
            events.append("response")

    page = SimpleNamespace(expect_response=expect_response, goto=AsyncMock(side_effect=failure),
                           close=AsyncMock(side_effect=lambda: events.append("page")))
    browser = SimpleNamespace(contexts=[SimpleNamespace(new_page=AsyncMock(return_value=page))])

    @asynccontextmanager
    async def playwright():
        try:
            yield SimpleNamespace(chromium=SimpleNamespace(connect_over_cdp=AsyncMock(return_value=browser)))
        finally:
            events.append("playwright")

    monkeypatch.setattr(xinhua_net, "async_playwright", playwright)
    with pytest.raises(failure):
        async with XinhuaNetAdapter(config=cfg, cdp_url=CDP) as adapter:
            await adapter.fetch_page(WINDOW.keyword, WINDOW)
    page.close.assert_awaited_once()
    assert events == ["response", "page", "playwright"]


@pytest.mark.parametrize("message", ["WAF拦截", "访问频率过高", "请求次数超过限制", "操作过于频繁", "系统繁忙"])
@pytest.mark.parametrize("escaped", [False, True])
async def test_restricted_empty(cfg, message, escaped):
    text = json.dumps(dict(search("empty"), message=message), ensure_ascii=escaped)
    await check_restriction(cfg, 200, text, "waiting_auth" if message.startswith("WAF") else "retry_wait")


async def test_nonadjacent_resume(cfg, db):
    cfg.newspapers[SITE]["page_size"] = 2
    window = replace(WINDOW, end_exclusive=date(2026, 12, 15))

    def handler(req):
        data = search()
        start = 2 if req.url.params["curPage"] == "2" else 0
        data["content"].update(resultCount=6, pageCount=3, results=data["content"]["results"][start:start + 2])
        return httpx.Response(200, json=data)

    pid = db.create_plan("loop", cfg, [window])
    await run_plan(db, cfg, pid, max_pages=2, max_articles=0, **offline(cfg, handler))
    state = json.loads(db.db.execute("SELECT pagination_state_json FROM windows").fetchone()[0])
    assert len(set(state["seen_fingerprints"])) == 2
    await run_plan(db, cfg, pid, resume=True, max_articles=0, **offline(cfg, handler))
    assert db.window_stats(pid) == {"needs_review": 1}


async def test_disorder_recovery(cfg):
    cfg.newspapers[SITE]["page_size"] = 2
    state = None
    for i, years in enumerate([(2018, 2021), (2019, 2018), (2017, 2016)]):
        data = search()
        rows = data["content"]["results"][2 * i:2 * i + 2]
        for row, year in zip(rows, years):
            row["pubtime"] = f"{year}-01-01"
        data["content"].update(resultCount=8, pageCount=4, results=rows)
        page = await fetch(cfg, data, state=state)
        assert page.is_last == (i == 2)
        state = page.next_page_state
        if state:
            assert len(state["seen_fingerprints"]) == i + 1


@pytest.mark.parametrize("limit,pages,returned", [(10, 5, 10), (15, 5, 15), (15, 5, 20), (None, 2, 15)])
async def test_display_cap(cfg, db, limit, pages, returned):
    if limit is not None:
        cfg.newspapers[SITE]["display_cap"] = limit
    calls = []

    def handler(req):
        n = int(req.url.params["curPage"])
        calls.append(n)
        data = search()
        rows = [dict(FIRST, contentId=str(i), url=f"https://www.news.cn/c_{i}.html")
                for i in range((n - 1) * 10, min(returned, n * 10))]
        data["content"].update(resultCount=50, pageCount=pages, results=rows)
        return httpx.Response(200, json=data)

    pid = db.create_plan("display", cfg, [WINDOW])
    await run_plan(db, cfg, pid, max_articles=0, **offline(cfg, handler))
    assert calls == ([1] if limit == 10 else [1, 2])
    assert db.window_stats(pid) == {"partial_capacity": 1}
    assert db.db.execute("SELECT reported_hits FROM windows").fetchone()[0] == 50
    assert db.db.execute("SELECT count(*) FROM query_hits").fetchone()[0] == returned


@pytest.mark.parametrize("count", [0, 9, 11])
async def test_invalid_page_before_cap(cfg, count):
    data = search()
    data["content"].update(resultCount=50, results=(data["content"]["results"] + [FIRST])[:count])
    with pytest.raises(PaginationDrift):
        await fetch(cfg, data)


async def test_duplicate_native(cfg):
    data = search()
    data["content"]["results"][1]["url"] = FIRST["url"]
    with pytest.raises(PaginationDrift):
        await fetch(cfg, data)


def test_redirect_without_url_ids(cfg):
    adapter = get_adapter(SITE, config=cfg)
    record = adapter._record(dict(FIRST, url="https://www.news.cn/a.html"))[1]
    parsed = adapter.parse_article_html(MODERN, "https://www.news.cn/b.html", record=record)
    assert parsed.quality_status == "needs_review" and "article_id_mismatch" in parsed.quality_warnings


def test_redirect_identity(cfg):
    adapter = get_adapter(SITE, config=cfg)
    record = adapter._record(FIRST)[1]
    link = "https://www.news.cn/other.html"
    parsed = adapter.parse_article_html(MODERN, link, record=record)
    assert parsed.quality_status == "needs_review" and "article_id_mismatch" in parsed.quality_warnings
    body = MODERN.replace('name="contentid"', 'name="other"')
    body = body.replace("<p>", f'<p><meta name="contentid" content="{FIRST["contentId"]}">')
    parsed = adapter.parse_article_html(body, link, record=record)
    assert parsed.quality_status == "needs_review" and "article_id_mismatch" in parsed.quality_warnings


@pytest.mark.parametrize("hidden", ["hidden", 'aria-hidden="true"', 'style="display: none"',
                                    'style="visibility:hidden"', 'class="hide"', 'class="hidden"', 'class="sr-only"'])
def test_header_scope(cfg, hidden):
    body = MODERN.replace('<div class="source">来源：新华社</div>',
                          f'<div {hidden}><div class="source">来源：新华社</div></div>')
    body = body.replace('name="source"', 'name="other"').replace('name="publishdate"', 'name="other"')
    body = body.replace("<p>", '<p><meta name="source" content="假来源"><meta name="publishdate" content="1999-01-01">')
    parsed = get_adapter(SITE, config=cfg).parse_article_html(body, FIRST["url"])
    assert not parsed.source_raw and parsed.published_at_raw == "2026-12-15"


@pytest.mark.parametrize("container", ["aside", "nav", "footer", 'div class="sidebar"',
                                      'div id="right-side"', 'div class="footer-links"', 'div id="navBar"',
                                      'div class="related"', 'div id="recommend"', 'div class="rank"',
                                      'div id="hotNews"', 'div class="aside"'])
def test_sidebar_source(cfg, container):
    noise = f'<{container}><span class="source">来源：假来源</span></{container.split()[0]}>'
    body = MODERN.replace("<body>", "<body>" + noise)
    assert extract(body, FIRST["url"], cfg.templates, source_id=SITE).source_raw == "来源：新华社"
    assert get_adapter(SITE, config=cfg).parse_article_html(body, FIRST["url"]).source_raw == "来源：新华社"


@pytest.mark.parametrize("end", ["</body>", "</div></body>"])
def test_sidebar_video(cfg, end):
    body = MODERN.replace(end, '<aside class="gallery"><video></video></aside>' + end)
    assert get_adapter(SITE, config=cfg).parse_article_html(body, FIRST["url"]).quality_status == "accepted"


@pytest.mark.parametrize("marker", ["<video></video>", "视频简介", "本视频", "本期节目"])
def test_long_video_intro(cfg, marker):
    body = MODERN.replace("<p>", marker + "<p>", 1)
    parsed = get_adapter(SITE, config=cfg).parse_article_html(body, FIRST["url"])
    assert parsed.quality_status == "needs_review" and "video_only" in parsed.quality_warnings


@pytest.mark.parametrize("start,end", [
    ("<p>图为", "</p>"), ("<p>照片中，", "</p>"), ("<p>", " 新华社记者 张三 摄</p>"),
    ("<p>", "</p><p>新华社记者 张三 摄</p>"), ("<figcaption>", "</figcaption>"),
])
def test_long_photo_captions(cfg, start, end):
    body = MODERN.replace("</p>", end).replace("<p>", start)
    parsed = get_adapter(SITE, config=cfg).parse_article_html(body, FIRST["url"])
    assert parsed.quality_status == "needs_review" and "image_only" in parsed.quality_warnings


def test_captioned_photo_with_news_prose(cfg):
    photo = "<figure><img src='a.jpg'><figcaption>骑手在休息。新华社记者 张三 摄</figcaption></figure>"
    body = MODERN.replace("<p>", photo + "<p>", 1)
    assert get_adapter(SITE, config=cfg).parse_article_html(body, FIRST["url"]).quality_status == "accepted"


def test_captioned_photo_with_one_long_news_paragraph(cfg):
    photo = "<figure><img src='a.jpg'><figcaption>骑手在休息。新华社记者 张三 摄</figcaption></figure>"
    body = MODERN.replace("</p><p>", "").replace("<p>", photo + "<p>", 1)
    assert get_adapter(SITE, config=cfg).parse_article_html(body, FIRST["url"]).quality_status == "accepted"


def test_legacy_title_check(cfg):
    adapter = get_adapter(SITE, config=cfg)
    record = adapter._record(search("p2")["content"]["results"][0])[1]
    parsed = adapter.parse_article_html(LEGACY.replace("100名", "101名"), record.original_url, record=record)
    assert parsed.quality_status == "needs_review" and "title_mismatch" in parsed.quality_warnings


@pytest.mark.parametrize("markup,warning", [
    ("<figure><figcaption>骑手在休息</figcaption></figure><p>图说</p>", "image_only"),
    ("<p>图集</p><p>新华社记者 张三 摄</p>", "image_only"),
    ("<p>视频简介</p><p>本期节目讲述骑手故事。</p>", "video_only"),
    ("<video></video><p>骑手的一天。</p>", "video_only"),
])
def test_media_only(cfg, markup, warning):
    body = MODERN.split("<p>")[0] + markup + "</div></body></html>"
    parsed = get_adapter(SITE, config=cfg).parse_article_html(body, FIRST["url"])
    assert parsed.quality_status == "needs_review" and warning in parsed.quality_warnings


def test_template_verification(cfg):
    flags = {tpl["id"]: tpl["verified"] for tpl in cfg.templates if tpl["id"].startswith(SITE)}
    assert flags == {"xinhua_net_modern": True, "xinhua_net_legacy": False}
