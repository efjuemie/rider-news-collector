"""Offline CCTV search and article tests using synthetic HTML."""
import json
import shutil
from contextlib import closing
from dataclasses import replace
from datetime import date
from pathlib import Path
from urllib.parse import quote

import httpx
import pytest

from newscollector.archive import HtmlArchive
from newscollector.config import load_config
from newscollector.db.repository import Repository
from newscollector.index.base import IndexRecordInput, PaginationDrift
from newscollector.index.newspapers import get_adapter, list_sources, list_website_sources
from newscollector.index.newspapers.cctv_web import CctvWebAdapter, classify_cctv_provenance, unwrap_cctv_link
from newscollector.index.planner import Window
from newscollector.parse.template_engine import extract
from newscollector.runner import run_plan

SITE = "cctv_web"
WINDOW = Window("外卖骑手", date(2020, 1, 1), date(2027, 1, 1), source_id=SITE)
URL = "https://news.cctv.com/2026/12/15/ARTIabc261215.shtml"
RECORD = IndexRecordInput("ARTIabc261215", "新增12处骑手驿站", original_url=URL, date_raw="2026-12-15")


def fixture(name):
    return (Path(__file__).parents[1] / "fixtures/websites" / f"cctv_web_{name}.html").read_text("utf8")


TEXT = fixture("article_2026_text")
P1, P2, EMPTY = [fixture("search_" + name) for name in ("p1", "p2", "empty")]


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


async def fetch(cfg, text, state=None, window=WINDOW, code=200):
    transport = httpx.MockTransport(lambda req: httpx.Response(code, text=text))
    async with CctvWebAdapter(config=cfg, transport=transport) as adapter:
        return await adapter.fetch_page(window.keyword, window, state)


def test_registry_and_isolation(cfg):
    assert list_website_sources() == ["people_cn", "xinhua_net", "chinanews", SITE]
    assert len(list_sources()) == 4 and not set(list_sources()).intersection(list_website_sources())
    caps = get_adapter(SITE, config=cfg).capabilities()
    assert caps.supports_sort and not caps.supports_date_filter and not caps.requires_browser
    assert caps.pagination_type == "page" and caps.page_size == 10
    assert caps.max_pages is caps.display_cap is None
    assert extract(TEXT, URL, cfg.templates) is None
    assert extract(TEXT, URL, cfg.templates, SITE).template_id == "cctv_web_modern"


@pytest.mark.parametrize("url", [URL, "http://news.cntv.cn/0.html?a=1&b=%20", "https://cctv.com/1.html"])
def test_links(url):
    assert unwrap_cctv_link(url) == url
    assert unwrap_cctv_link("https://search.cctv.com/link_p.php?targetpage=" + quote(url, safe="") + "&ref=a") == url


@pytest.mark.parametrize("bad", ["", "javascript:void(0)", "file:///tmp/x", "https://user@cctv.com/1",
                                 "https://fakecctv.com/1", "https://cntv.cn.evil.org/1", "http://127.0.0.1/1"])
def test_invalid_links(bad):
    assert not unwrap_cctv_link(bad)
    assert not unwrap_cctv_link("link_p.php?targetpage=" + quote(bad))


async def test_search(cfg):
    def handler(req):
        assert req.method == "GET" and str(req.url).split("?")[0] == "https://search.cctv.com/search.php"
        assert dict(req.url.params) == dict(qtext=WINDOW.keyword, type="web", sort="date", datepid="1",
                                           channel="", vtime="-1", page="1")
        return httpx.Response(200, text=P1)

    async with CctvWebAdapter(config=cfg, transport=httpx.MockTransport(handler)) as adapter:
        page = await adapter.fetch_page(WINDOW.keyword, WINDOW)
    assert len(page.records) == 10 and page.reported_hits == 13
    first = page.records[0]
    assert first.original_url == URL and first.provider_id == "ARTIABC261215"
    assert (first.title_raw, first.summary_raw, first.publisher_raw) == (RECORD.title_raw, "关于验证码的报道", "央视网")
    second = await fetch(cfg, P2, page.next_page_state)
    assert second.is_last and second.status == "succeeded" and len(second.records) == 1
    record = second.records[0]
    parsed = CctvWebAdapter(config=cfg).parse_article_html(fixture("article_transcript"), record.original_url,
                                                         record=record)
    assert parsed.quality_status == "accepted" and len(parsed.paragraphs) == 2
    assert "节目字幕" not in parsed.body_text
    transcript = fixture("article_transcript").replace("聊聊天。", "聊聊天。一起去看看！")
    assert parse(cfg, transcript, record.original_url, record).quality_status == "accepted"
    empty = await fetch(cfg, EMPTY)
    assert empty.empty_confirmed and empty.is_last and empty.reported_hits == 0


@pytest.mark.parametrize("code,message,status", [
    (403, "", "waiting_auth"), (429, "", "retry_wait"), (502, "", "retry_wait"),
    (200, "触发WAF防护", "waiting_auth"), (200, "验证码", "waiting_auth"),
    (200, "请求已被限流", "retry_wait"), (200, "访问频率过高", "retry_wait"),
    (200, "HTTP 503", "retry_wait"), (200, "403", "waiting_auth"), (200, "429", "retry_wait"),
    (200, "WAF已阻止访问", "waiting_auth"), (200, "已阻止访问", "waiting_auth"),
    (200, "WAF拦截", "waiting_auth"), (200, "HTTP/1.1 403", "waiting_auth"),
])
async def test_restrictions(cfg, code, message, status):
    for signal in (message, f"<script>msg={json.dumps(message)}</script>"):
        page = await fetch(cfg, EMPTY + signal, code=code)
        assert page.status == status and not page.empty_confirmed


@pytest.mark.parametrize("text", ["", "<html>加载中</html>", EMPTY + P1, EMPTY + "共1条"])
async def test_unconfirmed(cfg, text):
    page = await fetch(cfg, text)
    assert not page.empty_confirmed and page.status == "needs_review"


@pytest.mark.parametrize("js,status", [
    ("var status=429;", "retry_wait"), ("code=403", "waiting_auth"), ("status=503", "retry_wait"),
    ("statusCode:'401'", "waiting_auth"), ('httpStatus="502"', "retry_wait"),
])
async def test_script_status(cfg, js, status):
    page = await fetch(cfg, EMPTY + f"<script>{js}</script>")
    assert page.status == status and not page.empty_confirmed


async def test_css_dimensions(cfg):
    style = "<style>.box{width:500px;}</style>"
    assert (await fetch(cfg, P1 + style)).status == "succeeded"
    assert (await fetch(cfg, EMPTY + style)).empty_confirmed


async def test_pagination_numbers_are_not_status_codes(cfg):
    page = await fetch(cfg, P1.replace("共13", "共500") + '<a href="?page=403">403</a>')
    assert page.status == "succeeded" and page.reported_hits == 500


@pytest.mark.parametrize("attr", ['id="text_area"', 'class="cnt_bd"', 'class="cnt_body"'])
def test_legacy(cfg, attr):
    parsed = parse(cfg, TEXT.replace('id="content_area"', attr).replace("ARTIabc261215", "0"),
                   "https://news.cntv.cn/0.shtml",
                   replace(RECORD, original_url="https://news.cntv.cn/0.shtml", provider_id="0"))
    assert parsed.quality_status == "accepted" and parsed.paragraphs == parse(cfg).paragraphs


def test_empty_modern_and_legacy_body(cfg):
    text = TEXT.replace('<div id="content_area">', '<div id="content_area"></div><div id="text_area">')
    assert parse(cfg, text).quality_status == "accepted"


def test_embedded_intro(cfg):
    intro = '<iframe src="player"></iframe><p>' + "本视频带您了解驿站情况。" * 8 + "</p>"
    parsed = parse(cfg, fixture("article_video_empty").replace('<div id="text_area"></div>', intro))
    assert parsed.quality_status == "needs_review" and "video_only" in parsed.quality_warnings


@pytest.mark.parametrize("text", [
    P1.replace("targetpage=", "targetpage=&x="), P1.replace("news.cctv.com", "evilcctv.com"),
    P1.replace("2026-12-15", "2026-02-30", 1), P1.replace(RECORD.title_raw, ""),
    P1.replace("/1.shtml", "/0.shtml").replace("/2.shtml", "/00.shtml"),
    P1.replace("/1.shtml", "/artiABC261215.shtml"),
    P1.replace("/1.shtml", "/legacy.htm?timestamp=2").replace("/2.shtml", "/legacy.htm?utm_source=x"),
    P1.replace("/1.shtml", "/story?id=1&amp;id=2"),
    P1.replace("10:00:00", "10:00", 1),
    P1.replace("10:00:00", "10:00:00</span><span>发布时间：2026-12-15 11:00:00", 1),
    P1.replace("关于验证码的报道", "发布时间：2026-12-15").replace("发布时间：2026-12-15 10:00:00", "", 1),
])
async def test_atomic_invalid(cfg, text):
    with pytest.raises(PaginationDrift):
        await fetch(cfg, text)


@pytest.mark.parametrize("field", ['<span class="tim">2026-12-15 15:27:24</span>',
                                   '<div class="src-tim"><strong>发布时间：</strong>2026-12-15 15:27:24</div>',
                                   '<div class="src-tim">发布时间：<span>2026-12-15 15:27:24</span></div>'])
async def test_publication_field(cfg, field):
    page = await fetch(cfg, P1.replace("<span>发布时间：2026-12-15 10:00:00</span>", field))
    assert [row.date_raw for row in page.records] == ["2026-12-15"] * 10


@pytest.mark.parametrize("day,error", [("2026-12-14", "conflicting"), ("2026-02-30", "Invalid")])
async def test_nested_publication_conflict(cfg, day, error):
    field = f'<div class="src-tim"><strong>发布时间：</strong>{day} 10:00:00</div>'
    with pytest.raises(PaginationDrift, match=error):
        await fetch(cfg, P1.replace("</li>", field + "</li>", 1))


async def test_summary_dates_do_not_filter_hits(cfg, db):
    summary = "原发布时间：2018-01-01"
    page = P1.replace("关于验证码的报道", summary).replace("10:00:00", "15:27:24")
    page = page.replace("<p>", '<div class="bre">', 1).replace("</p>", "</div>", 1)
    pid = db.create_plan("dates", cfg, [WINDOW])
    await run_plan(db, cfg, pid, max_pages=1, max_articles=0,
                   **offline(cfg, lambda req: httpx.Response(200, text=page)))
    rows = db.db.execute("SELECT date_raw, summary_raw FROM index_records JOIN query_hits USING(index_pk)")
    assert list(map(tuple, rows)) == [("2026-12-15", summary)] * 10


async def test_skip_resume_and_short_tail(cfg, db):
    calls = []

    def handler(req):
        calls.append(req.url.params["page"])
        return httpx.Response(200, text=P1 if calls[-1] == "1" else P2.replace("2019-", "2021-"))

    window = replace(WINDOW, end_exclusive=date(2026, 12, 15))
    pid = db.create_plan("scan", cfg, [window])
    await run_plan(db, cfg, pid, max_pages=1, max_articles=0, **offline(cfg, handler))
    cursor = json.loads(db.db.execute("SELECT pagination_state_json FROM windows").fetchone()[0])
    assert cursor["page_no"] == 1 and cursor["raw_page"] == 2 and len(cursor["seen_fingerprints"]) == 1
    await run_plan(db, cfg, pid, resume=True, max_articles=0, **offline(cfg, handler))
    assert calls == ["1", "2"] and db.window_stats(pid) == {"partial_capacity": 1}
    assert db.db.execute("SELECT count(*) FROM query_hits").fetchone()[0] == 3
    assert "2021-12-30" in db.db.execute("SELECT error_msg FROM windows").fetchone()[0]


async def test_truncated_boundary_page(cfg, db):
    def handler(req):
        text = P1 if req.url.params["page"] == "1" else P2
        return httpx.Response(200, text=text.replace("共13", "共30"))

    pid = db.create_plan("truncated", cfg, [WINDOW])
    await run_plan(db, cfg, pid, max_articles=0, **offline(cfg, handler))
    assert db.window_stats(pid) == {"partial_capacity": 1}
    assert db.db.execute("SELECT count(*) FROM query_hits").fetchone()[0] == 11


@pytest.mark.parametrize("limit", ["max_pages", "display_cap", "tail", "no_next"])
async def test_capacity(cfg, db, limit):
    text = P1
    if limit == "tail":
        text = P1.replace("共13", "共100").split("<li>")[0] + "<li>" + P1.split("<li>")[1] + "</ul>"
    elif limit == "no_next":
        text = P1.split("</ul>")[0] + "</ul>"
    else:
        cfg.newspapers[SITE][limit] = 1 if limit == "max_pages" else 7
    pid = db.create_plan("limit", cfg, [WINDOW])
    await run_plan(db, cfg, pid, max_articles=0, **offline(cfg, lambda req: httpx.Response(200, text=text)))
    assert db.window_stats(pid) == {"partial_capacity": 1}
    assert db.db.execute("SELECT count(*) FROM index_records").fetchone()[0] == (1 if limit == "tail" else 10)


def batch(i, years):
    rows = "".join(f'<li><a href="https://news.cctv.com/{i}{j}.shtml">新闻</a>发布时间：{y}-01-01</li>'
                   for j, y in enumerate(years))
    return f'<ul class="outer">{rows}</ul>共10条<a href="?page={i+1}">下一页</a>'


async def test_disorder(cfg):
    cfg.newspapers[SITE]["page_size"] = 2
    cursor = None
    for i, years in enumerate([(2018, 2021), (2019, 2018), (2017, 2016)], 1):
        page = await fetch(cfg, batch(i, years), cursor)
        assert page.is_last == (i == 3)
        cursor = page.next_page_state
        if i == 2:
            assert page.status == "scan_continue" and cursor["descending_streak"] == 1


async def test_loop_resume(cfg, db):
    cfg.newspapers[SITE]["page_size"] = 2
    a, b = batch(1, [2028, 2028]), batch(2, [2026, 2026])
    calls = []

    def handler(req):
        calls.append(req.url.params["page"])
        return httpx.Response(200, text=b if calls[-1] == "2" else a)

    pid = db.create_plan("loop", cfg, [WINDOW])
    await run_plan(db, cfg, pid, max_pages=2, max_articles=0, **offline(cfg, handler))
    cursor = json.loads(db.db.execute("SELECT pagination_state_json FROM windows").fetchone()[0])
    assert len(set(cursor["seen_fingerprints"])) == 2
    with pytest.raises(PaginationDrift):
        await fetch(cfg, a, cursor)
    await run_plan(db, cfg, pid, resume=True, max_articles=0, **offline(cfg, handler))
    assert calls == ["1", "2", "3"]
    assert tuple(db.db.execute("SELECT status,next_page_no FROM windows").fetchone()) == ("needs_review", 2)
    assert db.db.execute("SELECT count(*) FROM query_hits").fetchone()[0] == 2


@pytest.mark.parametrize("name,expected", [
    ("央视网", SITE), ("央视新闻客户端", "cctv_news_app"), ("央视新闻", "cctv_news_app"),
    ("总台央视新闻", "cctv_news_app"), ("中央广播电视总台", "cctv_news_app"),
    ("中国青年报", "external_repost"), ("新华社", "external_repost"), ("人民日报", "external_repost"),
])
def test_source(name, expected):
    assert classify_cctv_provenance("央视网", "来源：" + name) == expected
    assert classify_cctv_provenance(name, None) == expected
    assert classify_cctv_provenance(None, "来源不明") == "unknown_source"


def parse(cfg, text=TEXT, url=URL, record=RECORD):
    return CctvWebAdapter(config=cfg).parse_article_html(text, url, record=record)


def test_archive_inline_cookie(cfg, tmp_path):
    script = fixture("inline_cookie")
    body = TEXT.replace("</head>", script + "</head>").encode()
    assert b"synthetic" in body and len(body) <= 10240
    archive = HtmlArchive(tmp_path)
    saved = archive.read_bytes(archive.write_bytes(body))
    assert saved == body
    parsed = parse(cfg, saved.decode())
    assert parsed.quality_status == "accepted" and parsed.paragraphs == parse(cfg).paragraphs


def test_archive_contentdate(cfg, tmp_path):
    body = fixture("2026_contentdate").encode()
    assert b"synthetic" in body and len(body) <= 10240
    archive = HtmlArchive(tmp_path)
    saved = archive.read_bytes(archive.write_bytes(body))
    assert saved == body
    parsed = parse(cfg, saved.decode())
    assert parsed.quality_status == "accepted" and parsed.template_id == "cctv_web_modern"
    assert parsed.paragraphs == [
        "央视网消息：社区新增12处骑手驿站。骑手小李说：“送完午高峰的订单，我能在这里喝口热水，歇歇脚。”",
        "驿站的开放时间由社区工作人员和骑手协商确定。每天晚上，志愿者会检查饮水设备，补充常用物品。",
    ]
    assert "噪声" not in parsed.body_text and "责任编辑" not in parsed.body_text


@pytest.mark.parametrize("wrapper", [
    "<script>/*\n{}\n*/</script>", "<script>// {}</script>",
    '<script type="text/plain">{}</script>', '<script src="other.js">{}</script>',
    '<script hidden>{}</script>', '<script class="related">{}</script>',
    "<template><script>{}</script></template>", "<aside><script>{}</script></aside>",
    "<script>const other = ` ;{} `;</script>",
])
def test_inactive_contentdate(cfg, wrapper):
    text = fixture("2026_contentdate")
    start = text.index('<script type="text/javascript">')
    end = text.index("</script>", start)
    assignment = text[text.index("var contentdate"):end].strip()
    body = text[:start] + wrapper.format(assignment) + text[end + 9:]
    assert parse(cfg, body).quality_status == "needs_review"


def test_contentdate_double_quotes(cfg):
    text = fixture("2026_contentdate").replace("= '", '= "').replace("';", '"')
    text = text.replace("小李", r"小\u674e\x41\'\"\\")
    assert """小李A'"\\说""" in parse(cfg, text).body_text


def test_contentdate_preserves_existing_body(cfg):
    text = TEXT.replace("</body>", "<script>var contentdate = '<p>其他正文</p>';</script></body>")
    assert parse(cfg, text).paragraphs == parse(cfg).paragraphs


@pytest.mark.parametrize("replacement", ["var unrelated", "// var contentdate"])
def test_empty_content_area_without_assignment(cfg, replacement):
    parsed = parse(cfg, fixture("2026_contentdate").replace("var contentdate", replacement))
    assert parsed.quality_status == "needs_review"
    assert {"video_only", "empty"} <= set(parsed.quality_warnings)


def test_article(cfg):
    parsed = parse(cfg)
    assert parsed.quality_status == "accepted" and parsed.parser_version.endswith("+cctv_web")
    assert parsed.source_raw == "中国青年报" and parsed.title == RECORD.title_raw
    assert parsed.published_at_raw == "2026年12月15日 15:15"
    assert parsed.paragraphs == [p.split("</p>")[0] for p in TEXT.split("<p>")[1:3]]
    assert parse(cfg, record=replace(RECORD, summary_raw="".join(parsed.paragraphs))).quality_status == "needs_review"
    assert "summary_only" in parse(cfg, record=replace(RECORD, summary_raw=parsed.body_text)).quality_warnings


def test_header_paragraph_publication_date(cfg):
    stamp = '<time itemprop="datePublished" datetime="2026-12-14">昨天</time>'
    parsed = parse(cfg, TEXT.replace("<h1>", f"<header><p>{stamp}</p></header><h1>"))
    assert parsed.quality_status == "needs_review" and "date_mismatch" in parsed.quality_warnings
    assert parse(cfg, TEXT.replace("<p>", "<p>" + stamp, 1)).quality_status == "accepted"


def test_prose_and_nested_editor(cfg):
    text = TEXT.replace("责任编辑：甲", "记者在现场拍摄。</p><p><strong>责任编辑：</strong>甲")
    parsed = parse(cfg, text)
    assert parsed.quality_status == "accepted"
    assert parsed.paragraphs == [*parse(cfg).paragraphs, "记者在现场拍摄。"]


@pytest.mark.parametrize("prefix", ["简讯", "快讯", "短讯", "本报讯", "新华社北京电"])
def test_short_brief(cfg, prefix):
    body = f"<p>{prefix} 今日新增12处骑手驿站，提供饮水和充电服务。</p>"
    parsed = parse(cfg, fixture("article_video_empty").replace('<div id="text_area"></div>', body))
    assert parsed.quality_status == "accepted" and "non_text_page" not in parsed.quality_warnings


def test_player_and_credits_are_not_prose(cfg):
    for noise in ("<video>" + "播放器提示" * 20 + "</video>", "<p>摄影记者：" + "张某 " * 50 + "</p>"):
        text = fixture("article_video_empty").replace('<div id="text_area"></div>', noise)
        assert parse(cfg, text).quality_status == "needs_review"


@pytest.mark.parametrize("query,accepted", [("slug=b", False), ("id=1&id=2", False),
                                           ("slug=a&utm_source=x&timestamp=3", True)])
def test_url_identity(cfg, query, accepted):
    base = "https://news.cctv.com/story?"
    record = replace(RECORD, original_url=base + "slug=a", provider_id="cctv_web:story")
    text = TEXT.replace('<meta name="contentid" content="ARTIabc261215">', "")
    parsed = parse(cfg, text, base + query, record)
    assert parsed.quality_status == ("accepted" if accepted else "needs_review")
    assert ("article_id_mismatch" in parsed.quality_warnings) != accepted


def test_conflicting_ids_on_original_url(cfg):
    parsed = parse(cfg, record=replace(RECORD, original_url=URL + "?id=1&id=2"))
    assert parsed.quality_status == "needs_review" and "article_id_mismatch" in parsed.quality_warnings


def test_inert_template(cfg):
    block = ('<template><h1>假标题</h1><div class="info">来源：假 | 2021-01-01</div>'
             '<div id="content_area"><p>假正文</p></div></template>')
    parsed = parse(cfg, TEXT.replace("<body>", "<body>" + block).replace("</body>", block + "</body>"))
    assert parsed.quality_status == "accepted" and parsed.source_raw == "中国青年报"
    assert parsed.paragraphs == parse(cfg).paragraphs


def test_unrecognized_redirect_with_query_id(cfg):
    parsed = parse(cfg, url="https://news.cctv.com/other?contentid=ARTIabc261215")
    assert parsed.quality_status == "needs_review" and "article_id_mismatch" in parsed.quality_warnings


@pytest.mark.parametrize("noise", ["<aside>", "<nav>", "<footer>", '<div class="sidebar">', '<div hidden>',
                                   '<div class="video_list">', '<div class="recommend">', '<div aria-hidden="true">',
                                   '<div style="display:none">', '<div class="hidden">'])
def test_header_scope(cfg, noise):
    bad = '<div class="info1">来源：假 | 2021-01-01</div><video></video>'
    block = noise + bad + "</" + noise[1:].split(">")[0].split()[0] + ">"
    text = TEXT.replace("<body>", "<body>" + block + '<meta name="contentid" content="0">')
    text = text.replace('class="info"', 'class="inside info1"')
    parsed = parse(cfg, text.replace("<p>", '<p><span class="info">2022-01-01</span>', 1))
    assert parsed.quality_status == "accepted" and parsed.source_raw == "中国青年报"


@pytest.mark.parametrize("text,url,record,reason", [
    (TEXT, URL.replace("news.cctv.com", "evil.com"), RECORD, "external_host_redirect"),
    (TEXT, URL.replace("abc", "def"), RECORD, "article_id_mismatch"),
    (TEXT, URL.replace("ARTIabc261215", "other"), RECORD, "article_id_mismatch"),
    (TEXT.replace("ARTIabc261215", "0"), URL, RECORD, "article_id_mismatch"),
    (TEXT, URL, replace(RECORD, provider_id=0), "article_id_mismatch"),
    (TEXT.replace("12处", "13处"), URL, RECORD, "title_mismatch"),
    (TEXT.replace("2026年12月15日", ""), URL, RECORD, "missing_publish_date"),
    (TEXT, URL, replace(RECORD, date_raw="2026-12-14"), "date_mismatch"),
    (TEXT.replace("</head>", '<meta name="publishdate" content="2026-12-15">'
                  '<meta name="pubtime" content="2026-12-14"></head>'), URL, RECORD, "date_mismatch"),
    (TEXT.replace("<h1>", '<div class="info">2026-12-14</div><h1>'), URL, RECORD, "date_mismatch"),
    (TEXT.replace("15:15", "15:15 2026-12-14"), URL, RECORD, "date_mismatch"),
    (TEXT.replace("<h1>", '<header><time itemprop="datePublished" datetime="2026-12-14"></time></header><h1>'),
     URL, RECORD, "date_mismatch"),
])
def test_identity(cfg, text, url, record, reason):
    parsed = parse(cfg, text, url, record)
    assert parsed.quality_status == "needs_review" and reason in parsed.quality_warnings


@pytest.mark.parametrize("part", ["VIDE12", "PHOA12", "TOPC12", "special/story", "zt/story",
                                  "tv.cctv.com", "photo.cctv.com", "live.cctv.com", "audio.cctv.com"])
def test_nontext_urls(cfg, part):
    url = URL.replace("news.cctv.com", part) if "." in part else URL.replace("ARTIabc261215", part)
    parsed = parse(cfg, url=url)
    assert parsed.quality_status == "needs_review"
    assert {"video_only", "image_only", "non_text_page"}.intersection(parsed.quality_warnings)


@pytest.mark.parametrize("body", ["", "<video></video>", "<iframe></iframe><p>来看现场。</p>",
                                  "<p>本期节目主要内容：" + "节目介绍" * 25 + "</p>",
                                  "<p>本期节目主要内容" + "节目介绍" * 25 + "</p>",
                                  "<iframe></iframe><p>视频简介</p><p>" + "节目介绍" * 25 + "</p>",
                                  "<video></video><p>视频介绍</p><p>" + "节目介绍" * 25 + "</p>",
                                  "<iframe></iframe><p>" + "节目介绍" * 25 + "一起去看看。</p>",
                                  "<p>央视网消息：" + "节目介绍" * 25 + "一起去看看。</p>"])
def test_video(cfg, body):
    for text in (fixture("article_video_empty").replace('<div id="text_area"></div>', body),
                 fixture("article_video_intro")):
        parsed = parse(cfg, text)
        assert parsed.quality_status == "needs_review" and "video_only" in parsed.quality_warnings


@pytest.mark.parametrize("intro", ["央视网消息： 本期节目主要内容" + "节目介绍" * 25,
                                   "节目介绍" * 25 + "一起去看看！"])
def test_playerless_intro(cfg, intro):
    text = fixture("article_video_empty").replace('<div id="text_area"></div>', f"<p>{intro}</p>")
    parsed = parse(cfg, text)
    assert parsed.quality_status == "needs_review" and "video_only" in parsed.quality_warnings


@pytest.mark.parametrize("tag", ['p class="Caption"', 'p class="caption"', "figcaption"])
def test_photo(cfg, tag):
    photo = f'<img src="x"><{tag}>' + "驿站照片" * 25 + f'</{tag.split()[0]}><p>记者 张某 摄</p>'
    parsed = parse(cfg, fixture("article_video_empty").replace('<div id="text_area"></div>', photo))
    assert parsed.quality_status == "needs_review" and "image_only" in parsed.quality_warnings
    mixed = parse(cfg, TEXT.replace("<p>", photo + "<p>", 1))
    assert mixed.quality_status == "accepted" and mixed.paragraphs == parse(cfg).paragraphs


async def test_dedup(cfg, db):
    downloads = []
    rows = "".join(f'<li><a href="{URL.replace("abc", key)}">{RECORD.title_raw}</a>发布时间：2026-12-15</li>'
                   for key in ("abc", "def"))

    def handler(req):
        if req.url.host == "search.cctv.com":
            return httpx.Response(200, text=f'共2条<ul class="outer">{rows}</ul>')
        downloads.append(str(req.url))
        return httpx.Response(200, text=TEXT.replace("abc", "def") if "def" in req.url.path else TEXT)

    pid = db.create_plan("dedup", cfg, [WINDOW, replace(WINDOW, keyword="外卖员")])
    await run_plan(db, cfg, pid, **offline(cfg, handler))
    assert len(downloads) == len(set(downloads)) == 2
    assert db.db.execute("SELECT count(*) FROM query_hits").fetchone()[0] == 4
    assert tuple(db.db.execute("SELECT count(*),count(DISTINCT body_hash) FROM articles "
                               "WHERE quality_status='accepted'").fetchone()) == (2, 1)
