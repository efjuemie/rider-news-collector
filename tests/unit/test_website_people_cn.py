"""Offline W1 checks. All HTTP responses are synthetic."""
import asyncio
import json
import shutil
from contextlib import closing
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from newscollector.cli import _show_auth, app
from newscollector.config import load_config
from newscollector.db.repository import Repository
from newscollector.fetch.encoding import decode_html
from newscollector.index.base import IndexRecordInput, PaginationDrift
from newscollector.index.newspapers import get_adapter, list_all_sources, list_sources, list_website_sources
from newscollector.index.newspapers.people_cn import PeopleCnAdapter, classify_people_cn_provenance
from newscollector.index.newspapers.web_common import (detect_restriction, extract_iso_date, stable_provider_id,
                                                      validate_official_url)
from newscollector.index.planner import Window
from newscollector.monitor import plan_audit_summary, render
from newscollector.runner import run_plan

FIX = Path(__file__).parents[1] / "fixtures/websites"
SITE = "people_cn"
CONFIG = "config/rider_four_websites.yaml"
WINDOW = Window("外卖骑手", date(2025, 1, 1), date(2025, 2, 1), source_id=SITE)
URL = "https://society.people.com.cn/n1/2025/0116/c1-0.html"
TITLE = "100名外卖骑手走进驿站"
ARTICLE = (FIX / "people_cn_article_2025_pd.html").read_text("utf8")


@pytest.fixture
def local(tmp_path):
    shutil.copytree("config", tmp_path / "config")
    cfg = load_config(tmp_path / CONFIG)
    return replace(cfg, fetch=replace(cfg.fetch, per_host_min_interval_seconds=0))


@pytest.fixture
def db(local):
    with closing(Repository(local.paths.db_path)) as repo:
        yield repo


def search(page="p1"):
    return json.loads((FIX / f"people_cn_search_{page}.json").read_bytes())


def subset(count=1):
    body = search()
    body["data"].update(pages=1, total=count, records=body["data"]["records"][:count])
    return body


def offline(config, handler):
    transport = httpx.MockTransport(handler)
    return dict(adapter_factory=lambda source: get_adapter(source, config=config, transport=transport),
                downloader_transport=transport)


def test_registry_and_helpers():
    assert len(list_sources()) == 4 and SITE in list_website_sources()
    assert list_all_sources() == list_sources() + list_website_sources()
    assert stable_provider_id(SITE, URL, " 42 ") == "42"
    assert len(stable_provider_id(SITE, URL).split(":")[1]) == 24
    assert validate_official_url(URL, ["people.com.cn"])
    assert validate_official_url(URL, [], exact_hosts=["society.people.com.cn"])
    for host in ("evilpeople.com.cn", "people.com.cn.evil.test", "user@people.com.cn"):
        assert not validate_official_url("https://" + host, ["people.com.cn"])
    for host in ("127.0.0.1", "10.0.0.1", "169.254.0.1", "[::1]", "240.0.0.1"):
        assert not validate_official_url("https://" + host, [], exact_hosts=[host])
    for url in ("javascript:alert(1)", "file://people.com.cn/file"):
        assert not validate_official_url(url, ["people.com.cn"])
    for value in ("2025年01月16日", "2025-1-16", "2025/01/16", "2025.01.16"):
        assert extract_iso_date(value) == "2025-01-16"
    assert detect_restriction(200, '<div id="root"></div><script>load()</script>')


@pytest.mark.parametrize("status,text", [(403, ""), (429, ""), (503, ""), (200, "WAF 验证码"),
                                         (200, "当前用户较多，请稍后重试"), (200, ""), (200, "not json"),
                                         (200, '{"code":"1"}'), (200, '{"code":"0","data":{}}')])
async def test_broken_search(local, status, text):
    transport = httpx.MockTransport(lambda _: httpx.Response(status, text=text))
    async with PeopleCnAdapter(config=local, transport=transport) as adapter:
        page = await adapter.fetch_page(WINDOW.keyword, WINDOW)
        assert page.status != "succeeded" and not page.empty_confirmed
    assert list((local.paths.html_dir / "index").rglob("*.gz"))


async def test_pages(local):
    replies = [search(), search("p2"), search("empty")]
    requests = []

    def handle(req):
        requests.append(req)
        return httpx.Response(200, json=replies.pop(0))

    async with PeopleCnAdapter(config=local, transport=httpx.MockTransport(handle)) as adapter:
        first = await adapter.fetch_page(WINDOW.keyword, WINDOW)
        second = await adapter.fetch_page(WINDOW.keyword, WINDOW, first.next_page_state)
        empty = await adapter.probe("zqxvkm987654不存在词", WINDOW)
    req = requests[0]
    assert req.method == "POST" and str(req.url) == "http://search.people.cn/search-platform/front/search"
    assert req.headers["Origin"] == "http://search.people.cn"
    assert req.headers["Referer"] == "http://search.people.cn/s"
    assert "Chrome/131.0.0.0" in req.headers["User-Agent"]
    assert req.headers["Accept-Encoding"] == "identity"
    assert req.headers["Accept-Language"] == "zh-CN,zh;q=0.9"
    assert req.headers["Content-Type"] == "application/json;charset=UTF-8"
    assert req.headers["Accept"] == "application/json, text/plain, */*"
    assert json.loads(req.content) == dict(key=WINDOW.keyword, page=1, limit=10, hasTitle=True, hasContent=True,
                                            type=0, isFuzzy=False, sortType=0, belongsId=[],
                                            startTime=1735660800000, endTime=1738339199999)
    assert first.reported_hits == 11 and not first.is_last and second.is_last and len(second.records) == 1
    assert empty.empty_confirmed and empty.is_last and empty.reported_hits == 0
    record = first.records[0]
    assert (record.title_raw, record.date_raw, record.original_url) == (TITLE, "2025-01-16", URL)
    assert record.summary_raw == "骑手说：“ＡＢＣ。”" and record.carrier == "website"


@pytest.mark.parametrize("code,text", [
    (403, '{"rule_id":"80001","error_403_type":"cli_ip","message":"请稍后重试"}'),
    (200, (FIX / "people_cn_waf_rule80001.html").read_text("utf8")),
])
async def test_hard_block_precedes_rate_limit(local, code, text):
    transport = httpx.MockTransport(lambda _: httpx.Response(code, text=text))
    async with PeopleCnAdapter(config=local, transport=transport) as adapter:
        page = await adapter.fetch_page(WINDOW.keyword, WINDOW)
    assert page.status == "waiting_auth" and "rule_id=80001" in page.error_msg


@pytest.mark.parametrize("code,text,status", [
    (403, "Forbidden", "waiting_auth"), (200, "<html>验证码</html>", "waiting_auth"),
    (403, '{"error_403_type":"cli_ip"}', "retry_wait"), (500, "error", "retry_wait"),
])
async def test_restricted_bootstrap(local, code, text, status):
    calls = []

    def serve(request):
        calls.append(request.method)
        return httpx.Response(code, text=text)

    async with PeopleCnAdapter(config=local) as adapter:
        adapter.client = httpx.AsyncClient(transport=httpx.MockTransport(serve))
        page = await adapter.fetch_page(WINDOW.keyword, WINDOW)
        assert calls == ["GET"] and page.status == status
        assert not adapter._bootstrapped


def test_search_headers(local):
    for site in ("chinanews", "xinhua_net", "cctv_web"):
        assert get_adapter(site, config=local)._search_headers() == {"Accept-Encoding": "identity"}
    headers = PeopleCnAdapter(config=local)._search_headers()
    assert "Chrome/" in headers["User-Agent"] and headers["Accept-Language"] == "zh-CN,zh;q=0.9"


async def test_session_bootstrap(local):
    calls = []

    def serve(req):
        calls.append(req.method)
        if req.method == "GET":
            assert str(req.url) == "http://search.people.cn/s/"
            return httpx.Response(200, text="search", headers={"Set-Cookie": "__jsluid_h=synthetic; Path=/"})
        assert req.headers["Cookie"] == "__jsluid_h=synthetic"
        return httpx.Response(200, json=subset())

    async with PeopleCnAdapter(config=local, transport=httpx.MockTransport(serve)) as adapter:
        await adapter._ensure_session()
        await adapter._ensure_session()
        await adapter.fetch_page(WINDOW.keyword, WINDOW)
    assert calls == ["GET", "POST"]


@pytest.mark.parametrize("message", ["访问已被拒绝", "Access Denied"])
async def test_explicit_denial_precedes_cli_ip(local, message):
    response = httpx.Response(403, json={"error_403_type": "cli_ip", "message": message})
    async with PeopleCnAdapter(config=local, transport=httpx.MockTransport(lambda _: response)) as adapter:
        page = await adapter.fetch_page(WINDOW.keyword, WINDOW)
    assert page.status == "waiting_auth" and page.error_msg.startswith("access_denied:")


@pytest.mark.parametrize("code,body,delay", [
    (403, '{"error_403_type":"cli_ip"}', None),
    (403, (FIX / "people_cn_waf_cli_ip.html").read_text("utf8"), None),
    (403, "创宇盾 请稍后重试", "23"),
    (200, (FIX / "people_cn_waf_cli_ip.html").read_text("utf8"), None),
])
async def test_waf_cooldown(local, code, body, delay):
    headers = {"Content-Type": "text/html"}
    if delay:
        headers["Retry-After"] = delay
    replies = iter([httpx.Response(code, text=body, headers=headers), httpx.Response(200, json=subset())])
    async with PeopleCnAdapter(config=local, transport=httpx.MockTransport(lambda _: next(replies))) as adapter:
        page = await adapter.fetch_page(WINDOW.keyword, WINDOW)
        assert page.status == "retry_wait" and page.headers == {"Retry-After": delay or "15"}
        assert page.error_msg == f"waf_rate_limit: cli_ip (HTTP {code})"
        assert (await adapter.fetch_page(WINDOW.keyword, WINDOW)).records


async def test_waf_retry_checkpoint(local, db):
    pid = db.create_plan("cooldown", local, [WINDOW])
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    replies = iter([httpx.Response(403, json={"error_403_type": "cli_ip"}), httpx.Response(200, json=subset())])
    options = offline(local, lambda _: next(replies))
    report = await run_plan(db, local, pid, max_pages=1, max_articles=0, clock=lambda: now, **options)
    assert not report["auth_diagnostics"] and db.window_stats(pid) == {"retry_wait": 1}
    assert datetime.fromisoformat(report["next_retry_at"]) == now + timedelta(seconds=15)
    now += timedelta(seconds=16)
    await run_plan(db, local, pid, resume=True, max_articles=0, clock=lambda: now, **options)
    assert db.window_stats(pid) == {"succeeded": 1}


@pytest.mark.parametrize("text,reason", [("疑似黑客攻击", "access_denied"),
                                         ("创宇盾 请稍后重试 验证码", "captcha_required"),
                                         ("创宇盾 请稍后重试 请登录", "login_expired")])
async def test_waf_manual_review(local, text, reason):
    transport = httpx.MockTransport(lambda _: httpx.Response(403, text=text))
    async with PeopleCnAdapter(config=local, transport=transport) as adapter:
        page = await adapter.fetch_page(WINDOW.keyword, WINDOW)
    assert page.status == "waiting_auth" and page.error_msg.startswith(reason)


def test_waf_block_retry_resume(local, db, tmp_path, monkeypatch, capsys):
    pid = db.create_plan("r2's", local, [WINDOW])
    config = tmp_path / CONFIG
    body = (FIX / "people_cn_waf_rule80001.html").read_text("utf8")
    options = offline(local, lambda _: httpx.Response(403, text=body))
    for resume in (False, True):
        report = asyncio.run(run_plan(db, local, pid, resume=resume, config_path=config, **options))
        info, = report["auth_diagnostics"]
        assert (info["source"], info["stage"], info["auth_reason"]) == (SITE, "index", "access_denied")
        assert info["status_code"] == 403 and info["article_title"] == WINDOW.keyword
        assert info["inspect_url"] == local.newspapers[SITE]["search_url"]
        assert info["window_id"] == db.db.execute("SELECT window_id FROM windows").fetchone()[0]
        assert info["page_no"] == 1
        assert info["detail"] == "access_denied: cloudwaf rule_id=80001 (HTTP 403)"
        assert info["check_command"] is None
        common = "--plan 'r2''s' --source people_cn"
        suffix = " --config '" + str(config).replace("'", "''") + "'"
        assert info["resume_commands"] == [
            f"python -m newscollector retry {common} --stage index --reason waiting_auth" + suffix,
            f"python -m newscollector resume {common}" + suffix]
    _show_auth(info)
    output = capsys.readouterr().err
    assert "【people_cn 已暂停】" in output and info["detail"] in output
    assert "198.51.100.1" not in output and "synthetic-secret" not in output
    args = ["--plan", "r2's", "--source", SITE, "--config", str(config)]
    cli = CliRunner()
    result = cli.invoke(app, ["retry", *args, "--stage", "index", "--reason", "waiting_auth"])
    assert result.exit_code == 0 and db.window_stats(pid) == {"pending": 1}
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json=subset()))
    monkeypatch.setattr("newscollector.runner.get_adapter", lambda *a, **kw: PeopleCnAdapter(transport=transport, **kw))
    result = cli.invoke(app, ["resume", *args, "--max-articles", "0"])
    assert result.exit_code == 0, (result.output, result.exception)
    assert db.window_stats(pid) == {"succeeded": 1}


async def test_inspect_url_redaction(local, db, capsys):
    local.newspapers[SITE]["search_url"] += "?jwt=synthetic&sid=private&code=private#frag"
    pid = db.create_plan("redaction", local, [WINDOW])
    report = await run_plan(db, local, pid, **offline(local, lambda _: httpx.Response(403)))
    info, = report["auth_diagnostics"]
    assert info["inspect_url"] == local.newspapers[SITE]["search_url"].split("?")[0]
    _show_auth(info)
    stats = db.db.execute("SELECT stats_json FROM executions").fetchone()[0]
    for output in (json.dumps(info), capsys.readouterr().err, stats):
        assert "jwt" not in output and "private" not in output and "#frag" not in output


async def test_fetch_auth_diagnostic(local, db):
    pid = db.create_plan("fetch", local, [WINDOW])
    options = offline(local, lambda req: httpx.Response(200, json=subset()) if req.method == "POST"
                      else httpx.Response(401, text="请登录"))
    report = await run_plan(db, local, pid, **options)
    info, = report["auth_diagnostics"]
    assert info["stage"] == "fetch" and info["status_code"] == 401
    assert info["window_id"] is info["page_no"] is None
    assert info["article_title"] == TITLE and info["inspect_url"] == URL


async def test_resume_and_drift(local, db):
    pid = db.create_plan("resume", local, [WINDOW])
    calls = []

    def serve(req):
        n = json.loads(req.content)["page"]
        calls.append(n)
        result = search(f"p{n}")
        if len(calls) == 2:
            result["data"]["records"] = search()["data"]["records"]
        return httpx.Response(200, json=result)

    options = offline(local, serve)
    await run_plan(db, local, pid, max_articles=0, max_pages=1, **options)
    await run_plan(db, local, pid, max_articles=0, resume=True, **options)
    assert tuple(db.db.execute("SELECT next_page_no,status FROM windows").fetchone()) == (2, "needs_review")
    assert db.db.execute("SELECT count(*) FROM query_hits").fetchone()[0] == 10
    assert db.retry(pid, [SITE], "index", "needs_review") == 1
    await run_plan(db, local, pid, max_articles=0, resume=True, **options)
    assert calls == [1, 2, 2] and db.window_stats(pid) == {"succeeded": 1}
    assert db.db.execute("SELECT count(*) FROM query_hits").fetchone()[0] == 11


async def test_overlapping_last_page_rolls_back(local, db):
    first, last = search(), search("p2")
    first["data"]["total"] = last["data"]["total"] = 12
    last["data"]["records"].append(first["data"]["records"][0])
    replies = iter([first, last])
    pid = db.create_plan("atomic", local, [WINDOW])
    await run_plan(db, local, pid, max_articles=0,
                   **offline(local, lambda _: httpx.Response(200, json=next(replies))))
    assert db.window_stats(pid) == {"needs_review": 1}
    assert db.db.execute("SELECT next_page_no FROM windows").fetchone()[0] == 2
    for table in ("index_records", "url_targets", "query_hits"):
        assert db.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 10


async def test_non_advancing_and_filtered(local, db):
    payload = subset(3)
    payload["data"]["records"][1]["displayTime"] = 1738339200000
    payload["data"]["records"][2]["url"] = "https://notpeople.com.cn/1"
    async with PeopleCnAdapter(config=local, transport=httpx.MockTransport(
            lambda _: httpx.Response(200, json=payload))) as adapter:
        with pytest.raises(PaginationDrift):
            await adapter.fetch_page(WINDOW.keyword, WINDOW, {"page_no": 2})
        page = await adapter.fetch_page(WINDOW.keyword, WINDOW)
    pid = db.create_plan("filter", local, [WINDOW])
    db.commit_index_page(1, page)
    assert db.window_stats(pid) == {"succeeded": 1}
    assert [row[0] for row in db.db.execute("SELECT original_url FROM url_targets")] == [URL]


async def test_empty_tail_after_complete_page(local, db):
    payload = search()
    payload["data"]["total"] = 10
    pid = db.create_plan("eof", local, [WINDOW])
    async with PeopleCnAdapter(config=local, transport=httpx.MockTransport(
            lambda _: httpx.Response(200, json=payload))) as adapter:
        first = await adapter.fetch_page(WINDOW.keyword, WINDOW)
        db.commit_index_page(1, first)
        payload["data"].update(current=2, records=[])
        tail = await adapter.fetch_page(WINDOW.keyword, WINDOW, first.next_page_state)
        assert tail.is_last and not tail.empty_confirmed
        db.commit_index_page(1, tail)
    assert db.window_stats(pid) == {"succeeded": 1}


async def test_capacity(local, db):
    local.newspapers[SITE]["max_pages"] = 1
    options = offline(local, lambda _: httpx.Response(200, json=search()))
    pid = db.create_plan("split", local, [WINDOW])
    await run_plan(db, local, pid, max_pages=1, **options)
    assert db.window_stats(pid) == {"split": 1, "pending": 2}
    children = db.db.execute("SELECT * FROM windows WHERE parent_id IS NOT NULL ORDER BY window_id").fetchall()
    assert children[0]["start_date"] == children[1]["end_exclusive"]
    day = replace(WINDOW, end_exclusive=date(2025, 1, 2))
    pid = db.create_plan("cap", local, [day])
    await run_plan(db, local, pid, **options)
    assert db.window_stats(pid) == {"partial_capacity": 1}
    hits, msg = db.db.execute("SELECT reported_hits,error_msg FROM windows WHERE plan_id=?", (pid,)).fetchone()
    assert hits == 11 and msg


@pytest.mark.parametrize("provider_id,content_id,expected", [
    ("41735359", "L_41735359", "accepted"),
    ("2000041735359", "L_41735359", "accepted"),
    ("2000041735350", "L_41735359", "needs_review"),
    ("9999941735359", "L_41735359", "needs_review"),
    ("41735359", "L_41735350", "needs_review"),
])
def test_n2_article_identity(local, provider_id, content_id, expected):
    url = "https://jl.people.com.cn/n2/2025/0116/c358232-41735359.html"
    text = (FIX / "people_cn_n2_empty_h1.html").read_text("utf8").replace("L_41735359", content_id)
    record = IndexRecordInput(provider_id, TITLE, original_url=url)
    result = PeopleCnAdapter(config=local).parse_article_html(text, url, record=record)
    assert result.template_id == "people_cn_modern"
    assert result.title == record.title_raw
    assert result.quality_status == expected
    assert ("article_id_mismatch" in result.quality_warnings) == (expected == "needs_review")


def test_n1_article_identity(local):
    url = "https://gongyi.people.com.cn/n1/2025/0116/c151132-40812996.html"
    text = ARTICLE.replace("</head>", '<meta name="contentid" content="40812996"></head>')
    record = IndexRecordInput("1000040812996", TITLE, original_url=url)
    result = PeopleCnAdapter(config=local).parse_article_html(text, url, record=record)
    assert result.quality_status == "accepted"


def test_articles(local):
    adapter = PeopleCnAdapter(config=local)
    parsed = adapter.parse_article_html(ARTICLE, URL, TITLE)
    assert parsed.quality_status == "accepted" and parsed.source_raw == "人民网－人民日报"
    assert parsed.published_at_raw == "2025年01月16日08:42"
    assert parsed.paragraphs[0] == "骑手说：“孩子问我‘今天能早些回来吗？’，我说‘能！’”"
    assert "ＡＢＣ区有１２张椅子" in parsed.paragraphs[1] and len(parsed.paragraphs) == 2
    old = decode_html((FIX / "people_cn_article_2021_local_gbk.html").read_bytes())
    assert old.encoding == "gb18030"
    for body in ('class="rm_txt_con"', 'id="rwb_zw"', 'class="box_con"'):
        result = adapter.parse_article_html(old.text.replace('class="rm_txt_con"', body),
                                            "https://he.people.com.cn/n2/2021/a.html", "街角的休息站")
        assert result.quality_status == "accepted" and result.source_raw == "人民网－河北频道"
        assert result.published_at_raw.startswith("2021年12月16日") and len(result.paragraphs) == 2
    gallery = (FIX / "people_cn_article_image_only.html").read_text("utf8")
    for text, host in [(gallery, "pic"), (ARTICLE, "v"), (ARTICLE.replace("rm_txt_zw", "summary"), "www")]:
        assert adapter.parse_article_html(text, f"https://{host}.people.com.cn/a", TITLE).quality_status != "accepted"
    paper = IndexRecordInput("1", TITLE, original_url="https://paper.people.com.cn/rmrb/2025/a.html")
    assert adapter.validate_carrier(paper) == "website"
    assert adapter.validate_carrier(replace(paper, edition_raw="第03版")) == "newspaper"


@pytest.mark.parametrize("name,key", [
    ("人民网－《人民日报》", "peoples_daily_main"), ("人民网－人民日报海外版", "peoples_daily_overseas"),
    ("人民网", "people_cn_main"), ("人民网－河北频道", "people_cn_local"),
    ("新华社", "external_repost"), (None, "unknown_source"),
    ("人民日报客户端", "external_repost"), ("人民日报海外网", "external_repost")])
def test_provenance(name, key):
    assert classify_people_cn_provenance(name, None, URL) == key
    assert classify_people_cn_provenance("人民网－人民日报", "新华社", URL) == "external_repost"


def test_body_mentions_are_not_source_evidence(local):
    text = ARTICLE.replace("来源：人民网－人民日报", "来源：人民网").replace("骑手说", "人民日报报道，骑手说")
    parsed = PeopleCnAdapter(config=local).parse_article_html(text, URL, "【快讯】" + TITLE)
    assert parsed.quality_status == "accepted"
    assert classify_people_cn_provenance(None, parsed.source_raw, URL) == "people_cn_main"


@pytest.mark.parametrize("title,day,url,warning", [
    ("200名外卖骑手走进驿站", "2025-01-16", URL, "title_mismatch"),
    ("100名外卖骑手走进社区", "2025-01-16", URL, "title_mismatch"),
    (TITLE, "2025-01-14", URL, "date_mismatch"),
    (TITLE, "2025-01-17", "https://outside.test/a", "external_host_redirect")])
def test_identity(local, title, day, url, warning):
    record = IndexRecordInput("1", title, date_raw=day, original_url=URL)
    result = PeopleCnAdapter(config=local).parse_article_html(ARTICLE, url, record=record)
    assert result.quality_status == "needs_review" and warning in result.quality_warnings
    assert result.title == TITLE and "ＡＢＣ" in result.body_text


@pytest.mark.parametrize("redirect", [True, False])
async def test_failed_snapshot(local, db, redirect):
    pid = db.create_plan("reject", local, [WINDOW])
    calls = []

    def handle(req):
        calls.append(req.url.host)
        if req.method == "POST":
            return httpx.Response(200, json=subset())
        if redirect:
            return httpx.Response(302, headers={"Location": "https://outside.test/a"})
        return httpx.Response(200, text=ARTICLE.replace("100名", "200名"))

    await run_plan(db, local, pid, **offline(local, handle))
    assert calls == ["search.people.cn", "society.people.com.cn"]
    status, path = db.db.execute("SELECT parse_status,raw_path FROM snapshots").fetchone()
    assert status == "needs_review" and (local.paths.html_dir / path).is_file()
    if redirect:
        assert db.db.execute("SELECT last_error FROM url_targets").fetchone()[0] == "external_host_redirect"
    else:
        assert "title_mismatch" in db.db.execute("SELECT warnings_json FROM articles").fetchone()[0]


async def test_dedup_and_audit(local, db, tmp_path, capsys):
    legacy = db.create_plan("legacy", local, [replace(WINDOW, source_id="people_daily")])
    before = plan_audit_summary(db, legacy)
    assert "people_cn_provenance" not in before
    pid = db.create_plan("audit", local, [WINDOW, replace(WINDOW, keyword="外卖员")])
    downloads = []

    def handle(req):
        if req.method == "POST":
            return httpx.Response(200, json=subset(2))
        downloads.append(str(req.url))
        return httpx.Response(200, text=ARTICLE)

    await run_plan(db, local, pid, **offline(local, handle))
    assert len(downloads) == len(set(downloads)) == 2
    assert db.db.execute("SELECT count(*) FROM query_hits").fetchone()[0] == 4
    assert tuple(db.db.execute("SELECT count(*),count(DISTINCT body_hash) FROM articles").fetchone()) == (2, 1)
    result = CliRunner().invoke(app, ["audit", "--config", str(tmp_path / CONFIG), "--plan", "audit", "--json"])
    assert result.exit_code == 0, (result.output, result.exception)
    report = json.loads(result.output)
    stats = report["people_cn_provenance"]
    expected = dict(indexed_records=2, accepted_articles=2, earliest_date="2025-01-16", latest_date="2025-01-16")
    assert stats["by_year"]["2025"] == stats["by_provenance"]["peoples_daily_main"] == expected
    assert stats["rows"] == [dict(year="2025", provenance_class="peoples_daily_main", **expected)]
    render(report)
    assert "Provenance" in capsys.readouterr().out
    assert plan_audit_summary(db, legacy) == before
