"""Deterministic M4 scenarios. All HTTP is served from synthetic fixtures."""
import asyncio
import gzip
import json
import shutil
import subprocess
import sys
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import parse_qsl

import httpx
import pyarrow.parquet as pq
import pytest
from typer.testing import CliRunner

from newscollector.cli import app
from newscollector.config import load_config
from newscollector.db.repository import Repository
from newscollector.export import export_plan
from newscollector.index.base import IndexPageResult, IndexRecordInput
from newscollector.index.newspapers import get_adapter, list_sources
from newscollector.index.newspapers.base import DetailResult, SourceCapabilities
from newscollector.index.planner import full_range_window
from newscollector.index.ringdata_cdp import AuthRequiredError
from newscollector.monitor import plan_status_summary
from newscollector.parse.base import ParseResult
from newscollector.runner import run_plan

WORKER = "workercn_grrb"
PEOPLE = "people_daily"
CYOL = "cyol_zgqnb"
WORD = "外卖骑手"
CONFIG = Path("config/rider_four_newspapers.yaml")
FIX = Path(__file__).parents[1] / "fixtures/newspapers"
FIELDS = """article_id title subtitle intro_title content_raw paragraphs publication_date_index
publication_date_page publisher_raw original_source source_id carrier author section edition article_url
detail_url final_url provider_id matched_keywords crawl_time parser_name parser_version quality_status
relevance_status raw_html_path""".split()


@pytest.fixture
def cfg(tmp_path):
    shutil.copytree("config", tmp_path / "config")
    config = load_config(tmp_path / CONFIG)
    return replace(config, fetch=replace(config.fetch, per_host_min_interval_seconds=0))


@pytest.fixture
def repo(cfg):
    with closing(Repository(cfg.paths.db_path)) as db:
        yield db


def create(repo, cfg, sources=(WORKER,)):
    return repo.create_plan("sample", cfg, [full_range_window(
        WORD, cfg.search.start_date, cfg.search.end_date, s) for s in sources])


def cli(*args):
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 0, (result.output, result.exception)
    return result.output


def worker(cfg, calls, stop=None):
    def serve(request):
        if "pageIndex" in request.url.params:
            n = int(request.url.params["pageIndex"]) + 1
            calls.append(n)
            data = json.loads((FIX / f"workercn_search_p{n}.json").read_bytes())
            if stop is not None:
                data["data"].update(total=2, pageSize=1)
                if n == 1:
                    stop.set()
            return httpx.Response(200, json=data)
        assert "Chrome/" in request.headers["User-Agent"]
        calls.append(request.url.path)
        year = 2026 if "2026" in request.url.path else 2020
        return httpx.Response(200, content=(FIX / f"workercn_article_{year}.html").read_bytes())

    transport = httpx.MockTransport(serve)
    return dict(adapter_factory=lambda s: get_adapter(s, config=cfg, transport=transport),
                downloader_transport=transport)


async def test_search_archives_are_separate_from_snapshots(repo, cfg, monkeypatch):
    pid = create(repo, cfg, list_sources())
    searches = {WORKER: (FIX / "workercn_search_p1.json").read_bytes(),
                PEOPLE: (FIX / "people_search_empty.html").read_bytes(),
                CYOL: (FIX / "cyol_search_empty.html").read_bytes(),
                "gmw_gmrb": (FIX / "gmw_search_empty.jsonp").read_bytes()}
    article = (FIX / "workercn_article_2026.html").read_bytes()

    def offline(source, **kwargs):
        raw = searches[source]
        adapter = get_adapter(source, transport=httpx.MockTransport(lambda _: httpx.Response(200, content=raw)),
                              **kwargs)
        if source == "gmw_gmrb":
            page = MagicMock()
            response = MagicMock(url="https://zhonghua.gmw.cn/service/search.do?cp=1&q=" + WORD,
                                 ok=True, body=AsyncMock(return_value=raw))
            page.goto = AsyncMock(side_effect=lambda *a, **kw: page.on.call_args.args[1](response))
            adapter.page, adapter.keyword = page, None
        return adapter

    monkeypatch.setattr("newscollector.runner.get_adapter", offline)
    transport = httpx.MockTransport(lambda _: httpx.Response(200, content=article))
    result = await run_plan(repo, cfg, pid, downloader_transport=transport)
    assert result["status"] == "succeeded", result
    root = cfg.paths.html_dir
    stale = root / "index/.tmp/interrupted.gz"
    stale.write_bytes(b"partial")
    resumed = await run_plan(repo, cfg, pid, resume=True, downloader_transport=transport)
    assert resumed["orphan_archives"] == [] and not stale.exists()
    assert {gzip.decompress(p.read_bytes()) for p in root.glob("index/??/*.html.gz")} == set(searches.values())
    snapshot, = root.glob("??/*.html.gz")
    assert gzip.decompress(snapshot.read_bytes()) == article
    assert snapshot.relative_to(root).as_posix() == repo.db.execute("SELECT raw_path FROM snapshots").fetchone()[0]


async def test_stop_after_page_one(repo, cfg):
    pid = create(repo, cfg)
    calls, stop = [], asyncio.Event()
    args = worker(cfg, calls, stop)
    result = await run_plan(repo, cfg, pid, stop_event=stop, **args)
    assert result["stop_reason"] == "stopped" and calls == [1]
    assert tuple(repo.db.execute("SELECT status,next_page_no FROM windows").fetchone()) == ("pending", 2)
    await run_plan(repo, cfg, pid, resume=True, **args)
    assert [v for v in calls if isinstance(v, int)] == [1, 2]
    for table in ("index_pages", "index_records", "query_hits", "articles"):
        assert repo.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 2
    assert repo.db.execute("SELECT status FROM windows").fetchone()[0] == "succeeded"


@pytest.mark.parametrize("hard", [False, True])
async def test_crash_before_commit(repo, cfg, hard):
    pid = create(repo, cfg)
    if hard:
        child = """
import os, sys
from pathlib import Path
from contextlib import contextmanager
from newscollector.db.repository import Repository
from newscollector.index.base import IndexPageResult, IndexRecordInput
from newscollector.lock import SingleInstanceLock
from newscollector.archive import HtmlArchive
db = Path(sys.argv[1])
with SingleInstanceLock(db.with_suffix(".lock")):
    repo = Repository(db)
    repo.create_execution(1)
    repo.db.execute("UPDATE windows SET status='running'")
    transaction = repo.transaction
    @contextmanager
    def crash():
        with transaction() as execute:
            yield execute
            assert execute("SELECT next_page_no FROM windows").fetchone()[0] == 2
            (HtmlArchive(Path(sys.argv[2])).temp / "barrier.gz").write_bytes(b"partial")
            os._exit(1)
    repo.transaction = crash
    repo.commit_index_page(1, IndexPageResult(1, [IndexRecordInput("x","x",original_url="https://x.invalid")],True))
"""
        process = subprocess.run([sys.executable, "-c", child, cfg.paths.db_path, cfg.paths.html_dir],
                                 timeout=30, capture_output=True)
        assert process.returncode == 1 and b"Traceback" not in process.stderr, process.stderr
        assert (cfg.paths.html_dir / ".tmp/barrier.gz").is_file()
    else:
        transaction = repo.transaction

        @contextmanager
        def crash():
            with transaction() as execute:
                yield execute
                assert execute("SELECT count(*) FROM index_pages").fetchone()[0] == 1
                raise RuntimeError("before commit")

        repo.db.execute("UPDATE windows SET status='running'")
        repo.transaction = crash
        with pytest.raises(RuntimeError, match="before commit"):
            repo.commit_index_page(1, IndexPageResult(1, [IndexRecordInput(
                "x", "x", original_url="https://x.invalid")], True))
        repo.transaction = transaction
    assert tuple(repo.db.execute("SELECT status,next_page_no FROM windows").fetchone()) == ("running", 1)
    for table in ("index_pages", "query_hits", "index_records", "url_targets", "record_targets"):
        assert not repo.db.execute(f"SELECT * FROM {table}").fetchall()
    with closing(Repository(cfg.paths.db_path)) as fresh:
        result = await run_plan(fresh, cfg, pid, resume=True, **worker(cfg, []))
        assert result["status"] == "succeeded", result
        assert not list((cfg.paths.html_dir / ".tmp").glob("*.gz"))
        assert fresh.db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert fresh.db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert fresh.db.execute("SELECT count(*) FROM index_pages").fetchone()[0] == 1
        if hard:
            assert fresh.db.execute("SELECT stop_reason FROM executions WHERE execution_id=1").fetchone()[0] == "interrupted"


async def test_completed_reuse(repo, cfg):
    pid = create(repo, cfg)
    calls = []
    for resume in (False, False, True):
        assert (await run_plan(repo, cfg, pid, resume=resume, **worker(cfg, calls)))["status"] == "succeeded"
    assert len(calls) == 2
    assert repo.db.execute("SELECT attempts FROM url_targets").fetchone()[0] == 1


async def test_add_keyword(repo, cfg, tmp_path):
    pid = create(repo, cfg)
    calls = []
    await run_plan(repo, cfg, pid, **worker(cfg, calls))
    for count in (1, 0):
        assert f"Added {count}" in cli("plan", "add-keywords", "--plan", "sample", "--keyword", "外卖员",
                                      "--config", str(tmp_path / CONFIG))
    assert repo.db.execute("SELECT status FROM windows WHERE window_id=1").fetchone()[0] == "succeeded"
    await run_plan(repo, cfg, pid, resume=True, **worker(cfg, calls))
    assert calls == [1, "/papers/grrb/2026/11/30/5/news-1.html", 1]
    assert repo.db.execute("SELECT count(*) FROM query_hits").fetchone()[0] == 2
    export_plan(repo, "sample", tmp_path)
    row, = pq.read_table(tmp_path / "articles.parquet").to_pylist()
    assert set(row["matched_keywords"]) == {WORD, "外卖员"}
    assert "“Ａ区（１号门）”" in row["content_raw"] and row["intro_title"] == "街巷观察"



@pytest.mark.parametrize("fault", ["auth", "503"])
async def test_concurrent_isolation(repo, cfg, fault, tmp_path):
    pid = create(repo, cfg, list_sources())
    cfg = replace(cfg, retry=replace(cfg.retry, max_idle_wait_seconds=0, jitter_ratio=0))
    barrier = asyncio.Barrier(4)

    class Adapter:
        def __init__(self, source):
            self.source = source

        def capabilities(self):
            return SourceCapabilities()

        async def fetch_page(self, keyword, window, state):
            await asyncio.wait_for(barrier.wait(), 5)
            if fault == "503" and self.source == WORKER:
                httpx.Response(503, request=httpx.Request("GET", "https://example.invalid")).raise_for_status()
            url = ("https://data.people.com.cn/rmrb/pd.html?position=0" if self.source == PEOPLE
                   else f"https://example.invalid/{self.source}")
            record = IndexRecordInput("1", WORD, original_url=None if self.source == PEOPLE else url,
                                      detail_url=url, carrier="newspaper")
            return IndexPageResult(1, [record], True, 1)

        def parse_article_html(self, text, url, title):
            return ParseResult("synthetic", "1", title=title, body_text=text, paragraphs=[text],
                               quality_status="accepted", carrier="newspaper")

        async def resolve_detail(self, record):
            if fault == "auth":
                raise AuthRequiredError()
            parsed = self.parse_article_html("数据库正文", record.detail_url, WORD)
            return DetailResult(record.detail_url, None, "数据库正文".encode(), "identity", 200,
                                record.detail_url, parsed)

    transport = httpx.MockTransport(lambda r: httpx.Response(200, text="<p>合成正文</p>"))
    result = await run_plan(repo, cfg, pid, adapter_factory=Adapter, downloader_transport=transport)
    summary = plan_status_summary(repo, pid)["sources"]
    bad = PEOPLE if fault == "auth" else WORKER
    assert result["status"] == ("waiting_auth" if fault == "auth" else "retry_wait"), result
    assert {s for s, m in summary.items() if m["accepted"] == 1} == set(list_sources()) - {bad}
    if fault == "auth":
        assert tuple(repo.db.execute("""SELECT detail_status,detail_attempts FROM index_records
            WHERE source_id='people_daily'""").fetchone()) == ("waiting_auth", 1)
        assert repo.db.execute("SELECT next_page_no FROM windows WHERE source_id='people_daily'").fetchone()[0] == 2
    else:
        assert repo.db.execute("SELECT status_code FROM attempts WHERE stage='index'").fetchone()[0] == 503
        assert repo.db.execute("SELECT status FROM windows WHERE source_id=?", (WORKER,)).fetchone()[0] == "retry_wait"
    cli("export", "--config", str(tmp_path / CONFIG), "--plan", "sample", "--carrier", "newspaper",
        "--out", str(tmp_path))
    table = pq.read_table(tmp_path / "articles.parquet")
    assert table.column_names == FIELDS
    assert set(table["source_id"].to_pylist()) == set(list_sources()) - {bad}
    if fault == "503":
        people, = [r for r in table.to_pylist() if r["source_id"] == PEOPLE]
        assert people["article_url"] == people["detail_url"] == people["final_url"]
        assert repo.db.execute("SELECT original_url FROM index_records WHERE source_id=?", (PEOPLE,)).fetchone()[0] is None
    assert (tmp_path / "media_coverage.csv").read_bytes().startswith(b"\xef\xbb\xbf")
    assert all(key in (tmp_path / "data_dictionary.md").read_text("utf-8") for key in FIELDS)
    manifest = json.loads((tmp_path / "manifest.json").read_bytes())
    assert manifest["carrier_filter"] == "newspaper" and manifest["counts"]["crawl_failures"] == 1
    assert "Reset 1" in cli("retry", "--config", str(tmp_path / CONFIG), "--plan", "sample",
                            "--source", bad, "--stage", "detail" if fault == "auth" else "index",
                            "--reason", "waiting_auth" if fault == "auth" else "transient")


async def test_cyol_post_and_gbk(repo, cfg):
    pid = create(repo, cfg, [CYOL])
    posts = []
    stop = asyncio.Event()

    def serve(request):
        if request.method == "POST":
            form = dict(parse_qsl(request.content.decode()))
            posts.append((form["pageNo"], form["pager.offset"], form["allContentKey"]))
            if len(posts) == 1:
                stop.set()
                return httpx.Response(200, content=(FIX / "cyol_search_p1.html").read_bytes())
            return httpx.Response(200, content=(FIX / "cyol_search_p2_gbk.html").read_bytes())
        if "/html/2020-12/" in request.url.path:
            text = (FIX / "cyol_article_2020_old.html").read_text("utf-8")
            text = text.replace("第１批", "街巷里，送餐员每天在风雨中穿行。" * 4 + "第１批")
            return httpx.Response(200, content=text.encode("gbk"), headers={"Content-Type": "text/html; charset=gbk"})
        title = repo.db.execute("SELECT title_raw FROM index_records WHERE original_url=?",
                                (str(request.url),)).fetchone()[0]
        text = (FIX / "cyol_article_2026_new.html").read_text("utf-8")
        start, end = text.index("<h1>"), text.index("</h1>")
        text = text[:start] + "<h1>" + title + text[end:]
        return httpx.Response(200, text=text.replace("</p>\n<script>", "synthetic body " * 8 + "</p>\n<script>"))

    adapters = []

    def factory(source):
        adapters.append(get_adapter(source, config=cfg, transport=httpx.MockTransport(serve)))
        return adapters[-1]

    args = dict(adapter_factory=factory, downloader_transport=httpx.MockTransport(serve))
    await run_plan(repo, cfg, pid, stop_event=stop, **args)
    state = json.loads(repo.db.execute("SELECT pagination_state_json FROM windows").fetchone()[0])
    assert state["offset"] == 20 and state["seen_layouts"]
    result = await run_plan(repo, cfg, pid, resume=True, **args)
    assert result["status"] == "succeeded", result
    assert result["sources"][CYOL]["accepted_total"] == 21
    assert adapters[0] is not adapters[1]
    assert posts == [("1", "0", WORD), ("2", "20", WORD)]
    assert repo.db.execute("SELECT count(*) FROM query_hits").fetchone()[0] == 21
    assert tuple(repo.db.execute("SELECT status,next_page_no FROM windows").fetchone()) == ("succeeded", 3)
    row = repo.db.execute("SELECT title,content_raw,quality_status FROM articles WHERE template_id='cyol_zgqnb_old'").fetchone()
    assert row["title"] == "杭州20名外卖骑手获职业技能等级证书" and row["quality_status"] == "accepted"
    assert "他说：“师傅叮嘱我，‘慢一点！’我记住了。”" in row["content_raw"] and "第１批" in row["content_raw"]


def test_cli_config_and_reports(cfg, tmp_path, monkeypatch):
    shutil.copyfile("tests/fixtures/keywords.yaml", tmp_path / "config/keywords.yaml")
    monkeypatch.chdir(tmp_path)
    assert "20 windows" in cli("plan", "create", "--config", str(CONFIG))
    for command in ("status", "audit"):
        result = json.loads(cli(command, "--plan", cfg.plan_name, "--json"))
        assert set(result["sources"]) == set(list_sources())
        assert result["sources"][WORKER]["current"]["reported_hits"] is None
        assert "reported_hits" in cli(command, "--plan", cfg.plan_name)
    assert CliRunner().invoke(app, ["plan", "create"]).exit_code != 0


async def test_cli_reparse_and_filter(repo, cfg, tmp_path):
    pid = create(repo, cfg)
    await run_plan(repo, cfg, pid, **worker(cfg, []))
    repo.db.execute("UPDATE articles SET carrier='website', content_raw='old'")
    args = ("--config", str(tmp_path / CONFIG), "--plan", "sample")
    assert "Reparsed 1" in cli("reparse", *args, "--source", WORKER)
    row = repo.db.execute("SELECT * FROM articles").fetchone()
    assert row["carrier"] == "website" and "‘路上慢点儿’" in row["content_raw"]
    for carrier, count in (("newspaper", 0), ("website", 1), ("all", 1), ("unknown", 0)):
        cli("export", *args, "--carrier", carrier, "--out", str(tmp_path))
        assert pq.read_table(tmp_path / "articles.parquet").num_rows == count
        assert pq.read_table(tmp_path / "index_records.parquet").num_rows == 1
        assert pq.read_table(tmp_path / "query_hits.parquet").num_rows == 1

