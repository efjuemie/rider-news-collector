import json
from dataclasses import replace
from datetime import date
from pathlib import Path

import httpx
import pytest

from newscollector.archive import HtmlArchive
from newscollector.fetch.classifier import classify_page
from newscollector.index.base import IndexRecordInput
from newscollector.index.newspapers import get_adapter
from newscollector.index.newspapers.workercn import WorkerCNAdapter, article_url
from newscollector.index.planner import full_range_window
from newscollector.parse.pipeline import parse_html
from newscollector.parse.template_engine import extract

SOURCE = "workercn_grrb"
WINDOW = full_range_window("外卖骑手", date(2020, 1, 1), date(2026, 11, 30), SOURCE)


def sample(name):
    data = (Path(__file__).parents[1] / "fixtures/newspapers" / ("workercn_" + name)).read_bytes()
    assert len(data) <= 10240 and b"synthetic" in data
    return data


async def test_pages_and_cursor(repo, cfg, tmp_path):
    requests = []

    def respond(request):
        assert request.method == "GET"
        assert str(request.url).split("?")[0] == "https://www.workercn.cn/cms/front/paper/search"
        assert request.headers["referer"] == "https://www.workercn.cn/search/result.shtml"
        assert "Mozilla" in request.headers["user-agent"]
        assert dict(request.url.params) == dict(siteID="122", query="外卖骑手", pageIndex=str(len(requests)),
                                                pageSize="15", sort="date", startDate="2020-01-01",
                                                endDate="2026-11-30")
        requests.append(request)
        payload = json.loads(sample(f"search_p{len(requests)}.json"))
        if len(requests) == 1:
            item = payload["data"]["data"][0]
            items = [dict(item, id=f"grrb-20261130-5-{i}") for i in range(15)]
            payload["data"].update(total=16, data=items)
        return httpx.Response(200, json=payload)

    adapter = get_adapter(SOURCE, transport=httpx.MockTransport(respond), archive=HtmlArchive(tmp_path))
    pid = repo.create_plan("paper", cfg, [WINDOW])
    page = await adapter.fetch_page(WINDOW.keyword, WINDOW)
    assert page.reported_hits == 16 and page.page_size == 15 and not page.is_last
    assert page.next_page_state == {"page_no": 2, "page_index": 1}
    assert len(page.records) == 15
    record = page.records[0]
    assert record.title_raw == "驿站里的对话" and record.intro_title == "街巷观察"
    assert record.summary_raw == "检索片段：“外卖骑手”……"
    assert record.detail_url == "https://www.workercn.cn/papers/grrb/2026/11/30/5/news-1.html"
    assert record.original_url is None and record.carrier == "newspaper"
    assert adapter.validate_carrier(replace(record, paper_name="other")) == "website"
    assert adapter.validate_carrier(replace(record, detail_url="https://workercn.cn/news/x")) == "website"
    assert adapter.validate_carrier(replace(record, detail_url="https://fakeworkercn.cn/papers/grrb/x")) == "unknown"
    repo.commit_index_page(1, page)
    repo.commit_index_page(1, page)
    state = json.loads(repo.list_pending_windows(pid, SOURCE)[0]["pagination_state_json"])
    assert state == page.next_page_state
    row = repo.db.execute("SELECT * FROM index_records").fetchone()
    assert (row["source_id"], row["carrier"], row["author_raw"], row["edition_raw"]) == (
        SOURCE, "newspaper", "记者 甲", "5")
    last = await adapter.fetch_page(WINDOW.keyword, WINDOW, state)
    assert last.page_no == 2 and last.is_last and last.next_page_state is None
    assert last.records[0].detail_url.endswith("/2020/12/31/06/news-2.html")
    repo.commit_index_page(1, last)
    repo.commit_index_page(1, page)
    assert repo.db.execute("SELECT pagination_state_json FROM windows").fetchone()[0] is None


async def test_empty(tmp_path):
    async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda req: httpx.Response(200, content=sample("search_empty.json")))) as client:
        page = await WorkerCNAdapter(client, archive=HtmlArchive(tmp_path)).fetch_page("外卖骑手", WINDOW)
        assert not client.is_closed
    assert page.empty_confirmed and page.is_last and page.reported_hits == 0 and not page.records


@pytest.mark.parametrize("code,error", [(503, httpx.HTTPStatusError), (200, ValueError)])
async def test_error(code, error, tmp_path):
    adapter = WorkerCNAdapter(archive=HtmlArchive(tmp_path), transport=httpx.MockTransport(
        lambda req: httpx.Response(code, json={"status": 0, "message": "synthetic"})))
    with pytest.raises(error):
        await adapter.fetch_page("外卖骑手", WINDOW)


@pytest.mark.parametrize("year,key,intro,title,day,edition", [
    (2020, "grrb-20201231-06-1", "冬日走访", "雨夜里的约定", "2020年12月31日", "06版"),
    (2026, "grrb-20261130-5-0", "街巷观察", "驿站里的对话", "2026年11月30日", "05版"),
])
def test_pipeline(cfg, year, key, intro, title, day, edition):
    text = sample(f"article_{year}.html").decode()
    result = parse_html(text, article_url(key), title, cfg.templates)
    assert result.template_id == SOURCE and result.quality_status == "accepted"
    assert (result.intro_title, result.title, result.subtitle) == (intro, title, "听一名外卖骑手讲述")
    assert (result.author_raw, result.source_raw, result.published_at_raw, result.edition) == (
        "记者 甲", "《工人日报》", day, edition)
    assert result.paragraphs == [
        "他回忆：“听见那句‘路上慢点儿’，我才发现，雨已经停了。”",
        f"{year}年，街角的驿站换了招牌。傍晚６点，外卖骑手把车停在门前，摘下头盔，进屋接了一杯热水。",
        "“明天还来吗？”他点点头，在登记簿上写下了“Ａ区（１号门）”。",
    ]
    assert result.body_text == "\n".join(result.paragraphs)
    assert extract(text, "https://www.workercn.cn/news/story", cfg.templates) is None


def test_article_after_empty_body(cfg):
    url = article_url("grrb-20261214-5-2")
    text = sample("article_2026.html").decode()
    expected = parse_html(text, url, "驿站里的对话", cfg.templates)
    malformed = text.replace("</body>", "").replace("<body>", '<body>\n\n</body><div class="header">报头</div>')
    assert classify_page(url, url, 200, malformed) == "article"
    result = parse_html(malformed, url, "驿站里的对话", cfg.templates)
    assert (result.template_id, result.quality_status) == (SOURCE, "accepted")
    assert result.paragraphs == expected.paragraphs and len(result.paragraphs) == 3
    assert result.body_text == expected.body_text


def test_prose_after_empty_body_excludes_page_furniture():
    url = article_url("grrb-20261214-5-2")
    text = ('<!-- synthetic --><html><head><title>报纸</title></head><body></body>'
            '<header><form action="login">登录</form></header><nav>' + "导航" * 80 + '</nav>')
    assert classify_page(url, url, 200, text + "</html>") == "blocked_or_paywall"
    assert classify_page(url, url, 200, text + "<p>" + "骑手报道。" * 30 + "</p></html>") == "article"


async def test_round_trip(repo, cfg, tmp_path):
    def respond(request):
        name = "search_p1.json" if "search" in request.url.path else "article_2026.html"
        return httpx.Response(200, content=sample(name))

    adapter = WorkerCNAdapter(transport=httpx.MockTransport(respond), archive=HtmlArchive(tmp_path))
    repo.create_plan("restart", cfg, [WINDOW])
    repo.commit_index_page(1, await adapter.fetch_page(WINDOW.keyword, WINDOW))
    row = repo.db.execute("SELECT * FROM index_records").fetchone()
    record = IndexRecordInput(**{k: row[k] for k in row.keys() if k in IndexRecordInput.__dataclass_fields__})
    restarted = WorkerCNAdapter(transport=httpx.MockTransport(respond), archive=HtmlArchive(tmp_path))
    assert record.paper_name is None and restarted.validate_carrier(record) == "newspaper"
    assert (await restarted.resolve_detail(record)).parse_result.title == "驿站里的对话"
    id_only = replace(record, detail_url=None)
    assert restarted.validate_carrier(id_only) == "newspaper"
    assert (await restarted.resolve_detail(id_only)).detail_url == record.detail_url
    original = replace(record, original_url=record.detail_url, detail_url=None)
    assert restarted.validate_carrier(original) == "newspaper"
    assert (await restarted.resolve_detail(original)).parse_result.title == "驿站里的对话"


@pytest.mark.parametrize("count,total,number", [(0, 1, 1), (1, 16, 1), (1, 2, 1), (1, 17, 2)])
async def test_short_page(tmp_path, count, total, number):
    payload = json.loads(sample("search_p1.json"))
    data = payload["data"]
    data.update(total=total, pageIndex=number - 1, data=data["data"][:count])
    adapter = WorkerCNAdapter(archive=HtmlArchive(tmp_path),
                              transport=httpx.MockTransport(lambda req: httpx.Response(200, json=payload)))
    with pytest.raises(ValueError, match="Incomplete"):
        await adapter.fetch_page(WINDOW.keyword, WINDOW, {"page_no": number})
    if number == 1:
        with pytest.raises(ValueError, match="Incomplete"):
            await adapter.probe(WINDOW.keyword, WINDOW)


def test_nested_body(cfg):
    text = sample("article_2026.html").decode().replace(
        "<ul", '<div><p>前<strong>引</strong>\n下<script>脚本</script>文<style>样式</style>'
        '<noscript>提示</noscript>。<br>另起一段。</p></div><ul')
    result = parse_html(text, article_url("grrb-20261130-5-0"), templates=cfg.templates)
    assert result.paragraphs[:2] == ["前引下文。", "另起一段。"]
    assert len(result.paragraphs) == 5 and result.quality_status == "accepted"
    assert "脚本" not in result.body_html and "图片干扰" not in result.body_text
    assert result.author_raw == "记者 甲" and result.edition == "05版"


def test_layout_drift(cfg):
    text = sample("article_2026.html").decode().replace('id="ccontent" class="ccontent"', 'id="changed"')
    text = text.replace("邻篇导航", "邻篇导航" * 50).replace("图片干扰文字", "图片干扰文字" * 50)
    result = parse_html(text, article_url("grrb-20261130-5-0"), templates=cfg.templates)
    assert result.quality_status == "needs_review" and "template_miss" in result.quality_warnings
    assert "邻篇导航" not in result.body_text and "图片干扰" not in result.body_text


async def test_confirmed_website_is_not_a_paper():
    adapter = WorkerCNAdapter(transport=httpx.MockTransport(lambda req: pytest.fail("unexpected request")))
    key = "grrb-20261130-5-0"
    for url in (None, article_url(key)):
        record = IndexRecordInput(key, "标题", source_id=SOURCE, carrier="website", detail_url=url)
        assert adapter.validate_carrier(record) == "website"
        with pytest.raises(ValueError, match="paper detail"):
            await adapter.resolve_detail(record)


@pytest.mark.parametrize("attribute", ['id="ccontent"', 'class="ccontent"'])
def test_mixed_container(cfg, attribute):
    text = f"""<!-- synthetic --><html><body><div {attribute}>开头<br>第二行
        <p>段<strong>中</strong>话<script>脚本</script>。</p>尾文<div>分区<style>样式</style>
        <p>嵌套“‘原话’”</p>下文</div>结尾<noscript>提示</noscript>。</div></body></html>"""
    result = parse_html(text, article_url("grrb-20261130-5-0"), templates=cfg.templates)
    assert result.paragraphs == ["开头", "第二行", "段中话。", "尾文", "分区", "嵌套“‘原话’”", "下文", "结尾。"]
