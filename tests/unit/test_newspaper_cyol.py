import gzip
import json
from dataclasses import replace
from datetime import date
from pathlib import Path
from urllib.parse import parse_qsl

import httpx
import pytest
from typer.testing import CliRunner

from newscollector import cli
from newscollector.archive import HtmlArchive
from newscollector.index.base import IndexRecordInput, PaginationDrift
from newscollector.index.newspapers import get_adapter
from newscollector.index.planner import Window

SOURCE = "cyol_zgqnb"
WORD = "外卖骑手"
WINDOW = Window(WORD, date(2020, 12, 1), date(2026, 12, 1), source_id=SOURCE)
SEARCH = "http://sou.cyol.com/servlet/SearchServlet.do"
PC = "http://zqb.cyol.com/pc/content/202611/29/content_433533.html"
OLD = "http://zqb.cyol.com/html/2020-12/09/nw.D110000zgqnb_20201209_5-01.htm"
RECORD = IndexRecordInput("id", "", original_url=PC, publisher_raw="中国青年报")


def sample(name):
    raw = (Path(__file__).parents[1] / "fixtures/newspapers" / f"cyol_{name}.html").read_bytes()
    assert b"synthetic" in raw and len(raw) <= 15 * 1024
    return raw


def offline(tmp_path, raw, *, status=200, headers=None, **kwargs):
    def serve(request):
        assert "Chrome/131." in request.headers["User-Agent"]
        assert request.headers["Accept-Language"] == "zh-CN,zh;q=0.9"
        assert request.headers["Referer"]
        return httpx.Response(status, stream=httpx.ByteStream(raw), headers=headers)

    return get_adapter(SOURCE, transport=httpx.MockTransport(serve), archive=HtmlArchive(tmp_path), **kwargs)


@pytest.mark.parametrize("encoding", ["utf-8", "gbk"])
async def test_probe_form(tmp_path, cfg, encoding):
    assert cfg.newspapers[SOURCE]["request_encoding"] == "utf-8"
    cfg.newspapers[SOURCE]["request_encoding"] = encoding

    def serve(request):
        assert request.method == "POST" and str(request.url) == SEARCH
        assert request.headers["Content-Type"] == "application/x-www-form-urlencoded"
        assert dict(parse_qsl(request.content.decode("ascii"), keep_blank_values=True, encoding=encoding)) == {
            "op": "adv", "isall": "1", "allContentKey": WORD, "paperName": "中国青年报",
            "dateFrom": "2020-12-01", "dateEnd": "2026-11-30", "sort": "date",
            "siteID": "", "nodeID": "0", "pageNo": "1", "pager.offset": "0",
        }
        return httpx.Response(200, content=sample("search_p1"))

    adapter = get_adapter(SOURCE, config=cfg, archive=HtmlArchive(tmp_path), transport=httpx.MockTransport(serve))
    assert not adapter.capabilities().requires_browser
    probe = await adapter.probe(WORD, WINDOW)
    assert (probe.reported_hits, probe.record_count, probe.page_size, probe.is_last) == (22, 19, 20, False)
    assert not list(tmp_path.rglob("*.gz"))


async def test_resume_db_and_gbk(repo, cfg, tmp_path):
    repo.create_plan("cyol", cfg, [WINDOW])
    adapter = offline(tmp_path, sample("search_p1"))
    first = await adapter.fetch_page(WORD, WINDOW)
    assert len(first.records) == 19 and first.reported_hits is None
    paper, other = first.records[:2]
    assert paper.provider_id == "zgqnb:202611/29/content_433533" and paper.original_url == PC
    assert paper.title_raw == "贵阳云岩:骑手代表、委员走上社会治理大舞台"
    assert paper.summary_raw == "仅摘要：骑手出发。" and paper.date_raw == "2026-11-29"
    assert (paper.publisher_raw, other.publisher_raw) == ("中国青年报", "青年参考")
    assert first.records[2].publisher_raw is None
    repo.commit_index_page(1, first)
    state = json.loads(repo.db.execute("SELECT pagination_state_json FROM windows").fetchone()[0])
    assert state["seen_layouts"][paper.provider_id] == "both"
    assert state["seen_layouts"][other.provider_id] == "pc"
    assert state == dict(page_no=2, offset=20, raw_total=22, page_count=2, op="adv", paper_name="中国青年报",
                         date_from="2020-12-01", date_end="2026-11-30", sort="date", keyword=WORD,
                         seen_layouts=state["seen_layouts"], had_pad_dedup=True)
    rows = repo.db.execute("SELECT * FROM index_records ORDER BY index_pk LIMIT 2")
    for row, carrier in zip(rows.fetchall(), ["newspaper", "website"], strict=True):
        record = IndexRecordInput(**{k: row[k] for k in row.keys() if k in IndexRecordInput.__dataclass_fields__})
        assert adapter.validate_carrier(replace(record, publisher_raw=None)) == record.carrier == carrier

    def serve(request):
        form = dict(parse_qsl(request.content.decode()))
        assert request.method == "POST" and (form["pageNo"], form["pager.offset"]) == ("2", "20")
        assert form["allContentKey"] == WORD and form["dateEnd"] == state["date_end"]
        return httpx.Response(200, content=sample("search_p2_gbk"))

    fresh = get_adapter(SOURCE, archive=HtmlArchive(tmp_path), transport=httpx.MockTransport(serve))
    page = await fresh.fetch_page(WORD, WINDOW, state)
    assert page.is_last and page.next_page_state is None and page.reported_hits == 21
    old, channel = page.records
    assert old.provider_id == "zgqnb:2020-12/09/nw.D110000zgqnb_20201209_5-01"
    assert old.date_raw == "2020-12-09" and old.title_raw == "杭州20名外卖骑手获职业技能等级证书"
    assert channel.provider_id == "cyol:news.cyol.com/story.html" and channel.carrier == "website"
    repo.commit_index_page(1, page)
    assert repo.db.execute("SELECT count(*) FROM query_hits").fetchone()[0] == 21


async def test_first_dedup_on_last_page(repo, cfg, tmp_path):
    repo.create_plan("late", cfg, [WINDOW])
    raw = sample("search_p1").replace(b"pad/content", b"pc/content").replace(b"433533", b"433534", 1)
    first = await offline(tmp_path, raw).fetch_page(WORD, WINDOW)
    assert first.reported_hits is None and not first.next_page_state["had_pad_dedup"]
    repo.commit_index_page(1, first)
    pair = sample("search_p1").split(b"</tr>", 2)
    raw = b"</tr>".join(pair[:2]) + b"</tr></table>"
    raw = raw.replace(b"1-20", b"21-22").replace(b"433533", b"433500")
    last = await offline(tmp_path, raw).fetch_page(WORD, WINDOW, first.next_page_state)
    assert last.reported_hits == 21 and len(last.records) == 1
    repo.commit_index_page(1, last)
    assert tuple(repo.db.execute("SELECT reported_hits,status FROM windows").fetchone()) == (21, "succeeded")


@pytest.mark.parametrize("first_layout,second_layout", [("pc", "pad"), ("pad", "pc"), ("pc", "pc"), ("pad", "pad")])
async def test_cross_page_coverage(repo, cfg, tmp_path, first_layout, second_layout):
    repo.create_plan("split", cfg, [WINDOW])
    # Keep the first pair on page one and repeat a different article on page two.
    url = PC.replace("433533", "433531")
    raw = sample("search_p1").replace(url.encode(), url.replace("/pc/", f"/{first_layout}/").encode())
    first = await offline(tmp_path, raw).fetch_page(WORD, WINDOW)
    repo.commit_index_page(1, first)
    state = json.loads(repo.db.execute("SELECT pagination_state_json FROM windows").fetchone()[0])
    raw = sample("search_p2_gbk").replace(OLD.encode(), url.replace("/pc/", f"/{second_layout}/").encode())
    last = await offline(tmp_path, raw).fetch_page(WORD, WINDOW, state)
    if first_layout == second_layout:
        with pytest.raises(PaginationDrift, match="distinct coverage"):
            repo.commit_index_page(1, last)
        assert repo.db.execute("SELECT status FROM windows").fetchone()[0] == "needs_review"
        assert repo.db.execute("SELECT count(*) FROM index_pages").fetchone()[0] == 1
    else:
        repo.commit_index_page(1, last)
        assert tuple(repo.db.execute("SELECT status,reported_hits FROM windows").fetchone()) == ("succeeded", 20)
        assert repo.db.execute("SELECT count(DISTINCT index_pk) FROM query_hits").fetchone()[0] == 20


async def test_resume_bound_to_query(tmp_path):
    page = await offline(tmp_path, sample("search_p1")).fetch_page(WORD, WINDOW)
    requests = []
    adapter = get_adapter(SOURCE, transport=httpx.MockTransport(requests.append))
    with pytest.raises(PaginationDrift, match="Search keyword drifted during resume"):
        await adapter.fetch_page("外卖员", WINDOW, page.next_page_state)
    for field in ("keyword", "date_from", "date_end", "paper_name"):
        state = page.next_page_state.copy()
        del state[field]
        with pytest.raises(PaginationDrift):
            await adapter.fetch_page(WORD, WINDOW, state)
    assert requests == []


async def test_empty_and_drift(tmp_path):
    empty = sample("search_empty")
    page = await offline(tmp_path, empty).fetch_page(WORD, WINDOW)
    assert page.records == [] and page.is_last and page.empty_confirmed and page.reported_hits == 0
    for raw in (empty + "约有 1 项符合".encode(), sample("search_p1").replace(b"TableBody1", b"missing", 1)):
        with pytest.raises(PaginationDrift):
            await offline(tmp_path, raw).fetch_page(WORD, WINDOW)
    with pytest.raises(ValueError):
        await offline(tmp_path, b"<p>error</p>").fetch_page(WORD, WINDOW)
    first = await offline(tmp_path, sample("search_p1")).fetch_page(WORD, WINDOW)
    for change in (dict(raw_total=23), dict(page_count=3), dict(offset=0)):
        with pytest.raises(PaginationDrift):
            await offline(tmp_path, sample("search_p2_gbk")).fetch_page(WORD, WINDOW, first.next_page_state | change)


@pytest.mark.parametrize("detail", [False, True])
@pytest.mark.parametrize("status,error", [(503, httpx.HTTPStatusError), (200, ValueError)])
async def test_archive_before_errors(tmp_path, status, error, detail):
    raw = b"invalid gzip"
    adapter = offline(tmp_path, raw, status=status, headers={"Content-Encoding": "gzip"})
    with pytest.raises(error):
        await adapter.probe(WORD, WINDOW)
    assert not list(tmp_path.rglob("*.gz"))
    with pytest.raises(error):
        if detail:
            await adapter.resolve_detail(RECORD)
        else:
            await adapter.fetch_page(WORD, WINDOW)
    path, = tmp_path.rglob("*.gz")
    assert path.name.endswith(".gzip.html.gz") and gzip.decompress(path.read_bytes()) == raw


def test_title_edges_preserve_fullwidth_and_body():
    text = sample("article_2026_new").decode()
    titles = {"h1": "贵阳云岩：骑手“Ａ组”", "h2": "副标题（１）", "h3": "引题·甲\u200b乙"}
    for tag, title in titles.items():
        start = text.index(f"<{tag}>") + len(tag) + 2
        end = text.index(f"</{tag}>")
        text = text[:start] + "\u200b\ufeff" + title + "\ufeff\u200b" + text[end:]
    text = text.replace("Ａ区", "\u200bＡ区")
    article = get_adapter(SOURCE).parse_article_html(text, PC)
    assert (article.title, article.subtitle, article.intro_title) == tuple(titles.values())
    assert article.paragraphs[-1] == "\u200bＡ区的灯亮了，门口挂着“欢迎”二字。"


def test_carriers():
    adapter = get_adapter(SOURCE)
    for url in (PC, PC.replace("/pc/", "/pad/"), OLD):
        assert adapter.validate_carrier(replace(RECORD, original_url=url, publisher_raw=None)) == "newspaper"
    for label in ("青年参考", "青年作家报", "中青在线"):
        assert adapter.validate_carrier(replace(RECORD, publisher_raw=label)) == "website"
    for host in ("news", "qnck"):
        assert adapter.validate_carrier(replace(RECORD, original_url=PC.replace("zqb", host))) == "website"
    assert adapter.validate_carrier(replace(RECORD, original_url="https://example.org/")) == "unknown"
    assert not adapter.parse_article_html(sample("search_p1").decode(), PC).body_text


@pytest.mark.parametrize("encoding", ["utf-8", "gbk"])
@pytest.mark.parametrize("old", [True, False])
async def test_detail(tmp_path, encoding, old):
    url = OLD if old else PC
    raw = sample("article_2020_old" if old else "article_2026_new").decode().encode(encoding)
    adapter = offline(tmp_path, raw, headers={"Content-Type": f"text/html; charset={encoding}"})
    detail = await adapter.resolve_detail(replace(RECORD, original_url=None if old else PC, detail_url=OLD))
    assert detail.raw_bytes == raw and detail.final_url == url
    assert gzip.decompress(next(tmp_path.rglob("*.gz")).read_bytes()) == raw
    article = detail.parse_result
    assert (article.source_raw, article.edition, article.carrier) == ("中国青年报", "01版", "newspaper")
    if old:
        assert article.intro_title == "引题" and article.title == "杭州20名外卖骑手获职业技能等级证书"
        assert article.subtitle == "可享受政府培训补贴、积分落户加分政策"
        assert article.published_at_raw == "2020-12-09" and article.author_raw is None
        assert article.paragraphs == ["他说：“师傅叮嘱我，‘慢一点！’我记住了。”", "第１批骑手，领到了证书。", "来源：中国青年报"]
    else:
        assert article.intro_title == "贵州“共青团·伙伴计划”盘活存量资源扩大服务覆盖"
        assert article.title == "打造家门口的成长港湾" and article.subtitle == "副标题"
        assert article.published_at_raw == "2026-11-29"
        assert article.author_raw == "中青报·中青网记者 李雅娟 通讯员 蔡彩虹"
        assert article.paragraphs == ["她说：“孩子问我，‘今天还能来吗？’我说，‘当然！’”", "Ａ区的灯亮了，门口挂着“欢迎”二字。"]


@pytest.mark.parametrize("name,url", [("article_2020_old", OLD), ("article_2026_new", PC)])
async def test_detail_revalidates(tmp_path, name, url):
    raw = sample(name).replace("中国青年报".encode(), "青年作家报".encode())
    detail = await offline(tmp_path, raw).resolve_detail(replace(RECORD, original_url=url, carrier="newspaper"))
    assert (detail.parse_result.source_raw, detail.parse_result.carrier) == ("青年作家报", "website")


@pytest.mark.parametrize("name,url", [("article_2020_old", OLD), ("article_2026_new", PC)])
def test_body_boundaries(name, url):
    adapter = get_adapter(SOURCE)
    text = sample(name).decode()
    text = text.replace("<p>来源：中国青年报", "<p>上一版方案保留了原文。</p><p>来源：中国青年报")
    clean = adapter.parse_article_html(text, url)
    nav = ('<nav>导航</nav><div class="side nav">其他版面</div><p class="page-nav box">跳转</p>'
           '<p><a>上一篇</a> <a>下一篇</a></p><div>上一版 下一版</div><p>下一篇：其他报道</p>')
    if url == OLD:
        assert "上一版方案保留了原文。" in clean.paragraphs
        text = text.replace("<!--enpcontent-->", "<p>版面索引</p><!--enpcontent-->" + nav)
        text = text.replace("<!--/enpcontent-->", "<!--/enpcontent--><p>正文之外</p>")
    else:
        text = text.replace("</div></div></div>", nav + "<p>2026年11月29日 01版</p></div></div></div>")
    article = adapter.parse_article_html(text, url)
    assert article.paragraphs == clean.paragraphs
    assert "导航" not in article.body_html


def test_probe_cli(tmp_path, monkeypatch):
    adapter = offline(tmp_path, sample("search_p1"))
    monkeypatch.setattr(cli, "get_adapter", lambda source, **kwargs: adapter)
    result = CliRunner().invoke(cli.app, ["probe", "--source", SOURCE, "--keyword", WORD,
                                         "--start", "2020-12-01", "--end", "2026-11-30"])
    assert result.exit_code == 0
    report = json.loads(result.stdout)
    assert report["source_id"] == SOURCE and report["reported_hits"] == 22
    assert not list(tmp_path.rglob("*.gz"))
