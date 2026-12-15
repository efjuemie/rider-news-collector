import hashlib
import json
from dataclasses import replace
from datetime import date
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from typer.testing import CliRunner

from newscollector import cli
from newscollector.archive import HtmlArchive
from newscollector.index.base import IndexRecordInput, PaginationDrift
from newscollector.index.newspapers import get_adapter, people_daily
from newscollector.index.planner import Window
from newscollector.index.ringdata_cdp import AuthRequiredError

SOURCE = "people_daily"
WORD = "外卖骑手"
WINDOW = Window(WORD, date(2026, 12, 1), date(2027, 1, 1), source_id=SOURCE)
SEARCH = "https://data.people.com.cn/rmrb/s"
RECORD = IndexRecordInput("id", "题", detail_url=SEARCH[:-1] + "pd.html")


def sample(name):
    data = (Path(__file__).parents[1] / "fixtures/newspapers" / f"people_{name}.html").read_bytes()
    assert len(data) <= 10240 and b"synthetic" in data
    if name == "detail_2026":
        return b'<meta name="article-id" content="9538a9051da4422e854f520fd5e08d4c">' + data
    if name == "detail_2020":
        return b'<meta name="article-id" content="id">' + data
    return data


def offline(tmp_path, handler, **kwargs):
    return get_adapter(SOURCE, transport=httpx.MockTransport(handler), archive=HtmlArchive(tmp_path), **kwargs)


async def test_browser_headers_on_search_and_detail(tmp_path):
    def serve(request):
        agent = request.headers["user-agent"]
        assert agent.startswith("Mozilla/5.0 ") and "Chrome/" in agent and "python-httpx" not in agent
        assert request.headers["accept-language"] == "zh-CN,zh;q=0.9"
        name = "search_empty" if request.url.path == "/rmrb/s" else "detail_2026"
        return httpx.Response(200, content=sample(name))

    adapter = offline(tmp_path, serve)
    await adapter.probe(WORD, WINDOW)
    await adapter.resolve_detail(RECORD)


async def test_query_and_probe(tmp_path):
    def search(request):
        assert request.method == "GET" and str(request.url).split("?")[0] == SEARCH
        params = dict(request.url.params)
        qs = json.loads(params.pop("qs"))
        assert params == dict(type="1", tr="A", pageNo="1", pageSize="50")
        common = dict(vlr="AND", qtp="DEF")
        assert qs == dict(cds=[
            dict(fld="dataTime.start", cdr="AND", hlt=False, val="2026-12-01", **common),
            dict(fld="dataTime.end", cdr="AND", hlt=False, val="2026-12-31", **common),
            dict(cdr="AND", cds=[
                dict(fld=field, cdr="OR", hlt=highlight, val=WORD, **common)
                for field, highlight in [("title", True), ("subTitle", False), ("introTitle", False),
                                         ("authors", True), ("contentText", True)]])],
            obs=[dict(fld="dataTime", drt="DESC")])
        return httpx.Response(200, content=sample("search_p1"))

    adapter = offline(tmp_path, search)
    caps = adapter.capabilities()
    assert caps.source_id == SOURCE and caps.supports_date_filter and caps.supports_sort
    assert (caps.default_sort, caps.pagination_type, caps.page_size) == ("date_desc", "page", 50)
    assert caps.direct_fulltext and caps.supports_direct_fulltext and not caps.requires_browser
    result = await adapter.probe(WORD, WINDOW)
    assert (result.reported_hits, result.record_count, result.plan_action) == (3, 2, "collect")
    assert not list(tmp_path.rglob("*.gz"))


async def test_roundtrip(repo, cfg, tmp_path):
    def serve(request):
        if request.url.path == "/rmrb/s":
            name = "search_p" + request.url.params["pageNo"]
        else:
            assert request.headers["referer"] == SEARCH and request.url.path == "/rmrb/pd.html"
            name = "detail_2026"
        return httpx.Response(200, content=sample(name))

    repo.create_plan("people", cfg, [WINDOW])
    adapter = offline(tmp_path, serve)
    first = await adapter.fetch_page(WORD, WINDOW)
    paper, other = first.records
    assert paper.provider_id == "rmrb:20261213/7/9538a9051da4422e854f520fd5e08d4c"
    assert paper.detail_url == SEARCH[:-1] + "pd.html?qs=test&tr=A&pageNo=1&pageSize=2&position=0"
    assert (paper.date_raw, paper.edition_raw, paper.publisher_raw) == ("2026-12-13", "07版", "人民日报")
    assert paper.title_raw == "路上的外卖骑手（人文茶座）" and paper.original_url is None
    assert paper.summary_raw == "仅供检索的片段，不可入文。" and other.summary_raw == "小记"
    assert other.provider_id == "rmrb:hash:" + hashlib.sha256("2026-12-12|01版|街角".encode()).hexdigest()[:16]
    first.records[1] = replace(other, carrier="website")
    repo.commit_index_page(1, first)
    state = json.loads(repo.db.execute("SELECT pagination_state_json FROM windows").fetchone()[0])
    assert state == dict(page_no=2, raw_total=3, page_count=2, page_size=2)
    second = await offline(tmp_path, serve).fetch_page(WORD, WINDOW, state)
    assert second.is_last and second.next_page_state is None and second.records[0].date_raw == "2026-12-01"
    repo.commit_index_page(1, second)
    rows = repo.db.execute("SELECT * FROM index_records ORDER BY index_pk LIMIT 2")
    paper, web = [IndexRecordInput(**{k: r[k] for k in r.keys() if k in IndexRecordInput.__dataclass_fields__})
                  for r in rows]
    assert adapter.validate_carrier(web) == web.carrier == "website"
    assert adapter.validate_carrier(paper) == paper.carrier == "newspaper"
    with pytest.raises(ValueError):
        await adapter.resolve_detail(web)
    detail = await adapter.resolve_detail(paper)
    assert detail.original_url is None and detail.raw_bytes == sample("detail_2026")
    assert len(list(tmp_path.rglob("*.gz"))) == 3
    parsed = detail.parse_result
    assert parsed.quality_status == "accepted" and parsed.title == paper.title_raw
    assert all(tag not in parsed.body_html for tag in ("<font", "highlight", "<em", "<b>", "noise"))
    repo.commit_direct_detail(1, detail.raw_bytes, detail.content_encoding, detail.status_code,
                              detail.final_url, detail.detail_url, parsed, adapter.archive)
    assert tuple(repo.db.execute("SELECT original_url,detail_status,source_id,carrier FROM index_records "
                                 "WHERE index_pk=1").fetchone()) == (None, "succeeded", SOURCE, "newspaper")
    row = repo.db.execute("SELECT * FROM articles").fetchone()
    assert (row["source_id"], row["carrier"], row["template_id"]) == (SOURCE, "newspaper", SOURCE)
    assert (row["intro_title"], row["subtitle"], row["author_raw"]) == ("冬日走访", "街巷里的故事", "耿  磊")
    assert (row["published_at_raw"], row["edition"], row["section"], row["source_raw"]) == (
        "2026-12-13", "07版", "人文", "人民日报")
    assert row["content_raw"].splitlines() == [
        "她说：“他嘱咐我，‘慢些，别急！’我记住了。”", "路口的外卖骑手停下车，等绿灯亮起。",
        "车筐里放着ＡＢＣ，还有１２３。", "天色渐暗，沿街的小店陆续亮起了灯，几位熟悉的店主朝她挥手道别。"]


def test_detail_alternate_titles_and_single_digit_date():
    text = sample("detail_2026").decode().replace("intro_title", "pretitle").replace("subtitle", "sub_title")
    parsed = get_adapter(SOURCE).parse_article_html(text.replace("12月13日", "2月3日"), RECORD.detail_url)
    assert (parsed.intro_title, parsed.subtitle) == ("冬日走访", "街巷里的故事")
    assert parsed.published_at_raw == "2026-02-03"


async def test_wrong_detail_path(tmp_path):
    adapter = offline(tmp_path, lambda req: pytest.fail("Unexpected request to non-detail page"))
    with pytest.raises(ValueError):
        await adapter.resolve_detail(replace(RECORD, detail_url=SEARCH))


async def test_empty_and_drift(tmp_path):
    raw = sample("search_empty")
    adapter = offline(tmp_path, lambda request: httpx.Response(200, content=raw))
    empty = await adapter.fetch_page(WORD, WINDOW)
    assert empty.records == [] and empty.empty_confirmed and empty.is_last and empty.reported_hits == 0
    for raw in (raw.replace(b"= 0", b"= 1"), sample("search_p1").replace(b"Size = 2", b"Size = 3")):
        with pytest.raises(PaginationDrift):
            await adapter.fetch_page(WORD, WINDOW)
    raw = sample("search_p2")
    for change in (dict(raw_total=4), dict(page_count=3), dict(page_size=3)):
        with pytest.raises(PaginationDrift):
            await adapter.fetch_page(WORD, WINDOW, dict(page_no=2, **change))


@pytest.mark.parametrize("code,body", [
    (200, "<script>noaccess();</script>"), (200, "<div>您尚未登录，请先登录</div>"),
    (200, '<script>window.location.replace("/member/login")</script>'),
    (200, '<script>location.assign(appPath + "/member/login")</script>'),
    (403, sample("detail_noaccess")),
    (200, sample("detail_noaccess")), (200, "<title>未登录</title>"),
    (200, '<body onload="noaccess()">'), (200, '<script>location.href = appPath+"/member/login?a"</script>'),
    (200, '<form action="/member/login"></form>'), (401, ""), (302, "")])
async def test_auth(tmp_path, code, body):
    headers = {"Location": "/member/login"} if code == 302 else {}
    adapter = offline(tmp_path, lambda req: httpx.Response(code, content=body, headers=headers))
    assert (await adapter.probe(WORD, WINDOW)).status == "waiting_auth"
    with pytest.raises(AuthRequiredError):
        await adapter.fetch_page(WORD, WINDOW)
    with pytest.raises(AuthRequiredError) as exc:
        await adapter.resolve_detail(RECORD)
    assert exc.value.status == "waiting_auth"
    assert not list(tmp_path.rglob("*.gz"))


@pytest.mark.parametrize("code,raw,error", [
    (401, b"unauthorized", AuthRequiredError),
    (200, sample("detail_noaccess"), AuthRequiredError),
    (403, sample("detail_noaccess"), AuthRequiredError),
    (403, b"forbidden", httpx.HTTPStatusError),
    (200, b"\xffinvalid", UnicodeDecodeError),
    (503, b"\xffunavailable", httpx.HTTPStatusError),
])
async def test_archive_only_non_auth_errors(tmp_path, code, raw, error):
    adapter = offline(tmp_path, lambda req: httpx.Response(code, content=raw))
    if error is AuthRequiredError:
        assert (await adapter.probe(WORD, WINDOW)).status == "waiting_auth"
    else:
        with pytest.raises(error):
            await adapter.probe(WORD, WINDOW)
    assert not list(tmp_path.rglob("*.gz"))
    with pytest.raises(error):
        await adapter.fetch_page(WORD, WINDOW)
    if error is AuthRequiredError:
        with pytest.raises(error):
            await adapter.resolve_detail(RECORD)
        assert not list(tmp_path.rglob("*.gz"))
        return
    path, = tmp_path.rglob("*.gz")
    assert adapter.archive.read_bytes(path) == raw
    detail_adapter = offline(tmp_path / "detail", lambda req: httpx.Response(code, content=raw))
    with pytest.raises(error):
        await detail_adapter.resolve_detail(RECORD)
    path, = (tmp_path / "detail").rglob("*.gz")
    assert detail_adapter.archive.read_bytes(path) == raw


@pytest.mark.parametrize("publisher", ["人民日报海外版", "人民网", "海外版"])
async def test_publisher_evidence(tmp_path, publisher):
    search = sample("search_p1").decode().replace("2026年12月13日", publisher + " 2026年12月13日")
    search = search.replace('<div class="sreach_li">', f'<div class="sreach_li"><span>{publisher}</span>')
    detail = sample("detail_2026").decode().replace("【人民日报", f"【{publisher} ")
    if publisher == "人民网":
        detail = detail.replace("【人民网 ", "【<strong>人民网</strong>")
    if publisher == "海外版":
        detail = detail.replace("海外版 <span>2026年12月13日</span> 第<span>7</span>版 <span>人文</span>",
                                "海外版2026年12月13日 第7版 人文")
    adapter = offline(tmp_path, lambda req: httpx.Response(
        200, text=search if req.url.path == "/rmrb/s" else detail))
    page = await adapter.fetch_page(WORD, WINDOW)
    for record in page.records:
        assert (record.publisher_raw, record.carrier) == (publisher, "website")
    direct = await adapter.resolve_detail(replace(RECORD, publisher_raw="人民日报", carrier="newspaper"))
    for parsed in (direct.parse_result, adapter.parse_article_html(detail, RECORD.detail_url)):
        assert (parsed.source_raw, parsed.carrier) == (publisher, "website")


async def test_publisher_excludes_headline_and_summary(tmp_path):
    search = sample("search_p1").decode().replace("路上的", "人民网报道").replace("仅供检索", "海外版")
    search = search.replace("/rmrb/pd.html?position=1", "/rmrbhwb/pd.html?position=1")
    adapter = offline(tmp_path, lambda req: httpx.Response(200, text=search))
    paper, other = (await adapter.fetch_page(WORD, WINDOW)).records
    assert (paper.publisher_raw, paper.carrier) == ("人民日报", "newspaper")
    assert (other.publisher_raw, other.carrier) == (None, "website")


async def test_historical_detail(tmp_path):
    raw = sample("detail_2020")
    adapter = offline(tmp_path, lambda req: httpx.Response(200, content=raw))
    detail = await adapter.resolve_detail(replace(RECORD, title_raw="一盏灯，照着回家的路",
                                                  date_raw="2020-02-09", edition_raw="06版"))
    assert detail.raw_bytes == raw and detail.original_url is None
    parsed = detail.parse_result
    assert (parsed.template_id, parsed.source_id, parsed.carrier) == (SOURCE, SOURCE, "newspaper")
    assert (parsed.intro_title, parsed.title, parsed.subtitle, parsed.author_raw) == (
        "城市里的守望", "一盏灯，照着回家的路", "记冬夜里的配送员", "林  川")
    assert (parsed.source_raw, parsed.published_at_raw, parsed.edition, parsed.section) == (
        "人民日报", "2020-02-09", "06版", "民生")
    assert parsed.quality_status == "accepted"
    assert parsed.paragraphs == [
        "小林说：“出门前，母亲总叮嘱我，‘路上慢些，别忘了吃饭！’”",
        "巷口的外卖骑手停下车，看了看门牌（Ａ座１２号）。",
        "那盏暖黄的灯，还亮着。",
        "他把餐盒放在门口，退后几步，听到屋里传来一声“谢谢！”。",
    ]
    assert parsed.body_text == "\n".join(parsed.paragraphs)
    assert "<font" not in parsed.body_html and "highlight" not in parsed.body_html


@pytest.mark.parametrize("path,publisher,expected", [
    ("paper.people.com.cn/rmrb/pc/", None, "newspaper"),
    ("data.people.com.cn/rmrb/pd.html", "人民日报海外版", "website"),
    ("paper.people.com.cn/rmrbhwb/", "人民日报", "website"),
    ("society.people.com.cn/a", "人民日报", "website"),
    ("politics.people.com.cn/a", None, "website"),
    ("data.people.com.cn/rmrb/", "人民网", "website"),
    ("other.example/rmrb/", "人民日报", "unknown")])
def test_carrier(path, publisher, expected):
    record = replace(RECORD, detail_url="https://" + path, publisher_raw=publisher)
    assert get_adapter(SOURCE).validate_carrier(record) == expected


def test_probe_cli(tmp_path, monkeypatch):
    adapter = offline(tmp_path, lambda req: httpx.Response(200, content=sample("search_p1")))
    monkeypatch.setattr(cli, "get_adapter", lambda source, **kwargs: adapter)
    result = CliRunner().invoke(cli.app, ["probe", "--source", SOURCE, "--keyword", WORD,
                                         "--start", "2026-12-01", "--end", "2026-12-31"])
    assert result.exit_code == 0
    report = json.loads(result.stdout)
    assert report["source_id"] == SOURCE and report["reported_hits"] == 3


async def test_cookie_sync(tmp_path, monkeypatch):
    browser = MagicMock()
    context = browser.contexts[0]
    context.cookies = AsyncMock(return_value=[dict(name="sid", value="synthetic",
                                                   domain=".people.com.cn", path="/rmrb", secure=True)])
    manager = MagicMock()
    connect = AsyncMock(return_value=browser)
    manager.__aenter__.return_value.chromium.connect_over_cdp = connect
    monkeypatch.setattr(people_daily, "async_playwright", lambda: manager)

    responses = [200, 200, 401, 200, 401, 401]

    def serve(request):
        assert request.headers["cookie"] == "sid=synthetic"
        return httpx.Response(responses.pop(0), content=sample("search_empty"))

    adapter = offline(tmp_path, serve, cdp_url="http://localhost:9222")
    async with adapter:
        assert (await adapter.probe(WORD, WINDOW)).empty_confirmed
        client = adapter.client
        cookie, = client.cookies.jar
        assert (cookie.domain, cookie.path, cookie.secure) == (".people.com.cn", "/rmrb", True)
        assert (await adapter.probe(WORD, WINDOW)).empty_confirmed
        assert client is adapter.client
        connect.assert_awaited_once_with("http://localhost:9222")
        assert (await adapter.probe(WORD, WINDOW)).empty_confirmed
        assert connect.await_count == 2
        assert (await adapter.probe(WORD, WINDOW)).status == "waiting_auth"
        assert not responses and connect.await_count == 3
    assert client.is_closed
    connect.assert_awaited_with("http://localhost:9222")
    browser.close.assert_not_called()
    context.close.assert_not_called()
    context.new_page.assert_not_called()


@pytest.mark.parametrize("change,reason", [
    (dict(title_raw="路上的外卖司机（人文茶座）"), "title"),
    (dict(date_raw="2026-12-12"), "date"),
    (dict(edition_raw="第08版"), "edition"),
    (dict(provider_id="rmrb:20261213/7/wrong"), "id"),
])
async def test_position_drift(tmp_path, change, reason):
    raw = b'<link rel="canonical" href="/rmrb/20261213/7/story_page">' + sample("detail_2026")
    async with offline(tmp_path, lambda _: httpx.Response(200, content=raw)) as adapter:
        paper = replace(RECORD, title_raw="路上的外卖骑手", date_raw="2026年12月13日", edition_raw="7版")
        parsed = (await adapter.resolve_detail(replace(paper, **change))).parse_result
        assert parsed.quality_status == "needs_review"
        assert reason + "_mismatch" in parsed.quality_warnings


@pytest.mark.parametrize("title", [
    "【人文茶座】路上的外卖骑手", "路上的<em>外卖</em>骑手（人文茶座）",
    "冬日走访 路上的外卖骑手 街巷里的故事", "路上的&nbsp;<b>外卖</b>骑手",
    "路上的\u200b<font color='red'>外卖</font>骑手",
])
async def test_title_variants(tmp_path, title):
    raw = sample("detail_2026").decode().replace("路口", "登录平台后，路口")
    async with offline(tmp_path, lambda _: httpx.Response(200, text=raw)) as adapter:
        record = replace(RECORD, provider_id="rmrb:20261213/7/9538a9051da4422e854f520fd5e08d4c",
                         title_raw=title, date_raw="2026/12/13", edition_raw="第07版")
        parsed = (await adapter.resolve_detail(record)).parse_result
        assert parsed.quality_status == "accepted" and parsed.title == "路上的外卖骑手（人文茶座）"
        assert "登录" in parsed.body_text and "ＡＢＣ" in parsed.body_text
