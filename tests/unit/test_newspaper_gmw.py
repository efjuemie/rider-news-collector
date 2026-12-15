import json
from dataclasses import replace
from datetime import date
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, call
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from typer.testing import CliRunner

from newscollector import cli
from newscollector.archive import HtmlArchive
from newscollector.index.base import IndexRecordInput, PaginationDrift
from newscollector.index.newspapers import get_adapter, gmw
from newscollector.index.newspapers.gmw import GmwAdapter, parse_jsonp
from newscollector.index.planner import Window

SOURCE = "gmw_gmrb"
WORD = "外卖骑手"
WINDOW = Window(WORD, date(2020, 12, 9), date(2026, 12, 14), source_id=SOURCE)


def fixture(name):
    raw = (Path(__file__).parents[1] / "fixtures/newspapers" / ("gmw_" + name)).read_bytes()
    assert len(raw) <= 15360 and b"synthetic" in raw
    return raw.decode("utf-8")


def search(name):
    return fixture(f"search_{name}.jsonp")


async def pages(keyword, number):
    assert keyword == WORD
    return search(f"p{number}")


async def test_cursor_roundtrip(repo, cfg):
    adapter = get_adapter(SOURCE, page_fetcher=pages)
    caps = adapter.capabilities()
    assert caps.source_id == SOURCE and caps.page_size == 10 and caps.requires_browser
    assert caps.default_sort == "date_desc" and caps.pagination_type == "page"
    assert not (caps.supports_date_filter or caps.supports_sort or caps.supports_direct_fulltext)
    window = replace(WINDOW, end_exclusive=date(2026, 12, 13))
    pid = repo.create_plan("gmw", cfg, [window])
    first = await adapter.fetch_page(WORD, window)
    assert first.reported_hits is None and not first.is_last
    assert [r.provider_id for r in first.records] == ["gmrb:202612/12/content_32788"]
    assert first.records[0].summary_raw == "检索片段：外卖骑手……"
    repo.commit_index_page(1, first)
    state = json.loads(repo.list_pending_windows(pid, SOURCE)[0]["pagination_state_json"])
    assert state == {"page_no": 2, "raw_page": 2, "raw_total": 4, "page_count": 2,
                     "raw_page_size": 2}
    fetcher = AsyncMock(side_effect=pages)
    last = await GmwAdapter(fetcher).fetch_page(WORD, window, state)
    fetcher.assert_awaited_once_with(WORD, 2)
    assert last.is_last and last.reported_hits is None and last.next_page_state is None
    assert [r.provider_id for r in last.records] == ["gmrb:2020-12/09/nw.D110000gmrb_20201209_1-01"]
    repo.commit_index_page(1, last)
    assert not repo.list_pending_windows(pid, SOURCE)


@pytest.mark.parametrize("total,formatted,expected", [(272, " 272 ", 28), (1272, " 1,272 ", 128)])
async def test_zero_page_count(total, formatted, expected):
    data = parse_jsonp(search("p1"))
    data["page"].update(totalCount=total, numPerPage=10)
    data["result"].update(total=formatted, count=formatted)
    data["result"]["list"] *= 5
    probe = await GmwAdapter(AsyncMock(return_value=data)).probe(WORD, WINDOW)
    assert probe.page_count == expected and probe.raw_total == total and not probe.is_last


@pytest.mark.parametrize("field", ["total", "count"])
async def test_conflicting_empty(field):
    data = parse_jsonp(search("empty"))
    data["result"][field] = "4"
    adapter = GmwAdapter(AsyncMock(return_value=data))
    for method in (adapter.probe, adapter.fetch_page):
        with pytest.raises(ValueError, match="Conflicting search totals"):
            await method(WORD, WINDOW)


async def test_nonzero_page_count():
    data = parse_jsonp(search("empty"))
    data["page"]["pageCount"] = 1
    assert (await GmwAdapter(AsyncMock(return_value=data)).probe(WORD, WINDOW)).empty_confirmed
    data = parse_jsonp(search("p1"))
    data["page"]["pageCount"] = 3
    with pytest.raises(ValueError, match="Unexpected page count"):
        await GmwAdapter(AsyncMock(return_value=data)).fetch_page(WORD, WINDOW)


@pytest.mark.parametrize("total,size", [(3, 2), (4, 1), (0, 2)])
async def test_resume_drift(repo, cfg, total, size):
    repo.create_plan("drift", cfg, [WINDOW])
    first = await GmwAdapter(pages).fetch_page(WORD, WINDOW)
    repo.commit_index_page(1, first)
    checkpoint = repo.db.execute("SELECT pagination_state_json FROM windows").fetchone()[0]
    state = json.loads(checkpoint)
    data = parse_jsonp(search("p2"))
    data["page"].update(totalCount=total, numPerPage=size)
    data["result"].update(total=str(total), count=str(total))
    data["result"]["list"] = data["result"]["list"][:min(total, 1)]
    adapter = GmwAdapter(AsyncMock(return_value=data))
    with pytest.raises(PaginationDrift, match="drifted during pagination"):
        with repo.pagination_guard(1):
            page = await adapter.fetch_page(WORD, WINDOW, state)
        repo.commit_index_page(1, page)
    row = repo.db.execute("SELECT * FROM windows").fetchone()
    assert row["status"] == "needs_review" and "drifted" in row["error_msg"]
    assert row["next_page_no"] == 2 and row["pagination_state_json"] == checkpoint
    assert state == first.next_page_state
    assert repo.db.execute("SELECT count(*) FROM index_pages").fetchone()[0] == 1


async def test_skip_and_bound():
    fetcher = AsyncMock(side_effect=pages)
    window = replace(WINDOW, end_exclusive=date(2020, 12, 10))
    page = await GmwAdapter(fetcher).fetch_page(WORD, window)
    assert fetcher.await_args_list == [call(WORD, 1), call(WORD, 2)]
    assert page.page_no == 1 and len(page.records) == 1 and page.is_last
    adapter = GmwAdapter(pages)
    adapter.max_scan_pages = 1
    partial = await adapter.fetch_page(WORD, window)
    assert not partial.empty_confirmed and not partial.is_last and partial.status == "scan_continue"
    assert partial.next_page_state["raw_page"] == 2
    assert await adapter.fetch_page(WORD, window, partial.next_page_state) == page


async def test_unordered_within_page():
    window = replace(WINDOW, start_date=date(2025, 1, 1), end_exclusive=date(2026, 1, 1))
    calls = []

    async def fetch(word, n):
        calls.append(n)
        days = {1: ["2024-12-31", "2025-01-10"], 4: ["2025-01-02", "2024-12-01"]}
        items = [dict(title="synthetic", pubtime=day, url=f"https://a.test/{n}/{i}")
                 for i, day in enumerate(days.get(n, ["2024-12-15", "2024-12-15"]))]
        return dict(page=dict(totalCount=8, pageCount=4, numPerPage=2, currentPage=n), result=dict(list=items))

    adapter = GmwAdapter(fetch)
    first = await adapter.fetch_page(WORD, window)
    assert [r.date_raw for r in first.records] == ["2025-01-10"]
    last = await adapter.fetch_page(WORD, window, first.next_page_state)
    assert calls == [1, 2, 3, 4] and last.is_last
    assert [r.date_raw for r in last.records] == ["2025-01-02"]


async def test_page_size_drift_with_same_total_and_count():
    async def fetch(word, n):
        size, ids = (3, [1, 2, 3]) if n == 1 else (4, [5, 6])
        items = [dict(title="synthetic", pubtime="2025-01-01", url=f"https://a.test/{i}") for i in ids]
        return dict(page=dict(totalCount=6, pageCount=2, numPerPage=size, currentPage=n), result=dict(list=items))

    adapter = GmwAdapter(fetch)
    first = await adapter.fetch_page(WORD, WINDOW)
    with pytest.raises(PaginationDrift) as error:
        await adapter.fetch_page(WORD, WINDOW, first.next_page_state)
    assert not hasattr(error.value, "pagination_state")
    assert first.next_page_state["raw_page_size"] == 3


async def test_first_matching_page_is_not_last():
    fetcher = AsyncMock(side_effect=pages)
    page = await GmwAdapter(fetcher).fetch_page(WORD, replace(WINDOW, start_date=date(2026, 12, 13)))
    fetcher.assert_awaited_once_with(WORD, 1)
    assert not page.is_last and not page.empty_confirmed and page.reported_hits is None
    assert [r.provider_id for r in page.records] == ["gmrb:202612/13/content_32789"]


@pytest.mark.parametrize("start,end", [(2018, 2019), (2022, 2023), (2027, 2028)])
async def test_empty_window(start, end):
    window = Window(WORD, date(start, 1, 1), date(end, 1, 1), source_id=SOURCE)
    page = await GmwAdapter(pages).fetch_page(WORD, window)
    assert page.is_last and page.empty_confirmed and not page.records and page.reported_hits == 0


async def test_empty_search():
    adapter = GmwAdapter(AsyncMock(return_value=search("empty")))
    for result in (await adapter.fetch_page(WORD, WINDOW), await adapter.probe(WORD, WINDOW)):
        assert result.is_last and result.empty_confirmed and result.reported_hits == 0


@pytest.mark.parametrize("raw", [search("blocked"), {"token": "wait"}, 'cb({"token":"wait"})'])
async def test_block(raw):
    adapter = GmwAdapter(AsyncMock(return_value=raw))
    for result in (await adapter.fetch_page(WORD, WINDOW), await adapter.probe(WORD, WINDOW)):
        assert result.status == "retry_wait" and not result.empty_confirmed and not result.is_last


@pytest.mark.parametrize("raw", ["cb({", "cb({});alert(1)", "cb([])", {}, None])
async def test_anomaly(raw):
    if raw is None:
        raw = parse_jsonp(search("p1"))
        raw["result"]["list"] = []
    adapter = GmwAdapter(AsyncMock(return_value=raw))
    for method in (adapter.probe, adapter.fetch_page):
        with pytest.raises(ValueError):
            await method(WORD, WINDOW)


@pytest.mark.parametrize("host,publisher,expected", [
    ("epaper.gmw.cn/gmrb/", None, "newspaper"),
    ("epaper.gmw.cn/gmrb/", "《光明日报》", "newspaper"),
    ("epaper.gmw.cn/gmrb/", "光明日报 光明网", "unknown"),
    ("epaper.gmw.cn/gmrb/", "中华读书报", "unknown"),
    ("epaper.gmw.cn/gmrb/", "文摘报", "unknown"),
    ("news.gmw.cn/story", "光明日报", "website"),
    ("epaper.gmw.cn/wzb/", "光明日报", "website"),
    ("fakegmw.cn/gmrb/", None, "unknown"),
])
def test_carrier(host, publisher, expected):
    record = IndexRecordInput("id", "标题", publisher_raw=publisher, detail_url="https://" + host)
    assert GmwAdapter().validate_carrier(record) == expected


async def test_carrier_roundtrip(repo, cfg, tmp_path):
    repo.create_plan("gmw", cfg, [WINDOW])
    page = await GmwAdapter(pages).fetch_page(WORD, WINDOW)
    page.records[1] = replace(page.records[1], carrier="website")
    repo.commit_index_page(1, page)
    rows = repo.db.execute("SELECT * FROM index_records ORDER BY index_pk")
    paper, website = [IndexRecordInput(**{k: r[k] for k in r.keys() if k in IndexRecordInput.__dataclass_fields__})
                      for r in rows]
    text = fixture("article_2026_new.html")
    transport = httpx.MockTransport(lambda req: httpx.Response(200, content=text.encode()))
    adapter = GmwAdapter(transport=transport, archive=HtmlArchive(tmp_path))
    assert adapter.validate_carrier(website) == website.carrier == "website"
    assert adapter.validate_carrier(paper) == paper.carrier == "newspaper"
    with pytest.raises(ValueError):
        await adapter.resolve_detail(website)
    detail = await adapter.resolve_detail(paper)
    assert detail.raw_bytes == text.encode() and detail.parse_result.title == paper.title_raw
    assert "检索片段" not in detail.parse_result.body_text


@pytest.mark.parametrize("layout", ["new", "direct", "old"])
@pytest.mark.parametrize("multi_class", [False, True])
def test_article(layout, multi_class):
    old = layout == "old"
    url = parse_jsonp(search("p2" if old else "p1"))["result"]["list"][0]["url"]
    text = fixture("article_2020_old.html" if old else "article_2026_new.html")
    if layout == "direct":
        text = text.replace("<h1></h1><p>法治活水润陇原</p>", "<h1>法治活水润陇原</h1>")
        text = text.replace("<h3></h3><p>一线走访</p>", "<h3></h3>")
    if multi_class:
        for cls in ("m-article-content", "m-article-author", "m-article-version", "m-article-text",
                    "m-article-main", "m-article-tool", "text_c", "lai"):
            text = text.replace(f'class="{cls}"', f'class="extra {cls} clearfix"')
        noise = "".join(f'<div class="{cls} clearfix">工具导航</div>' for cls in
                        ("m-article-tool", "m-article-prev", "m-article-next", "m-article-back", "nav"))
        text = text.replace("<!--enpcontent-->", noise)
        text = text.replace("<p>他说", '<p class="nav-story">他说')
    result = GmwAdapter().parse_article_html(text, url)
    assert result.source_id == SOURCE and result.source_raw == "光明日报"
    assert result.quality_status == "accepted" and result.carrier == "newspaper"
    assert (result.intro_title, result.title, result.subtitle) == (
        ("引题", "领航定向 破浪前行", "——副标题") if old else
        (None if layout == "direct" else "一线走访", "法治活水润陇原", "——甘肃法院以高质量司法服务高质量发展"))
    assert (result.author_raw, result.published_at_raw, result.edition) == (
        ("韩洁 刘红霞", "2020-12-09", "01版") if old else ("本报记者 张惠惠", "2026-12-13", "07版"))
    assert result.paragraphs == [
        "他说：“听见‘慢点儿’，我就停了下来。”",
        "傍晚６点，外卖骑手走进Ａ区（１号门），把头盔放在桌上。",
        "他问：“今天还开门吗？”",
        "站长把热水递过去，指了指墙上的值班表，笑着说：“一直等到最后一班。”",
    ]
    assert result.body_text == "\n".join(result.paragraphs)
    missing = text.replace("articleContent" if old else "m-article-main", "changed")
    result = GmwAdapter().parse_article_html(missing, url)
    assert result.quality_status == "needs_review" and not result.body_text
    assert "template_miss" in result.quality_warnings


@pytest.mark.parametrize("blocked", [True, False])
def test_probe_cli(monkeypatch, blocked):
    fetcher = AsyncMock(return_value=search("blocked" if blocked else "p1"))
    monkeypatch.setattr(cli, "get_adapter", lambda source, **kw: get_adapter(source, page_fetcher=fetcher, **kw))
    result = CliRunner().invoke(cli.app, ["probe", "--source", SOURCE, "--keyword", WORD,
                                          "--start", "2020-01-01", "--end", "2020-12-31"])
    fetcher.assert_awaited_once_with(WORD, 1)
    assert result.exit_code == int(blocked) and WORD not in result.output
    report = json.loads(result.output)
    assert report["status"] == ("retry_wait" if blocked else "succeeded")
    if not blocked:
        assert report["reported_hits"] == report["raw_total"] == 4
        assert report["raw_page"] == 1 and report["page_count"] == 2 and report["record_count"] == 2


async def test_browser(monkeypatch, tmp_path):
    pw = MagicMock()
    chrome, context, page = AsyncMock(), AsyncMock(), AsyncMock()
    pw.chromium.launch = AsyncMock(side_effect=[gmw.PlaywrightError("missing chrome"), chrome])
    chrome.new_context.return_value = context
    context.new_page.return_value = page
    manager = MagicMock()
    manager.__aenter__.return_value = pw
    monkeypatch.setattr(gmw, "async_playwright", lambda: manager)
    page.on, page.remove_listener = MagicMock(), MagicMock()

    def emit(path, value):
        response = MagicMock(url="https://zhonghua.gmw.cn/service/" + path, ok=True)
        response.body = AsyncMock(return_value=value.encode())
        page.on.call_args.args[1](response)

    def goto(url, **kw):
        params = parse_qs(urlsplit(url).query)
        assert params["c"] == ["g"] and params["cp"] == ["1"] and params["q"] == [WORD]
        emit("getToken.do", 'cb({"token":"ok"})')
        emit("search.do?cp=2&q=" + WORD, search("p2"))
        emit("search.do?cp=1&q=" + WORD, search("p1"))

    page.goto.side_effect = goto
    page.evaluate.side_effect = lambda js, args: emit("search.do?cp=2&q=" + WORD, search("p2"))
    async with GmwAdapter(archive=HtmlArchive(tmp_path)) as adapter:
        first = await adapter.fetch_page(WORD, WINDOW)
        assert (await adapter.fetch_page(WORD, WINDOW, first.next_page_state)).is_last
    assert {HtmlArchive(tmp_path).read_bytes(path) for path in tmp_path.rglob("*.gz")} == {
        search("p1").encode(), search("p2").encode()}
    assert pw.chromium.launch.await_args_list == [call(channel="chrome", headless=True), call(headless=True)]
    page.goto.assert_awaited_once()
    assert page.evaluate.await_args.args[1] == [WORD, 2]
    for resource in (page, context, chrome):
        resource.close.assert_awaited_once()
    manager.__aexit__.assert_awaited_once()


async def test_cdp_token_wait(monkeypatch):
    manager = MagicMock()
    browser, context, page = AsyncMock(), AsyncMock(), AsyncMock()
    browser.contexts = [context]
    context.new_page.return_value = page
    connect = AsyncMock(return_value=browser)
    manager.__aenter__.return_value.chromium.connect_over_cdp = connect
    monkeypatch.setattr(gmw, "async_playwright", lambda: manager)
    page.on, page.remove_listener = MagicMock(), MagicMock()

    def goto(url, **kw):
        token = MagicMock(url="https://zhonghua.gmw.cn/service/getToken.do", ok=True)
        token.body = AsyncMock(return_value=b'cb({"token":"wait"})')
        page.on.call_args.args[1](token)

    page.goto.side_effect = goto
    adapter = GmwAdapter(cdp_url="http://localhost:9222")
    result = await adapter.probe(WORD, WINDOW)
    assert result.status == "retry_wait" and not result.empty_confirmed
    connect.assert_awaited_once_with("http://localhost:9222")
    page.close.assert_awaited_once()
    browser.close.assert_not_awaited()
    context.close.assert_not_awaited()
    assert adapter.archive is None and adapter.page is None and adapter.stack is None
