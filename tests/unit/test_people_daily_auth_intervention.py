"""Offline only. All inline responses and browser doubles are synthetic."""
import asyncio
import json
import shutil
import sys
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import quote

import httpx
import pytest
from typer.testing import CliRunner

from newscollector import cli, runner
from newscollector.config import load_config
from newscollector.index.base import IndexPageResult, IndexRecordInput
from newscollector.index.newspapers import people_daily as pd
from newscollector.index.newspapers.base import SourceCapabilities
from newscollector.index.planner import Window
from newscollector.index.ringdata_cdp import AuthRequiredError
from newscollector.monitor import plan_audit_summary

SOURCE = "people_daily"
OTHERS = ("workercn_grrb", "gmw_gmrb", "cyol_zgqnb")
CDP = "http://127.0.0.1:9222"
URL = pd.ORIGIN + "/rmrb/pd.html?position=1"
WINDOW = Window("骑手", date(2020, 1, 1), date(2027, 1, 1), source_id=SOURCE)
ITEM = IndexRecordInput("rmrb:20230503/7/abc", "街头见闻", detail_url=URL, carrier="newspaper",
                        publisher_raw="人民日报", date_raw="2023-05-03", edition_raw="07版")
SECOND = replace(ITEM, provider_id="other", title_raw="第二篇", detail_url=URL[:-1] + "2")


def sample(name):
    raw = (Path(__file__).parents[1] / "fixtures/newspapers" / f"people_{name}.html").read_bytes()
    assert b"synthetic" in raw and len(raw) <= 10240
    return raw


WALLS = {
    "captcha_required": (200, sample("validate")),
    "login_expired": (401, b"login"),
    "access_denied": (403, b"forbidden"),
    "cdp_connect_failed": (None, None),
}


@pytest.fixture
def local(cfg, tmp_path, monkeypatch):
    config = replace(cfg, paths=replace(cfg.paths, db_path=tmp_path / "db.sqlite", html_dir=tmp_path / "html"))
    config = replace(config, retry=replace(config.retry, max_idle_wait_seconds=0))
    monkeypatch.setattr(cli, "load_config", lambda path: config)
    return config


@pytest.fixture
def chrome(monkeypatch):
    manager = MagicMock()
    connect = AsyncMock()
    manager.__aenter__.return_value.chromium.connect_over_cdp = connect
    monkeypatch.setattr(pd, "async_playwright", lambda: manager)
    context, browser = MagicMock(), MagicMock()
    browser.contexts = [context]
    connect.return_value = browser
    page = AsyncMock()
    page.content.return_value = sample("variant").decode()
    page.url = URL
    context.new_page = AsyncMock(return_value=page)
    response = MagicMock(status=200, headers={"content-encoding": "gzip"})
    response.body = AsyncMock(return_value=sample("variant"))
    page.goto.return_value = response
    return connect, browser, context, page, response


def restrict(chrome, reason):
    connect, _, _, _, response = chrome
    response.status, response.body.return_value = WALLS[reason]
    if response.status is None:
        connect.side_effect = RuntimeError("synthetic?token=PRIVATE")


def invoke(cmd, *args):
    return CliRunner().invoke(cli.app, [cmd, "--plan", "p", "--config", "my team's.yaml", "--cdp-url", CDP, *args])


@pytest.mark.parametrize("code,body,location,reason", [
    (200, "校验验证码", "", "captcha_required"),
    (200, '<form action="/member/validateCode">账号无法正常使用</form>', "", "captcha_required"),
    (200, '<img src="/validateCodeServlet">', "", "captcha_required"),
    (200, "captcha", "", "captcha_required"),
    (401, "", "", "login_expired"),
    (302, "", "/login?ticket=PRIVATE", "login_expired"),
    (200, '<form action="/login"><input type="password"></form>', "", "login_expired"),
    (200, '<form id="login_form"><input type="password"></form>', "", "login_expired"),
    (200, "<script>noaccess()</script>", "", "login_expired"),
    (200, "未登录", "", "login_expired"),
    (200, '{"token":"PRIVATE"}', "", "login_expired"),
    (403, "forbidden", "", "access_denied"),
    *[(200, text, "", "access_denied") for text in ("403 Forbidden", "拒绝访问", "无权访问", "账号无法正常使用")],
])
async def test_reason(local, code, body, location, reason):
    transport = httpx.MockTransport(lambda _: httpx.Response(code, text=body, headers={"location": location}))
    async with pd.PeopleDailyAdapter(config=local, transport=transport) as adapter:
        with pytest.raises(AuthRequiredError) as caught:
            await adapter.resolve_detail(ITEM)
    exc = caught.value
    assert (exc.reason, exc.status_code, exc.inspect_url) == (reason, code, URL)
    assert "PRIVATE" not in str(exc)
    assert not local.paths.html_dir.exists()


@pytest.mark.parametrize("code", [408, 418, 429, 503])
async def test_transient(local, chrome, code):
    chrome[-1].status = code
    chrome[-1].body.return_value = b"temporary"
    async with pd.PeopleDailyAdapter(config=local, cdp_url=CDP) as adapter:
        with pytest.raises(httpx.HTTPStatusError) as caught:
            await adapter.resolve_detail(ITEM)
    assert caught.value.response.status_code == code
    chrome[3].close.assert_awaited_once()


async def test_visible_reuse(local, chrome):
    connect, browser, context, page, response = chrome
    response.body.side_effect = [sample("search_empty"), RuntimeError()]
    page.content.return_value = sample("variant").decode()
    async with pd.PeopleDailyAdapter(config=local, cdp_url=CDP) as adapter:
        assert (await adapter.fetch_page(WINDOW.keyword, WINDOW)).empty_confirmed
        assert (await adapter.resolve_detail(ITEM)).parse_result.quality_status == "accepted"
    connect.assert_awaited_once_with(CDP)
    context.new_page.assert_awaited_once()
    assert "pageNo=1" in page.goto.await_args_list[0].args[0]
    page.goto.assert_awaited_with(URL, wait_until="domcontentloaded")
    assert len(list(local.paths.html_dir.rglob("*.gz"))) == 2
    page.close.assert_awaited_once()
    browser.close.assert_not_called()
    context.close.assert_not_called()
    context.pages[0].close.assert_not_called()


@pytest.mark.parametrize("mode", ["browser", "cookies"])
async def test_empty_context(local, chrome, mode):
    chrome[1].contexts = []
    async with pd.PeopleDailyAdapter(config=local, cdp_url=CDP, cdp_fetch_mode=mode) as adapter:
        with pytest.raises(AuthRequiredError) as caught:
            await adapter.resolve_detail(ITEM)
    assert (caught.value.reason, caught.value.inspect_url) == ("cdp_connect_failed", URL)


@pytest.mark.parametrize("reason", WALLS)
@pytest.mark.parametrize("command", ["run", "resume"])
def test_first_wall(repo, local, chrome, monkeypatch, reason, command):
    repo.create_plan("p", local, [WINDOW, replace(WINDOW, keyword="下一词")])
    repo.commit_index_page(1, IndexPageResult(1, [ITEM, SECOND], True))
    restrict(chrome, reason)
    wait = AsyncMock()
    monkeypatch.setattr(runner, "_wait", wait)
    result = invoke(command)
    assert result.exit_code == 0, result.exception
    report = json.loads(result.stdout)
    info, = report["auth_diagnostics"]
    assert report["sources"][SOURCE]["auth_diagnostic"] == info
    assert (info["auth_reason"], info["stage"], info["article_title"], info["inspect_url"]) == (
        reason, "detail", ITEM.title_raw, URL)
    assert all("--config 'my team''s.yaml'" in cmd for cmd in [info["check_command"], *info["resume_commands"]])
    assert CDP in info["check_command"] and CDP in info["resume_commands"][-1]
    assert all(word in result.stderr for word in ("人民日报", reason, ITEM.title_raw, URL, "auth-check", "retry", "resume"))
    assert "PRIVATE" not in result.output
    assert report["status"] == "waiting_auth"
    wait.assert_not_awaited()
    chrome[0].assert_awaited_once()
    page = chrome[3]
    if reason != "cdp_connect_failed":
        page.goto.assert_awaited_once()
        page.bring_to_front.assert_awaited_once()
        page.close.assert_not_awaited()
    else:
        page.goto.assert_not_awaited()
    assert not list(local.paths.html_dir.rglob("*.gz"))
    assert not repo.db.execute("SELECT * FROM snapshots").fetchall()
    attempt, = repo.db.execute("SELECT error_msg,status_code FROM attempts")
    assert attempt[0].startswith(reason + ":") and attempt[1] == WALLS[reason][0]
    assert repo.db.execute("SELECT detail_error FROM index_records WHERE index_pk=1").fetchone()[0] == attempt[0]
    assert plan_audit_summary(repo, 1)["attempts"][0]["auth_reason"] == reason
    assert repo.window_stats(1) == {"pending": 1, "succeeded": 1}


@pytest.mark.parametrize("reason", WALLS)
def test_check_blocked(repo, local, chrome, reason):
    repo.create_plan("p", local, [WINDOW])
    repo.commit_index_page(1, IndexPageResult(1, [SECOND, ITEM], True))
    repo.db.execute("UPDATE index_records SET detail_status='waiting_auth' WHERE index_pk=2")
    before = list(repo.db.iterdump())
    restrict(chrome, reason)
    result = invoke("auth-check", "--json", "--reset-on-ok")
    assert result.exit_code == 1, result.exception
    report = json.loads(result.stdout)
    assert (report["auth_reason"], report["article_title"], report["inspect_url"]) == (reason, ITEM.title_raw, URL)
    assert not report["page_accessible"] and not report["identity_verified"]
    assert report["batch_authorization"] == "not_verified"
    assert list(repo.db.iterdump()) == before and "PRIVATE" not in result.output
    chrome[0].assert_awaited_once()
    if reason != "cdp_connect_failed":
        chrome[3].goto.assert_awaited_once_with(URL, wait_until="domcontentloaded")
        chrome[3].close.assert_not_awaited()
    assert not list(local.paths.html_dir.rglob("*.gz"))


def test_secret_redirect(repo, local, chrome):
    repo.create_plan("p", local, [WINDOW])
    chrome[3].url = pd.ORIGIN + "/login?%74oken=PRIVATE"
    assert AuthRequiredError(inspect_url=chrome[3].url).inspect_url is None
    result = invoke("run")
    info, = json.loads(result.stdout)["auth_diagnostics"]
    assert info["stage"] == "index" and info["article_title"] == WINDOW.keyword
    assert "pageNo=1" in info["inspect_url"]
    assert "PRIVATE" not in result.output + str(list(repo.db.iterdump()))
    assert repo.window_stats(1) == {"waiting_auth": 1}
    assert not list(local.paths.html_dir.rglob("*.gz"))


@pytest.mark.parametrize("index", [True, False])
@pytest.mark.parametrize("reset", [True, False])
def test_accessible(repo, local, chrome, index, reset):
    repo.create_plan("p", local, [WINDOW, replace(WINDOW, keyword="另一词"), replace(WINDOW, source_id=OTHERS[0])])
    if index:
        chrome[-1].body.return_value = sample("search_empty")
    else:
        repo.commit_index_page(1, IndexPageResult(1, [ITEM], True))
        repo.db.execute("UPDATE index_records SET detail_status='waiting_auth'")
    repo.db.execute("UPDATE windows SET status='waiting_auth' WHERE status='pending'")
    before = list(repo.db.iterdump())
    result = invoke("auth-check", "--json", *(["--reset-on-ok"] if reset else []))
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)
    assert (report["status"], report["article_title"]) == ("accessible", WINDOW.keyword if index else ITEM.title_raw)
    assert report["resume_commands"][-1].endswith("'" + CDP + "'")
    if reset:
        assert repo.window_stats(1)["waiting_auth"] == 1
        assert repo.db.execute("SELECT status FROM windows WHERE window_id=3").fetchone()[0] == "waiting_auth"
        assert not repo.db.execute("SELECT * FROM index_records WHERE detail_status!='pending'").fetchall()
    else:
        assert list(repo.db.iterdump()) == before
        assert "retry" in report["resume_commands"][0]
    chrome[3].goto.assert_awaited_once()
    chrome[3].close.assert_awaited_once()
    assert not list(local.paths.html_dir.rglob("*.gz"))


@pytest.mark.parametrize("reason", WALLS)
def test_four_sources(repo, local, chrome, monkeypatch, reason):
    repo.create_plan("p", local, [WINDOW, *(replace(WINDOW, source_id=s) for s in OTHERS)])
    repo.commit_index_page(1, IndexPageResult(1, [ITEM, SECOND], True))
    assert invoke("run", "--source", SOURCE, "--max-articles", "1").exit_code == 0
    tables = ("articles", "snapshots", "query_hits", "index_pages")
    def evidence():
        return [repo.db.execute(f"SELECT * FROM {table}").fetchall() for table in tables]
    before = evidence()
    assert before[0][0]["quality_status"] == "accepted"
    archives = {p: p.read_bytes() for p in local.paths.html_dir.rglob("*.gz")}
    restrict(chrome, reason)
    original = runner.get_adapter
    def factory(source, **kwargs):
        if source == SOURCE:
            return original(source, **kwargs)
        assert "cdp_url" not in kwargs
        adapter = MagicMock(spec=["capabilities", "fetch_page"])
        adapter.capabilities.return_value = SourceCapabilities()
        adapter.fetch_page = AsyncMock(return_value=IndexPageResult(1, [], True, 0, 50, True))
        return adapter
    monkeypatch.setattr(runner, "get_adapter", factory)
    report = json.loads(invoke("resume").stdout)
    assert report["auth_diagnostics"][0]["auth_reason"] == reason
    assert report["status"] == "waiting_auth"
    assert repo.window_stats(1) == {"succeeded": 4}
    assert evidence()[:3] == before[:3] and evidence()[3][:1] == before[3]
    assert {p: p.read_bytes() for p in local.paths.html_dir.rglob("*.gz")} == archives


def test_unconfirmed_and_nothing_due(repo, local, chrome):
    repo.create_plan("p", local, [WINDOW])
    repo.db.execute("UPDATE windows SET status='waiting_auth'")
    chrome[-1].body.return_value = b"<html>synthetic unexpected page</html>"
    result = invoke("auth-check", "--reset-on-ok", "--json")
    assert result.exit_code == 1 and json.loads(result.stdout)["status"] == "unconfirmed"
    assert repo.window_stats(1) == {"waiting_auth": 1}
    repo.db.execute("UPDATE windows SET status='succeeded'")
    assert json.loads(invoke("auth-check", "--json").stdout)["status"] == "no_pending"
    chrome[3].goto.assert_awaited_once()


@pytest.mark.parametrize("check", [True, False])
async def test_cookie_login_does_not_replay(local, check):
    serve = AsyncMock(return_value=httpx.Response(401))
    async with pd.PeopleDailyAdapter(config=local, cdp_url=CDP, transport=httpx.MockTransport(serve)) as adapter:
        adapter._sync_cookies = AsyncMock()
        with pytest.raises(AuthRequiredError):
            if check:
                await adapter.check_access(ITEM)
            else:
                await adapter.resolve_detail(ITEM)
        adapter._sync_cookies.assert_awaited_once()
    serve.assert_awaited_once()


def test_reset_preserves_accepted_and_cursor(repo, local, chrome):
    repo.create_plan("p", local, [WINDOW])
    repo.commit_index_page(1, IndexPageResult(1, [ITEM, SECOND], next_page_state={"page_no": 2}))
    assert invoke("run", "--max-articles", "1", "--max-pages", "0").exit_code == 0
    repo.db.execute("UPDATE index_records SET detail_status='waiting_auth' WHERE index_pk=2")
    repo.db.execute("UPDATE windows SET status='waiting_auth'")
    before = repo.db.execute("SELECT * FROM articles").fetchall()
    assert before[0]["quality_status"] == "accepted"
    cursor = "SELECT next_page_no,pagination_state_json FROM windows"
    checkpoint = repo.db.execute(cursor).fetchone()
    assert checkpoint[0] == 2
    response = chrome[-1]
    result = invoke("auth-check", "--reset-on-ok", "--json")
    assert result.exit_code == 1 and json.loads(result.stdout)["status"] == "unconfirmed"
    response.body.return_value = sample("variant").replace(b'"abc"', b'"other"').replace(
        ITEM.title_raw.encode(), SECOND.title_raw.encode())
    chrome[3].url = SECOND.detail_url
    result = invoke("auth-check", "--reset-on-ok", "--json")
    assert json.loads(result.stdout)["reset"] == {"index": 1, "detail": 1}
    assert repo.db.execute(cursor).fetchone() == checkpoint
    assert repo.db.execute("SELECT * FROM articles").fetchall() == before
    assert repo.db.execute("SELECT count(*) FROM snapshots").fetchone()[0] == 1


@pytest.mark.parametrize("key", [
    "client_secret", "access_key", "api_key", "x-api-key", "session", "auth_code", "signature",
    "sig", "secret", "token", "ticket", "cookie", "password", "passwd", "credential", "oauth",
    "foo-key", "custom_token", "mySESSIONvalue", "auth_client_code", "%63lient-secret", "unknown",
])
async def test_url_rejected_before_storage_or_request(repo, local, chrome, key):
    url = URL + "&" + key + "=PRIVATE"
    if key != "unknown":
        assert pd.has_credentials("https://example.org/?" + key + "=PRIVATE")
    repo.create_plan("p", local, [WINDOW])
    unsafe = replace(ITEM, detail_url=url)
    with pytest.raises(ValueError):
        repo.commit_index_page(1, IndexPageResult(1, [unsafe], True))
    async with pd.PeopleDailyAdapter(config=local, cdp_url=CDP) as adapter:
        with pytest.raises(AuthRequiredError):
            await adapter.resolve_detail(unsafe)
    chrome[0].assert_not_awaited()
    info = runner.auth_diagnostic(AuthRequiredError(url), "detail", url, url, runner.auth_commands("p", None, url))
    assert info["inspect_url"] is None
    assert "PRIVATE" not in str(info) + str(list(repo.db.iterdump()))


@pytest.mark.parametrize("host", ["data.people.com.cn:443", "DATA.people.com.cn", "data.people.com.cn:444"])
def test_stop_claiming_after_first_wall(repo, local, chrome, monkeypatch, host):
    repo.create_plan("p", local, [WINDOW])
    other = replace(SECOND, detail_url=SECOND.detail_url.replace("data.people.com.cn", host))
    repo.commit_index_page(1, IndexPageResult(1, [ITEM, other], True))
    restrict(chrome, "captcha_required")
    wait = AsyncMock()
    monkeypatch.setattr(runner, "_wait", wait)
    info, = json.loads(invoke("run").stdout)["auth_diagnostics"]
    assert info["inspect_url"] == URL
    wait.assert_not_awaited()
    chrome[3].goto.assert_awaited_once()
    chrome[3].bring_to_front.assert_awaited_once()
    chrome[3].close.assert_not_awaited()
    if host.endswith(":443") or host.startswith("DATA"):
        assert repo.retry(1, [SOURCE], "detail", "waiting_auth") == 2


@pytest.mark.parametrize("command", ["run", "auth-check"])
@pytest.mark.parametrize("dom,reason", [
    ("请完成安全验证后继续访问", "captcha_required"),
    ("完成安全验证", "captcha_required"),
    *[(sample("variant").decode().replace("ozoom", "FontZoom") + control, "captcha_required")
      for control in ('<form action="/login/validateCode"><input type="password"></form>',
                      '<input name="validateCode"><img src="/validateCode">',
                      '<input id="captcha"><button>提交</button>')],
    ("<title>验证码</title><p>请填写验证码</p>", "captcha_required"),
    ('<form id="login_form" action="/login"></form>', "login_expired"),
    ("<p>访问被拒绝</p>", "access_denied"),
    (sample("validate").decode(), "captcha_required"),
])
def test_rendered_wall(repo, local, chrome, command, dom, reason):
    repo.create_plan("p", local, [WINDOW])
    repo.commit_index_page(1, IndexPageResult(1, [ITEM], True))
    chrome[3].content.return_value = dom
    if command == "auth-check":
        repo.db.execute("UPDATE index_records SET detail_status='waiting_auth'")
        result = invoke(command, "--json", "--reset-on-ok")
        assert result.exit_code == 1
        info = json.loads(result.stdout)
    else:
        info, = json.loads(invoke(command).stdout)["auth_diagnostics"]
    assert info["auth_reason"] == reason
    assert repo.db.execute("SELECT detail_status FROM index_records").fetchone()[0] == "waiting_auth"
    assert not repo.db.execute("SELECT * FROM snapshots").fetchall()
    assert not list(local.paths.html_dir.rglob("*.gz"))
    chrome[3].goto.assert_awaited_once()
    chrome[3].content.assert_awaited_once()
    chrome[3].close.assert_not_awaited()


@pytest.mark.parametrize("legacy,status", [(True, "needs_review"), (False, "needs_review"), (False, "waiting_auth")])
def test_check_rejected_hash(repo, local, chrome, monkeypatch, legacy, status):
    repo.create_plan("p", local, [WINDOW])
    repo.commit_index_page(1, IndexPageResult(1, [ITEM], True))
    assert invoke("run").exit_code == 0
    assert repo.db.execute("SELECT count(*) FROM snapshots").fetchone()[0] == 1
    repo.db.execute("UPDATE snapshots SET parse_status=?", (status,))
    if legacy:
        repo.db.execute("UPDATE snapshots SET identity_json=NULL")
    repo.db.execute("""UPDATE articles SET quality_status='needs_review',warnings_json='["id_mismatch"]'""")
    repo.db.execute("UPDATE record_targets SET verify_status='needs_review'")
    repo.db.execute("UPDATE index_records SET detail_status='waiting_auth'")
    chrome[3].close.reset_mock()
    restrict(chrome, "captcha_required")
    terminal(monkeypatch, "\r")
    before = list(repo.db.iterdump())
    result = invoke("auth-check", "--json", "--reset-on-ok")
    assert result.exit_code == 1 and json.loads(result.stdout)["status"] == "unconfirmed"
    chrome[3].close.assert_not_awaited()
    assert list(repo.db.iterdump()) == before


@pytest.mark.parametrize("url", [CDP + "?key=PRIVATE", CDP + "?token=PRIVATE", "ws://u:PRIVATE@localhost"])
def test_config_secrets(repo, local, tmp_path, url):
    folder = tmp_path / "config"
    shutil.copytree("config", folder, ignore=shutil.ignore_patterns("*.sqlite*"))
    with (folder / "newspapers/gmw.yaml").open("a", encoding="utf8") as file:
        file.write(f"\ncdp_url: {url}\n")
    with pytest.raises(ValueError) as error:
        load_config(folder / "default.yaml")
    assert "PRIVATE" not in str(error.value)
    with pytest.raises(ValueError) as error:
        repo.create_plan("p", replace(local, config_json=json.dumps({"search_url": url})))
    assert "PRIVATE" not in str(error.value) and not repo.get_plan("p")
    assert "--cdp-url" not in str(runner.auth_commands("p", None, url))


@pytest.mark.parametrize("suffix", ["?key=PRIVATE", "/path?custom=PRIVATE#more"])
def test_cdp_diagnostic_storage(repo, local, chrome, suffix):
    repo.create_plan("p", local, [WINDOW])
    restrict(chrome, "cdp_connect_failed")
    result = CliRunner().invoke(cli.app, ["run", "--plan", "p", "--cdp-url", CDP + suffix])
    assert result.exit_code == 0 and json.loads(result.stdout)["auth_diagnostics"]
    assert "PRIVATE" not in result.stdout + result.stderr
    assert "PRIVATE" not in repo.db.execute("SELECT stats_json FROM executions").fetchone()[0]


def test_cdp_origin_only():
    commands = runner.auth_commands("p", None, "ws://[::1]:9222/path?custom=PRIVATE#fragment")
    assert "--cdp-url 'ws://[::1]:9222'" in commands["check_command"]
    assert "PRIVATE" not in str(commands)


def test_check_uses_index_identity(repo, local, chrome):
    repo.create_plan("p", local, [WINDOW, replace(WINDOW, keyword="街头")])
    repo.commit_index_page(1, IndexPageResult(1, [replace(ITEM, detail_url=URL+"&id=wrong")], True))
    repo.commit_index_page(2, IndexPageResult(1, [ITEM], True))
    repo.db.execute("UPDATE index_records SET detail_status='waiting_auth'")
    result = invoke("auth-check", "--json", "--reset-on-ok")
    chrome[3].goto.assert_awaited_once_with(URL, wait_until="domcontentloaded")
    assert result.exit_code == 1 and json.loads(result.stdout)["status"] == "unconfirmed"
    assert "身份" in result.stderr
    report = json.loads(result.stdout)
    assert report["page_accessible"] and not report["identity_verified"]
    assert report["quality_status"] == "needs_review" and "id_mismatch" in report["warnings"]
    assert repo.db.execute("SELECT detail_status FROM index_records").fetchone()[0] == "waiting_auth"


@pytest.mark.parametrize("failure", [type("TargetClosedError", (Exception,), {})(), RuntimeError("Connection closed")])
def test_lost_browser(repo, local, chrome, failure):
    repo.create_plan("p", local, [WINDOW])
    chrome[3].goto.side_effect = failure
    info, = json.loads(invoke("run").stdout)["auth_diagnostics"]
    assert info["auth_reason"] == "cdp_connect_failed"
    assert repo.window_stats(1) == {"waiting_auth": 1}


@pytest.mark.parametrize("code", [408, 418, 429, 500, 503])
async def test_corrupt_gzip_retry(repo, local, code):
    repo.create_plan("p", local, [WINDOW])
    repo.commit_index_page(1, IndexPageResult(1, [ITEM], True))
    def serve(request):
        return httpx.Response(code, stream=httpx.ByteStream(b"corrupt"),
                              headers={"Content-Encoding": "gzip", "Retry-After": "3600"})
    adapter = pd.PeopleDailyAdapter(config=local, transport=httpx.MockTransport(serve))
    await runner.run_plan(repo, local, 1, adapter_factory=lambda _: adapter)
    row, = repo.db.execute("SELECT error_type,status_code FROM attempts")
    assert tuple(row) == ("HTTPStatusError", code)
    status, delay = repo.db.execute("""SELECT detail_status,
        (julianday(next_retry_at)-julianday(created_at))*86400 FROM index_records JOIN attempts ON ref_id=index_pk""").fetchone()
    assert status == "retry_wait" and delay >= 3598


@pytest.mark.parametrize("stage", ["index", "detail"])
def test_resume_diagnostic_without_request(repo, local, chrome, stage):
    repo.create_plan("p", local, [WINDOW])
    if stage == "detail":
        repo.commit_index_page(1, IndexPageResult(1, [ITEM], True))
        repo.db.execute("UPDATE index_records SET detail_status='waiting_auth'")
        repo.record_attempt(stage, 1, None, "AuthRequiredError", "captcha_required: ?client_secret=PRIVATE", 200)
    else:
        repo.db.execute("UPDATE windows SET status='waiting_auth'")
    result = invoke("resume")
    info, = json.loads(result.stdout)["auth_diagnostics"]
    assert info["stage"] == stage
    assert info["auth_reason"] == ("captcha_required" if stage == "detail" else "waiting_auth")
    assert "auth-check" in result.stderr and "PRIVATE" not in result.output
    assert "PRIVATE" not in repo.db.execute("SELECT stats_json FROM executions").fetchone()[0]
    chrome[0].assert_not_awaited()


@pytest.mark.parametrize("key", ["client_secret", "unknown"])
def test_search_url_never_echoed(repo, local, chrome, monkeypatch, key):
    repo.create_plan("p", local, [WINDOW])
    url = pd.ORIGIN + "/rmrb/s?" + key + "=PRIVATE"
    monkeypatch.setitem(local.newspapers[SOURCE], "search_url", url)
    result = invoke("run")
    info, = json.loads(result.stdout)["auth_diagnostics"]
    assert info["inspect_url"] is None
    assert "PRIVATE" not in result.stdout + result.stderr
    for query in ("SELECT stats_json FROM executions", "SELECT error_msg FROM attempts"):
        assert "PRIVATE" not in repo.db.execute(query).fetchone()[0]
    chrome[0].assert_not_awaited()


@pytest.mark.parametrize("scheme,port", [("http", 80), ("https", 443)])
def test_endpoint_key(scheme, port):
    assert runner._endpoint(f"{scheme.upper()}://DATA.people.com.cn:{port}/rmrb/s?a=1") == (
        scheme, "data.people.com.cn", None, "/rmrb/s")


def test_legacy_unsafe_waiting_url(repo, local, chrome):
    repo.create_plan("p", local, [WINDOW])
    repo.commit_index_page(1, IndexPageResult(1, [ITEM], True))
    unsafe = URL + "&opaque=PRIVATE"
    repo.db.execute("UPDATE index_records SET detail_status='waiting_auth',detail_url=?", (unsafe,))
    repo.db.execute("UPDATE query_hits SET observed_detail_url=?", (unsafe,))
    result = invoke("resume")
    info, = json.loads(result.stdout)["auth_diagnostics"]
    assert info["inspect_url"] is None and "PRIVATE" not in result.output
    assert "PRIVATE" not in repo.db.execute("SELECT stats_json FROM executions").fetchone()[0]
    chrome[0].assert_not_awaited()
    exc = AuthRequiredError(inspect_url="https://example.org/?opaque=PRIVATE")
    assert runner.auth_diagnostic(exc, "detail", "标题", URL, {})["inspect_url"] is None


async def test_live_page_after_post(local, chrome):
    connect, browser, context, page, response = chrome
    restrict(chrome, "captcha_required")
    entered, confirm = asyncio.Event(), asyncio.Event()

    async def wait(info):
        entered.set()
        await confirm.wait()
        return True

    manager = pd.async_playwright()
    async with pd.PeopleDailyAdapter(config=local, cdp_url=CDP, human_waiter=wait) as adapter:
        adapter.defer_detail_archive = True
        task = asyncio.create_task(adapter.resolve_detail(ITEM))
        await asyncio.wait_for(entered.wait(), 2)
        assert not task.done() and adapter._page is page and adapter._keep_page_open
        manager.__aexit__.assert_not_awaited()
        browser.close.assert_not_called()
        context.close.assert_not_called()
        page.close.assert_not_awaited()
        page.url = pd.ORIGIN + "/member/validateCode"
        confirm.set()
        result = await task
        assert result.raw_bytes == sample("variant") and result.final_url == page.url
        assert result.parse_result.quality_status == "accepted" and not adapter._keep_page_open
        assert not list(local.paths.html_dir.rglob("*.gz"))
    connect.assert_awaited_once()
    context.new_page.assert_awaited_once()
    response.body.assert_awaited_once()
    page.goto.assert_awaited_once()
    page.reload.assert_not_awaited()


async def test_repeated_intervention_only_archives_verified_articles(repo, local, chrome):
    repo.create_plan("p", local, [WINDOW])
    repo.commit_index_page(1, IndexPageResult(1, [ITEM, SECOND], True))
    restrict(chrome, "captcha_required")
    page = chrome[3]
    good = sample("variant").decode()
    second = good.replace('"abc"', '"other"').replace(ITEM.title_raw, SECOND.title_raw)
    answers = iter(["<html>synthetic loading</html>", second, good, second])
    prompts = []

    async def wait(info):
        prompts.append(info)
        expected = int(info["article_title"] == SECOND.title_raw)
        assert repo.db.execute("SELECT count(*) FROM snapshots").fetchone()[0] == expected
        assert len(list(local.paths.html_dir.rglob("*.gz"))) == expected
        page.content.return_value = next(answers)
        return True

    adapter = pd.PeopleDailyAdapter(config=local, cdp_url=CDP, human_waiter=wait)
    result = await runner.run_plan(repo, local, 1, adapter_factory=lambda _: adapter)
    assert result["status"] == "succeeded" and len(prompts) == 4
    assert prompts[1]["warnings"] == ["正文仍在加载，请等待加载完成"]
    assert "title_mismatch" in prompts[2]["warnings"]
    assert [r[0] for r in repo.db.execute("SELECT quality_status FROM articles")] == ["accepted"] * 2
    assert len(list(local.paths.html_dir.rglob("*.gz"))) == 2
    chrome[0].assert_awaited_once()
    chrome[2].new_page.assert_awaited_once()
    assert [call.args[0] for call in page.goto.await_args_list] == [URL, SECOND.detail_url]
    page.reload.assert_not_awaited()


def terminal(monkeypatch, keys, ready=lambda: True):
    chars = iter(keys)
    monkeypatch.setattr(cli, "sys", SimpleNamespace(stdin=MagicMock(isatty=lambda: True)))
    monkeypatch.setattr(cli, "os", SimpleNamespace(name="nt"))
    monkeypatch.setitem(sys.modules, "msvcrt", SimpleNamespace(kbhit=ready, getwch=lambda: next(chars)))


async def test_terminal_wait_allows_other_paper_to_commit(repo, local, chrome, monkeypatch):
    local = replace(local, fetch=replace(local.fetch, per_host_min_interval_seconds=0))
    repo.create_plan("p", local, [WINDOW, *(replace(WINDOW, source_id=s) for s in OTHERS)])
    public = IndexRecordInput("public", "公开", original_url="https://a.test/public")
    repo.commit_index_page(1, IndexPageResult(1, [ITEM, public], True))
    for i in range(2, 5):
        record = IndexRecordInput(str(i), str(i), original_url=f"https://a.test/{i}")
        repo.commit_index_page(i, IndexPageResult(1, [record], True))
    requests = []
    restrict(chrome, "login_expired")
    polling = asyncio.Event()

    def ready():
        polling.set()
        return repo.db.execute("SELECT count(*) FROM articles WHERE quality_status='accepted'").fetchone()[0] == 3

    async def serve(request):
        await polling.wait()
        requests.append(request.url.path)
        return httpx.Response(200, text=f"<p>synthetic {request.url.path}</p>")

    terminal(monkeypatch, "x\bq\r", ready)
    worker = MagicMock(spec=["parse_article_html"])
    worker.parse_article_html.side_effect = lambda text, url, title: pd.ParseResult(
        "synthetic", "1", title=title, body_text=text, quality_status="accepted")
    people = pd.PeopleDailyAdapter(config=local, cdp_url=CDP)
    result = await asyncio.wait_for(runner.run_plan(
        repo, local, 1, adapter_factory=lambda s: people if s == SOURCE else worker,
        downloader_transport=httpx.MockTransport(serve), **cli._human_options(CDP, None)), 5)
    assert all(result["sources"][s]["accepted_total"] == 1 for s in OTHERS)
    assert sorted(requests) == ["/2", "/3", "/4"]
    assert result["status"] == "waiting_auth" and not people.stop_event.is_set()


@pytest.mark.parametrize("key", ["q\r", "\x03"])
async def test_persistent_wall_preserves_checkpoint(repo, local, chrome, monkeypatch, key):
    repo.create_plan("p", local, [WINDOW])
    repo.commit_index_page(1, IndexPageResult(1, [ITEM, SECOND], True))
    page = chrome[3]
    page.content.side_effect = [sample("variant").decode(), sample("validate").decode(),
                                sample("validate").decode(), "<p>拒绝访问</p>"]
    terminal(monkeypatch, "\r\r" + key)
    options = cli._human_options(CDP, True)
    adapter = pd.PeopleDailyAdapter(config=local, cdp_url=CDP)
    result = await runner.run_plan(repo, local, 1, adapter_factory=lambda _: adapter, **options)
    assert options["stop_event"].is_set() == (key == "\x03")
    assert result["stop_reason"] == ("stopped" if key == "\x03" else "waiting_auth")
    assert [r[0] for r in repo.db.execute("SELECT detail_status FROM index_records ORDER BY index_pk")] == [
        "succeeded", "waiting_auth"]
    assert repo.db.execute("SELECT title FROM articles").fetchone()[0] == ITEM.title_raw
    assert repo.db.execute("SELECT count(*) FROM snapshots").fetchone()[0] == 1
    assert len(list(local.paths.html_dir.rglob("*.gz"))) == 1
    assert page.goto.await_count == 2 and page.content.await_count == 4
    page.reload.assert_not_awaited()
    page.close.assert_not_awaited()


def test_resume_waits_for_valid_index(repo, local, chrome, monkeypatch):
    repo.create_plan("p", local, [WINDOW])
    page = chrome[3]
    page.goto.side_effect = lambda url, **kw: setattr(page, "url", url) or chrome[-1]
    page.content.side_effect = ["请先登录", "<html>synthetic loading</html>", sample("search_empty").decode()]
    terminal(monkeypatch, "\r\r")
    result = invoke("resume", "--wait-for-human")
    assert result.exit_code == 0 and repo.window_stats(1) == {"succeeded": 1}, result.output
    assert WINDOW.keyword in result.stderr and "Missing search field" in result.stderr
    assert len(list(local.paths.html_dir.rglob("*.gz"))) == 1
    page.goto.assert_awaited_once()
    page.reload.assert_not_awaited()


def test_interactive_check_reports_scope(repo, local, chrome, monkeypatch):
    repo.create_plan("p", local, [WINDOW])
    repo.commit_index_page(1, IndexPageResult(1, [ITEM], True))
    repo.db.execute("UPDATE index_records SET detail_status='waiting_auth'")
    page = chrome[3]
    restrict(chrome, "captcha_required")
    page.content.side_effect = ["请先登录", "拒绝访问", sample("variant").decode()]
    terminal(monkeypatch, "\r\r")
    result = invoke("auth-check", "--json")
    report = json.loads(result.stdout)
    assert result.exit_code == 0 and report["page_accessible"] and report["identity_verified"]
    assert report["batch_authorization"] == "single_page_verified_only"
    assert report["quality_status"] == "accepted" and "access_denied" in result.stderr
    page.goto.assert_awaited_once()
    page.reload.assert_not_awaited()
    assert repo.db.execute("SELECT detail_status FROM index_records").fetchone()[0] == "waiting_auth"
    assert not list(local.paths.html_dir.rglob("*.gz"))


FRAGMENTED_DENIAL = '<div role="dialog" aria-modal="true">账号<span id="reason">无法正常使用</span></div>'


@pytest.mark.parametrize("overlay,reason", [
    (FRAGMENTED_DENIAL, "access_denied"),
    ('<div role="dialog" aria-modal="true">账号无法正常使用</div>', "access_denied"),
    ('<div style="position:fixed;inset:0;background:white;z-index:9999">请先登录</div>', "login_expired"),
    ('<div style="position:absolute;z-index:10">账户无法正常使用</div>', "access_denied"),
    ('<div role="dialog">拒绝访问</div>', "access_denied"),
    ('<div role="alertdialog">请先登录</div>', "login_expired"),
    ('<div aria-modal="true"><input name="validateCode"></div>', "captcha_required"),
    ('<div class="overlay">安全验证</div>', "captcha_required"),
])
def test_overlay_prevents_reset(repo, local, chrome, monkeypatch, overlay, reason):
    repo.create_plan("p", local, [WINDOW])
    repo.commit_index_page(1, IndexPageResult(1, [ITEM], True))
    repo.db.execute("UPDATE index_records SET detail_status='waiting_auth'")
    restrict(chrome, "captcha_required")
    chrome[3].content.side_effect = ["请先登录", sample("variant").decode() + overlay]
    terminal(monkeypatch, "\rq\r")
    result = invoke("auth-check", "--json", "--reset-on-ok")
    assert json.loads(result.stdout)["status"] == "waiting_auth" and reason in result.stderr
    assert repo.db.execute("SELECT detail_status FROM index_records").fetchone()[0] == "waiting_auth"
    chrome[3].close.assert_not_awaited()


@pytest.mark.parametrize("code", [401, 403])
async def test_unchanged_forbidden(local, chrome, code):
    page, response = chrome[3:]
    response.status = code
    good = sample("variant").decode()
    changes = ["", "<!-- tick -->", '<div style="display:none">请先登录</div>', "<footer>12:01</footer>",
               "<script>tick()</script><style>body{}</style>", "<template>tick</template>",
               '<div style="opacity:0">tick</div>']
    page.content.side_effect = [good, *(good + change for change in changes)]
    wait = AsyncMock(side_effect=[True] * len(changes) + [False])
    async with pd.PeopleDailyAdapter(config=local, cdp_url=CDP, human_waiter=wait) as adapter:
        with pytest.raises(AuthRequiredError):
            await adapter.resolve_detail(ITEM)
    assert wait.await_count == len(changes) + 1
    assert not local.paths.html_dir.exists()
    page.goto.assert_awaited_once()
    page.reload.assert_not_awaited()


@pytest.mark.parametrize("hidden", ["hidden", 'aria-hidden="true"', 'style="display:none"',
                                    'style="visibility:hidden"', 'style="opacity: 0"'])
def test_inactive_overlay(hidden):
    pd.checked_document(sample("variant").decode() + f'<div {hidden}><div role="dialog">请先登录</div></div>')


async def test_forbidden_search_cosmetic_changes(local, chrome):
    page, response = chrome[3:]
    response.status = 403
    page.url = pd.ORIGIN + "/member/validateCode"
    qs = json.dumps(pd.build_qs(WINDOW.keyword, WINDOW))
    dom = sample("search_empty").decode() + f"""<input type="hidden" name="qs" value='{qs}'>"""
    page.content.side_effect = [dom, dom + "<!-- tick -->", dom + "<footer>12:01</footer>"]
    wait = AsyncMock(side_effect=[True, True, False])
    async with pd.PeopleDailyAdapter(config=local, cdp_url=CDP, human_waiter=wait) as adapter:
        with pytest.raises(AuthRequiredError):
            await adapter.fetch_page(WINDOW.keyword, WINDOW)
    page.goto.assert_awaited_once()
    assert not local.paths.html_dir.exists()


async def test_forbidden_replaced_by_article(local, chrome):
    restrict(chrome, "access_denied")
    page = chrome[3]
    good = sample("variant").decode()
    page.content.side_effect = ["拒绝访问", good.replace('id="ozoom"', 'id="ozoom" hidden'), good]
    wait = AsyncMock(side_effect=[True, True])
    async with pd.PeopleDailyAdapter(config=local, cdp_url=CDP, human_waiter=wait) as adapter:
        assert (await adapter.resolve_detail(ITEM)).parse_result.quality_status == "accepted"
    assert wait.await_count == 2
    page.goto.assert_awaited_once()


@pytest.mark.parametrize("marker", [
    'aria-busy="true"', 'class="skeleton"', 'data-loading="true"', "加载中…", "正文加载中…",
    "正在加载中，请稍候…", "加载<span>中…</span>", "内容加载中", "loading...", "ancestor", "trailing",
])
async def test_loading_body(local, chrome, marker):
    restrict(chrome, "captcha_required")
    good = sample("variant").decode().replace("<p>他又出发了，车筐里有ＡＢＣ。</p>", "")
    busy = good.replace('id="ozoom"', f'id="ozoom" {marker}') if "=" in marker else good.replace(
        "</p>", f"</p><p>{marker}</p>")
    if marker == "ancestor":
        busy = good.replace('class="div_detail"', 'class="div_detail" aria-busy="true"')
    elif marker == "trailing":
        busy = good.replace("</p>", "</p><br>正文加载中…")
    adapter = pd.PeopleDailyAdapter(config=local)
    assert adapter.parse_article_html(busy, URL, record=ITEM).quality_status != "accepted"
    chrome[3].content.side_effect = ["请先登录", busy, good]
    wait = AsyncMock(side_effect=[True, True])
    async with pd.PeopleDailyAdapter(config=local, cdp_url=CDP, human_waiter=wait) as adapter:
        result = await adapter.resolve_detail(ITEM)
    assert result.raw_bytes == good.encode() and "加载" in str(wait.await_args)
    chrome[3].goto.assert_awaited_once()
    chrome[3].reload.assert_not_awaited()


@pytest.mark.parametrize("case", ["hidden", "template", "fragmented"])
async def test_unconfirmed_detail_after_post(local, chrome, case):
    restrict(chrome, "captcha_required")
    page = chrome[3]
    page.url = pd.ORIGIN + "/member/validateCode"
    good = sample("variant").decode()
    blocked = {"hidden": good.replace('id="ozoom"', 'id="ozoom" hidden'),
               "template": f"<template>{good}</template>", "fragmented": good + FRAGMENTED_DENIAL}
    page.content.side_effect = ["请先登录", blocked[case], good]
    wait = AsyncMock(side_effect=[True, True])
    async with pd.PeopleDailyAdapter(config=local, cdp_url=CDP, human_waiter=wait) as adapter:
        assert (await adapter.resolve_detail(ITEM)).raw_bytes == good.encode()
    assert wait.await_count == 2
    page.goto.assert_awaited_once()
    page.reload.assert_not_awaited()


@pytest.mark.parametrize("text", ["本报讯　今日起全市恢复通车。", "本报讯　工作人员说，系统正在加载中，预计今日全市恢复通车。"])
async def test_brief_after_post(local, chrome, text):
    restrict(chrome, "captcha_required")
    page = chrome[3]
    page.url = pd.ORIGIN + "/member/validateCode"
    good = sample("variant").decode().split('<div id="ozoom">')[0] + f'<div id="ozoom"><p>{text}</p></div></div>'
    page.content.side_effect = ["请先登录", good]
    async with pd.PeopleDailyAdapter(config=local, cdp_url=CDP, human_waiter=AsyncMock(side_effect=[True])) as adapter:
        assert (await adapter.resolve_detail(ITEM)).parse_result.quality_status == "accepted"
    page.goto.assert_awaited_once()
    page.reload.assert_not_awaited()


@pytest.mark.parametrize("code", [408, 418, 429, 500, 502, 503, 504])
@pytest.mark.parametrize("body,reason", [
    (sample("variant") + '<div role="dialog">账号无法正常使用</div>'.encode(), "access_denied"),
    (sample("validate"), "captcha_required"),
    ("请先登录".encode(), "login_expired"),
    ("访问受限".encode(), "access_denied"),
], ids=["modal", "captcha", "login", "denial"])
async def test_transient_wall(local, chrome, code, body, reason):
    chrome[-1].body.return_value = body
    chrome[-1].status = code
    chrome[3].content.return_value = body.decode()
    wait = AsyncMock(side_effect=[True, False])
    async with pd.PeopleDailyAdapter(config=local, cdp_url=CDP, human_waiter=wait) as adapter:
        with pytest.raises(AuthRequiredError):
            await adapter.resolve_detail(ITEM)
    assert wait.await_count == 2 and wait.await_args.args[0]["auth_reason"] == reason
    chrome[3].goto.assert_awaited_once()


@pytest.mark.parametrize("code", [429, 503])
@pytest.mark.parametrize("restricted", [False, True])
async def test_transient_retries(repo, local, chrome, code, restricted):
    config = replace(local, retry=replace(local.retry, max_auto_retries=2, max_idle_wait_seconds=120, jitter_ratio=0))
    repo.create_plan("p", config, [WINDOW])
    repo.commit_index_page(1, IndexPageResult(1, [ITEM], True))
    page, response = chrome[3:]
    page.content.return_value = sample("variant").decode() + FRAGMENTED_DENIAL if restricted else "temporary"
    response.body.return_value = page.content.return_value.encode()
    response.status = code
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)

    async def sleep(seconds):
        nonlocal now
        now += timedelta(seconds=seconds)

    wait = AsyncMock(side_effect=[True, False])
    adapter = pd.PeopleDailyAdapter(config=config, cdp_url=CDP)
    await runner.run_plan(repo, config, 1, adapter_factory=lambda _: adapter, human_waiter=wait,
                          clock=lambda: now, sleep=sleep)
    assert page.goto.await_count == (1 if restricted else 3)
    assert wait.await_count == (2 if restricted else 0)
    status = repo.db.execute("SELECT detail_status FROM index_records").fetchone()[0]
    assert status == ("waiting_auth" if restricted else "failed")


@pytest.mark.parametrize("name", ["search_empty", "search_p1"])
async def test_recover_bound_search_only(local, chrome, name):
    restrict(chrome, "captcha_required")
    page = chrome[3]
    dom = sample(name).decode()
    qs = json.dumps(pd.build_qs(WINDOW.keyword, WINDOW))
    dom = dom.replace("qs=test", "qs=" + quote(qs))
    post = pd.ORIGIN + "/member/validateCode"
    answers = iter([
        (str(httpx.URL(pd.ORIGIN + "/rmrb/s", params={"qs": json.dumps(pd.build_qs("快递员", WINDOW))})), dom),
        (post, dom + f"""<input name="qs" value='{qs.replace("2020-", "2021-")}'>"""),
        (post, dom),
        (pd.ORIGIN + "/unrelated", dom + f"""<input name="qs" value='{qs}'>"""),
        (post, dom + f"""<nav><input type="hidden" name="qs" value='{qs}'></nav>"""),
    ])

    async def confirm(info):
        page.url, page.content.return_value = next(answers)
        return True

    wait = AsyncMock(side_effect=confirm)
    async with pd.PeopleDailyAdapter(config=local, cdp_url=CDP, human_waiter=wait) as adapter:
        if name == "search_p1":
            adapter.settings = dict(adapter.settings, page_size=2)
        result = await adapter.fetch_page(WINDOW.keyword, WINDOW)
    assert result.empty_confirmed == (name == "search_empty")
    assert wait.await_count == 5 and "检索" in str(wait.await_args)
    page.goto.assert_awaited_once()
    page.reload.assert_not_awaited()
    assert len(list(local.paths.html_dir.rglob("*.gz"))) == 1


@pytest.mark.parametrize("case", [
    "template", "noscript", "script", "nav", "type", "tr", "pageSize", "link", "summary", "select", "pagination",
    "split", "prefixed", "disabled",
])
async def test_reject_unbound_or_conflicting_search(local, chrome, case):
    restrict(chrome, "captcha_required")
    page = chrome[3]
    qs = json.dumps(pd.build_qs(WINDOW.keyword, WINDOW))
    field = f"""<input type="hidden" name="qs" value='{qs}'>"""
    dom = sample("search_empty").decode()
    page.url = pd.ORIGIN + "/member/validateCode"
    if case in ("template", "noscript"):
        dom += f"<{case}>{field}</{case}>"
    elif case == "script":
        dom += f'<script type="text/template">{field}</script>'
    elif case == "nav":
        dom += field + '<nav><input name="keyword" value="其他"></nav>'
    elif case == "summary":
        dom += field + '<div class="query-summary">检索词：其他</div>'
    elif case == "split":
        dom += field + "<div><span>检索词：</span><b>快递员</b></div>"
    elif case == "prefixed":
        dom += field + "<div>当前条件：检索词：快递员</div>"
    elif case == "disabled":
        dom += f"<fieldset disabled>{field}</fieldset>"
    elif case == "select":
        dom += field + '<header><select name="type"><option selected value="2">其他</option></select></header>'
    elif case == "pagination":
        dom += field + '<script>pageNo=2;</script>'
    elif case == "link":
        other = quote(json.dumps(pd.build_qs("其他", WINDOW)))
        dom = sample("search_p1").decode().replace("qs=test", "qs=" + other) + field
    else:
        page.url = str(httpx.URL(pd.ORIGIN + "/rmrb/s", params={"qs": qs, case: "99"}))
    page.content.side_effect = ["请先登录", dom]
    wait = AsyncMock(side_effect=[True, False])
    async with pd.PeopleDailyAdapter(config=local, cdp_url=CDP, human_waiter=wait) as adapter:
        if case == "link":
            adapter.settings = dict(adapter.settings, page_size=2)
        with pytest.raises(AuthRequiredError):
            await adapter.fetch_page(WINDOW.keyword, WINDOW)
    page.goto.assert_awaited_once()
    page.reload.assert_not_awaited()
    assert not local.paths.html_dir.exists()


def test_first_legend_binds_search_despite_keywords_in_results():
    qs = json.dumps(pd.build_qs(WINDOW.keyword, WINDOW))
    dom = sample("search_empty").decode() + f"""
        <fieldset disabled><legend><input type="hidden" name="qs" value='{qs}'></legend></fieldset>
        <div class="sreach_li"><h3>检索词：快递员</h3></div>
        <ul class="result-list"><li>关键词：配送</li></ul>"""
    pd._check_search_binding(pd._document(dom), pd.ORIGIN + "/member/validateCode",
                             WINDOW.keyword, WINDOW, {"qs": qs})


@pytest.mark.parametrize("command", ["auth-check", "resume"])
@pytest.mark.parametrize("summary", [
    "<div><span>检索</span>词：<b>快递员</b></div>",
    "<div><span>检索</span><span>词</span>：<b>快<span>递员</span></b></div>",
])
def test_inline_summary_conflict(repo, local, chrome, monkeypatch, command, summary):
    repo.create_plan("p", local, [WINDOW])
    page = chrome[3]
    page.goto.side_effect = lambda url, **kw: setattr(page, "url", url) or chrome[-1]
    page.content.side_effect = ["请先登录", sample("search_empty").decode() + summary]
    terminal(monkeypatch, "\rq\r")
    if command == "auth-check":
        repo.db.execute("UPDATE windows SET status='waiting_auth'")
        result = invoke(command, "--reset-on-ok")
    else:
        result = invoke(command, "--wait-for-human")
    assert "无法确认检索词和日期范围" in result.stderr, result.output
    assert repo.window_stats(1) == {"waiting_auth": 1}
    assert not list(local.paths.html_dir.rglob("*.gz"))


async def test_visible_search_summary(local, chrome):
    restrict(chrome, "captcha_required")
    page = chrome[3]
    page.url = pd.ORIGIN + "/member/validateCode"
    summary = '<div class="query-summary">检索词：<b>骑手</b> 日期：2020-01-01 至 2026-12-31 第1页 每页50条</div>'
    page.content.side_effect = ["请先登录", sample("search_empty").decode() + summary]
    wait = AsyncMock(side_effect=[True])
    async with pd.PeopleDailyAdapter(config=local, cdp_url=CDP, human_waiter=wait) as adapter:
        assert (await adapter.fetch_page(WINDOW.keyword, WINDOW)).empty_confirmed
    page.goto.assert_awaited_once()


@pytest.mark.parametrize("keys,expected", [("\xe0Hq\r", False), ("\x00;\r", True)])
async def test_extended_key(monkeypatch, keys, expected):
    polls = iter([True, False, True, True, True])
    terminal(monkeypatch, keys, lambda: next(polls))
    assert await cli.wait_for_human_confirmation("", asyncio.Event()) is expected


@pytest.mark.parametrize("keys,expected", [
    ("\x1b[[Aq\n\n", False), ("\x1b[1;2A\x1bOP中\x7fq\n", False), ("中\b\n", True), ("", False),
])
async def test_posix_input(monkeypatch, keys, expected):
    data = iter(keys.encode())
    monkeypatch.setattr(cli, "sys", SimpleNamespace(stdin=MagicMock(isatty=lambda: True)))
    monkeypatch.setattr(cli, "os", SimpleNamespace(name="posix", read=lambda *_: bytes([next(data)]) if keys else b""))
    monkeypatch.setitem(sys.modules, "select", SimpleNamespace(select=lambda *_: ([1], [], [])))
    assert await cli.wait_for_human_confirmation("", asyncio.Event()) is expected


async def test_paste_yields(monkeypatch):
    terminal(monkeypatch, "x" * 1000 + "\x03")
    stop = asyncio.Event()
    asyncio.get_running_loop().call_soon(stop.set)
    read = MagicMock(wraps=sys.modules["msvcrt"].getwch)
    monkeypatch.setattr(sys.modules["msvcrt"], "getwch", read)
    assert not await cli.wait_for_human_confirmation("", stop)
    assert 0 < read.call_count < 1000


def test_recovery_snippet():
    doc = Path("docs/people-daily-auth-and-epaper-assessment.md").read_text(encoding="utf8")
    assert "ConvertFrom-Json" in doc and "if ($LASTEXITCODE -eq 0 -and $check.status -eq 'accessible')" in doc
