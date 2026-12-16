import pytest

from newscollector import runner
from newscollector.fetch.encoding import Decoded, decode_html
from newscollector.parse import gne_engine, trafilatura_engine
from newscollector.parse.base import ParseResult
from newscollector.parse.pipeline import parse_html

URL = "https://news.test/a"


def test_template(fixture, monkeypatch):
    tpl = dict(id="local", domains=["news.test"], verified=True, title_xpath="//h1",
               body_xpath="//section", match_xpath="//section[@id='news']", remove_xpaths=["//aside"])
    text = fixture("template").decode()
    for change in (dict(verified=False), dict(domains=["x.test"]), dict(match_xpath="//missing")):
        assert parse_html(text, URL, templates=[tpl | change]).parser_name != "template"
    monkeypatch.setattr(trafilatura_engine, "extract", lambda *a: pytest.fail("unexpected main"))
    result = parse_html(text, URL, templates=[tpl])
    assert result.template_id == "local" and result.title == "简讯：骑手驿站"
    assert result.paragraphs == ["第一段：“听说‘有热水’。”", "第二段：全天开放。"]


@pytest.mark.parametrize("name", ["utf8", "brief"])
def test_main(fixture, monkeypatch, name):
    monkeypatch.setattr(gne_engine, "extract", lambda *a: pytest.fail("unexpected fallback"))
    result = parse_html(fixture(name).decode(), URL)
    assert result.parser_name == "trafilatura" and result.quality_status == "accepted"
    assert result.author_raw is result.published_at_raw is None
    if name == "utf8":
        assert "“刚才有人对我说‘慢一点，路上小心’，听了心里很暖。”" in result.body_text
        assert "Ａ区提供饮水，Ｂ区可以充电。" in result.body_text


def test_real_fallback(fixture):
    text = fixture("weak").decode()
    assert "返回首页" in trafilatura_engine.extract(text, URL).body_text
    result = parse_html(text, URL)
    assert result.parser_name == "gne" and result.quality_status == "accepted"
    assert result.author_raw is result.published_at_raw is None
    assert result.body_html and "‘欢迎光临’" in result.paragraphs[1]
    assert "返回首页" not in result.body_text


@pytest.mark.parametrize("title,body", [("其他消息", "字"*100), ("骑手服务站开放", "返回首页"+"字"*100), ("", "")])
def test_reasons(fixture, monkeypatch, title, body):
    monkeypatch.setattr(trafilatura_engine, "extract", lambda *args: ParseResult("main", "1", title=title, body_text=body))
    assert parse_html(fixture("weak").decode(), URL, "骑手服务站开放").parser_name == "gne"


def test_empty(fixture):
    assert parse_html("", URL).quality_status == "unavailable"
    assert parse_html(fixture("empty").decode(), URL).quality_status == "unavailable"


def test_no_date_inferred_from_url(fixture):
    result = parse_html(fixture("utf8").decode(), "https://news.test/2023/10/01/a.html")
    assert result.published_at_raw is None


@pytest.mark.parametrize("name,warning", [("summary", "summary_only"), ("comments", "comment_only")])
def test_no_body(fixture, name, warning):
    text = fixture(name).decode()
    result = parse_html(text, URL)
    assert result.quality_status == ("needs_review" if name == "summary" else "unavailable")
    assert warning in result.quality_warnings
    assert not result.body_text
    assert "网友评论" not in gne_engine.extract(text, URL).body_text


def test_evidence(fixture):
    text = fixture("evidence").decode()
    for engine in (gne_engine, trafilatura_engine):
        assert engine.extract(text, URL).published_at_raw is None
    result = parse_html(text, URL)
    assert result.published_at_raw is result.source_raw is None
    assert "网友评论" not in result.body_text
    assert "2021年10月1日" in result.body_text
    result = parse_html(fixture("metadata").decode(), URL)
    assert result.source_raw == "新华社"
    assert result.published_at_raw == "2026-09-10T12:30:00+08:00"


def test_bad_template(fixture):
    tpl = dict(id="bad", domains=["news.test"], verified=True, body_xpath="//h1")
    text = fixture("utf8").decode()
    assert parse_html(text, URL, templates=[tpl]).parser_name == "trafilatura"
    result = parse_html(text, URL, templates=[tpl | {"body_xpath": "["}])
    assert result.quality_status == "accepted" and "template_error" in result.quality_warnings


def test_primary_error(fixture, monkeypatch):
    def broken(*args):
        raise RuntimeError
    monkeypatch.setattr(trafilatura_engine, "extract", broken)
    result = parse_html(fixture("utf8").decode(), URL)
    assert result.parser_name == "gne" and "trafilatura_error" in result.quality_warnings



@pytest.mark.parametrize("name,date", [("jsonld", "2025-11-11"), ("time", "2025-11-12"),
                                       ("date", "2025年11月13日 10:00")])
def test_explicit_date(fixture, name, date):
    result = parse_html(fixture(name).decode(), URL)
    assert result.published_at_raw == date
    if name == "jsonld":
        assert result.source_raw == "新华社"



@pytest.mark.parametrize("name", ["prefix", "description", "camel", "commentlist", "titleonly"])
def test_exclude_non_articles(fixture, name):
    result = parse_html(fixture(name).decode(), URL)
    assert result.quality_status in ("needs_review", "unavailable")
    if name in ("prefix", "description", "camel"):
        assert result.quality_status == "needs_review" and "summary_only" in result.quality_warnings
    if name == "commentlist":
        assert "comment_only" in result.quality_warnings


@pytest.mark.parametrize("prefix", ["摘要:", "【摘要】", "内容摘要：", "内容提要:"])
def test_prefixes(fixture, prefix):
    result = parse_html(fixture("prefix").decode().replace("摘要：", prefix), URL)
    assert "summary_only" in result.quality_warnings and not result.body_text


def test_independent_article(fixture):
    result = parse_html(fixture("mixed").decode(), URL)
    assert result.quality_status == "accepted" and "摘要" not in result.body_text


@pytest.mark.parametrize("entity", ["VideoObject", "ImageObject", "Comment"])
def test_not_article_date(fixture, entity):
    assert parse_html(fixture("video").decode().replace("VideoObject", entity), URL).published_at_raw is None
    assert parse_html(fixture("event").decode(), URL).published_at_raw is None


@pytest.mark.parametrize("sep", ["。", "，", "；", "|", "（", " ", ",", ";"])
def test_source_boundary(fixture, sep):
    assert parse_html(fixture("source").decode().replace("。今日", sep+"今日"), URL).source_raw == "新华社"


@pytest.mark.parametrize("warning", ["encoding_ambiguous", "high_mojibake", "high_replacement_rate",
                                     "replacement_char:utf-8", "replacement_char_fallback", "decode_failed:utf-8"])
def test_encoding_review(fixture, warning, cfg):
    text = fixture("utf8").decode()
    result = parse_html(text, URL, encoding_warnings=[warning])
    assert result.quality_status == "needs_review" and warning in result.quality_warnings
    row = dict(source_id=None, observed_detail_url=None, detail_url=URL, title_raw=None, verified="website")
    parsed, _ = runner._parse(cfg, None, row, Decoded(text, "utf-8", [warning]), URL)
    assert parsed.quality_status == "needs_review" and warning in parsed.quality_warnings


@pytest.mark.parametrize("field", ["title", "body_text"])
def test_extracted_replacement(fixture, monkeypatch, cfg, field):
    def extract(*args):
        result = ParseResult("main", "1", title="骑手", body_text="正文" * 50, quality_status="accepted")
        setattr(result, field, getattr(result, field) + "\ufffd")
        return result

    text = fixture("utf8").decode()
    monkeypatch.setattr(trafilatura_engine, "extract", extract)
    result = parse_html(text, URL)
    monkeypatch.setattr(runner, "parse_html", extract)
    row = dict(source_id=None, observed_detail_url=None, detail_url=URL, title_raw=None, verified="website")
    parsed, _ = runner._parse(cfg, None, row, Decoded(text, "utf-8", []), URL)
    for article in (result, parsed):
        assert article.quality_status == "needs_review"
        assert article.quality_warnings.count("replacement_char_body") == 1


def test_declared_gb18030_after_utf8_failure(fixture):
    text = fixture("utf8").decode().replace("utf-8", "gb2312").replace("清晨", "𠀀清晨")
    decoded = decode_html(text.encode("gb18030"), "charset=utf-8")
    assert decoded.encoding == "gb18030" and decoded.text == text
    assert decoded.warnings == ["encoding_conflict"]
    result = parse_html(decoded.text, URL, encoding_warnings=decoded.warnings)
    assert result.quality_status == "accepted" and "𠀀清晨" in result.body_text


def test_invalid_article_bytes(fixture):
    raw = fixture("utf8").replace(b"<p>", b"<p>\xff", 1) + b"<!-- synthetic -->"
    decoded = decode_html(raw)
    assert "decode_failed:utf-8" in decoded.warnings
    assert parse_html(decoded.text, URL, encoding_warnings=decoded.warnings).quality_status == "needs_review"



@pytest.mark.parametrize("name", ["nested_summary", "repeated_heading"])
def test_no_independent_body(fixture, name):
    result = parse_html(fixture(name).decode(), URL)
    assert result.quality_status in ("needs_review", "unavailable")
    if name == "nested_summary":
        assert "summary_only" in result.quality_warnings



@pytest.mark.parametrize("state", ["no-comments", "comments-closed", "has-comments", "comments-open",
                                   "allow-comments", "comment-enabled", "comment-disabled"])
@pytest.mark.parametrize("tag", ["article", "div"])
def test_comment_state(fixture, state, tag):
    from newscollector.fetch.classifier import classify_page
    text = fixture("utf8").decode().replace("<article>", f'<{tag} class="news {state}">').replace("</article>", f"</{tag}>")
    assert classify_page(URL, URL, 200, text) == "article"
    result = parse_html(text, URL)
    assert result.quality_status == "accepted" and "清晨" in result.body_text
    assert "清晨" in gne_engine.extract(text, URL).body_text


@pytest.mark.parametrize("token", ["comment", "comments", "comment-list", "commentBox", "comment-area",
                                    "comment-section", "comment-wrap", "comments-area", "reply-list", "discuss-list"])
def test_comment_tokens(fixture, token):
    text = fixture("commentlist").decode().replace('id="commentList"', f'class="news {token}"')
    assert "comment_only" in parse_html(text, URL).quality_warnings


def test_label_summary(fixture):
    result = parse_html(fixture("label_summary").decode(), URL)
    assert result.quality_status == "needs_review" and "summary_only" in result.quality_warnings


@pytest.mark.parametrize("container", ["footer", "aside", "nav", "site-footer", "sidebar", "aside-list",
                                       "related", "recommend", "hot", "rank", "widget"])
def test_secondary_dates(fixture, container):
    text = fixture("side_date").decode()
    if container in ("footer", "aside", "nav"):
        text = text.replace("footer", container)
    else:
        text = text.replace("<footer>", f'<div class="{container}">').replace("</footer>", "</div>")
    assert parse_html(text, URL).published_at_raw is None


@pytest.mark.parametrize("label", ["最后更新", "更新时间"])
def test_update_not_publication(fixture, label):
    text = fixture("updated").decode().replace("最后更新", label)
    assert parse_html(text, URL).published_at_raw is None


@pytest.mark.parametrize("container", ["content", "plain", "article-body", "content date"])
def test_div_event_without_paragraph(fixture, container):
    text = fixture("div_event").decode().replace("<p>", "").replace("</p>", "")
    assert parse_html(text.replace('class="content"', f'class="{container}"'), URL).published_at_raw is None


@pytest.mark.parametrize("container", ["pubtime", "publish", "meta", "byline", "date"])
def test_metadata_time(fixture, container):
    text = fixture("div_event").decode().replace('class="content"', f'class="{container}"')
    assert parse_html(text, URL).published_at_raw is None
    assert parse_html(text.replace("，项目开始筹建。", ""), URL).published_at_raw == "2021-10-01"


@pytest.mark.parametrize("attr", ['itemprop="datePublished"', 'class="publish-time"', 'id="pubtime"'])
def test_explicit_time_in_paragraph(fixture, attr):
    text = fixture("div_event").decode().replace("<time ", f"<time {attr} ")
    assert parse_html(text, URL).published_at_raw == "2021-10-01"


def test_pure_publication_line(fixture):
    text = fixture("div_event").decode().replace("<p>", "<p>发布时间：").replace("，项目开始筹建。", "")
    assert parse_html(text, URL).published_at_raw == "2021-10-01"

