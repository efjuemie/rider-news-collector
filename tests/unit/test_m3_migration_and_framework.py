import gzip
import json
import shutil
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import date
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from newscollector import cli
from newscollector.archive import HtmlArchive
from newscollector.config import load_config
from newscollector.db.repository import Repository
from newscollector.db.schema import migrate
from newscollector.index.base import IndexPageResult, IndexRecordInput
from newscollector.index.importer import import_index
from newscollector.index.newspapers import get_adapter, list_sources
from newscollector.index.newspapers.base import SourceCapabilities
from newscollector.index.planner import decide_window_plan, full_range_window, monthly_windows, plan_windows_from_probe
from newscollector.parse.base import ParseResult

SOURCE = "workercn_grrb"
WINDOW = full_range_window("外卖骑手", date(2026, 11, 1), date(2026, 11, 30), SOURCE)
FIXTURES = Path(__file__).parents[1] / "fixtures/newspapers"


def test_optional_config(tmp_path):
    folder = tmp_path / "config"
    folder.mkdir()
    for file in ("default.yaml", "keywords.yaml", "ringdata_selectors.yaml", "media_templates.yaml"):
        shutil.copyfile(Path("config") / file, folder / file)
    path = folder / "default.yaml"
    original = load_config(path)
    assert original.sources == original.newspapers == {}
    (folder / "sources.yaml").write_text("sources: {workercn_grrb: {enabled: true}}", "utf-8")
    (folder / "newspapers.yaml").write_text("workercn_grrb: {page_size: 15}", "utf-8")
    updated = load_config(path)
    assert updated.sources[SOURCE]["enabled"] and updated.newspapers[SOURCE]["page_size"] == 15
    assert updated.config_hash != original.config_hash


def test_migration_rollback(tmp_path):
    path = tmp_path / "broken.sqlite"
    with closing(sqlite3.connect(path, isolation_level=None)) as db:
        db.executescript((FIXTURES.parent / "synthetic_m1.sql").read_text("utf-8"))
        db.execute("""INSERT INTO windows(plan_id,keyword,start_date,end_exclusive,updated_at)
                   VALUES(99,'missing plan','2026-01-01','2026-01-02','then')""")
        db.execute("PRAGMA foreign_keys=ON")
        with pytest.raises(sqlite3.IntegrityError):
            migrate(db)
        assert db.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM windows WHERE plan_id=99").fetchone()[0] == 1
        assert "intro_title" not in {row[1] for row in db.execute("PRAGMA table_info(articles)")}
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='windows_m3'").fetchone()


def test_migration(tmp_path):
    path = tmp_path / "legacy.sqlite"
    with closing(sqlite3.connect(path, isolation_level=None)) as db:
        db.execute("PRAGMA foreign_keys=ON")
        db.executescript((FIXTURES.parent / "synthetic_m1.sql").read_text("utf-8"))
        original = {}
        for (table,) in db.execute("SELECT name FROM sqlite_master WHERE type='table'"):
            columns = ",".join(row[1] for row in db.execute(f"PRAGMA table_info({table})"))
            query = f"SELECT {columns} FROM {table} ORDER BY rowid"
            original[query] = db.execute(query).fetchall()
        assert len(original) == 11 and all(original.values())
    for iteration in range(2):
        with closing(Repository(path)) as repo:
            db = repo.db
            if iteration == 0:
                for query, rows in original.items():
                    assert list(map(tuple, db.execute(query))) == rows
            version = db.execute("PRAGMA schema_version").fetchone()[0]
            migrate(db)
            assert db.execute("PRAGMA schema_version").fetchone()[0] == version
            assert not db.execute("PRAGMA foreign_key_check").fetchall()
            assert db.execute("PRAGMA foreign_keys").fetchone()[0] == 1
            assert tuple(db.execute("""SELECT w.parent_id,i.title_raw,i.source_id,i.carrier,p.page_fingerprint
                FROM query_hits JOIN windows w USING(window_id) JOIN index_records i USING(index_pk)
                JOIN index_pages p USING(window_id,page_no)""").fetchone()) == (7, "原题", "ringdata", "unknown", "digest")
            repo.upsert_windows(1, [WINDOW, WINDOW, replace(WINDOW, source_id="gmw_gmrb")])
            assert len(repo.list_pending_windows(1)) == 4
            assert len(repo.list_pending_windows(1, SOURCE)) == 1


def test_sources_and_windows(repo, tmp_path):
    folder = shutil.copytree("config", tmp_path / "config")
    shutil.copyfile("tests/fixtures/keywords.yaml", folder / "keywords.yaml")
    cfg = load_config(folder / "default.yaml")
    assert cfg.keywords["primary"] == cfg.keywords["tier1_core"] + ["网约配送员"]
    assert len(cfg.keywords["expanded"]) == 16
    assert SOURCE in cfg.newspapers and SOURCE in list_sources()
    assert get_adapter("gmw_gmrb").source_id == "gmw_gmrb"
    assert get_adapter("people_daily").source_id == "people_daily"
    assert get_adapter("workercn_grrb").source_id == "workercn_grrb"
    assert get_adapter("cyol_zgqnb").source_id == "cyol_zgqnb"
    with pytest.raises(ValueError):
        get_adapter("unknown")
    pid = repo.create_plan("papers", cfg, [WINDOW, replace(WINDOW, source_id="gmw_gmrb")])
    repo.split_window(repo.list_pending_windows(pid, SOURCE)[0]["window_id"])
    assert len(repo.list_pending_windows(pid, SOURCE)) == 2
    assert len(repo.list_pending_windows(pid, "gmw_gmrb")) == 1
    for source in (SOURCE, "gmw_gmrb"):
        window = repo.list_pending_windows(pid, source)[0]
        repo.commit_index_page(window["window_id"], IndexPageResult(1, [IndexRecordInput("same", source)]))
    assert {tuple(r) for r in repo.db.execute("SELECT provider,source_id FROM index_records")} == {
        (SOURCE, SOURCE), ("gmw_gmrb", "gmw_gmrb")}



@pytest.mark.parametrize("limits", [dict(display_cap=30), dict(max_pages=2, page_size=15)])
def test_capacity(limits):
    caps = SourceCapabilities(supports_date_filter=True, **limits)
    assert WINDOW.end_exclusive == date(2026, 12, 1)
    for hits in [None, 0, 30]:
        assert decide_window_plan(WINDOW, hits, caps) == (WINDOW,)
    newer, older = decide_window_plan(WINDOW, 31, caps)
    assert newer.start_date == older.end_exclusive == date(2026, 11, 16)
    assert newer.source_id == older.source_id == SOURCE
    day = full_range_window("词", WINDOW.start_date, WINDOW.start_date)
    assert decide_window_plan(day, 31, caps) == "partial_capacity"
    assert decide_window_plan(WINDOW, 31, replace(caps, supports_date_filter=False)) == "partial_capacity"


def test_import(repo, cfg, tmp_path):
    repo.create_plan("import", cfg, [WINDOW])
    file = tmp_path / "synthetic.csv"
    for url, accepted in [("javascript:bad", 0), ("https://example.org/detail", 1)]:
        file.write_text(f"id,title,detail_url\n1,标题,{url}\n", "utf-8")
        report = import_index(repo, file, window_id=1, provider=SOURCE)
        assert report["accepted"] == accepted
    row = repo.db.execute("SELECT * FROM index_records").fetchone()
    assert row["detail_url"] == url and row["original_url"] is None
    assert row["source_id"] == SOURCE


@pytest.mark.parametrize("compressed", [False, True])
async def test_direct_detail(repo, cfg, tmp_path, compressed):
    raw = (FIXTURES / "workercn_article_2026.html").read_bytes()
    wire = gzip.compress(raw) if compressed else raw

    def respond(request):
        if "search" in request.url.path:
            return httpx.Response(200, content=(FIXTURES / "workercn_search_p1.json").read_bytes())
        return httpx.Response(200, stream=httpx.ByteStream(wire),
                              headers={"Content-Encoding": "gzip" if compressed else "identity"})

    archive = HtmlArchive(tmp_path / "archive")
    adapter = get_adapter(SOURCE, transport=httpx.MockTransport(respond), archive=archive)
    pid = repo.create_plan("paper", cfg, [WINDOW])
    page = await adapter.fetch_page(WINDOW.keyword, WINDOW)
    repo.commit_index_page(1, page)
    detail = await adapter.resolve_detail(page.records[0])
    args = (1, detail.raw_bytes, detail.content_encoding, detail.status_code, detail.final_url,
            detail.detail_url, detail.parse_result, archive)
    repo.db.execute("""CREATE TRIGGER stop BEFORE INSERT ON articles
                     BEGIN SELECT RAISE(ABORT,'rollback'); END""")
    with pytest.raises(sqlite3.IntegrityError):
        repo.commit_direct_detail(*args)
    assert not repo.db.execute("SELECT * FROM snapshots").fetchall()
    assert not repo.db.execute("SELECT * FROM record_targets").fetchall()
    repo.db.execute("DROP TRIGGER stop")
    assert repo.commit_direct_detail(*args) == repo.commit_direct_detail(*args)
    article, = repo.db.execute("SELECT * FROM articles").fetchall()
    assert (article["source_id"], article["carrier"], article["intro_title"]) == (SOURCE, "newspaper", "街巷观察")
    assert "检索片段" not in article["content_raw"]
    snap, = repo.db.execute("SELECT * FROM snapshots").fetchall()
    assert archive.read_bytes(snap["raw_path"]) == wire
    assert archive.read_http_body(snap["raw_path"]) == raw
    assert tuple(repo.db.execute("SELECT original_url,detail_status FROM index_records").fetchone()) == (None, "succeeded")
    link = json.loads(repo.db.execute("SELECT link_source FROM record_targets").fetchone()[0])
    assert link["plans"][str(pid)]["source"] == "detail_url"
    assert dict(repo.export_queries(pid))["index_records"].fetchone()["original_url"] is None


@pytest.mark.parametrize("code", [200, 403])
def test_probe_cli(cfg, monkeypatch, tmp_path, code):
    calls = []
    def respond(request):
        calls.append(request)
        return httpx.Response(code, content=(FIXTURES / "workercn_search_p1.json").read_bytes())
    monkeypatch.setattr(cli, "get_adapter", lambda source, **kw: get_adapter(
        source, transport=httpx.MockTransport(respond), **kw))
    monkeypatch.setattr(cli, "load_config", lambda path: replace(cfg, paths=replace(
        cfg.paths, diagnostics_dir=tmp_path, db_path=tmp_path / "db")))
    args = ["probe", "--source", SOURCE, "--keyword", "敏感词", "--start", "2026-11-01", "--end", "2026-11-30"]
    out = None
    if code == 403:
        out = tmp_path / "custom.json"
        args.extend(["--out", str(out)])
    result = CliRunner().invoke(cli.app, args)
    assert len(calls) == 1 and list(tmp_path.iterdir()) == ([out] if out else [])
    assert result.exit_code == int(code != 200)
    if out:
        assert out.read_text("utf-8") == result.stdout
    assert len(result.stdout.splitlines()) <= 50
    assert not any(key in result.stdout for key in ("敏感词", "驿站", "https://", "grrb-2026"))
    report = json.loads(result.stdout)
    if code == 200:
        assert report["reported_hits"] == 1 and report["record_count"] == 1
    else:
        assert report["status_code"] == code


def test_nested_migration(repo):
    repo.db.execute("BEGIN")
    with pytest.raises(RuntimeError, match="outside an active transaction"):
        migrate(repo.db)
    assert repo.db.in_transaction
    repo.db.rollback()


@pytest.mark.parametrize("early", [True, False])
def test_direct_attribution(repo, cfg, tmp_path, early):
    first = repo.create_plan("first", cfg, [WINDOW, replace(WINDOW, keyword="骑手")])
    second = repo.create_plan("second", cfg, [replace(WINDOW, keyword="送餐员")])
    url = "https://www.workercn.cn/papers/grrb/2026/11/30/5/news-1.html"
    record = IndexRecordInput("same", "原题", detail_url=url, source_id=SOURCE, carrier="newspaper")
    page = IndexPageResult(1, [record], True)
    repo.commit_index_page(1, page)
    if early:
        repo.commit_index_page(2, page)
        repo.commit_index_page(3, page)
    parsed = ParseResult("template", "1", body_text="正文", quality_status="accepted", intro_title="引题")
    repo.commit_direct_detail(1, b"<!-- synthetic --><p>text</p>", "identity", 200, url, url,
                              parsed, HtmlArchive(tmp_path))
    if not early:
        repo.commit_index_page(2, page)
        repo.commit_index_page(3, page)
    for pid, words in [(first, {"外卖骑手", "骑手"}), (second, {"送餐员"})]:
        row, = dict(repo.export_queries(pid))["articles"].fetchall()
        assert set(json.loads(row["matched_keywords"])) == words
        assert row["article_url"] == url
        assert dict(repo.export_queries(pid))["index_records"].fetchone()["original_url"] is None
    assert list(map(tuple, repo.db.execute("SELECT attempts FROM url_targets"))) == [(1,)]
    assert repo.db.execute("SELECT count(*) FROM snapshots").fetchone()[0] == 1


def test_reparse_provenance(repo, cfg, tmp_path):
    repo.create_plan("test", cfg, [WINDOW])
    url = "https://example.org/detail"
    record = IndexRecordInput("key", "title", detail_url=url, carrier="newspaper")
    repo.commit_index_page(1, IndexPageResult(1, [record]))
    parsed = ParseResult("template", "1", intro_title="引题", body_text="原文")
    repo.commit_direct_detail(1, b"<!-- synthetic -->", "identity", 200, url, url, parsed, HtmlArchive(tmp_path))
    repo.commit_parse_result(1, ParseResult("other", "2", body_text="正文"))
    assert tuple(repo.db.execute("SELECT source_id,carrier FROM articles WHERE parser_name='other'").fetchone()) == (
        SOURCE, "newspaper")
    repo.db.execute("UPDATE index_records SET source_id='gmw_gmrb',carrier='website'")
    repo.commit_parse_result(1, ParseResult("template", "1", body_text="重解析", source_id="ringdata", carrier="unknown"))
    assert tuple(repo.db.execute("""SELECT intro_title,source_id,carrier,content_raw FROM articles
                                 WHERE parser_name='template'""").fetchone()) == ("引题", SOURCE, "newspaper", "重解析")


@pytest.mark.parametrize("number,message", [(1, "Page fingerprint drift"), (2, "Repeated adjacent page")])
def test_page_drift(repo, cfg, number, message):
    repo.create_plan("test", cfg, [WINDOW])
    record = IndexRecordInput("one", "title")
    repo.commit_index_page(1, IndexPageResult(1, [record], next_page_state={"page_no": 2}))
    bad = replace(record, provider_id="bad") if number == 1 else record
    with pytest.raises(ValueError, match=message):
        repo.commit_index_page(1, IndexPageResult(number, [bad]))
    row = repo.db.execute("SELECT * FROM windows").fetchone()
    assert (row["status"], row["error_msg"], row["next_page_no"]) == ("needs_review", message, 2)
    assert json.loads(row["pagination_state_json"]) == {"page_no": 2}
    assert repo.db.execute("SELECT count(*) FROM index_pages").fetchone()[0] == 1
    assert repo.db.execute("SELECT count(*) FROM query_hits").fetchone()[0] == 1


@pytest.mark.parametrize("last,total", [(True, 2), (False, 16), (True, 16)])
def test_incomplete_commit(repo, cfg, last, total):
    repo.create_plan("test", cfg, [WINDOW])
    with pytest.raises(ValueError, match="Incomplete"):
        repo.commit_index_page(1, IndexPageResult(1, [IndexRecordInput("1", "x")], last, total, 15))
    assert repo.db.execute("SELECT next_page_no FROM windows").fetchone()[0] == 1
    assert not repo.db.execute("SELECT * FROM index_records").fetchall()


def test_conflicting_source(repo, cfg):
    repo.create_plan("test", cfg, [WINDOW])
    with pytest.raises(ValueError, match="source"):
        repo.commit_index_page(1, IndexPageResult(1, [IndexRecordInput("1", "x", source_id="gmw_gmrb")]))
    assert not repo.db.execute("SELECT * FROM index_records").fetchall()


@pytest.mark.parametrize("via_cli", [False, True])
def test_import_provider(tmp_path, cfg, monkeypatch, via_cli):
    cfg = replace(cfg, paths=replace(cfg.paths, db_path=tmp_path / "db"))
    monkeypatch.setattr(cli, "load_config", lambda: cfg)
    file = tmp_path / "synthetic.csv"
    file.write_text("id,title,detail_url\n1,原题,https://example.org/detail\n", "utf-8")
    legacy = replace(WINDOW, source_id="ringdata")
    with closing(Repository(cfg.paths.db_path)) as repo:
        repo.create_plan("test", cfg, [legacy])
        if not via_cli:
            import_index(repo, file, plan="test", window=legacy, provider=SOURCE)
    if via_cli:
        result = CliRunner().invoke(cli.app, ["import-index", "--plan", "test", "--file", str(file),
            "--keyword", WINDOW.keyword, "--start", "2026-11-01", "--end", "2026-11-30", "--provider", SOURCE])
        assert result.exit_code == 0, result.output
    with closing(Repository(cfg.paths.db_path)) as repo:
        row, = repo.db.execute("""SELECT w.source_id,i.source_id,i.provider FROM windows w
                                JOIN query_hits USING(window_id) JOIN index_records i USING(index_pk)""")
        assert tuple(row) == (SOURCE, SOURCE, SOURCE)
        assert len(repo.list_pending_windows(1, "ringdata")) == 1


def test_probe_refuses_overwrite(tmp_path, monkeypatch):
    db = tmp_path / "db.sqlite3"
    db.write_bytes(b"untouched")
    monkeypatch.setattr(cli, "get_adapter", lambda *a, **kw: pytest.fail("unexpected request"))
    result = CliRunner().invoke(cli.app, ["probe", "--source", SOURCE, "--keyword", "词",
        "--start", "2026-11-01", "--end", "2026-11-02", "--out", str(db)])
    assert result.exit_code == 2 and db.read_bytes() == b"untouched"


@pytest.mark.parametrize("mode", ["legacy", "cli", "list", "mapping"])
def test_plan_sources(tmp_path, mode):
    folder = tmp_path / "config"
    shutil.copytree("config", folder)
    shutil.copyfile("tests/fixtures/keywords.yaml", folder / "keywords.yaml")
    path = folder / "default.yaml"
    args = ["plan", "create", "--name", "test", "--config", str(path)]
    if mode == "cli":
        args += ["--source", SOURCE, "--source", "gmw_gmrb"]
    if mode in ("list", "mapping"):
        sources = "[workercn_grrb, gmw_gmrb]" if mode == "list" else (
            "{workercn_grrb: {enabled: true}, gmw_gmrb: {}, people_daily: {enabled: false}}")
        path.write_text(path.read_text("utf-8") + "\nsources: " + sources + "\n", "utf-8")
    result = CliRunner().invoke(cli.app, args)
    assert result.exit_code == 0, result.output
    cfg = load_config(path)
    with closing(Repository(cfg.paths.db_path)) as repo:
        rows = repo.list_pending_windows(1)
    words = cfg.keywords["tier1_core"]
    if mode == "legacy":
        assert len(rows) == len(words) * len(monthly_windows("x", cfg.search.start_date, cfg.search.end_date))
        assert {r["source_id"] for r in rows} == {"ringdata"}
    else:
        assert len(rows) == 2 * len(words)
        assert {(r["source_id"], r["keyword"], r["start_date"], r["end_exclusive"]) for r in rows} == {
            (s, word, "2020-01-01", "2026-12-01") for s in [SOURCE, "gmw_gmrb"] for word in words}


def test_empty_positive_page(repo, cfg):
    repo.create_plan("test", cfg, [WINDOW])
    with pytest.raises(ValueError, match="Incomplete"):
        repo.commit_index_page(1, IndexPageResult(1, [], True, 1, 15, empty_confirmed=True))
    assert repo.window_stats(1) == {"needs_review": 1}
    assert not repo.db.execute("SELECT * FROM index_pages").fetchall()


@pytest.mark.parametrize("delayed", [False, True])
def test_direct_reuse_excludes_other_targets(repo, cfg, tmp_path, delayed):
    for name in ("direct", "external", "reuse"):
        repo.create_plan(name, cfg, [replace(WINDOW, keyword=name)])
    detail = "https://example.org/paper?utm_source=paper"
    record = IndexRecordInput("same", "标题", detail_url=detail, source_id=SOURCE)
    repo.commit_index_page(1, IndexPageResult(1, [record], True))
    parsed = ParseResult("template", "1", body_text="原文", quality_status="accepted")
    args = (1, b"<!-- synthetic -->", "identity", 200, detail, detail, parsed, HtmlArchive(tmp_path))
    if not delayed:
        repo.commit_direct_detail(*args)
    other = replace(record, original_url="https://other.example.org/article")
    repo.commit_index_page(2, IndexPageResult(1, [other], True))
    repo.commit_index_page(3, IndexPageResult(1, [record], True))
    if delayed:
        repo.commit_direct_detail(*args)
    for plan_id in (1, 3):
        article, = dict(repo.export_queries(plan_id))["articles"].fetchall()
        assert article["article_url"] == detail and article["content_raw"] == "原文"
    external = dict(repo.export_queries(2))
    assert external["articles"].fetchall() == []
    assert external["index_records"].fetchone()["original_url"] == other.original_url
    links = {url: json.loads(data)["plans"] for url, data in repo.db.execute(
        "SELECT canonical_url,link_source FROM record_targets JOIN url_targets USING(target_id)")}
    assert set(links["https://example.org/paper"]) == {"1", "3"}
    assert set(links[other.original_url]) == {"2"}


@pytest.mark.parametrize("source", [SOURCE, "ringdata"])
@pytest.mark.parametrize("size", [2, None])
def test_overlapping_final_page(repo, cfg, source, size):
    repo.create_plan("overlap", cfg, [replace(WINDOW, source_id=source)])
    a, b, c = [IndexRecordInput(k, k) for k in "abc"]
    repo.commit_index_page(1, IndexPageResult(1, [a, b], reported_hits=4, page_size=size))
    with pytest.raises(ValueError, match="Incomplete distinct coverage"):
        repo.commit_index_page(1, IndexPageResult(2, [b, c], True))
    row = repo.db.execute("SELECT * FROM windows").fetchone()
    assert row["status"] == "needs_review" and "overlapping pages" in row["error_msg"]
    assert row["next_page_no"] == 2
    assert repo.db.execute("SELECT count(*) FROM query_hits").fetchone()[0] == 2


@pytest.mark.parametrize("source", [SOURCE, "ringdata"])
def test_review_blocks_append(repo, cfg, source):
    repo.create_plan("review", cfg, [replace(WINDOW, source_id=source)])
    repo.db.execute("UPDATE windows SET status='needs_review',error_msg='review reason'")
    for records in ([IndexRecordInput("1", "标题")], []):
        with pytest.raises(ValueError, match="Cannot append to needs_review window"):
            repo.commit_index_page(1, IndexPageResult(1, records, True, empty_confirmed=not records))
    assert tuple(repo.db.execute("SELECT status,error_msg,next_page_no FROM windows").fetchone()) == (
        "needs_review", "review reason", 1)
    assert not repo.db.execute("SELECT * FROM index_pages").fetchall()


def test_provider_source_conflict(repo, cfg, tmp_path):
    repo.create_plan("sources", cfg, [WINDOW])
    file = tmp_path / "synthetic.csv"
    file.write_text("id,title\n1,正文\n", "utf-8")
    with pytest.raises(ValueError, match="provider"):
        import_index(repo, file, plan="sources", window=WINDOW, provider="gmw_gmrb", source_id=SOURCE)
    for source in (SOURCE, "ringdata"):
        record = IndexRecordInput("1", "正文", provider="gmw_gmrb", source_id=source)
        with pytest.raises(ValueError, match="provider"):
            repo.commit_index_page(1, IndexPageResult(1, [record]))
    assert not repo.db.execute("SELECT * FROM index_records").fetchall()


@pytest.mark.parametrize("days,cap,expected", [(2, 2, "collect"), (2, 1, "split"), (1, 1, "partial_capacity")])
def test_probe_plan_action(monkeypatch, days, cap, expected):
    payload = json.loads((FIXTURES / "workercn_search_p1.json").read_bytes())
    data = payload["data"]
    data["total"] = 2
    data["data"].append(dict(data["data"][0], id="grrb-20261130-5-1"))
    adapter = get_adapter(SOURCE, transport=httpx.MockTransport(lambda req: httpx.Response(200, json=payload)))
    caps = replace(adapter.capabilities(), display_cap=cap)
    monkeypatch.setattr(adapter, "capabilities", lambda: caps)
    monkeypatch.setattr(cli, "get_adapter", lambda *a, **kw: adapter)
    result = CliRunner().invoke(cli.app, ["probe", "--source", SOURCE, "--keyword", "敏感词",
        "--start", "2026-11-01", "--end", f"2026-11-0{days}"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["plan_action"] == expected
    assert "敏感词" not in result.stdout


async def test_probe_plans_newest_first(monkeypatch):
    payload = json.loads((FIXTURES / "workercn_search_p1.json").read_bytes())
    data = payload["data"]
    data["total"] = 16
    data["data"] = [dict(data["data"][0], id=f"grrb-20261130-5-{i}") for i in range(15)]
    adapter = get_adapter(SOURCE, transport=httpx.MockTransport(lambda req: httpx.Response(200, json=payload)))
    caps = SourceCapabilities(supports_date_filter=True, max_pages=1)
    monkeypatch.setattr(adapter, "capabilities", lambda: caps)
    result = await adapter.probe(WINDOW.keyword, WINDOW)
    action, children = plan_windows_from_probe(WINDOW, result, caps)
    assert action == result.plan_action == "split"
    assert children[0].start_date == children[1].end_exclusive == date(2026, 11, 16)
    assert all(child.source_id == SOURCE for child in children)


@pytest.mark.parametrize("source", ["ringdata", SOURCE])
def test_review_after_uncounted_replay_drift(repo, cfg, source):
    repo.create_plan("uncounted", cfg, [replace(WINDOW, source_id=source)])
    repo.commit_index_page(1, IndexPageResult(1, [IndexRecordInput("a", "原文")]))
    with pytest.raises(ValueError, match="Page fingerprint drift"):
        repo.commit_index_page(1, IndexPageResult(1, [IndexRecordInput("b", "漂移")]))
    with pytest.raises(ValueError, match="Cannot append to needs_review window"):
        repo.commit_index_page(1, IndexPageResult(2, [IndexRecordInput("c", "新页")], True))
    eof = IndexPageResult(2, [], True, empty_confirmed=True)
    if source == "ringdata":
        repo.commit_index_page(1, eof)
        assert repo.window_stats(1) == {"succeeded": 1}
    else:
        with pytest.raises(ValueError, match="Cannot append to needs_review window"):
            repo.commit_index_page(1, eof)
        assert repo.window_stats(1) == {"needs_review": 1}
    assert tuple(repo.db.execute("SELECT next_page_no,error_msg FROM windows").fetchone()) == (
        2, "Page fingerprint drift")
    assert repo.db.execute("SELECT count(*) FROM index_pages").fetchone()[0] == 1


@pytest.mark.parametrize("source", [SOURCE, "ringdata"])
def test_duplicate_single_final_page(repo, cfg, source):
    repo.create_plan("duplicates", cfg, [replace(WINDOW, source_id=source)])
    record = IndexRecordInput("same", "原题")
    with pytest.raises(ValueError, match="Incomplete distinct coverage"):
        repo.commit_index_page(1, IndexPageResult(1, [record, record], True, reported_hits=2))
    row = repo.db.execute("SELECT * FROM windows").fetchone()
    assert row["status"] == "needs_review" and "1/2" in row["error_msg"]
    assert row["next_page_no"] == 1
    for table in ("index_pages", "index_records", "query_hits"):
        assert not repo.db.execute(f"SELECT * FROM {table}").fetchall()
