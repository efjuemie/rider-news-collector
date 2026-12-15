"""W3 offline integration using synthetic website responses only."""
import asyncio
import csv
import errno
import json
import shlex
import shutil
from collections import Counter
from contextlib import closing
from dataclasses import replace
from datetime import date
from pathlib import Path

import httpx
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from typer.main import get_command
from typer.testing import CliRunner

from newscollector import cli
from newscollector.archive import HtmlArchive
from newscollector.config import load_config
from newscollector.db.repository import Repository
from newscollector.index.base import IndexPageResult, IndexRecordInput
from newscollector.index.newspapers import get_adapter, list_sources, list_website_sources
from newscollector.index.planner import Window
from newscollector.runner import run_plan

ROOT = Path(__file__).resolve().parents[2]
FIX = ROOT / "tests/fixtures/websites"
CONFIG = "config/rider_four_websites.yaml"
SITES = ["people_cn", "xinhua_net", "chinanews", "cctv_web"]
PAPERS = ["workercn_grrb", "people_daily", "cyol_zgqnb", "gmw_gmrb"]
WORDS = ["外卖骑手", "外卖员"]
FIELDS = """article_id title subtitle intro_title content_raw paragraphs publication_date_index
publication_date_page publisher_raw original_source source_id carrier author section edition
article_url detail_url final_url provider_id matched_keywords crawl_time parser_name parser_version
quality_status relevance_status raw_html_path""".split()


def invoke(*args):
    result = CliRunner().invoke(cli.app, args)
    assert result.exit_code == 0, (result.output, result.exception)
    return result.output


@pytest.fixture
def site(tmp_path, monkeypatch):
    shutil.copytree(ROOT / "config", tmp_path / "config")
    monkeypatch.chdir(tmp_path)
    cfg = load_config(CONFIG)
    assert cfg.paths.db_path == tmp_path / "data/websites/db/collector.sqlite3"
    assert cfg.paths.chrome_profile_dir == tmp_path / ".local/websites-chrome-profile"
    for key, path in vars(cfg.paths).items():
        if key != "chrome_profile_dir":
            assert path.is_relative_to(tmp_path / "data/websites")
    return replace(cfg, fetch=replace(cfg.fetch, per_host_min_interval_seconds=0))


def test_plan_isolation(site, tmp_path):
    assert list_sources() == PAPERS and list_website_sources() == SITES
    assert site.export.default_carrier == "all"
    assert "84 windows" in invoke("plan", "create", "--config", CONFIG, "--name", site.plan_name)
    with closing(Repository(site.paths.db_path)) as repo:
        rows = repo.db.execute("SELECT source_id,keyword,start_date,end_exclusive FROM windows").fetchall()
        words = site.keywords["primary"] + site.keywords["expanded"]
        assert len(rows) == 84 and len(set(words)) == 21
        assert set(map(tuple, rows)) == {(s, w, "2020-01-01", "2026-12-01") for s in SITES for w in words}
    legacy = "config/rider_four_newspapers.yaml"
    cfg = load_config(legacy)
    assert cfg.paths.db_path.is_relative_to(tmp_path) and cfg.paths.db_path != site.paths.db_path
    invoke("plan", "create", "--config", legacy)
    with closing(Repository(cfg.paths.db_path)) as repo:
        assert repo.get_plan(site.plan_name) is None
        assert set(repo.plan_sources(repo.get_plan(cfg.plan_name)["plan_id"])) == set(PAPERS)


def fixture(name):
    return (FIX / name).read_text("utf-8")


def responses():
    people = json.loads(fixture("people_cn_search_p1.json"))
    people["data"].update(total=2, pages=1, records=people["data"]["records"][:2])
    xinhua = json.loads(fixture("xinhua_net_search_p1.json"))
    xinhua["content"].update(resultCount=1, pageCount=1, results=xinhua["content"]["results"][:1])
    item = json.loads(fixture("chinanews_search_p1.html").split("docArr = ")[1].split(";")[0])[0]
    china = f"<!-- synthetic --><script>var pageNum=1; var totalNum=1; pageSize=10;docArr={json.dumps([item])};</script>"
    # Two older hits establish a descending crossing of the lower date boundary.
    first = fixture("cctv_web_search_p1.html").split("<li>")[1].split("</li>")[0]
    cctv = f'<!-- synthetic -->共3条<ul class="outer"><li>{first}</li>' + "".join(
        f'<li><a href="https://news.cctv.com/{i}.shtml">旧闻</a>发布时间：2019-12-31</li>'
        for i in (1, 2)) + "</ul>"
    return {
        "search.people.cn": json.dumps(people, ensure_ascii=False),
        "so.news.cn": json.dumps(xinhua, ensure_ascii=False),
        "sou.chinanews.com.cn": china,
        "search.cctv.com": cctv,
    }


@pytest.fixture
def sample(site):
    # December fixtures intentionally extend beyond the production end date.
    windows = [Window(word, date(2020, 1, 1), date(2027, 1, 1), source_id=s)
               for s in SITES for word in WORDS]
    with closing(Repository(site.paths.db_path)) as repo:
        pid = repo.create_plan("sample", site, windows)
        yield repo, pid


def offline(site, searches, downloads, stop=None):
    pages = responses()
    bodies = {
        "society.people.com.cn": "people_cn_article_2025_pd.html",
        "www.news.cn": "xinhua_net_article_2026_modern.html",
        "www.chinanews.com.cn": "chinanews_article_2026_modern.html",
        "news.cctv.com": "cctv_web_article_2026_text.html",
    }
    barrier = asyncio.Barrier(4)

    async def serve(request):
        host = request.url.host
        if host in pages:
            searches.append((str(request.url), request.content))
            if stop is not None:
                await asyncio.wait_for(barrier.wait(), 5)
            return httpx.Response(200, text=pages[host])
        downloads.append(str(request.url))
        if stop is not None:
            stop.set()
        return httpx.Response(200, text=fixture(bodies[host]))

    transport = httpx.MockTransport(serve)
    return dict(adapter_factory=lambda s: get_adapter(s, config=site, transport=transport),
                downloader_transport=transport)


def check_db(repo):
    assert list(map(tuple, repo.db.execute("PRAGMA integrity_check"))) == [("ok",)]
    assert repo.db.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize("disk_full", [False, True])
async def test_interrupt_and_resume(site, sample, monkeypatch, disk_full):
    repo, pid = sample
    searches, downloads = [], []
    stop = asyncio.Event()
    with monkeypatch.context() as patch:
        if disk_full:
            write = HtmlArchive.write_bytes

            def fail(archive, *args, **kwargs):
                if archive.root == site.paths.html_dir:
                    (archive.temp / "incomplete.gz").write_bytes(b"partial")
                    raise OSError(errno.ENOSPC, "synthetic disk full")
                return write(archive, *args, **kwargs)

            patch.setattr(HtmlArchive, "write_bytes", fail)
        args = offline(site, searches, downloads, None if disk_full else stop)
        result = await run_plan(repo, site, pid, stop_event=stop, **args)
    assert result["stop_reason"] == ("storage_error" if disk_full else "stopped"), result
    check_db(repo)
    committed = repo.db.execute("SELECT count(*) FROM index_pages").fetchone()[0]
    assert 0 < committed < 8
    if disk_full:
        assert result["status"] == "failed"
        assert cli.recover_storage(site)[0] >= 1
        assert not list((site.paths.html_dir / ".tmp").glob("*.gz"))
        check_db(repo)
    else:
        assert stop.is_set() and len(searches) == committed == 4
    before = len(searches)
    result = await run_plan(repo, site, pid, resume=True, **offline(site, searches, downloads))
    assert result["status"] == "succeeded", result
    assert len(searches) - before == 8 - committed
    if not disk_full:
        assert len(set(searches)) == 8
    assert repo.window_stats(pid) == {"succeeded": 8}
    assert repo.db.execute("SELECT count(*) FROM articles WHERE quality_status='accepted'").fetchone()[0] == 5
    check_db(repo)


async def test_export_and_audit(site, sample):
    repo, pid = sample
    downloads = []
    result = await run_plan(repo, site, pid, **offline(site, [], downloads))
    assert result["status"] == "succeeded", result
    assert len(downloads) == len(set(downloads)) == 5
    assert repo.db.execute("SELECT count(*) FROM query_hits").fetchone()[0] == 10
    accepted = {r[0] for r in repo.db.execute("SELECT article_id FROM articles WHERE quality_status='accepted'")}
    assert len(accepted) == 5
    args = ("--config", CONFIG, "--plan", "sample")
    report = json.loads(invoke("audit", *args, "--json"))
    assert set(report["sources"]) == set(SITES)
    assert report["people_cn_provenance"]["rows"] == [
        dict(year="2025", provenance_class="peoples_daily_main", indexed_records=2, accepted_articles=2,
             earliest_date="2025-01-16", latest_date="2025-01-16")]
    out = site.paths.exports_dir / "sample"
    invoke("export", *args, "--out", str(out))
    manifest = json.loads((out / "manifest.json").read_bytes())
    assert manifest["carrier_filter"] == "all"
    table = pq.read_table(out / "articles.parquet")
    types = dict(article_id=pa.int64(), paragraphs=pa.list_(pa.string()), matched_keywords=pa.list_(pa.string()))
    assert table.schema == pa.schema([(key, types.get(key, pa.string())) for key in FIELDS])
    assert set(table["article_id"].to_pylist()) == accepted
    assert Counter(table["source_id"].to_pylist()) == Counter(SITES + ["people_cn"])
    assert set(table["carrier"].to_pylist()) == {"website"}
    assert all(set(words) == set(WORDS) for words in table["matched_keywords"].to_pylist())
    assert manifest["counts"]["articles"] == table.num_rows == manifest["unique_targets"] == 5
    assert pq.read_table(out / "query_hits.parquet").num_rows == manifest["counts"]["query_hits"] == 10
    assert pq.read_table(out / "index_records.parquet").num_rows == manifest["counts"]["index_records"] == 5
    dictionary = (out / "data_dictionary.md").read_text("utf-8")
    assert all(f"\x60{k}\x60" in dictionary for k in FIELDS + list(manifest))
    for key, expected in dict(media_coverage=12, window_audit=8, crawl_failures=0, domain_metrics=4).items():
        path = out / f"{key}.csv"
        assert path.read_bytes().startswith(b"\xef\xbb\xbf")
        with path.open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.DictReader(stream, strict=True)
            assert reader.fieldnames and all(k in dictionary for k in reader.fieldnames)
            rows = list(reader)
            assert len(rows) == manifest["counts"][key] == expected
            assert all(None not in row and None not in row.values() for row in rows)


async def test_multiple_links_per_target(site, tmp_path):
    window = Window(WORDS[0], date(2025, 1, 1), date(2025, 2, 1), source_id="people_cn")
    url = "https://society.people.com.cn/n1/2025/0116/c1-0.html"
    records = [IndexRecordInput(key, "100名外卖骑手走进驿站", original_url=url, date_raw="2025-01-16",
                                carrier="website") for key in ("first", "second")]
    with closing(Repository(site.paths.db_path)) as repo:
        pid = repo.create_plan("links", site, [window])
        repo.commit_index_page(1, IndexPageResult(1, records, True))
        await run_plan(repo, site, pid, **offline(site, [], []))
        # Verify the second index link against the same archived article.
        snapshot = repo.db.execute("SELECT snapshot_id FROM snapshots").fetchone()[0]
        adapter = get_adapter("people_cn", config=site)
        parsed = adapter.parse_article_html(fixture("people_cn_article_2025_pd.html"), url, record=records[1])
        assert parsed.quality_status == "accepted"
        repo.commit_parse_result(snapshot, parsed, source_id="people_cn", index_pk=2)
        check_db(repo)
    for carrier, rows, targets in (("all", 2, 1), ("website", 2, 1), ("newspaper", 0, 0)):
        out = tmp_path / carrier
        invoke("export", "--config", CONFIG, "--plan", "links", "--out", str(out), "--carrier", carrier)
        manifest = json.loads((out / "manifest.json").read_bytes())
        assert manifest["counts"]["articles"] == pq.read_table(out / "articles.parquet").num_rows == rows
        assert manifest["unique_targets"] == targets


def test_manual_syntax():
    guide = (ROOT / "docs/web-news-windows-guide.md").read_text("utf-8")
    commands = set()
    for line in guide.splitlines():
        if " -m newscollector " not in line:
            continue
        name, *args = shlex.split(line.split(" -m newscollector ", 1)[1], posix=False)
        commands.add(name)
        command = get_command(cli.app).commands[name]
        if name == "plan":
            assert args.pop(0) == "create"
            command = command.commands["create"]
        with command.make_context(command.name, args) as context:
            assert not context.args
    assert commands == {"init", "plan", "probe", "resume", "status", "audit", "browser-launch",
                        "retry", "reparse", "export"}
