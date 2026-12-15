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


async def fetch(cfg, text, code=200, state=None):
    transport = httpx.MockTransport(lambda req: httpx.Response(code, text=text))
    async with ChinaNewsAdapter(config=cfg, transport=transport) as site:
        return await site.fetch_page(WINDOW.keyword, WINDOW, state)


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
