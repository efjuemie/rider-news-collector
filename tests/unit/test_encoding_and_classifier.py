import codecs

import pytest

from newscollector.fetch.classifier import classify_page
from newscollector.fetch.encoding import decode_html, is_blocking_encoding_warning


@pytest.mark.parametrize("bom,encoding", [(b"", "utf-8"), (codecs.BOM_UTF8, "utf-8-sig")])
def test_comment_only_gbk(bom, encoding):
    raw = b'<meta charset="utf-8"><!--\xc8\xce\xb5\xcf-->'
    decoded = decode_html(bom + raw)
    assert decoded.encoding == encoding and not decoded.warnings
    assert decoded.text == raw.decode(errors="replace")


@pytest.mark.parametrize("comment", [b"<!--x--!>", b"<!-->", b"<!--->"])
def test_invalid_utf8_after_comment(comment):
    decoded = decode_html(comment + b"<p>abc\xff</p><!--tail-->", "charset=utf-8")
    assert "decode_failed:utf-8" in decoded.warnings
    assert any(map(is_blocking_encoding_warning, decoded.warnings))


@pytest.mark.parametrize("raw", [
    b'<div title="<!--">abc\xff</div><!--tail-->',
    b'<script>const v="<!--";</script><p>abc\xff</p><!--tail-->',
    b"<STYLE data-x='>'>/* <!-- */</STYLE><p>abc\xff</p><!--tail-->",
])
def test_false_comment_opener(raw):
    with pytest.raises(UnicodeDecodeError):
        raw.decode("utf-8")
    decoded = decode_html(raw, "charset=utf-8")
    assert "decode_failed:utf-8" in decoded.warnings
    assert any(w.startswith("replacement_char:") for w in decoded.warnings)
    assert "high_mojibake" in decoded.warnings


def test_fallback_replacement_outside_comments(monkeypatch):
    from newscollector.fetch import encoding

    from unittest.mock import Mock

    monkeypatch.setattr(encoding, "from_bytes", Mock(**{"return_value.best.return_value": None}))
    raw = b'<meta charset="utf-8"><p>\xff</p><!--\xc8\xce\xb5\xcf-->'
    decoded = decode_html(raw)
    assert "decode_failed:utf-8" in decoded.warnings
    assert "replacement_char:utf-8" in decoded.warnings


@pytest.mark.parametrize("name", ["gbk", "gb18030"])
def test_gb(name, fixture):
    decoded = decode_html(fixture(name))
    assert decoded.encoding == "gb18030"
    assert "“天气真好！”" in decoded.text
    if name == "gb18030":
        assert "𠀀骑手" in decoded.text


def test_priority(fixture):
    data = fixture("utf8")
    assert decode_html(data).text == data.decode()
    assert decode_html(codecs.BOM_UTF8 + data).text == data.decode()
    assert decode_html(data, "text/html; charset=latin1").text == data.decode("latin1")
    assert "encoding_conflict" in decode_html(data, "charset=latin1").warnings
    assert "encoding_conflict" in decode_html(fixture("gbk"), "charset=gb18030").warnings
    assert decode_html("ＡＢＣ，中文".encode()).text == "ＡＢＣ，中文"
    assert "high_mojibake" in decode_html("中�".encode(), "charset=utf-8").warnings


@pytest.mark.parametrize("name,host,code,kind", [
    ("utf8", "news.test", 200, "article"), ("brief", "news.test", 200, "article"),
    ("js", "news.test", 200, "js_shell"), ("wall", "news.test", 200, "blocked_or_paywall"),
    ("empty", "news.test", 200, "js_shell"), ("captcha", "news.test", 200, "blocked_or_paywall"),
    ("wechat", "mp.weixin.qq.com", 200, "blocked_or_paywall"),
    ("utf8", "www.toutiao.com", 200, "blocked_or_paywall"),
    ("utf8", "baijiahao.baidu.com", 200, "blocked_or_paywall"),
    ("404", "news.test", 404, "not_found"), ("404", "news.test", 200, "not_found"),
    ("home", "news.test", 200, "home_redirect"), ("js", "news.test", 429, "rate_limited"),
    ("js", "news.test", 503, "transient_error"), ("js", "news.test", None, "transient_error")])
def test_pages(fixture, name, host, code, kind):
    url = f"https://{host}/a"
    final = f"https://{host}/" if name == "home" else url
    assert classify_page(url, final, code, fixture(name).decode()) == kind


@pytest.mark.parametrize("name", ["xhtml", "evidence", "sms"])
def test_brief_and_footer(fixture, name):
    assert classify_page("a", "a", 200, fixture(name).decode()) == "article"


def test_short_gbk(fixture):
    decoded = decode_html(fixture("short_gbk"))
    assert decoded.text == "<p>骑手</p>" and "encoding_ambiguous" in decoded.warnings



def test_wall_after_teaser(fixture):
    assert classify_page("a", "a", 200, fixture("gated").decode()) == "blocked_or_paywall"



@pytest.mark.parametrize("word", ["骑手", "外卖", "送餐", "驿站", "美团"])
def test_gb2312_zones(fixture, word):
    text = fixture("short_gbk").decode("gbk").replace("骑手", word)
    decoded = decode_html(text.encode("gbk"))
    assert decoded.text == text and decoded.encoding == "gb18030"


@pytest.mark.parametrize("name", ["loginnews", "loginprompt", "loginform"])
def test_login_context(fixture, name):
    expected = "article" if name == "loginnews" else "blocked_or_paywall"
    assert classify_page("a", "a", 200, fixture(name).decode()) == expected



def test_login_with_long_article(fixture):
    assert classify_page("a", "a", 200, fixture("site_login").decode()) == "article"


@pytest.mark.parametrize("prompt", ["开通会员阅读全文", "付费阅读全文", "购买后查看全文",
                                   "请登录后查看全文", "本文为付费内容", "继续阅读请登录"])
def test_text_gate(fixture, prompt):
    text = fixture("loginprompt").decode().replace("请先登录后阅读", prompt)
    assert classify_page("a", "a", 200, text) == "blocked_or_paywall"


@pytest.mark.parametrize("tag,prompt", [("p", "付费阅读全文"), ("div", "开通会员阅读全文"),
                                        ("a", "购买后查看全文"), ("button", "请登录后查看全文"),
                                        ("span", "本文为付费内容"), ("p", "继续阅读 请登录")])
def test_preview_gate(fixture, tag, prompt):
    text = fixture("site_login").decode().replace("</article>", f"<{tag}>{prompt}</{tag}></article>")
    assert classify_page("a", "a", 200, text) == "blocked_or_paywall"


def test_gb_punctuation():
    text = "驿站，驿站！"
    decoded = decode_html(text.encode("gbk"))
    assert decoded.text == text and decoded.encoding == "gb18030"
    assert "encoding_ambiguous" in decoded.warnings



@pytest.mark.parametrize("mention", ["too many requests", "noaccess()", "系统繁忙", "访问过于频繁"])
def test_ordinary_article_mentions(mention):
    url = "https://news.test/story"
    body = f"<p>synthetic 报道中引用了提示“{mention}”。</p>" + "<p>这是文章中的普通内容。</p>" * 30
    assert classify_page(url, url, 200, f"<h1>服务恢复</h1><p>本报讯，用户曾看到“{mention}”。</p>") == "article"
    assert classify_page(url, url, 200, body) == "article"
    assert classify_page(url, url, 200, f"<article>{mention}</article>") == "article"
    assert classify_page(url, url, 429, body) == "rate_limited"
    assert classify_page(url, url, 401, body) == "waiting_auth"


@pytest.mark.parametrize("mention", ["too many requests", "系统繁忙", "访问过于频繁"])
def test_standalone_rate_prompt(mention):
    url = "https://news.test/story"
    assert classify_page(url, url, 200, f"<p>{mention}</p>") == "rate_limited"
    assert classify_page(url, url, 200, f"<title>{mention}</title><div>请稍后再试</div>") == "rate_limited"


def test_noaccess_definition_is_not_a_gate():
    url = "https://news.test/story"
    assert classify_page(url, url, 200, "<script>function noaccess(){}</script><p>synthetic</p>") == "article"
    assert classify_page(url, url, 200, '<body onload="noaccess()">') == "waiting_auth"
