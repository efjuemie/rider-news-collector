import json
from dataclasses import replace
from datetime import date
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pyarrow.parquet as pq
import pytest

from typer.testing import CliRunner

from newscollector import cli, runner
from newscollector.archive import HtmlArchive
from newscollector.db.schema import migrate
from newscollector.export import export_plan
from newscollector.fetch.classifier import classify_page
from newscollector.fetch.downloader import AsyncDownloader, FetchResult, Snapshot
from newscollector.index.base import IndexPageResult, IndexRecordInput, PaginationDrift
from newscollector.index.newspapers import get_adapter, gmw
from newscollector.index.newspapers.people_daily import checked_document
from newscollector.index.planner import Window
from newscollector.index.ringdata_cdp import AuthRequiredError
from newscollector.monitor import plan_audit_summary, plan_status_summary
from newscollector.parse.base import ParseResult

PEOPLE = "people_daily"
URL = "https://data.people.com.cn/rmrb/pd.html?position=1"
RECORD = IndexRecordInput("rmrb:20230503/7/abc", "街头见闻", detail_url=URL, carrier="newspaper",
                          publisher_raw="人民日报", date_raw="2023-05-03", edition_raw="07版")
WINDOW = Window("送餐员", date(2020, 1, 1), date(2027, 1, 1), source_id="gmw_gmrb")


def sample(name):
    raw = (Path(__file__).parents[1] / "fixtures/newspapers" / name).read_bytes()
    assert len(raw) <= 10240 and b"synthetic" in raw
    return raw.decode()


WALL = sample("people_validate.html")
ARTICLE = sample("people_variant.html")
ZERO = sample("cyol_zero.html")


@pytest.fixture
def local(cfg, tmp_path):
    return replace(cfg, paths=replace(cfg.paths, html_dir=tmp_path / "html"))


@pytest.mark.parametrize("body", [WALL, '<form id="LOGIN-form">', '<form action="/member/validateCode">',
                                  '<input name="validateCode">', '<img src="/servlet/validateCodeServlet">',
                                  "<title>校验验证码</title>"])
def test_verification(body):
    with pytest.raises(AuthRequiredError, match="Verification required: validateCode"):
        checked_document(body)
    assert classify_page(URL, URL, 200, body) == "captcha"


async def collect(repo, local, body, resume=False):
    calls = []

    def serve(request):
        calls.append(request.url)
        return httpx.Response(200, text=body)

    adapter = get_adapter(PEOPLE, config=local, transport=httpx.MockTransport(serve), cdp_url="mock")
    adapter._sync_cookies = AsyncMock()
    result = await runner.run_plan(repo, local, 1, adapter_factory=lambda _: adapter, resume=resume,
                                   downloader_transport=httpx.MockTransport(lambda _: pytest.fail("unexpected fetch")))
    assert len(calls) == 1
    return result


async def test_stop_before_archive(repo, local):
    repo.create_plan("p", local, [replace(WINDOW, source_id=PEOPLE, keyword=word) for word in ("一", "二")])
    other = replace(RECORD, provider_id="other", detail_url=URL[:-1] + "2")
    repo.commit_index_page(1, IndexPageResult(1, [RECORD, other], True))
    assert (await collect(repo, local, WALL))["status"] == "waiting_auth"
    assert not list(local.paths.html_dir.rglob("*.gz"))
    assert not repo.db.execute("SELECT * FROM snapshots").fetchall()
    assert repo.window_stats(1) == {"succeeded": 1, "pending": 1}


@pytest.mark.parametrize("container", ['id="ozoom"', 'class="detail_con"', 'class="article"'])
def test_variant(container):
    body = ARTICLE.replace('id="ozoom"', container)
    assert classify_page(URL, URL, 200, body) == "article"
    p = get_adapter(PEOPLE).parse_article_html(body, URL, record=RECORD)
    assert p.quality_status == "accepted"
    assert (p.title, p.intro_title, p.subtitle, p.author_raw) == ("街头见闻", "走访", "骑手小记", "张 三")
    assert (p.source_raw, p.published_at_raw, p.edition) == ("人民日报", "2023-05-03", "07版")
    assert p.paragraphs == ["本报讯　骑手提醒大家：“别把验证码告诉别人。”", "他又出发了，车筐里有ＡＢＣ。"]


@pytest.mark.parametrize("old,new", [("街头见闻", "错稿"), ("2023年", "2024年"), ("第七版", "第八版"),
                                     ("abc", "wrong"), ("人民日报", "人民日报海外版"),
                                     ("第七版", ""), ('data-article-id="abc"', ""), ("ozoom", "summary")])
def test_variant_rejected(old, new):
    p = get_adapter(PEOPLE).parse_article_html(ARTICLE.replace(old, new), URL, record=RECORD)
    assert p.quality_status == "needs_review"


def test_span_metadata_and_summary():
    text = ARTICLE.replace("人民日报 2023年5月3日 第七版 社会",
                           "【<span>人民日报</span><span>2023年5月3日</span> 第<span>7</span>版 社会】")
    adapter = get_adapter(PEOPLE)
    parsed = adapter.parse_article_html(text, URL, record=RECORD)
    assert (parsed.quality_status, parsed.section) == ("accepted", "社会")
    record = replace(RECORD, summary_raw=parsed.body_text)
    assert adapter.parse_article_html(text, URL, record=record).quality_status == "needs_review"


def historical(repo, local, text):
    archive = HtmlArchive(local.paths.html_dir)
    path = archive.write_bytes(text.encode())
    snapshot = Snapshot(path, archive.read_decoded(path), 200, URL, "article", False)
    rejected = ParseResult("template", "1", quality_status="needs_review", quality_warnings=["template_miss"])
    repo.commit_direct_detail(1, text.encode(), "identity", 200, URL, URL, rejected, archive,
                              PEOPLE, "newspaper", plan_id=1, snapshot=snapshot)


def states(repo):
    return tuple(repo.db.execute("""SELECT detail_status,fetch_status,parse_status,verify_status,
        detail_error,last_error,i.next_retry_at,verified_snapshot_id FROM index_records i
        JOIN record_targets USING(index_pk) JOIN url_targets USING(target_id)
        JOIN snapshots ON snapshots.snapshot_id=verified_snapshot_id""").fetchone())


@pytest.mark.parametrize("wall", [True, False])
async def test_recovery(repo, local, tmp_path, wall):
    repo.create_plan("p", local, [replace(WINDOW, source_id=PEOPLE)])
    repo.commit_index_page(1, IndexPageResult(1, [RECORD], True))
    historical(repo, local, WALL if wall else ARTICLE)
    assert runner.reparse(repo, local, 1, PEOPLE) == 1
    if wall:
        assert repo.db.execute("SELECT count(*) FROM articles").fetchone()[0] == 0
        assert repo.quality_counts(1) == {}
        assert not repo.snapshots_for_parse(1, PEOPLE, pending=True).fetchall()
        assert runner.reparse(repo, local, 1, PEOPLE) == 1
        assert states(repo) == ("waiting_auth",) * 4 + ("AuthRequiredError", "AuthRequiredError", None, 1)
        assert repo.retry(1, [PEOPLE], "detail", "waiting_auth") == 1
        assert (await collect(repo, local, ARTICLE, True))["status"] == "succeeded"
        before = states(repo)
        repo.mark_auth_snapshot(1, 1)
        assert states(repo) == before
        assert runner.reparse(repo, local, 1, PEOPLE) == 2
        assert repo.db.execute("SELECT parse_status FROM snapshots WHERE snapshot_id=1").fetchone()[0] == "unavailable"
    assert repo.quality_counts(1) == {"accepted": 1}
    assert states(repo) == ("succeeded",) * 3 + ("accepted", None, None, None, 2 if wall else 1)
    for summary in (plan_status_summary, plan_audit_summary):
        metrics = summary(repo, 1)["sources"][PEOPLE]
        assert (metrics["accepted"], metrics["waiting_auth"], metrics["needs_review"]) == (1, 0, 0)
        assert metrics["stages"]["parse"] == {"succeeded": 1}
    export_plan(repo, "p", tmp_path)
    table = pq.read_table(tmp_path / "articles.parquet")
    assert table.shape == (1, 26) and "ＡＢＣ" in table["content_raw"][0].as_py()


@pytest.mark.parametrize("raw", ["2003-05-30T12:00:00Z", "2003-05-30T12:00:00+08:00",
                                 "2003-05-30- 00:00:00", "2003-05-30-", "2003-05-30.", "2003/5/30",
                                 "2003年05月30日", "2003.5.30", "2003-5-30"])
def test_pubtime(raw):
    assert gmw.parse_pubtime(raw) == date(2003, 5, 30)


async def test_gmw_last(repo, local):
    repo.create_plan("g", local, [WINDOW])
    url = "https://epaper.gmw.cn/gmrb/html/content/202612/13/content_32789.html"
    for n in range(1, 6):
        cursor = dict(page_no=n + 1, raw_page=n + 1, raw_total=59, page_count=6, raw_page_size=10)
        record = IndexRecordInput(str(n), "法治活水润陇原", detail_url=url.replace("32789", str(32788 + n)))
        repo.commit_index_page(1, IndexPageResult(n, [record], False, next_page_state=cursor))
    body = sample("gmw_article_2026_new.html")
    parsed = gmw.GmwAdapter(config=local).parse_article_html(body, url, record.title_raw)
    assert parsed.quality_status == "accepted"
    repo.commit_direct_detail(1, body.encode(), "identity", 200, url, url, parsed,
                              HtmlArchive(local.paths.html_dir), "gmw_gmrb", "newspaper", plan_id=1)
    articles = repo.db.execute("SELECT * FROM articles").fetchall()
    before = repo.db.execute("SELECT * FROM index_pages ORDER BY page_no").fetchall()
    repo.db.execute("UPDATE windows SET status='needs_review',error_msg='Invalid isoformat string'")
    assert repo.retry(1, ["gmw_gmrb"], "index", "needs_review") == 1
    state = json.loads(repo.db.execute("SELECT pagination_state_json FROM windows").fetchone()[0])
    fetch = AsyncMock(return_value=sample("gmw_search_p6.jsonp"))
    page = await gmw.GmwAdapter(fetch).fetch_page(WINDOW.keyword, WINDOW, state)
    fetch.assert_awaited_once_with(WINDOW.keyword, 6)
    assert (page.page_no, page.records, page.is_last) == (6, [], True)
    repo.commit_index_page(1, page)
    assert repo.window_stats(1) == {"succeeded": 1}
    assert repo.db.execute("SELECT * FROM index_pages WHERE page_no<6 ORDER BY page_no").fetchall() == before
    assert repo.db.execute("SELECT * FROM articles").fetchall() == articles


@pytest.mark.parametrize("bad", ["2003-02-30", "bad-date", "", None, 20230503, {"day": 1}, [1],
                                 "2023-01-01 99:99:99", "2023-01-01T23:60:00Z", "2023-01-01 12:00:60"])
async def test_gmw_bad_date(repo, cfg, bad):
    data = gmw.parse_jsonp(sample("gmw_search_p6.jsonp"))
    data["page"].update(currentPage=1, totalCount=2, pageCount=1)
    data["result"].update(total=2, count=2, list=data["result"]["list"][:2])
    for item, raw in zip(data["result"]["list"], [bad, "2023/5/3"]):
        item["pubtime"] = raw
    repo.create_plan("g", cfg, [WINDOW])
    page = await gmw.GmwAdapter(AsyncMock(return_value=data)).fetch_page(WINDOW.keyword, WINDOW)
    repo.commit_index_page(1, page)
    assert repo.window_stats(1) == {"succeeded": 1}
    a, b = repo.db.execute("SELECT * FROM index_records ORDER BY index_pk")
    assert (a["date_raw"], a["detail_status"]) == (str(bad), "needs_review")
    assert a["detail_error"].startswith("invalid_date:")
    assert (b["date_raw"], b["detail_status"]) == ("2023/5/3", "pending")
    assert repo.db.execute("SELECT error_msg FROM attempts").fetchone()[0] == a["detail_error"]
    assert repo.retry(1, ["gmw_gmrb"], "detail", "needs_review") == 0


async def test_gmw_mixed_page_downloads_only_valid_record(repo, local, monkeypatch, tmp_path):
    data = gmw.parse_jsonp(sample("gmw_search_p1.jsonp"))
    data["page"].update(totalCount=2, pageCount=1)
    data["result"].update(total=2, count=2)
    valid, invalid = data["result"]["list"]
    invalid["pubtime"] = "invalid"
    repo.create_plan("mixed", local, [WINDOW])
    calls = []

    def serve(request):
        calls.append(str(request.url))
        return httpx.Response(200, text=sample("gmw_article_2026_new.html"))

    adapter = gmw.GmwAdapter(AsyncMock(return_value=data), config=local)
    result = await runner.run_plan(repo, local, 1, adapter_factory=lambda _: adapter,
                                   downloader_transport=httpx.MockTransport(serve))
    assert calls == [valid["url"]]
    monkeypatch.setattr(cli, "load_config", lambda _: replace(
        local, paths=replace(local.paths, db_path=tmp_path / "db.sqlite")))
    report = CliRunner().invoke(cli.app, ["audit", "--plan", "mixed", "--json"])
    assert report.exit_code == 0
    assert dict(source_id="gmw_gmrb", stage="detail", error_type="InvalidDate", count=1) in json.loads(
        report.stdout)["attempts"]
    assert result["sources"]["gmw_gmrb"]["accepted_total"] == 1
    assert repo.window_stats(1) == {"succeeded": 1}
    assert repo.db.execute("SELECT count(*) FROM url_targets").fetchone()[0] == 1


async def cyol(local, window, body):
    adapter = get_adapter(window.source_id, config=local,
                          transport=httpx.MockTransport(lambda _: httpx.Response(200, text=body)))
    return await adapter.fetch_page(window.keyword, window)


CYOL = replace(WINDOW, keyword="外卖师傅", source_id="cyol_zgqnb")


@pytest.mark.parametrize("term", ["外卖师傅", " ‘外卖师傅’ "])
async def test_legacy_exact_keyword(local, term):
    page = await cyol(local, CYOL, f"找不到和您的查询{term}相符的报道")
    assert page.empty_confirmed


async def test_zero(repo, local):
    repo.create_plan("c", local, [CYOL])
    page = await cyol(local, CYOL, ZERO)
    assert page.empty_confirmed and page.is_last and page.reported_hits == 0 and not page.records
    repo.commit_index_page(1, page)
    assert repo.window_stats(1) == {"succeeded": 1}


@pytest.mark.parametrize("words", [" ", "兼职外卖师傅", "外卖师傅们", "外卖师傅 气候变化"])
async def test_zero_keyword_mismatch(local, words):
    with pytest.raises(ValueError, match="keyword mismatch"):
        await cyol(local, CYOL, ZERO.replace("外卖师傅 外卖师傅 外卖师傅", words))


async def test_zero_keyword_repeated_markup(local):
    body = ZERO.replace("外卖师傅 外卖师傅 外卖师傅", " Rider <span>RIDER</span> rider ")
    assert (await cyol(local, replace(CYOL, keyword="rider"), body)).empty_confirmed


@pytest.mark.parametrize("body", [ZERO.replace("外卖师傅", "气候变化"),
                                  ZERO.replace("<b>", '<a href="story"><b>').replace("</b>", "</b></a>"),
                                  ZERO.replace("<tr>", '<tr><td><a href="#">没有找到相应的记录</a></td></tr><tr>'),
                                  ZERO.replace("<tr>", "<tr></tr><tr>"),
                                  ZERO.replace('bgcolor="#CCCCCC"', 'class="TableBody2"'),
                                  ZERO.replace("以下是第 0-0 项", "</td></tr><tr><td>以下是第 0-0 项"),
                                  *[ZERO + f'<a href="{path}/202601/01/a.html">文章</a>'
                                    for path in ("pc/content", "pad/content", "html")],
                                  "", "<html></html>", WALL + ZERO, ZERO.replace("没有找到相应的记录", ""),
                                  ZERO.replace("<tr>", '<tr><td><a href="/html/wrong">文章</a></td>'),
                                  "约有 0 项符合 没有找到相应的记录", ZERO.replace("0-0", "1-0"),
                                  ZERO.replace("<tr>", '<tr class="TableBody1">')])
async def test_reject_false_zero(local, body):
    with pytest.raises((ValueError, PaginationDrift)):
        await cyol(local, CYOL, body)


PLACEHOLDER = ('<title>校验验证码</title><div id="FontZoom"></div>'
               '<img src="/servlet/validateCodeServlet"><input name="validateCode">')
NEIGHBOR = '<div class="article"><h1>邻篇</h1><p>本报讯 这是另一篇的正文。</p></div>'


@pytest.mark.parametrize("body", [
    *[ARTICLE.replace('id="ozoom"', container + ' data-article-id="other"')
      for container in ('class="detail_con"', 'class="article"', 'id="FontZoom"')],
    '<meta property="og:site_name" content="经济日报">' + ARTICLE,
    ARTICLE + NEIGHBOR, ARTICLE.split("<p>")[0] + "</div></div>" + NEIGHBOR,
    ARTICLE.replace('<div id="ozoom">', '</div><div id="ozoom">'),
    ARTICLE + '<div id="articleContent">本报讯 邻篇。</div>',
])
async def test_no_neighbor_export(repo, local, tmp_path, body):
    await assert_rejected_export(repo, local, tmp_path, body)


async def assert_rejected_export(repo, local, tmp_path, body):
    repo.create_plan("p", local, [replace(WINDOW, source_id=PEOPLE)])
    repo.commit_index_page(1, IndexPageResult(1, [RECORD], True))
    assert (await collect(repo, local, body))["status"] == "needs_review"
    assert "邻篇" not in (repo.db.execute("SELECT content_raw FROM articles").fetchone()[0] or "")
    export_plan(repo, "p", tmp_path)
    assert pq.read_table(tmp_path / "articles.parquet").shape == (0, 26)


@pytest.mark.parametrize("label", ["《经济日报》<span>2023年5月3日</span> 第七版",
                                   "【<span>光明日报</span> 2023年5月3日 第七版】"])
async def test_split_publisher(repo, local, tmp_path, label):
    body = ARTICLE + f"<div>{label}</div>"
    parsed = get_adapter(PEOPLE).parse_article_html(body, URL, record=RECORD)
    assert "publisher_mismatch" in parsed.quality_warnings
    await assert_rejected_export(repo, local, tmp_path, body)


@pytest.mark.parametrize("body", ['<title>校验验证码</title><div id="FontZoom"></div>'
                                  '<div class="article">访问量过大，请输入下方字符完成人机验证，提交验证码后继续访问。</div>',
                                  *[f'<title>{title}</title><div id="FontZoom"> </div>'
                                    '<div class="article">检测到您的访问异常，请完成验证后继续访问。</div>'
                                    for title in ("校验验证码", "安全验证")],
                                  "请完成安全验证后继续访问", "<p>完成安全验证</p>",
                                  PLACEHOLDER, '<title>请输入验证码</title><div id="FontZoom"></div>',
                                  PLACEHOLDER.split("</title>")[1],
                                  *[f'<form action="/{name}"></form>' + ARTICLE
                                    for name in ("captcha", "verifyCode", "validateCode")]])
async def test_wall_priority(repo, local, body):
    test_verification(body)
    repo.create_plan("p", local, [replace(WINDOW, source_id=PEOPLE)])
    repo.commit_index_page(1, IndexPageResult(1, [RECORD], True))
    assert (await collect(repo, local, body))["status"] == "waiting_auth"
    assert not list(local.paths.html_dir.rglob("*.gz"))
    assert not repo.db.execute("SELECT 1 FROM snapshots").fetchone()


@pytest.mark.parametrize("container", ['id="FontZoom"', 'id="ozoom"', 'class="detail_con"', 'id="articleContent"'])
@pytest.mark.parametrize("body", ["<title>如何应对人机验证难题</title>" + ARTICLE,
                                  ARTICLE.replace("他又出发了", "《经济日报》2023年5月3日也报道了这件事"),
                                  ARTICLE.replace("他又出发了", "社区开展了反诈宣传。工作人员讲解了短信验证码的用途。"
                                                  "骑手们听完讲解后，又回到各自的配送岗位。他又出发了")
                                  + '<footer><form><input type="password"></form></footer>',
                                  *[ARTICLE + f'<{tag}><form action="/login"><input type="password">登录</form></{tag}>'
                                    for tag in ("footer", "aside", "nav")],
                                  ARTICLE + '<footer><form id="login_form"></form></footer>',
                                  ARTICLE + '<footer><form action="/captcha"><input name="captcha"></form></footer>',
                                  ARTICLE + '<div style="display: none"><input name="captcha"><img src="/captcha"></div>',
                                  ARTICLE + '<input type="hidden" name="captcha"><img src="/captcha">',
                                  ARTICLE.replace("别把验证码告诉别人", "请先登录后再输入验证码")])
def test_news_context(container, body):
    body = body.replace('id="ozoom"', container)
    assert classify_page(URL, URL, 200, body) == "article"
    parsed = get_adapter(PEOPLE).parse_article_html(body, URL, record=RECORD)
    assert parsed.quality_status == "accepted" and "ＡＢＣ" in parsed.body_text


@pytest.mark.parametrize("container", ["FontZoom", "ozoom", "articleContent"])
@pytest.mark.parametrize("body,reason", [
    (ARTICLE.replace('id="ozoom"', 'id="ozoom" data-article-id="other"'), "id"),
    ('<meta property="og:site_name" content="经济日报">' + ARTICLE, "publisher"),
    (ARTICLE + '<div class="sha_left">澎湃新闻 2023年5月3日 第七版</div>', "publisher"),
    (ARTICLE + '<div class="sha_left">经济日报 2023年5月3日 第七版</div>', "publisher"),
    (ARTICLE.replace('data-article-id="abc"', ""), "id"),
    (ARTICLE.replace("第七版", ""), "edition"),
    (ARTICLE.replace("第七版", "").replace('data-article-id="abc"', ""), "id"),
    (ARTICLE + "<div>《光明日报》2023年5月3日 第七版</div>", "publisher"),
    (ARTICLE + '<div class="sha_left">《光明日报》2023年5月3日 第七版</div>', "publisher"),
    ('<meta name="source" content="人民日报海外版">' + ARTICLE, "publisher"),
    ('<meta name="publisher" content="海外版">' + ARTICLE, "publisher"),
    (ARTICLE + '<div class="sha_left">人民日报 2024年5月3日 第七版</div>', "date"),
    (ARTICLE + '<div class="sha_left">人民日报 2023年5月3日 第八版</div>', "edition"),
])
def test_independent_identity(container, body, reason):
    record = replace(RECORD, detail_url=URL + "&id=abc")
    parsed = get_adapter(PEOPLE).parse_article_html(body.replace("ozoom", container), record.detail_url, record=record)
    assert parsed.quality_status == "needs_review" and reason + "_mismatch" in parsed.quality_warnings


@pytest.mark.parametrize("body", [
    '<div id="result_list">没有找到相应的记录</div>', "找不到和您的查询",
    ZERO.replace("约有 0 项符合", ""), ZERO.replace("以下是第 0-0 项", ""),
    ZERO.replace("中青在线全文检索系统", "其他"), ZERO + "约有 9 项符合", ZERO + "约有 0 项符合",
    ZERO + "约有 9 项符合 以下是第 1-9 项", ZERO + '<img src="captcha.jpg"><input name="captcha">',
    ZERO + '<tr class="TableBody2"></tr>', ZERO.replace("</table>", "<tr><td>新闻</td></tr></table>"), *[ZERO.replace("0-0", "1" + sep + "9") for sep in "-–—~至"],
    *[base + f'<a href="/{path}/a.html">新闻</a>' for base in (ZERO, sample("cyol_search_empty.html"))
      for path in ("pc/content", "pad/content", "html")],
])
async def test_reject_incomplete_zero(local, body):
    with pytest.raises((ValueError, PaginationDrift)):
        await cyol(local, CYOL, body)


def gmw_page(valid):
    item = gmw.parse_jsonp(sample("gmw_search_p1.jsonp"))["result"]["list"][0]
    rec = gmw.GmwAdapter()._record(item)
    rec = replace(rec, original_url=rec.detail_url) if valid else replace(rec, date_raw="2003-02-30")
    return gmw.GmwPage(1, [rec], True, invalid_dates=() if valid else (1,))


@pytest.mark.parametrize("good,bad", [(1, 2), (2, 1)])
async def test_hit_isolation(repo, local, good, bad):
    for pid in (1, 2):
        repo.create_plan(str(pid), local, [WINDOW])
        repo.commit_index_page(pid, gmw_page(pid == good))
    calls = []

    def serve(request):
        calls.append(request.url)
        return httpx.Response(200, text=sample("gmw_article_2026_new.html"))

    for pid in (bad, good, bad):
        result = await runner.run_plan(repo, local, pid, adapter_factory=lambda _: gmw.GmwAdapter(config=local),
                                       downloader_transport=httpx.MockTransport(serve))
        assert result["sources"]["gmw_gmrb"]["accepted_total"] == int(pid == good)
        for name in ("articles", "index_records", "query_hits"):
            assert len(dict(repo.export_queries(pid))[name].fetchall()) == int(pid == good)
    assert len(calls) == 1
    assert repo.db.execute("SELECT date_raw FROM index_records").fetchone()[0] == "2026-12-13 00:00:00"
    assert "2003-02-30" in repo.db.execute("SELECT error_msg FROM query_hits WHERE hit_status='invalid_date'").fetchone()[0]


def test_corrected_replay(repo, local):
    repo.create_plan("g", local, [WINDOW])
    for valid in (False, True, True):
        repo.commit_index_page(1, gmw_page(valid))
    row, = repo.db.execute("""SELECT date_raw,detail_status,detail_error,hit_status,error_msg,fetch_status
        FROM index_records JOIN query_hits USING(index_pk) JOIN record_targets USING(index_pk)
        JOIN url_targets USING(target_id)""")
    assert tuple(row) == ("2026-12-13 00:00:00", "succeeded", None, None, None, "pending")


async def test_old_wall_does_not_override_review(repo, local):
    repo.create_plan("p", local, [replace(WINDOW, source_id=PEOPLE)])
    repo.commit_index_page(1, IndexPageResult(1, [RECORD], True))
    historical(repo, local, WALL)
    runner.reparse(repo, local, 1, PEOPLE)
    assert repo.retry(1, [PEOPLE], "detail", "waiting_auth") == 1
    assert (await collect(repo, local, ARTICLE.replace("街头见闻", "错稿"), True))["status"] == "needs_review"
    for _ in range(2):
        runner.reparse(repo, local, 1, PEOPLE)
        assert states(repo)[:5] == ("needs_review",) * 4 + ("title_mismatch",)
        assert plan_audit_summary(repo, 1)["sources"][PEOPLE]["waiting_auth"] == 0


async def test_same_hash_template_miss(repo, local):
    repo.create_plan("p", local, [replace(WINDOW, source_id=PEOPLE)])
    repo.commit_index_page(1, IndexPageResult(1, [RECORD], True))
    historical(repo, local, WALL)
    historical(repo, local, ARTICLE)
    repo.db.execute("UPDATE snapshots SET identity_json=NULL")
    runner.reparse(repo, local, 1, PEOPLE)
    assert plan_status_summary(repo, 1)["sources"][PEOPLE]["waiting_auth"] == 0
    assert repo.retry(1, [PEOPLE], "detail", "needs_review") == 1
    assert (await collect(repo, local, ARTICLE, True))["status"] == "succeeded"
    assert states(repo) == ("succeeded",) * 3 + ("accepted", None, None, None, 2)
    assert runner.reparse(repo, local, 1, PEOPLE) == 2
    assert len(dict(repo.export_queries(1))["articles"].fetchall()) == 1


async def test_no_delay_after_auth(repo, local, monkeypatch):
    repo.create_plan("p", local, [replace(WINDOW, source_id=PEOPLE)])
    records = [replace(RECORD, provider_id=str(i), detail_url=URL + str(i)) for i in range(6)]
    repo.commit_index_page(1, IndexPageResult(1, records, True))
    serve = AsyncMock(return_value=httpx.Response(200, text=WALL))
    adapter = get_adapter(PEOPLE, config=local, transport=httpx.MockTransport(serve))
    monkeypatch.setattr(runner, "get_adapter", lambda *args, **kwargs: adapter)
    wait = AsyncMock()
    monkeypatch.setattr(runner, "_wait", wait)
    claims = []
    claim = repo.claim_article

    def observe(stage, row, *args):
        claims.append(stage)
        return claim(stage, row, *args)

    monkeypatch.setattr(repo, "claim_article", observe)
    assert local.index.detail_delay_seconds
    await runner.run_plan(repo, local, 1, downloader_transport=httpx.MockTransport(serve))
    assert serve.await_count == 1
    assert claims == ["detail"]
    wait.assert_not_awaited()
    assert repo.db.execute("SELECT count(*) FROM index_records WHERE detail_status='waiting_auth'").fetchone()[0] == 6


def test_hit_migration_twice(repo, local):
    repo.create_plan("g", local, [WINDOW])
    repo.commit_index_page(1, gmw_page(False))
    repo.db.execute("ALTER TABLE query_hits DROP COLUMN hit_status")
    repo.db.execute("ALTER TABLE query_hits DROP COLUMN error_msg")
    for _ in range(2):
        migrate(repo.db)
        hit, = repo.db.execute("SELECT hit_status,error_msg FROM query_hits")
        assert hit[0] == "invalid_date" and "2003-02-30" in hit[1]
        assert not dict(repo.export_queries(1))["index_records"].fetchall()
        assert repo.db.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize("name", ["id", "title", "date", "edition", "publisher"])
async def test_same_hash_conflict_stays_rejected(repo, local, name):
    repo.create_plan("p", local, [replace(WINDOW, source_id=PEOPLE)])
    repo.commit_index_page(1, IndexPageResult(1, [RECORD], True))
    historical(repo, local, ARTICLE)
    repo.db.execute("UPDATE snapshots SET identity_json=NULL")
    repo.db.execute("UPDATE articles SET warnings_json=?", (json.dumps([name + "_mismatch"]),))
    assert repo.retry(1, [PEOPLE], "detail", "needs_review") == 1
    assert (await collect(repo, local, ARTICLE, True))["status"] == "needs_review"
    assert name + "_mismatch" in states(repo)[4]
    assert not dict(repo.export_queries(1))["articles"].fetchall()


def test_article_content_fallback():
    adapter = get_adapter(PEOPLE)
    body = ARTICLE.replace("ozoom", "articleContent")
    generic = runner.parse_html(body, URL, None, adapter.templates)
    assert "template_miss" in generic.quality_warnings
    parsed = adapter.parse_article_html(body, URL, record=RECORD)
    assert parsed.quality_status == "accepted"
    assert parsed.paragraphs == ["本报讯　骑手提醒大家：“别把验证码告诉别人。”", "他又出发了，车筐里有ＡＢＣ。"]
    summary = replace(RECORD, summary_raw=parsed.body_text)
    assert "summary_only" in adapter.parse_article_html(body, URL, record=summary).quality_warnings


def test_readonly_before_hit_migration(repo, local, tmp_path, monkeypatch):
    repo.create_plan("g", local, [WINDOW])
    repo.commit_index_page(1, gmw_page(True))
    repo.db.execute("ALTER TABLE query_hits DROP COLUMN hit_status")
    repo.db.execute("ALTER TABLE query_hits DROP COLUMN error_msg")
    monkeypatch.setattr(cli, "load_config", lambda _: replace(
        local, paths=replace(local.paths, db_path=tmp_path / "db.sqlite")))
    for args in (["status"], ["audit", "--json"]):
        result = CliRunner().invoke(cli.app, [*args, "--plan", "g"])
        assert result.exit_code == 0, result.exception
    assert "gmw_gmrb" in json.loads(result.stdout)["sources"]
    assert "hit_status" not in {r[1] for r in repo.db.execute("PRAGMA table_info(query_hits)")}


@pytest.mark.parametrize("good", [1, 2])
@pytest.mark.parametrize("owned", [True, False])
def test_legacy_shared_date(repo, local, good, owned):
    for pid in (1, 2):
        repo.create_plan(str(pid), local, [WINDOW])
        execution = repo.create_execution(pid) if owned else None
        repo.commit_index_page(pid, gmw_page(pid == good), execution_id=execution)
    if owned:
        repo.db.execute("DELETE FROM record_targets")  # Only the execution identifies the bad plan.
    repo.db.execute("ALTER TABLE query_hits DROP COLUMN hit_status")
    repo.db.execute("ALTER TABLE query_hits DROP COLUMN error_msg")
    for _ in range(2):
        migrate(repo.db)
        assert len(dict(repo.export_queries(good))["index_records"].fetchall()) == 1
        assert repo.db.execute("SELECT count(*) FROM query_hits WHERE hit_status IS NULL").fetchone()[0] == 2


@pytest.mark.parametrize("field,value", [("date_raw", "2023-05-03- 00:00:00"),
                                         ("detail_status", "succeeded"), ("detail_error", "other")])
def test_legacy_stale_invalid_date(repo, local, field, value):
    repo.create_plan("g", local, [WINDOW])
    repo.commit_index_page(1, gmw_page(False), execution_id=repo.create_execution(1))
    repo.db.execute(f"UPDATE index_records SET {field}=?", (value,))
    repo.db.execute("ALTER TABLE query_hits DROP COLUMN hit_status")
    repo.db.execute("ALTER TABLE query_hits DROP COLUMN error_msg")
    migrate(repo.db)
    assert repo.db.execute("SELECT hit_status FROM query_hits").fetchone()[0] is None


def test_legacy_link_protects_hit(repo, local):
    repo.create_plan("g", local, [WINDOW])
    repo.commit_index_page(1, gmw_page(True))
    repo.db.execute("UPDATE record_targets SET link_source='legacy'")
    repo.db.execute("""UPDATE index_records SET detail_status='needs_review',
                       detail_error='invalid_date: stale', date_raw='invalid'""")
    repo.db.execute("ALTER TABLE query_hits DROP COLUMN hit_status")
    repo.db.execute("ALTER TABLE query_hits DROP COLUMN error_msg")
    migrate(repo.db)
    assert repo.db.execute("SELECT hit_status FROM query_hits").fetchone()[0] is None


@pytest.mark.parametrize("good", [1, 2])
async def test_legacy_same_plan_windows(repo, local, good):
    repo.create_plan("g", local, [WINDOW, replace(WINDOW, keyword="骑手")])
    execution = repo.create_execution(1)
    for wid in (1, 2):
        repo.commit_index_page(wid, gmw_page(wid == good), execution_id=execution)
    transport = httpx.MockTransport(lambda _: httpx.Response(200, text=sample("gmw_article_2026_new.html")))
    await runner.run_plan(repo, local, 1, adapter_factory=lambda _: gmw.GmwAdapter(config=local, transport=transport),
                          downloader_transport=transport)
    articles = dict(repo.export_queries(1))["articles"].fetchall()
    assert len(articles) == 1
    repo.db.execute("UPDATE record_targets SET link_source='legacy'")
    repo.db.execute("ALTER TABLE query_hits DROP COLUMN hit_status")
    repo.db.execute("ALTER TABLE query_hits DROP COLUMN error_msg")
    migrate(repo.db)
    after, = dict(repo.export_queries(1))["articles"].fetchall()
    assert after["article_id"] == articles[0]["article_id"]
    assert not repo.db.execute("SELECT 1 FROM query_hits WHERE hit_status='invalid_date'").fetchone()


async def test_reverse_wall_replay(repo, local):
    repo.create_plan("p", local, [replace(WINDOW, source_id=PEOPLE)])
    repo.commit_index_page(1, IndexPageResult(1, [RECORD], True))
    wrong = ARTICLE.replace("街头见闻", "错稿")
    historical(repo, local, wrong)
    historical(repo, local, WALL)
    repo.db.execute("UPDATE snapshots SET parse_status='waiting_auth' WHERE snapshot_id=2")
    assert repo.retry(1, [PEOPLE], "detail", "needs_review") == 1
    await collect(repo, local, wrong, True)
    for _ in range(2):
        assert states(repo)[:5] == ("needs_review",) * 4 + ("title_mismatch",)
        assert repo.db.execute("SELECT parse_status FROM snapshots WHERE snapshot_id=2").fetchone()[0] == "unavailable"
        assert plan_status_summary(repo, 1)["sources"][PEOPLE]["waiting_auth"] == 0
        assert not repo.snapshots_for_parse(1, PEOPLE, pending=True).fetchall()
        runner.reparse(repo, local, 1, PEOPLE)


def test_reparse_wrong_after_previous_auth(repo, local):
    repo.create_plan("p", local, [replace(WINDOW, source_id=PEOPLE)])
    repo.commit_index_page(1, IndexPageResult(1, [RECORD], True))
    historical(repo, local, ARTICLE.replace("街头见闻", "错稿"))
    historical(repo, local, WALL)
    repo.db.execute("UPDATE snapshots SET parse_status='waiting_auth' WHERE snapshot_id=2")
    repo.db.execute("UPDATE index_records SET detail_status='waiting_auth',detail_error='AuthRequiredError'")
    repo.db.execute("UPDATE url_targets SET fetch_status='waiting_auth',last_error='AuthRequiredError'")
    repo.db.execute("UPDATE record_targets SET verify_status='waiting_auth'")
    runner.reparse(repo, local, 1, PEOPLE)
    assert states(repo)[:6] == ("needs_review",) * 4 + ("title_mismatch",) * 2


@pytest.mark.parametrize("bad_first", [True, False])
async def test_gmw_duplicate_date_replay(repo, local, bad_first):
    data = gmw.parse_jsonp(sample("gmw_search_p1.jsonp"))
    data["page"].update(totalCount=2, pageCount=1)
    item = data["result"]["list"][0]
    items = [dict(item, pubtime="invalid"), item]
    data["result"].update(total=2, count=2, list=items if bad_first else items[::-1])
    repo.create_plan("g", local, [WINDOW])
    transport = httpx.MockTransport(lambda _: httpx.Response(200, text=sample("gmw_article_2026_new.html")))
    adapter = gmw.GmwAdapter(AsyncMock(return_value=data), config=local, transport=transport)
    page = await adapter.fetch_page(WINDOW.keyword, WINDOW)
    assert len(page.records) == 1 and not page.invalid_dates
    repo.commit_index_page(1, page)
    await runner.run_plan(repo, local, 1, adapter_factory=lambda _: adapter, downloader_transport=transport)
    articles = dict(repo.export_queries(1))["articles"].fetchall()
    assert len(articles) == 1
    before = list(repo.db.iterdump())
    assert len(dict(repo.export_queries(1))["index_records"].fetchall()) == 1
    repo.commit_index_page(1, page)
    assert list(repo.db.iterdump()) == before
    assert dict(repo.export_queries(1))["articles"].fetchall() == articles
    assert len(dict(repo.export_queries(1))["index_records"].fetchall()) == 1


def test_quality_excludes_replaced_failure(repo, local):
    repo.create_plan("p", local, [replace(WINDOW, source_id=PEOPLE)])
    repo.commit_index_page(1, IndexPageResult(1, [RECORD], True))
    historical(repo, local, ARTICLE)
    assert repo.quality_counts(1) == {"needs_review": 1}
    good = ParseResult("template", "2", body_text="有效正文", quality_status="accepted")
    repo.commit_parse_result(1, good, index_pk=1)
    assert repo.db.execute("SELECT count(*) FROM articles").fetchone()[0] == 2
    assert plan_status_summary(repo, 1)["quality_counts"] == {"accepted": 1}


@pytest.mark.parametrize("status,body", [("accepted", ""), ("needs_review", "原文")])
def test_auth_preserves_evidence(repo, local, status, body):
    repo.create_plan("p", local, [replace(WINDOW, source_id=PEOPLE)])
    repo.commit_index_page(1, IndexPageResult(1, [RECORD], True))
    historical(repo, local, WALL)
    repo.db.execute("UPDATE articles SET quality_status=?,content_raw=?", (status, body))
    attempts = list(repo.db.execute("SELECT * FROM attempts"))
    runner.reparse(repo, local, 1, PEOPLE)
    assert tuple(repo.db.execute("SELECT quality_status,content_raw FROM articles").fetchone()) == (status, body)
    assert list(repo.db.execute("SELECT * FROM attempts")) == attempts
    assert repo.quality_counts(1) == {}


@pytest.mark.parametrize("index,title,accepted", [
    ("【一线】 Ａ，Ｂ！", "A B", True),
    ("街巷观察ＡＢ听一名外卖骑手讲述", "ＡＢ", True),
    ("&#65;&#66;", "ＡＢ", True),
    ("【娘家人暖心事】这次集体协商，谈到外卖员“心坎”上", "为救人，他从落差10多米的桥上跳入钱塘江……", False),
    ("奋斗，新时代青春的底色", "习近平向东帝汶当选总统奥尔塔致贺电", False),
    ("【工会服务】工会服务阵地建设", "【工会服务】工会服务项目转型", False),
])
def test_title_variants(local, index, title, accepted):
    text = sample("workercn_article_2026.html").replace("驿站里的对话", title)
    parsed = get_adapter("workercn_grrb", config=local).parse_article_html(text, WORKER_URL, index)
    assert parsed.title == title and "Ａ区（１号门）" in parsed.body_text
    assert parsed.quality_status == ("accepted" if accepted else "needs_review")
    assert ("title_mismatch" in parsed.quality_warnings) != accepted


WORKER_URL = "https://www.workercn.cn/papers/grrb/2026/11/30/5/news-1.html"
POSTER = """<!-- synthetic --><div id="ctitle">防护指南</div><div id="lai">《工人日报》（2026年11月30日 05版）</div>
<div id="ccontent"></div><div id="imgs"><img src="/poster.jpg"></div>"""


@pytest.mark.parametrize("text", ["此信息不存在\n", "信息不存在", "<p>文章不存在。</p>"])
def test_missing_prompt(text):
    assert classify_page(WORKER_URL, WORKER_URL, 200, text) == "not_found"
    assert classify_page(WORKER_URL, WORKER_URL, 200, f'<div id="ccontent">{text}</div>') == "article"


async def test_missing_no_retry(local):
    transport = httpx.MockTransport(lambda _: httpx.Response(200, text="此信息不存在\n"))
    async with AsyncDownloader(local.fetch, HtmlArchive(local.paths.html_dir), transport) as downloader:
        result = await downloader.download(WORKER_URL)
    assert (result.page_class, result.fetch_status, result.requests_sent) == ("not_found", "unavailable", 1)
    assert result.next_retry_at is None


@pytest.mark.parametrize("change", ["imgs", "ccontent", "lai", "ctitle", "/poster.jpg"])
def test_incomplete_poster(local, change):
    text = POSTER.replace(change, "")
    parsed = get_adapter("workercn_grrb", config=local).parse_article_html(text, WORKER_URL, "防护指南")
    assert "image_only" not in parsed.quality_warnings and parsed.quality_status != "accepted"


@pytest.mark.parametrize("missing", [True, False])
def test_worker_history(repo, local, tmp_path, missing):
    source = "workercn_grrb"
    repo.create_plan("w", local, [replace(WINDOW, source_id=source)])
    item = IndexRecordInput("grrb-20261130-5-0", "防护指南", original_url=WORKER_URL, carrier="newspaper")
    repo.commit_index_page(1, IndexPageResult(1, [item], True))
    archive = HtmlArchive(local.paths.html_dir)
    path = archive.write_bytes(("此信息不存在\n" if missing else POSTER).encode())
    snap = Snapshot(path, archive.read_decoded(path), 200, WORKER_URL, "article", False)
    repo.commit_fetch_result(1, FetchResult("succeeded", 1, [snap]))
    repo.commit_parse_result(1, ParseResult("template", "1", quality_status="needs_review",
                                           quality_warnings=["template_miss"]), source_id=source, index_pk=1)
    assert runner.reparse(repo, local, 1, source) == 1
    if missing:
        assert states(repo)[1:4] == ("unavailable",) * 3
        assert repo.quality_counts(1) == {}
        assert not repo.snapshots_for_parse(1, source, pending=True).fetchall()
    else:
        row = repo.db.execute("SELECT * FROM articles").fetchone()
        assert (row["quality_status"], row["title"], row["content_raw"]) == ("needs_review", "防护指南", "")
        assert json.loads(row["warnings_json"]) == ["image_only"]
        assert json.loads(row["images_json"]) == [{"url": "/poster.jpg", "caption": None}]
    export_plan(repo, "w", tmp_path)
    assert pq.read_table(tmp_path / "articles.parquet").num_rows == 0


@pytest.mark.parametrize("source", ["workercn_grrb", "gmw_gmrb"])
@pytest.mark.parametrize("index,title", [*[("开放1" + sep + "2号门", "开放12号门")
                                           for sep in ("、", ".", ",", "，", "/", "-")],
                                         ("【暂停运营】地铁一号线", "地铁一号线"),
                                         ("【一线】甲", "甲"), ("工资增长1.5%", "工资增长15%"), ("增长15%", "增长15"),
                                         ("【北京】骑手之家", "【上海】骑手之家"), ("骑手之家", "")])
def test_wrong_paper_title(local, source, index, title):
    if source == "gmw_gmrb":
        url = "https://epaper.gmw.cn/gmrb/html/content/202612/13/content_32789.html"
        text = sample("gmw_article_2026_new.html").replace("法治活水润陇原", title)
    else:
        url = WORKER_URL
        text = sample("workercn_article_2026.html").replace("驿站里的对话", title)
    parsed = get_adapter(source, config=local).parse_article_html(text, url, index)
    assert parsed.quality_status == "needs_review" and "title_mismatch" in parsed.quality_warnings


@pytest.mark.parametrize("body", [
    ZERO + '<script>location\n.href =\n "/captcha"</script>',
    ZERO + '<meta http-equiv="Refresh" content="0; URL=/login">',
    ZERO + '<meta http-equiv="refresh" content="1;url=/verify">',
    "找不到和您的查询气候变化相符的报道",
    ZERO + '<script>location.href="/captcha"</script>',
    ZERO + '<script>window.location.replace("/login")</script>',
    ZERO + '<a href="content_12345.html">稿件</a>',
    ZERO + '<a href="nw.D110000zgqnb_2020.htm">稿件</a>',
    ZERO.replace("没有找到相应的记录", "没有找到相应的记录 另有 1 条结果"),
    "找不到和您的查询‘气候变化’相符的报道", "找不到和您的查询“气候变化”相符的报道",
])
async def test_zero_conflicting_evidence(local, body):
    with pytest.raises(ValueError):
        await cyol(local, CYOL, body)


@pytest.fixture
def history(repo, local):
    repo.create_plan("p", local, [replace(WINDOW, source_id=PEOPLE)])
    repo.commit_index_page(1, IndexPageResult(1, [RECORD], True))
    historical(repo, local, WALL)


def test_empty_replacement_keeps_body(repo, local, history):
    repo.db.execute("UPDATE articles SET content_raw='历史原文'")
    before = repo.db.execute("SELECT * FROM articles").fetchone()
    runner.reparse(repo, local, 1, PEOPLE)
    historical(repo, local, "<p>synthetic</p>")
    assert repo.db.execute("SELECT * FROM articles").fetchone() == before
    assert states(repo)[2:4] == ("needs_review", "needs_review") and states(repo)[-1] == 2
    assert repo.db.execute("SELECT 1 FROM attempts WHERE stage='parse' AND ref_id=2").fetchone()


@pytest.mark.parametrize("same", [True, False])
def test_quality_unresolved(repo, local, same):
    repo.create_plan("p", local, [replace(WINDOW, source_id=PEOPLE)])
    repo.commit_index_page(1, IndexPageResult(1, [RECORD], True))
    historical(repo, local, ARTICLE)
    repo.commit_parse_result(1, ParseResult("template", "2", body_text="有效正文", quality_status="accepted"), index_pk=1)
    if same:
        repo.commit_parse_result(1, ParseResult("template", "2", quality_status="needs_review"), index_pk=1)
        assert not dict(repo.export_queries(1))["articles"].fetchall()
        assert "accepted" not in repo.quality_counts(1)
        assert repo.quality_counts(1)["needs_review"] >= 1
    else:
        historical(repo, local, "<p>synthetic</p>")
        assert repo.quality_counts(1) == {"accepted": 1, "needs_review": 1}


def test_public_auth_preserved(repo, history):
    repo.db.execute("UPDATE url_targets SET canonical_url='https://paper.people.com.cn/public'")
    before = list(repo.db.iterdump())
    repo.mark_auth_snapshot(1, 1)
    assert list(repo.db.iterdump()) == before


def test_multiple_auth_stable(repo, local, history):
    historical(repo, local, WALL + "<!-- synthetic 2 -->")
    for _ in range(2):
        runner.reparse(repo, local, 1, PEOPLE)
        assert [r[0] for r in repo.db.execute("SELECT parse_status FROM snapshots ORDER BY snapshot_id")] == [
            "unavailable", "waiting_auth"]
        assert states(repo)[-1] == 2


def test_latest_wall_by_fetch_time(repo, local, history):
    historical(repo, local, WALL + "<!-- synthetic 2 -->")
    repo.db.execute("UPDATE snapshots SET fetched_at='2099-01-01' WHERE snapshot_id=1")
    for _ in range(2):
        runner.reparse(repo, local, 1, PEOPLE)
        assert states(repo)[-1] == 1
        assert repo.db.execute("SELECT parse_status FROM snapshots WHERE snapshot_id=2").fetchone()[0] == "unavailable"


def test_shared_refetched_failure(repo, local):
    url = "https://news.test/shared"
    a, b = [IndexRecordInput(k, k, original_url=url) for k in ("a", "b")]
    for number, records in enumerate(([a, b], [a]), 1):
        repo.create_plan(str(number), local, [replace(WINDOW, source_id="ringdata")])
        repo.commit_index_page(number, IndexPageResult(1, records, True))
    archive = HtmlArchive(local.paths.html_dir)
    for key, status in [(2, "needs_review"), (1, "accepted"), (2, "needs_review")]:
        path = archive.write_bytes(f"<p>synthetic {key}</p>".encode())
        snap = Snapshot(path, archive.read_decoded(path), 200, url, "article", False)
        sid = repo.commit_fetch_result(1, FetchResult("succeeded", 1, [snap]))
        repo.commit_parse_result(sid, ParseResult("test", str(key), body_text="正文", quality_status=status),
                                 index_pk=key)
    assert repo.quality_counts(1) == {"accepted": 1, "needs_review": 1}
    assert repo.quality_counts(2) == {"accepted": 1}


def test_quality_protected_same_key(repo, local):
    repo.create_plan("p", local, [replace(WINDOW, source_id=PEOPLE)])
    repo.commit_index_page(1, IndexPageResult(1, [RECORD], True))
    historical(repo, local, ARTICLE)
    repo.commit_parse_result(1, ParseResult("template", "1", body_text="正文", quality_status="accepted"), index_pk=1)
    historical(repo, local, "<p>synthetic</p>")
    assert repo.quality_counts(1) == {"accepted": 1, "needs_review": 1}
