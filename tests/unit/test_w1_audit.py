"""Synthetic offline regressions for the W1 audit."""
import gzip
import json
import re
from dataclasses import replace
from datetime import date

import httpx
import pytest

from newscollector.index.base import IndexRecordInput
from newscollector.index.newspapers.people_cn import PeopleCnAdapter, classify_people_cn_provenance
from newscollector.index.newspapers.web_common import stable_provider_id
from newscollector.monitor import people_cn_provenance_summary
from newscollector.parse.pipeline import parse_html
from newscollector.runner import run_plan
from test_website_people_cn import ARTICLE, FIX, SITE, TITLE, URL, WINDOW, db, local, offline, search, subset

RECORD = IndexRecordInput("3", TITLE, original_url=URL.replace("-0.", "-3."), date_raw="2025-01-16")
DAY = replace(WINDOW, start_date=date(2025, 1, 16), end_exclusive=date(2025, 1, 17))


@pytest.mark.parametrize("text", [ARTICLE, ARTICLE.replace("rm_txt", "unmatched")])
def test_ringdata_scope(local, text):
    result = parse_html(text, URL, TITLE, local.templates)
    assert result.source_id in (None, "ringdata") and result.template_id is None
    assert "template_miss" not in result.quality_warnings


@pytest.mark.parametrize("message", ["验证码", "滑动验证", "安全验证", "当前用户较多", "访问过于频繁"])
async def test_escaped_restriction(local, message):
    text = json.dumps(dict(search("empty"), message=message))
    transport = httpx.MockTransport(lambda _: httpx.Response(200, text=text))
    async with PeopleCnAdapter(config=local, transport=transport) as adapter:
        page = await adapter.fetch_page(WINDOW.keyword, WINDOW)
    assert not page.empty_confirmed and page.status in ("waiting_auth", "retry_wait", "blocked_or_paywall")


@pytest.mark.parametrize("text,url,warning", [
    (ARTICLE, URL.replace("-0.", "-4."), "article_id_mismatch"),
    (ARTICLE.replace("</head>", '<meta name="contentid" content="4"></head>'), RECORD.original_url, "article_id_mismatch"),
    (re.sub(r'<meta name="publishdate"[^>]+>|<div class="channel">.*?</div>', "", ARTICLE),
     RECORD.original_url, "missing_publish_date"),
    (ARTICLE.replace("rm_txt_con", "photo-slider").replace("<p>", '<p class="caption">'),
     RECORD.original_url, "image_only"),
    (ARTICLE, RECORD.original_url.replace("society.", "pic."), "image_only"),
    (ARTICLE.replace("<p>", "<video></video><p>", 1).replace("</p>\n<p>", ""),
     RECORD.original_url, "video_only"),
])
def test_article_rejections(local, text, url, warning):
    result = PeopleCnAdapter(config=local).parse_article_html(text, url, record=RECORD)
    assert result.quality_status == "needs_review" and warning in result.quality_warnings


@pytest.mark.parametrize("cut", [0, 3])
def test_summary(local, cut):
    adapter = PeopleCnAdapter(config=local)
    original = adapter.parse_article_html(ARTICLE, RECORD.original_url, record=RECORD)
    summary = original.body_text.replace("\n", "&nbsp;").replace("骑手", "<em>骑手</em>")
    record = replace(RECORD, summary_raw=summary[:len(summary)-cut] + "…")
    result = adapter.parse_article_html(ARTICLE, RECORD.original_url, record=record)
    assert result.quality_status == "needs_review" and "summary_only" in result.quality_warnings
    assert result.paragraphs == original.paragraphs and len(result.paragraphs) == 2


@pytest.mark.parametrize("change", [dict(url=" "), dict(displayTime=1736988120), dict(title=""), dict(id="n0")])
async def test_invalid_page_atomic(local, db, change):
    payload = subset(2)
    payload["data"]["records"][1].update(change)
    pid = db.create_plan("bad", local, [WINDOW])
    await run_plan(db, local, pid, max_articles=0, **offline(local, lambda _: httpx.Response(200, json=payload)))
    assert db.window_stats(pid) == {"needs_review": 1}
    for table in ("index_records", "index_pages", "query_hits", "url_targets"):
        assert not db.db.execute(f"SELECT 1 FROM {table}").fetchone()


@pytest.mark.parametrize("window", [WINDOW, DAY])
async def test_observed_cap(local, db, window):
    payload = search()
    payload["data"]["pages"] = 1
    pid = db.create_plan("cap", local, [window])
    await run_plan(db, local, pid, max_pages=1, max_articles=0,
                   **offline(local, lambda _: httpx.Response(200, json=payload)))
    if window == WINDOW:
        assert db.window_stats(pid) == {"split": 1, "pending": 2}
        assert not db.db.execute("SELECT 1 FROM index_pages").fetchone()
    else:
        assert db.window_stats(pid) == {"partial_capacity": 1}
        assert db.db.execute("SELECT reported_hits FROM windows").fetchone()[0] == 11
        assert db.db.execute("SELECT count(*) FROM query_hits").fetchone()[0] == 10


def test_source_evidence(local):
    adapter = PeopleCnAdapter(config=local)
    text = re.sub('<div class="channel">.*?</div>', "", ARTICLE)
    result = adapter.parse_article_html(text.replace("<p>", "<p>来源：人民日报</p><p>"), URL)
    assert not result.source_raw
    nested = text.replace("<p>", '<p><span class="channel">来源：人民日报</span></p><p>')
    assert not adapter.parse_article_html(nested, URL).source_raw
    result = adapter.parse_article_html(ARTICLE.replace("人民网－人民日报", "人民日报 海外版"), URL)
    assert classify_people_cn_provenance(None, result.source_raw, URL) == "peoples_daily_overseas"


@pytest.mark.parametrize("origin", ["", "人民网"])
async def test_local_channel(local, db, origin):
    payload = subset()
    payload["data"]["records"][0].update(originName=origin, belongsName="河北频道#新闻")
    pid = db.create_plan("local", local, [WINDOW])
    await run_plan(db, local, pid, **offline(local, lambda req: httpx.Response(200, json=payload)
                   if req.method == "POST" else httpx.Response(200, text=ARTICLE.replace("－人民日报", ""))))
    assert db.db.execute("SELECT publisher_raw FROM index_records").fetchone()[0] == "河北频道"
    assert people_cn_provenance_summary(db, pid)["by_provenance"]["people_cn_local"]["accepted_articles"] == 1


@pytest.mark.parametrize("paper", ["rmrb", "rmrbhwb"])
def test_edition(local, paper):
    adapter = PeopleCnAdapter(config=local)
    text = (FIX / "people_cn_paper.html").read_text("utf-8-sig")
    url = f"https://paper.people.com.cn/{paper}/2025/a.html"
    result = adapter.parse_article_html(text, url)
    assert result.quality_status == "accepted" and result.edition == "第01版：要闻"
    assert result.carrier == "newspaper"
    modern = ARTICLE.replace("</head>", '<meta name="edition" content="第02版"></head>')
    assert adapter.parse_article_html(modern, url).carrier == "newspaper"
    assert adapter.parse_article_html(text.replace("edition", "other"), url).carrier == "website"
    assert adapter.parse_article_html(text, URL).carrier == "website"


async def test_redirect_identity_in_runner(local, db):
    pid = db.create_plan("redirect-id", local, [WINDOW])

    def respond(req):
        if req.method == "POST":
            return httpx.Response(200, json=subset())
        if str(req.url) == URL:
            return httpx.Response(302, headers={"Location": URL.replace("-0.", "-4.")})
        return httpx.Response(200, text=ARTICLE)

    await run_plan(db, local, pid, **offline(local, respond))
    status, warnings = db.db.execute("SELECT quality_status,warnings_json FROM articles").fetchone()
    assert status == "needs_review" and "article_id_mismatch" in warnings


async def test_sensitive_redirect(local, db, caplog):
    pid = db.create_plan("redirect", local, [WINDOW])

    def respond(req):
        if req.method == "POST":
            return httpx.Response(200, json=subset())
        assert req.url.host == "society.people.com.cn"
        return httpx.Response(302, content=b"safe evidence", headers={
            "Location": "https://outside.test/a?token=synthetic-secret"})

    await run_plan(db, local, pid, **offline(local, respond))
    assert tuple(db.db.execute("SELECT fetch_status,last_error FROM url_targets").fetchone()) == (
        "needs_review", "external_host_redirect")
    status, path = db.db.execute("SELECT parse_status,raw_path FROM snapshots").fetchone()
    assert status == "needs_review" and gzip.decompress((local.paths.html_dir / path).read_bytes()) == b"safe evidence"
    assert "synthetic-secret" not in caplog.text + "".join(db.db.iterdump())


async def test_redirect_echo_is_not_archived(local, db):
    pid = db.create_plan("echo", local, [WINDOW])
    redirect = httpx.Response(302, text="Redirecting with synthetic-secret",
                              headers={"Location": "https://outside.test/a?token=synthetic-secret"})
    await run_plan(db, local, pid, **offline(local, lambda req: httpx.Response(200, json=subset())
                   if req.method == "POST" else redirect))
    assert db.db.execute("SELECT last_error FROM url_targets").fetchone()[0] == "external_host_redirect"
    assert "synthetic-secret" not in "".join(db.db.iterdump())
    for path in local.paths.html_dir.rglob("*.gz"):
        assert b"synthetic-secret" not in gzip.decompress(path.read_bytes())


def test_volatile_params():
    for key in ("_", "t", "timestamp", "spm", "from", "isappinstalled", "utm_campaign"):
        assert stable_provider_id(SITE, URL + f"?{key}=123") == stable_provider_id(SITE, URL + f"?{key}=124")
    for key in ("id", "docid", "contentId", "article_id", "aid"):
        assert stable_provider_id(SITE, URL + f"?{key}=1") != stable_provider_id(SITE, URL + f"?{key}=2")
