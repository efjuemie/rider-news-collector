import csv
import json
from dataclasses import replace
from pathlib import Path

import httpx
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from typer.main import get_command
from typer.testing import CliRunner

from newscollector import cli, monitor
from newscollector.export import export_plan
from newscollector.index.base import IndexPageResult, IndexRecordInput
from newscollector.index.newspapers.people_daily import PeopleDailyAdapter
from newscollector.index.planner import full_range_window
from newscollector.parse.base import ParseResult
from newscollector.runner import run_plan

WORKER, PEOPLE = "workercn_grrb", "people_daily"
STATES = "pending running succeeded retry_wait waiting_auth needs_review unavailable failed".split()
FIELDS = """article_id title subtitle intro_title content_raw paragraphs publication_date_index
publication_date_page publisher_raw original_source source_id carrier author section edition
article_url detail_url final_url provider_id matched_keywords crawl_time parser_name parser_version
quality_status relevance_status raw_html_path""".split()


@pytest.fixture
def local(tmp_path, cfg, monkeypatch):
    config = replace(cfg, paths=replace(cfg.paths, db_path=tmp_path / "db.sqlite", html_dir=tmp_path / "html"),
                     fetch=replace(cfg.fetch, per_host_min_interval_seconds=0))
    monkeypatch.setattr(cli, "load_config", lambda _: config)
    return config


def window(cfg, source, word="word"):
    return full_range_window(word, cfg.search.start_date, cfg.search.end_date, source)


def invoke(command, *args):
    result = CliRunner().invoke(cli.app, [command, "--plan", "p", *args])
    assert result.exit_code == 0, result.exception
    return result.output


def test_states(repo, local):
    repo.create_plan("p", local, [window(local, WORKER, k) for k in STATES + ["extra"]])
    repo.db.execute("UPDATE windows SET status=keyword WHERE keyword!='extra'")
    repo.db.execute("""UPDATE windows SET status='retry_wait',next_retry_at=CASE keyword
        WHEN 'extra' THEN '2026-01-01T08:00:00+08:00' ELSE '2026-01-01T00:05:00Z' END
        WHERE keyword IN ('extra','retry_wait')""")
    for command in ("status", "audit"):
        output = invoke(command)
        assert all(key in output for key in STATES + ["next_retry_at", "articles_per_minute", "plan_status"])
        data = json.loads(invoke(command, "--json"))["sources"][WORKER]
        assert {k: data[k] for k in STATES} == dict(dict.fromkeys(STATES, 1), retry_wait=2)
        assert data["next_retry_at"] == "2026-01-01T00:00:00.000000+00:00"
        assert data["articles_per_minute"] == 0.0


def test_subset_and_config(repo, local):
    repo.create_plan("p", local, [window(local, s) for s in (WORKER, PEOPLE)])
    repo.db.execute("UPDATE windows SET status=CASE source_id WHEN ? THEN 'waiting_auth' ELSE 'succeeded' END",
                    (PEOPLE,))
    args = ["--source", WORKER, "--config", "my team's/db.yaml"]
    result = json.loads(invoke("resume", *args))
    assert result["status"] == result["selected_status"] == "succeeded"
    assert result["stop_reason"] == "completed" and result["plan_status"] == "waiting_auth"
    assert repo.get_plan("p")["status"] == "waiting_auth"
    for cmd in ("status", "audit"):
        report = json.loads(invoke(cmd, "--json"))
        assert report["plan_status"] == "waiting_auth" and report["selected_status"] == "succeeded"
        assert report["selected_sources"] == [WORKER]
    repo.db.execute("UPDATE windows SET status='retry_wait',next_retry_at='2099-01-01T00:00:00Z' WHERE source_id=?",
                    (WORKER,))
    result = json.loads(invoke("resume", *args, "--max-pages", "0"))
    assert "--config '" + str(Path("my team''s/db.yaml")) + "'" in result["resume_command"]
    assert "--source " + WORKER in result["resume_command"]


@pytest.mark.parametrize("mode", ["succeeded", "waiting_auth", "failed"])
def test_probe_closes_client(local, monkeypatch, mode):
    clients = []

    def serve(request):
        clients.append(adapter.client)
        if mode == "failed":
            raise httpx.ReadError("Cookie: secret")
        body = (Path(__file__).parents[1] / "fixtures/newspapers/people_search_empty.html").read_bytes()
        return httpx.Response(401 if mode == "waiting_auth" else 200, content=body)

    adapter = PeopleDailyAdapter(config=local, transport=httpx.MockTransport(serve))
    monkeypatch.setattr(cli, "get_adapter", lambda *a, **kw: adapter)
    result = CliRunner().invoke(cli.app, ["probe", "--source", PEOPLE, "--keyword", "word",
                                         "--start", "2023-01-01", "--end", "2023-01-07"])
    assert result.exit_code == int(mode != "succeeded"), result.exception
    assert json.loads(result.output)["status"] == mode and "secret" not in result.output
    assert clients and all(client.is_closed for client in clients)


async def test_verified_coverage_and_schema(repo, local, tmp_path, monkeypatch):
    pid = repo.create_plan("p", local, [window(local, s) for s in (WORKER, PEOPLE)])
    records = [IndexRecordInput(str(i), str(i), original_url=f"https://test.invalid/{i}",
                                carrier="newspaper") for i in range(4)]
    repo.commit_index_page(1, IndexPageResult(1, records, True))
    repo.commit_index_page(2, IndexPageResult(1, records[:1], True))

    class Adapter:
        def parse_article_html(self, text, url, title):
            return ParseResult("synthetic", "1", body_text=text, quality_status="accepted", carrier="newspaper")

    await run_plan(repo, local, pid, sources=[WORKER], adapter_factory=lambda _: Adapter(),
                   downloader_transport=httpx.MockTransport(lambda _: httpx.Response(200, text="<p>synthetic</p>")))
    repo.db.execute("UPDATE record_targets SET verify_status=NULL WHERE target_id=1")
    repo.db.execute("UPDATE record_targets SET verify_status='needs_review' WHERE target_id=2")
    repo.db.execute("UPDATE articles SET quality_status='low_quality' WHERE target_id=3")
    repo.db.execute("""UPDATE articles SET updated_at=CASE WHEN target_id=4 THEN '2020-01-01T00:00:00Z'
        ELSE '2026-01-01T00:00:30Z' END""")
    monkeypatch.setattr(monitor, "now", lambda: "2026-01-01T00:01:00Z")
    out = tmp_path / "out"
    export_plan(repo, "p", out, "newspaper")
    manifest = json.loads((out / "manifest.json").read_text("utf-8"))
    metrics = manifest["source_summary"]
    assert metrics[WORKER]["accepted"] == 2 and metrics[WORKER]["articles_per_minute"] == 1.0
    assert metrics[PEOPLE]["accepted"] == metrics[PEOPLE]["articles_per_minute"] == 0
    assert metrics[WORKER]["next_retry_at"] is None
    assert manifest["counts"]["articles"] == 2 and manifest["carrier_filter"] == "newspaper"
    table = pq.read_table(out / "articles.parquet")
    types = dict(article_id=pa.int64(), paragraphs=pa.list_(pa.string()), matched_keywords=pa.list_(pa.string()))
    assert table.schema == pa.schema([(key, types.get(key, pa.string())) for key in FIELDS])
    assert sorted(table["provider_id"].to_pylist()) == ["0", "3"]
    assert set(table["source_id"].to_pylist()) == {WORKER}
    headers = {
        "window_audit": "window_id plan_id keyword start_date end_exclusive parent_id sort_order reported_hits "
                        "page_size next_page_no status error_msg updated_at source_id pagination_state_json",
        "crawl_failures": "source_id stage ref_id status error_msg status_code",
        "domain_metrics": "domain targets attempts succeeded blocked",
        "media_coverage": "source_id carrier windows indexed_records newspaper website unknown accepted_articles failures",
    }
    assert {p.stem for p in out.glob("*.csv")} == set(headers)
    for key, header in headers.items():
        with (out / f"{key}.csv").open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.DictReader(stream)
            assert reader.fieldnames == header.split()
            rows = list(reader)
            assert len(rows) == manifest["counts"][key]
            if key == "media_coverage":
                for source in metrics:
                    assert sum(int(r["accepted_articles"]) for r in rows if r["source_id"] == source) == metrics[source]["accepted"]


@pytest.mark.parametrize("line", [
    "init", "browser-launch --url https://data.people.com.cn/rmrb/",
    "resume --plan p --cdp-url http://127.0.0.1:9222",
    "resume --plan p --source people_daily --cdp-url http://127.0.0.1:9222",
    "retry --plan p --stage index --source people_daily --reason waiting_auth",
    "retry --plan p --stage detail --source people_daily --reason waiting_auth",
    "status --plan p", "audit --plan p --json", "reparse --plan p --source people_daily",
    "export --plan p --carrier newspaper --out data/exports/four-newspapers",
    "probe --config sample.yaml --source gmw_gmrb --keyword word --start 2020-01-01 --end 2020-01-07",
    "run --config sample.yaml --plan p --max-pages 1 --max-articles 5 --cdp-url http://127.0.0.1:9222",
    "plan create --config sample.yaml --name sample",
])
def test_manual_syntax(line):
    command = get_command(cli.app)
    name, *args = line.split()
    if name == "plan":
        command = command.commands[name]
        name, *args = args
    with command.commands[name].make_context(name, args) as context:
        assert not context.args


async def test_diagnostic_credentials(repo, local, tmp_path):
    class Broken:
        async def fetch_page(self, *args):
            raise ValueError("Cookie: session=synthetic-secret")

    pid = repo.create_plan("p", local, [window(local, WORKER)])
    await run_plan(repo, local, pid, adapter_factory=lambda _: Broken(),
                   downloader_transport=httpx.MockTransport(lambda _: pytest.fail("unexpected download")))
    assert "synthetic-secret" not in repo.db.execute("SELECT error_msg FROM attempts").fetchone()[0]
    repo.db.execute("UPDATE windows SET error_msg='Authorization: Bearer synthetic-secret'")
    assert "synthetic-secret" not in json.dumps(monitor.plan_audit_summary(repo, pid))
    export_plan(repo, "p", tmp_path / "out")
    for file in (tmp_path / "out").glob("*.csv"):
        assert b"synthetic-secret" not in file.read_bytes()
