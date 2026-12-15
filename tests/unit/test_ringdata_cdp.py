"""Synthetic pages only. Field names here are not provider observations."""
import asyncio
import json
from playwright.async_api import Error
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from newscollector.config import load_config
from newscollector.index.base import compute_page_fingerprint
from newscollector.index.ringdata_cdp import (
    AuthRequiredError, Capture, PageDriftError, RingDataCdpClient, inspect_ringdata,
    redact_diagnostic_payload,
)

XHR = dict(url_pattern="/synthetic", records_path="box.rows", total_path="count",
           fields={"provider_id": "key", "title_raw": "label", "original_url": "link",
                   "detail_url": "more"}, detail_url_pattern="/info", original_url_path="external",
           page_param="page", page_size_param="pageSize")
DETAIL = "https://ringdata.com/detail/1"
ORIGINAL = "https://example.org/story"
ROW = dict(key="one", label="测试", more=DETAIL, link=ORIGINAL)


def response(row=ROW, status=200, url="/synthetic?page=1&pageSize=1", data=None):
    return SimpleNamespace(url="https://ringdata.com" + url + "&token=SECRET", status=status,
                           headers={"content-type": "application/json", "Cookie": "SECRET"},
                           request=SimpleNamespace(resource_type="xhr", post_data=None),
                           json=AsyncMock(return_value=data or {"box": {"rows": [row]}, "count": 3}))


def fake(*responses):
    page = MagicMock(url="about:blank")
    page.title = AsyncMock(return_value="test phone=SECRET")
    page.close = AsyncMock()
    page.wait_for_load_state = AsyncMock()
    page.wait_for_timeout = AsyncMock()
    page.evaluate = AsyncMock(return_value={"links": 4, "detail": DETAIL})
    loc = page.locator.return_value
    loc.first = loc
    loc.count = AsyncMock(return_value=0)
    loc.is_visible = AsyncMock(return_value=False)
    loc.get_attribute = AsyncMock(return_value=DETAIL)
    stream = iter(responses)

    async def navigate(url=None, **kw):
        if url:
            page.url = url
        item = next(stream)
        if item:
            page.on.call_args.args[1](item)
        return item

    page.goto = AsyncMock(side_effect=navigate)
    loc.click = AsyncMock(side_effect=navigate)
    page.get_by_text.return_value = loc
    loc.filter.return_value = loc
    return page


@pytest.mark.parametrize("main,status", [(False, 200), (False, 401), (True, 200)])
async def test_login_document_frame(main, status):
    page = fake()
    page.url = "https://www.ringdata.com/news/result"
    page.main_frame = object()
    capture = Capture(page, 1)
    item = response(status=status)
    item.url = "https://www.ringdata.com/user-center/free/login-center.html"
    item.request.resource_type = "document"
    item.frame = page.main_frame if main else object()
    capture.receive(item)
    if main:
        with pytest.raises(AuthRequiredError):
            await capture.check_auth()
    else:
        await capture.check_auth()
        assert capture.responses.empty() and capture.http_status is None


def synthetic_config(**overrides):
    return replace(load_config(), **({"xhr":None, "selectors":{}, "probes":{}} | overrides))


def client(page, **selectors):
    cfg = synthetic_config(xhr=XHR, selectors={"next_page": "synthetic", **selectors})
    return RingDataCdpClient(cfg, page=page, sleep=AsyncMock())


ARGS = ("测试", "2026-01-01", "2026-01-03")


def test_redact():
    value = redact_diagnostic_payload({"Cookie": "SECRET", "headers": {"authorization": "SECRET"},
        "nested": [{"access_token": "SECRET", "user": "SECRET", "studentId": "SECRET"}],
        "text": "abc@example.org 13800000000 token=SECRET", "html": "x" * 9000})
    text = json.dumps(value)
    assert all(x not in text for x in ("SECRET", "13800000000", "abc@", "x" * 500))


def test_null():
    with pytest.raises(ValueError, match="inspect-ringdata"):
        RingDataCdpClient(synthetic_config())


@pytest.mark.parametrize("detail", [False, True])
async def test_page(detail):
    page = fake(response(dict(ROW, link=None if detail else ORIGINAL)),
                response(url="/info?", data={"external": ORIGINAL}))
    async with client(page) as c:
        result = await c.fetch_page(*ARGS)
        assert result.reported_hits == 3 and result.records[0].original_url == ORIGINAL
        assert result.page_fingerprint == compute_page_fingerprint(["one"])
        assert page.goto.await_count == 1 + detail
        assert c.sleep.await_count == 1 + detail
    page.close.assert_not_called()


async def test_dom():
    page = fake(None)
    loc = page.locator.return_value
    loc.all = AsyncMock(return_value=[page])
    loc.inner_text = AsyncMock(return_value="synthetic")
    async with client(page, result_rows="row", fields={"provider_id": "a", "title_raw": "b"}) as c:
        assert (await c.fetch_page(*ARGS)).records[0].provider_id == "synthetic"


async def test_drift():
    page = fake(response(), response(), response())
    async with client(page) as c:
        await c.fetch_page(*ARGS)
        with pytest.raises(PageDriftError):
            await c.fetch_page(*ARGS, page_no=2)
    assert page.locator.return_value.click.await_count == 1


@pytest.mark.parametrize("item", [response(status=401), response(url="/carsi/login?"),
                                  response(data={"error": "未登录"})])
async def test_auth(item):
    if "/carsi/" in item.url:
        item.request.resource_type = "document"
    page = fake(item)
    async with client(page) as c:
        with pytest.raises(AuthRequiredError):
            await c.fetch_page(*ARGS)
    assert page.goto.await_count == 1


async def test_stop(tmp_path, capsys):
    page = fake(response())
    page.locator.return_value.click.side_effect = TimeoutError("SECRET")
    out = tmp_path / "inspect.json"
    report = await inspect_ringdata(*ARGS, config=synthetic_config(), page=page, out=out)
    assert report["failure_count"] == 2
    assert page.locator.return_value.click.await_count == 1
    assert "SECRET" not in out.read_text("utf8")
    assert 0 < len(capsys.readouterr().out.splitlines()) <= 50


async def test_inspect(tmp_path):
    page = fake(response(), response(dict(ROW, key="two"), url="/synthetic?page=2&pageSize=1"),
                response(url="/info?", data={"external": ORIGINAL, "token": "SECRET"}))
    browser = MagicMock()
    browser.contexts[0].new_page = AsyncMock(return_value=page)
    out = tmp_path / "ringdata_inspect.json"
    await inspect_ringdata(*ARGS, config=synthetic_config(), browser=browser, out=out)
    text = out.read_text("utf8")
    assert "SECRET" not in text and "Cookie" not in text
    assert "label" in text and "url_candidates" in text
    assert json.loads(text)["status"] == "succeeded"
    page.close.assert_awaited_once()
    browser.close.assert_not_called()


async def test_inspect_auth(tmp_path):
    page = fake(response(status=401))
    report = await inspect_ringdata(*ARGS, config=synthetic_config(), page=page, out=tmp_path / "report.json")
    assert report["status"] == "waiting_auth" and page.goto.await_count == 1
    assert "独立 Chrome" in report["last_error"]


async def test_retry_recovers():
    page = fake(response(), response())
    async def later(delay):
        if page.locator.return_value.click.await_count:
            page.on.call_args.args[1](response(dict(ROW, key="two"), url="/synthetic?page=2"))
    async with client(page) as c:
        await c.fetch_page(*ARGS)
        c.sleep = later
        result = await c.fetch_page(*ARGS, page_no=2)
        assert page.locator.return_value.click.await_count == 1
    assert result.records[0].provider_id == "two"


async def test_connect_and_detach(monkeypatch):
    from newscollector.index import ringdata_cdp
    monkeypatch.setattr(ringdata_cdp, "verify_cdp", lambda url: None)

    manager = MagicMock()
    monkeypatch.setattr(ringdata_cdp, "async_playwright", lambda: manager)
    connect = AsyncMock()
    manager.__aenter__.return_value.chromium.connect_over_cdp = connect
    browser = MagicMock()
    connect.return_value = browser
    page = fake(response())
    browser.contexts[0].new_page = AsyncMock(return_value=page)
    async with RingDataCdpClient(synthetic_config(xhr=XHR), sleep=AsyncMock()) as c:
        await c.fetch_page(*ARGS)
    connect.assert_awaited_once_with("http://127.0.0.1:9222")
    page.close.assert_awaited_once()
    browser.close.assert_not_called()


@pytest.mark.parametrize("status", [200, 404])
def test_smoke_command(monkeypatch, tmp_path, cfg, fixture, status):
    import httpx
    from typer.testing import CliRunner
    from newscollector import cli
    from newscollector.db.repository import Repository
    from newscollector.fetch import downloader

    paths = replace(cfg.paths, db_path=tmp_path / "db.sqlite", html_dir=tmp_path / "html")
    monkeypatch.setattr(cli, "load_config", lambda: replace(cfg, paths=paths))
    rows = [dict(ROW, label="骑手驿站开门迎客", link=f"https://example.org/{i}", key=str(i)) for i in range(4)]
    page = fake(response(data={"box": {"rows": rows}, "count": 4}))
    monkeypatch.setattr(cli, "RingDataCdpClient", lambda config: client(page))
    real = downloader.AsyncDownloader
    transport = httpx.MockTransport(lambda req: httpx.Response(status, content=fixture("utf8")))
    monkeypatch.setattr(downloader, "AsyncDownloader", lambda fetch, archive: real(
        replace(fetch, per_host_min_interval_seconds=0), archive, transport))
    result = CliRunner().invoke(cli.app, ["m2-smoke", "--keyword", ARGS[0], "--start", ARGS[1],
                                          "--end", ARGS[2], "--target-articles", "1"])
    assert result.exit_code == (0 if status == 200 else 1), (result.output, result.exception)
    stats = json.loads(result.output)
    assert stats["passed"] == int(status == 200)
    assert stats["attempted"] == (1 if status == 200 else 2)
    assert stats["mojibake"] == stats["unbalanced_quotes"] == 0
    repo = Repository(paths.db_path)
    try:
        assert repo.db.execute("SELECT count(*) FROM articles").fetchone()[0] == stats["passed"]
        assert repo.db.execute("SELECT count(*) FROM snapshots").fetchone()[0] == stats["attempted"]
    finally:
        repo.close()


async def test_encrypted_page_does_not_skip_ahead(capsys):
    encrypted = response(url="/synthetic?page=2")
    encrypted.json.side_effect = ValueError("private")
    page = fake(response(), encrypted)
    from newscollector.index.ringdata_cdp import LocationError

    async with client(page) as c:
        await c.fetch_page(*ARGS)
        with pytest.raises(LocationError):
            await c.fetch_page(*ARGS, page_no=2)
    assert page.locator.return_value.click.await_count == 1
    assert json.loads(capsys.readouterr().out)["failure_count"] == 2


async def test_html_auth_response():
    item = response()
    item.headers["content-type"] = "text/html"
    item.text = AsyncMock(return_value="<!-- synthetic --><form><input type=password></form>")
    async with client(fake(item)) as c:
        with pytest.raises(AuthRequiredError):
            await c.fetch_page(*ARGS)


async def test_inspect_comparison(tmp_path):
    page = fake(response(), response(dict(ROW, key="two"), url="/synthetic?page=2&pageSize=1"),
                response(url="/info?", data={"external": ORIGINAL}),
                response(data={"box": {"rows": [ROW]}, "count": 1}))
    cfg = synthetic_config(xhr=XHR)
    report = await inspect_ringdata(*ARGS, page=page, config=cfg, out=tmp_path / "report.json",
                                    check_containment_keyword="更多测试")
    assert report["first"]["reported_hits"] == 3
    assert report["comparison"]["reported_hits"] == 1
    assert report["pagination_changes"][0]["after"]["page"] == 2


def test_header_pairs():
    assert "opaque" not in json.dumps(redact_diagnostic_payload(
        {"headers": [{"name": "Authorization", "value": "opaque"}]}))


def test_sensitive_pairs():
    for data in ([["Set-Cookie","opaque"],["Authorization","opaque"]],
                 {"name":"Cookie","value":"opaque"}, {"title":"opaque","unknown":"opaque"},
                 {"url":"https://ringdata.com/detail?token=opaque"}):
        assert "opaque" not in json.dumps(redact_diagnostic_payload(data))


@pytest.mark.parametrize("changed,href", [(False, DETAIL), (True, "https://ringdata.com/about")])
async def test_inspect_no_false_positive(tmp_path, changed, href):
    page = fake(response(), response(dict(ROW, key="two" if changed else "one"), url="/synthetic?page=2" if changed else "/synthetic?page=1&pageSize=1"))
    page.title.return_value = "李小明，欢迎登录"
    page.evaluate.return_value = {"detail":href, "unknown":"李小明"}
    out = tmp_path / "diag"
    report = await inspect_ringdata(*ARGS, config=synthetic_config(), page=page, out=out)
    assert report["status"] == "needs_review"
    assert "李小明" not in out.read_text("utf8")
    page.title.assert_not_called()
    assert page.goto.await_count == 1 and page.locator.return_value.click.await_count == 1


@pytest.mark.parametrize("fail", ["auth", "sample"])
async def test_stop_playwright_error(tmp_path, capsys, fail):
    page = fake(response(), response(url="/synthetic?page=2"))
    if fail == "auth":
        page.locator.return_value.is_visible.side_effect = Error("opaque")
    else:
        page.evaluate.side_effect = [{"detail":DETAIL}, Error("opaque"), Error("opaque")]
    report = await inspect_ringdata(*ARGS, config=synthetic_config(), page=page, out=tmp_path / "diag")
    assert report["failure_count"] == 2
    assert page.locator.return_value.click.await_count <= 1
    output = capsys.readouterr().out
    assert "opaque" not in output and len(output.splitlines()) <= 50


@pytest.mark.parametrize("status,data,auth", [(500, {}, False),(200, {"nested":{"code":401}},True),
    (200, {"err":[{"message":"未登录"}]},True), (200, {"success":False}, False)])
async def test_error_not_empty(status,data,auth):
    item = response(status=status, data={"box":{"rows":[]}, "count":0, **data})
    async with client(fake(item)) as c:
        with pytest.raises(AuthRequiredError if auth else RuntimeError):
            await c.fetch_page(*ARGS)
        assert c.previous is None


@pytest.mark.parametrize("mime", ["application/json","text/html"])
async def test_slow_body_and_late_arrival(mime):
    from newscollector.index.ringdata_cdp import Capture
    page = fake()
    cap = Capture(page, 0.3)
    first = response()
    first.headers["content-type"] = mime
    late = response()
    async def hang():
        await asyncio.sleep(0.01)
        cap.receive(late)
        await asyncio.sleep(20)
    first.text = first.json = AsyncMock(side_effect=hang)
    cap.receive(first)
    await asyncio.wait_for(cap.collect(), 1)
    assert cap.samples[0][0] is late and cap.errors


@pytest.mark.parametrize("probe", ["authenticated", "results_ready"])
async def test_probes(probe):
    cfg = synthetic_config(xhr=XHR, probes={probe:"synthetic"})
    async with RingDataCdpClient(cfg,page=fake(response(),response()),sleep=AsyncMock()) as c:
        with pytest.raises(AuthRequiredError if probe == "authenticated" else RuntimeError):
            await c.fetch_page(*ARGS)


@pytest.mark.parametrize("text,bad", [("\u201c\u2018\u2019\u201d",False),
    ("\u201c\u2018\u201d\u2019",True), ("\u300d\u300c",True), ("\u300e",True)])
def test_quotes(text,bad):
    from newscollector.cli import _unbalanced_quotes
    assert _unbalanced_quotes(text) is bad


def test_replay_adds_url(repo, cfg):
    from newscollector.index.base import IndexPageResult, IndexRecordInput
    from newscollector.index.planner import Window
    from datetime import date
    pid = repo.create_plan("smoke",cfg,[Window("test",date(2026,1,1),date(2026,1,2))])
    wid = repo.list_pending_windows(pid)[0]["window_id"]
    row = IndexRecordInput("key","title")
    repo.commit_index_page(wid,IndexPageResult(1,[row],True))
    for _ in range(2):
        repo.commit_index_page(wid,IndexPageResult(1,[replace(row,original_url=ORIGINAL)],True))
    assert repo.db.execute("SELECT count(*) FROM record_targets").fetchone()[0] == 1
    assert repo.db.execute("SELECT original_url FROM index_records").fetchone()[0] == ORIGINAL
    assert repo.db.execute("SELECT next_page_no FROM windows").fetchone()[0] == 2


async def test_repeated_multi_response(tmp_path):
    page = fake(response(), response())
    async def extra(delay):
        page.on.call_args.args[1](response(url="/synthetic?page=2"))
    page.wait_for_timeout.side_effect = extra
    report = await inspect_ringdata(*ARGS, config=synthetic_config(), page=page, out=tmp_path / "diag")
    assert report["status"] == "needs_review" and page.goto.await_count == 1


@pytest.mark.parametrize("payload", [{"code":-1}, {"status":"failed"}, {"code":50001}])
async def test_business_error(payload):
    item = response(data={"count":0, "box":{"rows":[]}, **payload})
    async with client(fake(item)) as c:
        with pytest.raises(RuntimeError):
            await c.fetch_page(*ARGS)


async def test_confirmed_empty():
    item = response(data={"count":0, "box":{"rows":[]}})
    async with client(fake(item)) as c:
        assert (await c.fetch_page(*ARGS)).empty_confirmed


async def test_capture_budget():
    from newscollector.index.ringdata_cdp import Capture
    cap = Capture(fake(),0.2)
    for _ in range(10):
        item = response()
        async def hang():
            await asyncio.sleep(5)
        item.json.side_effect = hang
        cap.receive(item)
    await asyncio.wait_for(cap.collect(),1)
    assert "capture_timeout" in cap.errors


async def test_redirected_detail(tmp_path):
    page = fake(response(),response(dict(ROW, key="two"), url="/synthetic?page=2"),response(url="/info?"))
    navigate = page.goto.side_effect
    async def redirect(url,**kw):
        result = await navigate(url,**kw)
        if url == DETAIL:
            page.url = "https://ringdata.com/"
        return result
    page.goto.side_effect = redirect
    report = await inspect_ringdata(*ARGS, config=synthetic_config(), page=page,out=tmp_path / "report.json")
    assert report["status"] == "needs_review"
    assert page.goto.await_count == 2


async def test_response_arrives_during_auth_check():
    from newscollector.index.ringdata_cdp import Capture
    page = fake()
    cap = Capture(page, 1)
    item = response()

    async def visible():
        cap.receive(item)
        return False

    page.locator.return_value.is_visible.side_effect = visible
    await cap.collect()
    assert cap.samples[0][0] is item


async def test_bad_body_isolated():
    from newscollector.index.ringdata_cdp import Capture
    cap = Capture(fake(), 1)
    item = response()
    item.json.side_effect = RuntimeError("private-body")
    cap.receive(item)
    cap.receive(response())
    await cap.collect()
    assert len(cap.samples) == 1 and cap.errors == ["body_error"]
    assert "private-body" not in json.dumps(await cap.diagnostic("needs_review", None))


@pytest.mark.parametrize("segment", ["profile", "user", "users", "account", "member"])
def test_mask_identity_path(segment):
    url = f"https://ringdata.com/{segment}/alice_zhang/page?token=private"
    clean = redact_diagnostic_payload({"url": url})["url"]
    assert clean == f"https://ringdata.com/{segment}/<redacted>/page"


def test_dynamic_keys():
    from newscollector.index.ringdata_cdp import _structure
    sample = _structure({"alice_zhang": {"AliceZhang": 1}, "alice": "x", "rows": [
        {"id": "1", "title": "test", "accountId": "private", "alice_zhang": 9}]})
    text = json.dumps(redact_diagnostic_payload(sample))
    assert "alice" not in text.lower() and "accountId" not in text
    assert "<dynamic_key>" in text and "title" in text
    assert not redact_diagnostic_payload({"count_candidates": {"total_alice_zhang": 1}})["count_candidates"]


@pytest.mark.parametrize("same", [True, False])
async def test_inspect_requires_record_and_article_evidence(tmp_path, same):
    page = fake(response(), response(dict(ROW, key="one" if same else "two"), url="/synthetic?page=2"),
                response(url="/settings?", data={"stats": {"hits": 30}, "theme": "dark"}))
    report = await inspect_ringdata(*ARGS, config=synthetic_config(), page=page, out=tmp_path / "diag")
    assert report["status"] == "needs_review"
    assert page.goto.await_count == (1 if same else 2)


async def test_dom_sampling_late_response(tmp_path):
    page = fake(None, response(dict(ROW, key="two"), url="/synthetic?page=2"),
                response(url="/info?", data={"external": ORIGINAL}))
    async def evaluate(script):
        if page.evaluate.await_count == 1:
            page.on.call_args.args[1](response())
        return {"detail": DETAIL}
    page.evaluate.side_effect = evaluate
    report = await inspect_ringdata(*ARGS, config=synthetic_config(), page=page, out=tmp_path / "diag")
    assert report["first"]["responses"][0]["arrays"]
    assert report["status"] == "succeeded"


async def test_click_timeout_after_navigation():
    page = fake(response())
    async def click(**kwargs):
        page.on.call_args.args[1](response(dict(ROW, key="two"), url="/synthetic?page=2"))
        raise TimeoutError
    page.locator.return_value.click.side_effect = click
    async with client(page) as c:
        await c.fetch_page(*ARGS)
        result = await c.fetch_page(*ARGS, page_no=2)
    assert result.records[0].provider_id == "two"
    assert page.locator.return_value.click.await_count == 1


@pytest.mark.parametrize("payload", [{"errors": ["未登录"]}, {"nested": {"msgText": "请先登录"}},
                                      {"nested":{"status":"error"}}, {"nested":{"status":"failed"}},
                                      {"nested":{"code":-1}}])
async def test_nested_failure(payload):
    item = response(data={"box":{"rows":[]}, "count":0, **payload})
    auth = "登录" in str(payload)
    async with client(fake(item)) as c:
        with pytest.raises(AuthRequiredError if auth else RuntimeError):
            await c.fetch_page(*ARGS)
        assert c.previous is None


async def test_detail_retry_cannot_supply_its_own_evidence(tmp_path):
    page = fake(response(), response(dict(ROW, key="two"), url="/synthetic?page=2"),
                response(url="/settings?", data={"widgets":[{"key": "ui", "more": DETAIL,
                                                             "icon": "https://example.org/logo"}],
                                                "icon": "https://example.org/logo"}))
    report = await inspect_ringdata(*ARGS, config=synthetic_config(), page=page, out=tmp_path / "diag")
    assert report["status"] == "needs_review" and page.goto.await_count == 2


async def test_unmerged_response_count():
    from newscollector.index.ringdata_cdp import Capture
    cap = Capture(fake(response()), 1)
    cap.page.on("response", cap.receive)
    cap.receive(response())
    await cap.goto(DETAIL)
    assert (await cap.diagnostic("needs_review", None))["late_responses"] == 1


# Synthetic responses following the observed RingData contracts.
SITE = "https://www.ringdata.com"
WINDOW = ("外卖骑手", "2026-11-01", "2026-11-08")


def post(path, data, **params):
    item = response(data={"code": 0, "data": data})
    item.url = SITE + "/api/" + path
    item.request.method = "POST"
    item.request.post_data = json.dumps(params)
    return item


def es(number=1, size=50, total=1803, count=1):
    hits = [{"id": str(100 * number + i), "entity": {
        "title": "骑手驿站开门迎客", "media_name": "测试报", "pub_time": "2026-11-02",
        "ctHighLight": "摘要“片段”"}} for i in range(count)]
    return post("news/v1/ESQuery", {"esSearchResult": {"total": total, "esHitList": hits}},
                **{"from": number, "pageSize": size})


def entity(url=ORIGINAL):
    return post("news/v1/searchEntityById", {"url": url, "content": "仅作死链参考", "title": "测试"})


def observed(*items, rows=1):
    page = fake(*items)
    page.evaluate.return_value = {"links": 0}
    base = page.locator.return_value
    base.get_attribute.return_value = ""
    nodes = {}
    for selector in (".result-list", ".el-empty", ".result-list .list-item", ".responsive-xs-select-total"):
        node = MagicMock()
        node.first = node
        node.is_visible = AsyncMock(return_value=True)
        node.count = AsyncMock(return_value=rows)
        node.click = AsyncMock()
        nodes[selector] = node
    page.locator.side_effect = lambda selector: nodes.get(selector, base)
    return page


@pytest.mark.parametrize("resource", ["xhr", "fetch"])
async def test_permission_and_entity(resource):
    page = observed(es(), entity())
    permission = post("login/v1/userInfo/permission", {})
    permission.request.resource_type = resource
    page.wait_for_timeout.side_effect = lambda ms: page.on.call_args.args[1](permission)
    async with RingDataCdpClient(page=page, sleep=AsyncMock()) as c:
        result = await c.fetch_page(*WINDOW)
    assert result.reported_hits == 1803 and result.page_size == 50
    record, = result.records
    assert (record.provider_id, record.title_raw, record.publisher_raw, record.date_raw,
            record.summary_raw) == ("100", "骑手驿站开门迎客", "测试报", "2026-11-02", "摘要“片段”")
    assert record.original_url == ORIGINAL
    assert record.detail_url == SITE + "/news/detail?id=100"
    start, detail = [call.args[0] for call in page.goto.await_args_list]
    assert start.startswith(SITE + "/news/result?") and "startTime=2026-11-01&endTime=2026-11-07" in start
    assert detail == record.detail_url


async def test_inspect_vue(tmp_path):
    page = observed(es(), es(2), entity())
    out = tmp_path / "report.json"
    report = await inspect_ringdata("外卖骑手", "2026-11-01", "2026-11-07", page=page, out=out)
    assert report["status"] == "succeeded" and report["first"]["reported_hits"] == 1803
    assert report["pagination_changes"][0]["after"]["from"] == 2
    assert "endTime=2026-11-07" in page.goto.await_args_list[0].args[0]
    assert page.goto.await_args_list[-1].args[0] == SITE + "/news/detail?id=200"
    assert "仅作死链参考" not in out.read_text("utf8")


async def test_resize_and_paginate():
    page = observed(es(size=20), es(count=50), es(2))
    async with RingDataCdpClient(page=page, sleep=AsyncMock()) as c:
        result = await c.fetch_page(*WINDOW, detail_limit=0)
        assert result.page_size == len(result.records) == 50
        assert (await c.fetch_page(*WINDOW, page_no=2, detail_limit=0)).records[0].provider_id == "200"
    page.locator(".responsive-xs-select-total").click.assert_awaited_once()
    assert page.get_by_text.call_args.args[0] == "每页50条"


@pytest.mark.parametrize("total,rows,valid", [(0,0,True),(0,1,False),(100,0,False)])
async def test_chart_empty(total, rows, valid):
    page = observed(es(total=total, count=0), es(total=total, count=0), rows=rows)
    async with RingDataCdpClient(page=page, sleep=AsyncMock()) as c:
        if valid:
            assert (await c.fetch_page("test", "2026-11-01", "2026-11-02")).empty_confirmed
            assert "endTime=2026-11-01" in page.goto.call_args.args[0]
        else:
            with pytest.raises(RuntimeError):
                await c.fetch_page(*WINDOW)


@pytest.mark.parametrize("status,code", [(401, 0), (200, 401)])
async def test_permission_denied(status, code):
    permission = post("login/v1/userInfo/permission", {})
    permission.status = status
    permission.json.return_value["code"] = code
    async with RingDataCdpClient(page=observed(permission), sleep=AsyncMock()) as c:
        with pytest.raises(AuthRequiredError):
            await c.fetch_page(*WINDOW)


async def test_observed_smoke(tmp_path, cfg, fixture, monkeypatch):
    import httpx
    from newscollector import cli
    from newscollector.fetch import downloader
    from newscollector.index.planner import Window
    from datetime import date

    paths = replace(cfg.paths, db_path=tmp_path / "db.sqlite", html_dir=tmp_path / "html")
    cfg = replace(cfg, paths=paths, fetch=replace(cfg.fetch, per_host_min_interval_seconds=0))
    page = observed(es(total=50, count=50), entity(ORIGINAL + "1"), entity(ORIGINAL + "2"))
    monkeypatch.setattr(cli, "RingDataCdpClient", lambda config: RingDataCdpClient(config, page=page, sleep=AsyncMock()))
    real = downloader.AsyncDownloader
    started = asyncio.Event()
    requests = []

    async def serve(request):
        requests.append(str(request.url))
        if len(requests) == 2:
            started.set()
        await asyncio.wait_for(started.wait(), 2)
        return httpx.Response(200, content=fixture("utf8"))

    monkeypatch.setattr(downloader, "AsyncDownloader", lambda fetch, archive: real(
        fetch, archive, httpx.MockTransport(serve)))
    window = Window(WINDOW[0], date(2026,11,1), date(2026,11,8))
    with cli._open(cfg) as repo:
        stats = await cli._smoke(repo, cfg, "sample", window, 2)
        assert repo.db.execute("SELECT count(*) FROM articles").fetchone()[0] == 2
        assert repo.db.execute("SELECT count(*) FROM record_targets").fetchone()[0] == 2
    assert stats["indexed"] == 50
    assert stats["details_resolved"] == stats["downloaded"] == stats["accepted"] == 2
    assert stats["mojibake"] == stats["unbalanced_quotes"] == 0
    assert len(stats["sample_articles"]) == 2
    assert ORIGINAL not in json.dumps(stats) and "骑手驿站" not in str(stats)
    assert "endTime=2026-11-07" in page.goto.await_args_list[0].args[0]
    assert page.goto.await_count == 3 and requests == [ORIGINAL+"1", ORIGINAL+"2"]


async def test_single_day_capacity_and_missing_url(cfg, repo, tmp_path, monkeypatch):
    from datetime import date
    from newscollector import cli
    from newscollector.index.planner import Window
    from newscollector.fetch.downloader import AsyncDownloader

    cfg = replace(cfg, paths=replace(cfg.paths, html_dir=tmp_path / "html"))
    page = observed(es(total=cfg.search.reported_display_cap + 1, count=2), entity(None), entity(""))
    monkeypatch.setattr(cli, "RingDataCdpClient", lambda config: RingDataCdpClient(config, page=page, sleep=AsyncMock()))
    monkeypatch.setattr(AsyncDownloader, "download", AsyncMock(side_effect=AssertionError("no original URL")))
    window = Window("test", date(2026, 11, 1), date(2026, 11, 2))
    stats = await cli._smoke(repo, cfg, "single", window, 1)
    assert stats["details_resolved"] == stats["attempted"] == stats["accepted"] == 0
    assert repo.db.execute("SELECT status FROM windows").fetchone()[0] == "partial_capacity"
    assert not repo.db.execute("SELECT 1 FROM articles").fetchone()


async def test_keep_page_size_and_dom_title(cfg):
    cfg = replace(cfg, selectors={**cfg.selectors, "page_size_option": None})
    item = es(size=20)
    item.json.return_value["data"]["esSearchResult"]["esHitList"][0]["entity"]["title"] = ""
    page = observed(item)
    title = page.locator(".result-list .list-item").nth(0).locator("h3.title a.responsive-xs-title").first
    title.inner_text = AsyncMock(return_value="回退标题")
    async with RingDataCdpClient(cfg, page=page, sleep=AsyncMock()) as c:
        result = await c.fetch_page(*WINDOW, detail_limit=0)
    assert result.page_size == 20 and result.records[0].title_raw == "回退标题"
    page.locator(".responsive-xs-select-total").click.assert_not_awaited()


async def test_mapped_evidence_ignores_summary_limit(tmp_path):
    first, second = es(), es(2)
    for item in (first, second):
        data = item.json.return_value["data"]
        item.json.return_value["data"] = {**{str(n): n for n in range(50)}, **data}
    info = post("news/v1/searchEntityById", {"title": "标题", "mediaName": "测试报", "pubTime": "2026-11-02"})
    report = await inspect_ringdata("测试", "2026-11-01", "2026-11-07",
                                    page=observed(first, second, info), out=tmp_path / "report.json")
    assert report["status"] == "succeeded"
    assert report["detail"]["metadata_present"]
    assert not report["detail"]["original_url_present"]


async def test_news_text_is_not_login_signal():
    info = entity()
    info.json.return_value["data"]["content"] = "报道中提到“未登录”提示。"
    async with RingDataCdpClient(page=observed(es(), info), sleep=AsyncMock()) as c:
        record, = (await c.fetch_page(*WINDOW)).records
    assert record.original_url == ORIGINAL
