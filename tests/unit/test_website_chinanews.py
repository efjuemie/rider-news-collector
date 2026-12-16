"""Offline China News contracts. All responses are synthetic."""
import json
import shutil
from contextlib import closing
from dataclasses import replace
from datetime import date
from pathlib import Path
from urllib.parse import parse_qsl

import httpx
import pytest

from newscollector.archive import HtmlArchive
from newscollector.config import load_config
from newscollector.db.repository import Repository
from newscollector.fetch.encoding import decode_html
from newscollector.index.base import PaginationDrift
from newscollector.index.newspapers import get_adapter, list_sources, list_website_sources
from newscollector.index.newspapers.chinanews import (
    ChinaNewsAdapter, classify_chinanews_provenance, merge_chinanews_pages,
)
from newscollector.index.planner import Window
from newscollector.parse.template_engine import extract
from newscollector.runner import run_plan

SITE = "chinanews"
WINDOW = Window("外卖骑手", date(2020, 1, 1), date(2026, 12, 16), source_id=SITE)
DAY = replace(WINDOW, start_date=date(2026, 12, 15))


def fixture(name):
    path = Path(__file__).parents[1] / "fixtures/websites" / f"chinanews_{name}.html"
    raw = path.read_bytes()
    assert b"synthetic" in raw and len(raw) <= 10240
    return decode_html(raw)


MODERN = fixture("article_2026_modern").text
NEXT = fixture("article_page2").text
P1 = fixture("search_p1").text
P2 = fixture("search_p2").text
EMPTY = fixture("search_empty").text
FIRST = json.loads(P1.split("docArr = ")[1].split(";")[0])[0]
URL = FIRST["url"]
HEADER = MODERN.splitlines()[1]
PAGER = '<div id="function_code_page"><a href="10749279_2.shtml">2</a></div>'


@pytest.fixture
def cfg(tmp_path):
    shutil.copytree("config", tmp_path / "config")
    config = load_config(tmp_path / "config/rider_four_websites.yaml")
    assert config.paths.html_dir.is_relative_to(tmp_path)
    return replace(config, fetch=replace(config.fetch, per_host_min_interval_seconds=0))


@pytest.fixture
def adapter(cfg):
    return get_adapter(SITE, config=cfg)


@pytest.fixture
def db(cfg):
    with closing(Repository(cfg.paths.db_path)) as repo:
        yield repo


def offline(cfg, handler):
    transport = httpx.MockTransport(handler)
    return dict(adapter_factory=lambda source: get_adapter(source, config=cfg, transport=transport),
                downloader_transport=transport)


async def fetch(cfg, text, code=200, state=None, window=WINDOW):
    transport = httpx.MockTransport(lambda req: httpx.Response(code, text=text))
    async with ChinaNewsAdapter(config=cfg, transport=transport) as site:
        return await site.fetch_page(window.keyword, window, state)


def form(req):
    return dict(parse_qsl(req.content.decode(), keep_blank_values=True))


def search(number, total, rows):
    return (f"<script>var pageNum={number}; var totalNum={total}; pageSize=10;"
            f"docArr={json.dumps(rows)};</script>")


def rows(start, count):
    return [dict(FIRST, unique_id=f"4-8-{i}", url=URL.replace("10749279", str(i))) for i in range(start, start + count)]


def test_registry_and_ringdata(cfg, adapter):
    assert len(list_sources()) == 4 and SITE in list_website_sources() and SITE not in list_sources()
    caps = adapter.capabilities()
    assert caps.supports_sort and caps.supports_date_filter and not caps.requires_browser
    assert caps.pagination_type == "page" and caps.page_size == 10
    assert caps.max_pages is caps.display_cap is None
    templates = [t for t in cfg.templates if t.get("source_id") == SITE]
    assert len(templates) == 2 and all(t["only_source"] == SITE and t["verified"] for t in templates)
    assert extract(MODERN, URL, cfg.templates) is None
    assert adapter.allowed_url("https://www.chinanews.com/a")
    for host in ("evilchinanews.com", "chinanews.com.cn.invalid", "user@chinanews.com", "127.0.0.1"):
        assert not adapter.allowed_url(f"https://{host}/x")


async def test_search_and_resume(cfg, db):
    calls = []

    def handler(req):
        assert req.method == "POST" and str(req.url) == "https://sou.chinanews.com.cn/search/news"
        assert req.headers["origin"] == "https://sou.chinanews.com.cn"
        assert req.headers["referer"] == "https://sou.chinanews.com.cn/search.do"
        calls.append(form(req)["pageNum"])
        assert form(req) == dict(q=WINDOW.keyword, searchField="all", sortType="time", dateType="custom",
                                 startDate="2020-01-01", endDate="2026-12-15", channel="all", editor="",
                                 shouQiFlag="show", pageNum=str(len(calls)))
        return httpx.Response(200, text=P1 if len(calls) == 1 else P2)

    pid = db.create_plan("resume", cfg, [WINDOW])
    await run_plan(db, cfg, pid, max_pages=1, max_articles=0, **offline(cfg, handler))
    await run_plan(db, cfg, pid, resume=True, max_articles=0, **offline(cfg, handler))
    assert calls == ["1", "2"] and db.window_stats(pid) == {"succeeded": 1}
    assert db.db.execute("SELECT count(*) FROM query_hits").fetchone()[0] == 11
    first = db.db.execute("SELECT * FROM index_records ORDER BY index_pk").fetchone()
    assert first["title_raw"] == "100名外卖骑手有了休息站" and first["provider_id"] == "10749279"
    assert first["date_raw"] == "2026-12-15" and first["summary_raw"] == FIRST["content_without_tag"]
    assert len(list((cfg.paths.html_dir / "index").rglob("*.gz"))) == 2


async def test_list_title_and_script_template(cfg):
    text = fixture("search_list_title").text
    page = await fetch(cfg, text)
    assert page.status == "succeeded" and page.is_last and not page.empty_confirmed
    first, second = page.records
    assert first.title_raw == "“外卖骑手”，辛苦了！" and first.summary_raw == "原文含 ]; 符号。"
    assert first.original_url == "https://www.chinanews.com.cn/sh/2025/05-01/101.shtml"
    assert second.original_url == "https://www.chinanews.com.cn/sh/2025/04-30/102.shtml"
    assert second.date_raw == "2025-04-30" and second.summary_raw == "驿站开放。"
    external = await fetch(cfg, text.replace("//www.chinanews.com.cn", "//example.org"))
    assert external.records == [first] and external.reported_hits == 2
    assert page.raw_ids == ("101", "102")
    assert external.raw_ids[0] == "101" and external.raw_ids[1].startswith("isolated:external_host:2:")
    assert external.page_fingerprint != page.page_fingerprint
    with pytest.raises(PaginationDrift, match="Contradictory empty marker"):
        await fetch(cfg, text + "<p>没有找到相关内容</p>")


@pytest.mark.parametrize("bad", [
    {"title": []}, {"title": ["甲", "乙"]}, {"title": [1]}, {"title": {}}, {"title": 1},
    {"url": "//bad_host/story"}, {"url": "//user:pass@www.chinanews.com.cn/story"},
    {"pubtime": []}, {"content_without_tag": []}, {"unique_id": [1, 2]}, {"unique_id": [None]},
])
def test_malformed_scalar(adapter, bad):
    with pytest.raises(PaginationDrift, match="Malformed China News record"):
        adapter._record(dict(FIRST, **bad), WINDOW)


@pytest.mark.parametrize("field", ["title", "url"])
@pytest.mark.parametrize("absent", [True, False])
async def test_missing_field_isolated(cfg, field, absent):
    item = dict(FIRST)
    if absent:
        del item[field]
    else:
        item[field] = None
    page = await fetch(cfg, search(1, 2, [FIRST, item]))
    assert [r.original_url for r in page.records] == [URL]
    assert page.raw_ids[0] == "10749279"
    assert page.raw_ids[1].startswith(f"isolated:missing_{field}:2:")
    assert page.isolated_records == (dict(page_no=1, position=2, reason=f"missing_{field}", host=None),)


@pytest.mark.parametrize("ident", ["999", "10749279"])
async def test_external_id_isolated(cfg, ident):
    item = dict(FIRST, url=f"https://example.org/sh/{ident}.shtml?ref=synthetic", unique_id="4-8-11")
    page = await fetch(cfg, search(1, 2, [item, FIRST]))
    assert [r.original_url for r in page.records] == [URL]
    assert len(page.raw_ids) == 2
    assert page.isolated_records == (dict(page_no=1, position=1, reason="external_host", host="example.org"),)
    with pytest.raises(PaginationDrift, match="Malformed China News record"):
        await fetch(cfg, search(1, 2, [dict(item, url=URL), FIRST]))


async def test_external_id_matches_official(cfg):
    official = rows(101, 1)[0]
    external = dict(official, url="https://example.org/sh/101.shtml")
    page = await fetch(cfg, search(1, 2, [external, official]))
    assert [r.original_url for r in page.records] == [official["url"]]
    assert page.raw_ids[0].startswith("isolated:external_host:") and page.raw_ids[1] == "101"
    assert page.isolated_records == (dict(page_no=1, position=1, reason="external_host", host="example.org"),)


async def test_repeated_page_with_isolated_records(cfg, db):
    items = rows(101, 10)
    del items[0]["title"]
    del items[1]["url"]
    items[2]["url"] = "https://example.org/sh/103.shtml"
    first = await fetch(cfg, search(1, 20, items))
    second = await fetch(cfg, search(2, 20, items), state={"page_no": 2})
    assert first.raw_ids == second.raw_ids
    assert first.page_fingerprint == second.page_fingerprint
    pid = db.create_plan("repeat", cfg, [WINDOW])
    wid = db.list_pending_windows(pid)[0]["window_id"]
    db.commit_index_page(wid, first)
    with pytest.raises(PaginationDrift, match="Repeated web page"):
        db.commit_index_page(wid, second)


async def test_isolated_attempts_once_per_commit(cfg, db):
    page = await fetch(cfg, search(1, 3, [FIRST, dict(FIRST, title=None), dict(FIRST, url=None)]))
    pid = db.create_plan("isolated", cfg, [WINDOW])
    wid = db.list_pending_windows(pid)[0]["window_id"]
    eid = db.create_execution(pid)
    for _ in range(2):
        db.commit_index_page(wid, page, execution_id=eid)
    attempts = db.db.execute("""SELECT error_msg FROM attempts WHERE stage='index' AND ref_id=?
        AND execution_id=? AND error_type='IsolatedIndexRecord' ORDER BY attempt_id""", (wid, eid))
    messages = [json.loads(row[0]) for row in attempts]
    assert [(msg["page_no"], msg["reason"]) for msg in messages] == [
        (1, "missing_title"), (1, "missing_url")]


@pytest.mark.parametrize("query", [" 外卖师傅 ", "外卖师傅\u3000"])
async def test_js_empty_literal_query(cfg, query):
    text = fixture("search_js_empty").text.replace(r'"\u5916\u5356\u5E08\u5085"', json.dumps(query))
    page = await fetch(cfg, text, window=replace(WINDOW, keyword="外卖师傅"))
    assert page.status == "needs_review" and not page.empty_confirmed


async def test_js_empty(cfg):
    text = fixture("search_js_empty").text
    window = replace(WINDOW, keyword="外卖师傅")
    page = await fetch(cfg, text, window=window)
    assert page.status == "succeeded" and page.empty_confirmed and page.is_last and page.reported_hits == 0
    for bad in (text.replace("var q =", "var other ="), text.replace("没有找到相关内容", ""),
                text.replace(r"\u5085", r"\u624B")):
        page = await fetch(cfg, bad, window=window)
        assert page.status == "needs_review" and not page.empty_confirmed


async def test_visible_empty_mismatched_query(cfg):
    page = await fetch(cfg, EMPTY.replace("<script>", '<script>var q = "other";'))
    assert page.status == "needs_review" and not page.empty_confirmed


async def test_empty(cfg):
    page = await fetch(cfg, EMPTY)
    assert page.empty_confirmed and page.is_last and page.reported_hits == 0
    for bad in ("", "加载中", EMPTY.replace("没有找到相关内容", ""), EMPTY.replace("[]", "[{}]"),
                EMPTY.replace("没有找到相关内容", "<span hidden>没有找到相关内容</span>"),
                EMPTY.replace("docArr", "other"), EMPTY.replace("pageSize = 10", "pageSize = 0")):
        page = await fetch(cfg, bad)
        assert page.status == "needs_review" and not page.empty_confirmed


@pytest.mark.parametrize("code,marker,status", [
    (403, "", "waiting_auth"), (429, "", "retry_wait"), (503, "", "retry_wait"),
    (200, "WAF拦截", "waiting_auth"), (200, "验证码", "waiting_auth"),
    (200, "访问频率过高", "retry_wait"), (200, "请求次数超过限制", "retry_wait"),
    (200, "当前用户较多", "retry_wait"),
    (200, "触发WAF防护", "waiting_auth"), (200, "请求已被限流", "retry_wait"),
])
@pytest.mark.parametrize("escaped", [False, True])
async def test_restriction(cfg, code, marker, status, escaped):
    error = f"<script>var error={json.dumps({'msg': marker})};</script>" if escaped else marker
    page = await fetch(cfg, EMPTY + error, code)
    assert page.status == status and not page.empty_confirmed and not page.records


@pytest.mark.parametrize("escaped", [False, True])
async def test_restriction_outside_records(cfg, escaped):
    item = dict(FIRST, title="验证码新闻", content_without_tag="] 验证码与限流")
    text = search(1, 1, [item])
    if not escaped:
        text = text.replace(json.dumps([item]), json.dumps([item], ensure_ascii=False))
    page = await fetch(cfg, text)
    assert page.status == "succeeded" and page.records[0].title_raw == item["title"]
    assert (await fetch(cfg, text + "请求已被限流")).status == "retry_wait"


@pytest.mark.parametrize("bad", [{"url": " "}, {"title": ""}, {"pubtime": "2026-02-30"}, {"unique_id": "4-8-11"}])
async def test_atomic(cfg, db, bad):
    items = rows(1, 2)
    items[1].update(bad)
    pid = db.create_plan("atomic", cfg, [WINDOW])
    await run_plan(db, cfg, pid, max_articles=0, **offline(cfg, lambda _: httpx.Response(200, text=search(1, 2, items))))
    assert db.window_stats(pid) == {"needs_review": 1}
    assert db.db.execute("SELECT next_page_no FROM windows").fetchone()[0] == 1
    for table in ("index_pages", "index_records", "query_hits", "url_targets"):
        assert db.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0


async def test_drift(cfg):
    zero = dict(FIRST, unique_id=0, url="https://chinanews.com/story")
    for text in (search(1, 2, [zero, dict(zero, url=zero["url"] + "2")]), search(1, 2, [FIRST, FIRST]),
                 search(1, 11, rows(1, 9)), search(1, 1, rows(1, 2)), P2):
        with pytest.raises(PaginationDrift):
            await fetch(cfg, text)
    state = (await fetch(cfg, P1)).next_page_state
    with pytest.raises(PaginationDrift):
        await fetch(cfg, search(2, 12, rows(1, 2)), state=state)


async def test_nonadjacent_loop(cfg, db):
    calls = []

    def handler(req):
        number = int(form(req)["pageNum"])
        calls.append(number)
        return httpx.Response(200, text=search(number, 30, rows(10 if number == 2 else 0, 10)))

    pid = db.create_plan("loop", cfg, [DAY])
    await run_plan(db, cfg, pid, max_pages=2, max_articles=0, **offline(cfg, handler))
    state = json.loads(db.db.execute("SELECT pagination_state_json FROM windows").fetchone()[0])
    assert len(set(state["seen_fingerprints"])) == 2
    with pytest.raises(PaginationDrift, match="Repeated"):
        await fetch(cfg, search(3, 30, rows(0, 10)), state=state)
    await run_plan(db, cfg, pid, resume=True, max_articles=0, **offline(cfg, handler))
    assert calls == [1, 2, 3] and db.window_stats(pid) == {"needs_review": 1}
    assert db.db.execute("SELECT next_page_no FROM windows").fetchone()[0] == 3


@pytest.mark.parametrize("limit,count", [({"max_pages": 1}, 10), ({"max_pages": 2}, 20),
                                         ({"display_cap": 15}, 15), ({"display_cap": 15}, 20)])
async def test_capacity(cfg, db, limit, count):
    cfg.newspapers[SITE].update(limit)

    def handler(req):
        n = int(form(req)["pageNum"])
        start = (n - 1) * 10
        return httpx.Response(200, text=search(n, 31, rows(start, min(10, count - start))))

    pid = db.create_plan("split", cfg, [WINDOW])
    await run_plan(db, cfg, pid, max_pages=1, max_articles=0, **offline(cfg, handler))
    assert db.window_stats(pid) == {"split": 1, "pending": 2}
    newer, older = db.db.execute("SELECT * FROM windows WHERE parent_id IS NOT NULL ORDER BY window_id")
    assert older["end_exclusive"] == newer["start_date"]
    assert older["start_date"] == "2020-01-01" and newer["end_exclusive"] == "2026-12-16"
    pid = db.create_plan("day", cfg, [DAY])
    await run_plan(db, cfg, pid, max_articles=0, **offline(cfg, handler))
    assert db.window_stats(pid) == {"partial_capacity": 1}
    assert db.db.execute("SELECT reported_hits FROM windows WHERE plan_id=?", (pid,)).fetchone()[0] == 31
    assert db.db.execute("SELECT count(*) FROM query_hits").fetchone()[0] == count


async def test_single_day_without_site_cap(cfg, db):
    cfg = replace(cfg, search=replace(cfg.search, split_threshold=10))
    pid = db.create_plan("threshold", cfg, [DAY])
    await run_plan(db, cfg, pid, max_articles=0, **offline(cfg, lambda req: httpx.Response(
        200, text=P1 if form(req)["pageNum"] == "1" else P2)))
    assert db.window_stats(pid) == {"succeeded": 1}
    assert db.db.execute("SELECT count(*) FROM query_hits").fetchone()[0] == 11


async def test_gallery_cms_id(cfg, adapter):
    gallery = dict(unique_id="4-8-10720709", primary_channel="tp", title="漫步雄安新区 感受“千年之城”新韵",
                   url="http://www.chinanews.com.cn/tp/hd2011/2026/10-25/1208812.shtml",
                   pubtime="2026-10-25 16:25:23")
    page = await fetch(cfg, search(1, 2, [FIRST, gallery]))
    assert page.status == "succeeded" and len(page.records) == 2
    record = page.records[1]
    assert record.provider_id == "10720709" and record.original_url == gallery["url"]
    parsed = adapter.parse_article_html(MODERN, record.original_url, record=record)
    assert parsed.quality_status == "needs_review" and "image_only" in parsed.quality_warnings


def test_traversal_matching_id(adapter):
    with pytest.raises(PaginationDrift, match="Malformed China News record"):
        adapter._record(dict(FIRST, url="/tp/../sh/101.shtml", unique_id="4-8-101"), WINDOW)


def test_gallery_traversal(adapter):
    item = dict(FIRST, url="http://www.chinanews.com.cn/tp/../sh/999.shtml", unique_id="4-8-10720709")
    with pytest.raises(PaginationDrift, match="Malformed China News record"):
        adapter._record(item, WINDOW)


def test_article_id_mismatch(adapter):
    with pytest.raises(PaginationDrift, match="Malformed China News record"):
        adapter._record(dict(FIRST, unique_id="4-8-11"), WINDOW)


def test_identity_keys(adapter):
    def key(url, native=None):
        return adapter._record(dict(FIRST, url=url, unique_id=native), WINDOW)[0]

    assert key(URL, FIRST["unique_id"]) == key(URL.replace(".shtml", "_2.shtml")) == "10749279"
    base = "https://www.chinanews.com/story?id=9"
    assert key(base + "&timestamp=1&utm_source=x#top") == key(base + "&spm=2&t=3")
    assert key(base, 0) == "0"
    for change in ({"url": "https://evilchinanews.com/a"}, {"pubtime": "2026-12-16"}):
        assert adapter._record(dict(FIRST, **change), WINDOW)[1] is None


@pytest.mark.parametrize("publisher,source,kind", [
    ("中国新闻网", "中新社", "cns_agency"), ("中国新闻社", None, "cns_agency"),
    ("中新网", "", "chinanews_web"), (None, "来源：中国新闻网", "chinanews_web"),
    ("中新网", "人民日报客户端", "external_repost"), (None, "来源不明", "unknown_source"),
])
def test_provenance(publisher, source, kind):
    assert classify_chinanews_provenance(publisher, source) == kind


@pytest.mark.parametrize("name,encoding,stamp,source,template", [
    ("2026_modern", "utf-8", "2026-12-15", "人民日报客户端", "modern"),
    ("2020_gbk", "gb18030", "2020-12-31", "央视新闻客户端", "legacy"),
])
def test_articles(adapter, name, encoding, stamp, source, template):
    decoded = fixture("article_" + name)
    assert decoded.encoding == encoding and not decoded.warnings
    parsed = adapter.parse_article_html(decoded.text, URL)
    assert parsed.quality_status == "accepted" and parsed.template_id == SITE + "_" + template
    assert parsed.parser_version.endswith("+chinanews") and parsed.carrier == "website"
    assert parsed.source_raw == source and parsed.published_at_raw == stamp
    assert len(parsed.paragraphs) == 2 and "“听到同事说‘里面有热水’，我就进来看看。”" in parsed.paragraphs[0]


def test_article_comment_gbk(adapter):
    footer = b"<!--[4,322,105] published at 2018-01-11 16:38:48 from #10 by \xc8\xce\xb5\xcf-->"
    decoded = decode_html(MODERN.encode() + footer)
    assert decoded.encoding == "utf-8" and not decoded.warnings
    parsed = adapter.parse_article_html(decoded.text, URL, record=adapter._record(FIRST, WINDOW)[1])
    assert parsed.quality_status == "accepted"
    assert "“听到同事说‘里面有热水’，我就进来看看。”" in parsed.body_text
    assert "\ufffd" not in parsed.body_text


def test_identity(adapter):
    record = adapter._record(FIRST, WINDOW)[1]
    meta = '<meta name="contentid" content="10749279">'
    for text, url, warning in [
        (MODERN, URL.replace(".shtml", "_2.shtml"), "article_id_mismatch"),
        (MODERN, URL.replace("www.", "evil").replace(".cn/", ".cn.invalid/"), "external_host_redirect"),
        (MODERN, URL.replace("10749279", "999"), "article_id_mismatch"),
        (MODERN.replace("</head>", meta + "</head>"), URL.replace("10749279.shtml", "other"), "article_id_mismatch"),
        (MODERN.replace("100名", "101名"), URL, "title_mismatch"),
        (MODERN.replace("15日", "14日"), URL, "date_mismatch"),
        (MODERN.replace(HEADER, ""), URL, "missing_publish_date"),
    ]:
        parsed = adapter.parse_article_html(text, url, record=record)
        assert parsed.quality_status == "needs_review" and warning in parsed.quality_warnings
    good = adapter.parse_article_html(MODERN, URL, record=record)
    assert good.quality_status == "accepted"
    summary = replace(record, summary_raw="".join(good.paragraphs))
    rejected = adapter.parse_article_html(MODERN, URL, record=summary)
    assert rejected.quality_status == "needs_review" and "summary_only" in rejected.quality_warnings


@pytest.mark.parametrize("wrapper", ["aside", "nav", "footer", "p", 'div class="sidebar"', 'div class="news_source"',
                                     'div id="right-side"', 'div class="hidden"', 'div aria-hidden="true"',
                                     'div hidden', 'div style="display: none"', 'div style="visibility: hidden"'])
def test_header_scope(adapter, wrapper):
    inline = HEADER.replace("div", "span")
    text = MODERN.replace(HEADER, f"<{wrapper}>{inline}</{wrapper.split()[0]}>")
    text = text.replace("<p>", '<p><meta name="source" content="假来源">2026年12月15日 来源：假来源')
    result = adapter.parse_article_html(text, URL)
    assert result.source_raw is result.published_at_raw is None and "missing_publish_date" in result.quality_warnings


def test_metadata(adapter):
    article = MODERN.replace("人民日报客户端", "China News Service")
    assert adapter.parse_article_html(article, URL).source_raw == "China News Service"
    head = '<meta name="publishdate" content="2026-12-15"><meta name="source" content="中新社">'
    result = adapter.parse_article_html(MODERN.replace(HEADER, "").replace("</head>", head + "</head>"), URL)
    assert result.source_raw == "中新社" and result.published_at_raw == "2026-12-15"


def test_metadata_source_suffix(adapter):
    head = '<meta name="source" content="中新社 参与互动">'
    result = adapter.parse_article_html(MODERN.replace(HEADER, HEADER.split(" 来源")[0] + "</div>")
                                        .replace("</head>", head + "</head>"), URL)
    assert result.source_raw == "中新社"
    assert classify_chinanews_provenance(None, result.source_raw) == "cns_agency"


@pytest.mark.parametrize("attr", ['property="article:published_time"', 'name="article:published_time"',
                                  'name="pubdate"', 'name="publishdate"'])
def test_conflicting_dates(adapter, attr):
    head = f'<meta name="publishdate" content="2026-12-15"><meta {attr} content="2026-12-14T20:00:00">'
    result = adapter.parse_article_html(MODERN.replace(HEADER, "").replace("</head>", head + "</head>"), URL)
    assert result.quality_status == "needs_review" and "date_mismatch" in result.quality_warnings


def test_conflicting_header_dates(adapter):
    header = HEADER.replace("20:50", "20:50 <span>2026-12-14</span>")
    result = adapter.parse_article_html(MODERN.replace(HEADER, header), URL)
    assert result.quality_status == "needs_review" and "date_mismatch" in result.quality_warnings


@pytest.mark.parametrize("body,warning", [
    ('<p class="Caption">' + "图" * 82 + '</p><p>中新社记者 张三 摄</p>', "image_only"),
    ('<p id="Caption">' + "图" * 82 + '</p>', "image_only"),
    ('<iframe src="/video/player"></iframe><p>视频介绍：' + "文" * 82 + '</p>', "video_only"),
])
def test_long_media(adapter, body, warning):
    text = MODERN[:MODERN.index("<p>")] + body + MODERN[MODERN.rindex("</p>") + 4:]
    result = adapter.parse_article_html(text, URL)
    assert result.quality_status == "needs_review" and warning in result.quality_warnings


def test_continuation_cleanup(adapter):
    extra = ('<p class="inside">保留这段采访。</p><div class="news_list"><p>相关阅读：推荐</p>'
             '<p>推荐链接二</p></div><p>延伸阅读:推荐</p><p>相关阅读：推荐</p>')
    merged = merge_chinanews_pages([MODERN, NEXT.replace("</p>", "</p>" + extra)])
    body = adapter.parse_article_html(merged, URL).body_text
    assert "保留这段采访。" in body and "推荐" not in body


@pytest.mark.parametrize("header,reason", [
    ('<head><meta name="contentid" content="999"></head><body>', "article_id_mismatch"),
    ('<head><meta name="pubdate" content="2026-12-14"></head><body>', "date_mismatch"),
    ('<body><h1>另一篇新闻</h1>', "title_mismatch"),
])
async def test_continuation_identity(cfg, db, header, reason):
    def handler(req):
        if req.method == "POST":
            return httpx.Response(200, text=search(1, 1, [FIRST]))
        if str(req.url) == URL:
            return httpx.Response(200, text=MODERN.replace("</body>", PAGER + "</body>"))
        return httpx.Response(200, text=NEXT.replace("<body>", header))

    pid = db.create_plan("identity", cfg, [DAY])
    await run_plan(db, cfg, pid, **offline(cfg, handler))
    assert tuple(db.db.execute("SELECT fetch_status,last_error FROM url_targets").fetchone()) == ("needs_review", reason)
    assert db.db.execute("SELECT count(*) FROM articles").fetchone()[0] == 0


@pytest.mark.parametrize("path", ["shipin", "live", "zb", "tp"])
def test_media_path(adapter, path):
    result = adapter.parse_article_html(MODERN, URL.replace("/gn/", f"/{path}/"))
    warning = "image_only" if path == "tp" else "video_only"
    assert result.quality_status == "needs_review" and warning in result.quality_warnings


def test_media(adapter):
    for text, reason in [(fixture("article_video_photo").text, "video_only"),
                         (MODERN.replace("<p>", "<p>视频简介："), "video_only"),
                         (MODERN.replace("<p>", "<p>图为"), "image_only"),
                         (MODERN.replace("</p>", "</p><p>中新社记者 张三 摄</p>"), "image_only"),
                         (MODERN.replace("<p>", '<p class="gallery">'), "image_only"),
                         (MODERN.replace("<p>", '<p class="caption">'), "image_only"),
                         (MODERN.replace("<p>", "<figcaption>").replace("</p>", "</figcaption>"), "image_only")]:
        result = adapter.parse_article_html(text, URL)
        assert result.quality_status == "needs_review" and reason in result.quality_warnings
    photo = "<figure><img src='a.jpg'><figcaption>图为休息站。</figcaption></figure>"
    for text in (MODERN, MODERN.replace("</p><p>", "")):
        article = text.replace("<p>", photo + "<p>", 1).replace("<aside>", "<aside><video></video>")
        assert adapter.parse_article_html(article, URL).quality_status == "accepted"


async def test_merge_and_replay(adapter, cfg, db):
    with pytest.raises(ValueError, match="Repeated"):
        merge_chinanews_pages([MODERN, MODERN])
    noise = '<a href="99_2.shtml">其他</a><a href="https://m.chinanews.com.cn/gn/2026/12-15/10749279_3.shtml">3</a>'
    first = MODERN.replace("</body>", PAGER.replace("</div>", noise + "</div>") + "</body>")
    assert list(adapter._links(first.replace('id="function_code_page"', 'class="page_nav"'), URL)) == [2]
    merged = merge_chinanews_pages([first, NEXT])
    assert "推荐链接" not in merged and "更多新闻" not in merged
    calls = []

    def handler(req):
        if req.method == "POST":
            return httpx.Response(200, text=search(1, 1, [FIRST]))
        calls.append(str(req.url))
        return httpx.Response(200, text=first if len(calls) == 1 else NEXT)

    pid = db.create_plan("merge", cfg, [DAY])
    await run_plan(db, cfg, pid, **offline(cfg, handler))
    assert calls == [URL, URL.replace(".shtml", "_2.shtml")]
    assert db.db.execute("SELECT count(*) FROM snapshots WHERE page_class='article_part'").fetchone()[0] == 2
    row = db.db.execute("SELECT * FROM snapshots WHERE page_class='article'").fetchone()
    replay = HtmlArchive(cfg.paths.html_dir).read_decoded(row["raw_path"], row["encoding"])
    assert replay.text == merged
    body = db.db.execute("SELECT content_raw FROM articles WHERE quality_status='accepted'").fetchone()[0]
    assert body == adapter.parse_article_html(replay.text, URL).body_text
    assert body.index("社区工作人员") < body.index("第二页") and "推荐" not in body


async def test_page_redirect_fails_closed(cfg, db):
    calls = []

    def handler(req):
        if req.method == "POST":
            return httpx.Response(200, text=search(1, 1, [FIRST]))
        calls.append(str(req.url))
        if len(calls) == 1:
            return httpx.Response(200, text=MODERN.replace("</body>", PAGER + "</body>"))
        return httpx.Response(302, headers={"Location": URL.replace("10749279", "888")})

    pid = db.create_plan("redirect", cfg, [DAY])
    await run_plan(db, cfg, pid, **offline(cfg, handler))
    assert calls == [URL, URL.replace(".shtml", "_2.shtml")]
    assert db.db.execute("SELECT fetch_status FROM url_targets").fetchone()[0] == "needs_review"
    assert db.db.execute("SELECT count(*) FROM articles").fetchone()[0] == 0


async def test_dedup(cfg, db):
    calls = []

    def handler(req):
        if req.method == "POST":
            items = rows(1, 2)
            if form(req)["q"] != DAY.keyword:
                for item in items:
                    item.pop("unique_id")
                    item["url"] += "?utm_source=ref"
            return httpx.Response(200, text=search(1, 2, items))
        calls.append(str(req.url))
        return httpx.Response(200, text=MODERN)

    pid = db.create_plan("dedup", cfg, [DAY, replace(DAY, keyword="外卖员")])
    await run_plan(db, cfg, pid, **offline(cfg, handler))
    assert len(calls) == len(set(calls)) == 2
    assert db.db.execute("SELECT count(*) FROM query_hits").fetchone()[0] == 4
    assert tuple(db.db.execute("SELECT count(*),count(DISTINCT body_hash) FROM articles WHERE quality_status='accepted'").fetchone()) == (2, 1)
