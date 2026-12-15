import json
from dataclasses import replace
from datetime import date

import httpx
import pytest
from typer.testing import CliRunner

from newscollector import cli, runner
from newscollector.archive import HtmlArchive
from newscollector.fetch.downloader import AsyncDownloader
from newscollector.index.base import IndexPageResult, IndexRecordInput, PaginationDrift
from newscollector.index.newspapers.base import SourceCapabilities
from newscollector.index.newspapers.gmw import GmwPage
from newscollector.index.planner import full_range_window
from newscollector.index.ringdata_cdp import AuthRequiredError
from newscollector.monitor import plan_audit_summary
from newscollector.parse.base import ParseResult

SOURCE = "gmw_gmrb"
WINDOW = full_range_window("骑手", date(2026, 1, 1), date(2026, 1, 2), SOURCE)
URL = "https://epaper.gmw.cn/gmrb/sample"


@pytest.fixture
def local(cfg, tmp_path):
    return replace(cfg, retry=replace(cfg.retry, max_idle_wait_seconds=0, jitter_ratio=0),
                   paths=replace(cfg.paths, db_path=tmp_path / "db.sqlite", html_dir=tmp_path / "html"),
                   fetch=replace(cfg.fetch, per_host_min_interval_seconds=0))


class Adapter:
    def __init__(self, page):
        self.page = page

    def capabilities(self):
        return SourceCapabilities(supports_date_filter=True, display_cap=2)

    async def fetch_page(self, keyword, window, state):
        return self.page(window, state)

    def parse_article_html(self, html, url, title):
        return ParseResult("test", "1", body_text=html, quality_status="accepted", carrier="website")


def offline(page, code=200):
    return dict(adapter_factory=lambda _: Adapter(page),
                downloader_transport=httpx.MockTransport(lambda _: httpx.Response(code, text="<p>synthetic</p>")))


async def test_split_newer_first_then_partial(repo, local):
    pid = repo.create_plan("s", local, [WINDOW])
    calls = []

    def page(window, state):
        calls.append(window.start_date.day)
        if window.start_date.day == 1:
            return IndexPageResult(1, [], reported_hits=3)
        return IndexPageResult(1, [], True, 0, empty_confirmed=True)

    result = await runner.run_plan(repo, local, pid, **offline(page))
    assert calls == [1, 2, 1]
    assert result["status"] == "needs_review"
    assert repo.window_stats(pid) == {"split": 1, "partial_capacity": 1, "succeeded": 1}
    assert repo.db.execute("SELECT count(*) FROM index_pages").fetchone()[0] == 1


@pytest.mark.parametrize("error,state", [(AuthRequiredError, "waiting_auth"), (PaginationDrift, "needs_review"),
                                          (httpx.ReadTimeout, "retry_wait")])
async def test_index_errors(repo, local, error, state):
    pid = repo.create_plan("s", local, [WINDOW])

    def page(window, cursor):
        raise error() if error == AuthRequiredError else error("synthetic")

    await runner.run_plan(repo, local, pid, **offline(page))
    assert tuple(repo.db.execute("SELECT status,next_page_no FROM windows").fetchone()) == (state, 1)
    assert plan_audit_summary(repo, pid)["attempts"][0]["error_type"] == error.__name__
    assert repo.retry(pid, [SOURCE], "index", "all") == 1


async def test_retry_cursor_then_budget(repo, local):
    pid = repo.create_plan("s", local, [WINDOW])
    cursor = dict(raw_page=31, page_no=1)
    records = [IndexRecordInput(str(n), "标题", detail_url=URL + str(n), carrier="newspaper") for n in range(2)]

    def page(window, state):
        if state is None:
            return GmwPage(1, [], status="retry_wait", next_page_state=cursor)
        assert state == cursor
        return GmwPage(1, records, True)

    await runner.run_plan(repo, local, pid, **offline(page))
    assert repo.retry(pid, [SOURCE], "index", "transient") == 1
    result = await runner.run_plan(repo, local, pid, resume=True, max_pages=1, max_articles=1, **offline(page))
    assert result["status"] == "pending"
    assert repo.db.execute("SELECT carrier FROM articles").fetchone()[0] == "website"
    result = await runner.run_plan(repo, local, pid, resume=True, **offline(page, 503))
    assert result["status"] == "retry_wait"
    assert tuple(repo.db.execute("SELECT execution_id,status_code FROM attempts WHERE stage='fetch'").fetchone()) == (
        result["execution_id"], 503)
    assert repo.retry(pid, [SOURCE], "fetch", "transient") == 1
    assert (await runner.run_plan(repo, local, pid, resume=True, **offline(page)))["status"] == "succeeded"


async def test_resume_unparsed_snapshot(repo, local):
    pid = repo.create_plan("s", local, [WINDOW])
    repo.commit_index_page(1, IndexPageResult(1, [IndexRecordInput("1", "标题", original_url=URL)], True))
    args = offline(None)
    async with AsyncDownloader(local.fetch, HtmlArchive(local.paths.html_dir), args["downloader_transport"]) as client:
        repo.commit_fetch_result(1, await client.download(URL))
    result = await runner.run_plan(repo, local, pid, resume=True, **offline(None, 503))
    assert result["status"] == "succeeded"
    assert repo.db.execute("SELECT attempts FROM url_targets").fetchone()[0] == 1


@pytest.mark.parametrize("command", ["run", "resume"])
def test_cli_dispatch_only(monkeypatch, local, repo, command):
    repo.create_plan("s", local, [WINDOW])

    async def stub(repo, cfg, pid, **kwargs):
        return {k: v for k, v in kwargs.items() if k != "stop_event"}

    monkeypatch.setattr(runner, "run_plan", stub)
    monkeypatch.setattr(cli, "load_config", lambda _: local)
    result = CliRunner().invoke(cli.app, [command, "--plan", "s", "--source", SOURCE, "--max-pages", "1",
                                         "--max-articles", "5", "--cdp-url", "http://127.0.0.1:9222"])
    assert result.exit_code == 0, result.exception
    assert json.loads(result.output) == dict(resume=command == "resume", sources=[SOURCE], max_pages=1,
                                             max_articles=5, cdp_url="http://127.0.0.1:9222")



@pytest.mark.parametrize("failure,state", [("http", "retry_wait"), ("parse", "needs_review")])
async def test_people_detail_failure_and_retry(repo, local, failure, state):
    from pathlib import Path
    from newscollector.index.newspapers import get_adapter

    pid = repo.create_plan("s", local, [replace(WINDOW, source_id="people_daily")])
    url = "https://data.people.com.cn/rmrb/pd.html?id=1"
    record = IndexRecordInput("1", "路上的外卖骑手（人文茶座）", detail_url=url, carrier="newspaper",
                              date_raw="2026-12-13", edition_raw="07版")
    repo.commit_index_page(1, IndexPageResult(1, [record], True))
    raw = (Path(__file__).parents[1] / "fixtures/newspapers/people_detail_2026.html").read_bytes()
    raw = b'<meta name="article-id" content="1">' + raw
    responses = [httpx.Response(503 if failure == "http" else 200, content=b"<!-- synthetic --><p></p>"),
                 httpx.Response(200, content=raw)]
    transport = httpx.MockTransport(lambda _: responses.pop(0))

    def factory(source):
        return get_adapter(source, config=local, transport=transport)

    for resume in (False, True):
        result = await runner.run_plan(repo, local, pid, resume=resume, adapter_factory=factory,
                                       downloader_transport=transport)
        if not resume:
            row = repo.db.execute("SELECT * FROM index_records").fetchone()
            assert row["detail_status"] == state and row["detail_attempts"] == 1 and row["detail_error"]
            assert repo.db.execute("SELECT count(*) FROM attempts WHERE stage='detail'").fetchone()[0] == 1
            reason = "needs_review" if failure == "parse" else "transient"
            assert repo.retry(pid, ["people_daily"], "detail", reason) == 1
    assert result["status"] == "succeeded", result
    assert tuple(repo.db.execute("SELECT detail_status,original_url FROM index_records").fetchone()) == (
        "succeeded", None)
    assert "ＡＢＣ" in repo.db.execute("SELECT content_raw FROM articles").fetchone()[0]
    path = repo.db.execute("SELECT raw_path FROM snapshots WHERE parse_status='succeeded'").fetchone()[0]
    assert HtmlArchive(local.paths.html_dir).read_bytes(path) == raw

