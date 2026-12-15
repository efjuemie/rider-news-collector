import sqlite3

import pytest

from newscollector.archive import HtmlArchive
from newscollector.fetch.downloader import FetchResult, Snapshot
from newscollector.fetch.encoding import decode_html
from newscollector.index.base import IndexPageResult, IndexRecordInput
from newscollector.index.planner import monthly_windows
from newscollector.parse.base import ParseResult


def test_schema(repo):
    db = repo.db
    assert {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")} == set(
        "plans executions windows index_pages index_records query_hits url_targets record_targets snapshots articles attempts".split())
    for key, value in [("journal_mode", "wal"), ("foreign_keys", 1), ("busy_timeout", 10000)]:
        assert db.execute(f"PRAGMA {key}").fetchone()[0] == value


def windows(cfg, word):
    return monthly_windows(word, cfg.search.start_date, cfg.search.end_date)


def test_index(repo, cfg):
    pid = repo.create_plan("a", cfg, [windows(cfg, "甲")[0], windows(cfg, "乙")[0]])
    page = IndexPageResult(1, [IndexRecordInput("1", "标题", original_url="https://news.test/a")], True)
    for row in repo.list_pending_windows(pid):
        repo.commit_index_page(row["window_id"], page)
        repo.commit_index_page(row["window_id"], page)
    for table, n in [("index_records", 1), ("query_hits", 2), ("url_targets", 1),
                     ("record_targets", 1), ("index_pages", 2)]:
        assert repo.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == n
    assert repo.window_stats(pid) == {"succeeded": 2}


def test_rollback(repo, cfg):
    repo.create_plan("test", cfg, windows(cfg, "甲"))
    repo.db.execute("""CREATE TRIGGER abort_page BEFORE UPDATE ON windows
        BEGIN SELECT RAISE(ABORT,'rollback'); END""")
    with pytest.raises(sqlite3.IntegrityError):
        repo.commit_index_page(1, IndexPageResult(1, [IndexRecordInput("1", "标题", original_url="https://a.test/")]))
    for table in ("index_records", "query_hits", "url_targets", "record_targets", "index_pages"):
        assert not repo.db.execute(f"SELECT * FROM {table}").fetchall()
    assert repo.list_pending_windows(1)[0]["next_page_no"] == 1


def test_split_and_recovery(repo, cfg):
    pid = repo.create_plan("a", cfg)
    repo.upsert_windows(pid, windows(cfg, "甲")[:4])
    repo.split_window(1)
    first, second = repo.list_pending_windows(pid)[:2]
    assert first["parent_id"] == second["parent_id"] == 1
    assert first["start_date"] == second["end_exclusive"] == "2026-11-16"
    eid = repo.create_execution(pid)
    repo.record_attempt("index", 2, eid, "timeout", "failed")
    for wid, status in enumerate(["succeeded", "partial_capacity", "running"], 2):
        repo.db.execute("UPDATE windows SET status=? WHERE window_id=?", (status, wid))
    repo.recover_interrupted_runs()
    assert repo.window_stats(pid) == {"split": 1, "pending": 3, "succeeded": 1, "partial_capacity": 1}
    assert repo.db.execute("SELECT stop_reason FROM executions").fetchone()[0] == "interrupted"
    assert repo.get_plan("a")["status"] == "pending"
    repo.finish_execution(repo.create_execution(pid), "done", {})
    assert repo.get_plan("a")["status"] == "succeeded"


def test_fetch_parse_atomicity(repo, cfg, fixture, tmp_path):
    url = "https://news.test/a"
    repo.create_plan("a", cfg, windows(cfg, "甲")[:1])
    repo.commit_index_page(1, IndexPageResult(1, [IndexRecordInput("1", "标题", original_url=url)]))
    data = fixture("brief")
    archive = HtmlArchive(tmp_path / "html")
    snap = Snapshot(archive.write_bytes(data), decode_html(data), 200, url, "article", False)
    fetch = FetchResult("succeeded", 1, [snap])
    repo.db.execute("""CREATE TRIGGER abort_fetch BEFORE UPDATE ON url_targets
        BEGIN SELECT RAISE(ABORT,'rollback'); END""")
    with pytest.raises(sqlite3.IntegrityError):
        repo.commit_fetch_result(1, fetch)
    assert not repo.db.execute("SELECT * FROM snapshots").fetchall()
    assert archive.find_orphan_files([]) == [snap.raw_path]
    repo.db.execute("DROP TRIGGER abort_fetch")
    sid = repo.commit_fetch_result(1, fetch)
    assert repo.commit_fetch_result(1, fetch) == sid
    repo.db.execute("""CREATE TRIGGER abort_parse BEFORE UPDATE ON snapshots
        BEGIN SELECT RAISE(ABORT,'rollback'); END""")
    with pytest.raises(sqlite3.IntegrityError):
        repo.commit_parse_result(sid, ParseResult("template", "1", body_text="原文"))
    assert not repo.db.execute("SELECT * FROM articles").fetchall()
    assert repo.db.execute("SELECT parse_status FROM snapshots").fetchone()[0] == "pending"


def test_replay(repo, cfg):
    repo.create_plan("x", cfg, windows(cfg, "甲")[:1])
    record = IndexRecordInput("1", "旧")
    repo.commit_index_page(1, IndexPageResult(1, [record]))
    changes = repo.db.total_changes
    repo.commit_index_page(1, IndexPageResult(1, [IndexRecordInput("1", "新")]))
    assert repo.db.total_changes == changes
    for page in [IndexPageResult(1, [IndexRecordInput("2", "漂移")]), IndexPageResult(3, [record]),
                 IndexPageResult(2, [], True)]:
        with pytest.raises(ValueError):
            repo.commit_index_page(1, page)
    assert repo.db.execute("SELECT count(*) FROM query_hits").fetchone()[0] == 1
    assert repo.db.execute("SELECT title_raw FROM index_records").fetchone()[0] == "旧"
    repo.commit_index_page(1, IndexPageResult(2, [], True, empty_confirmed=True))
    assert repo.window_stats(1) == {"succeeded": 1}


@pytest.mark.parametrize("status", ["succeeded", "split", "partial_capacity"])
def test_terminal(repo, cfg, status):
    repo.create_plan("x", cfg, windows(cfg, "甲")[:1])
    repo.db.execute("UPDATE windows SET status=?", (status,))
    with pytest.raises(ValueError, match=status):
        repo.commit_index_page(1, IndexPageResult(1, [IndexRecordInput("1", "新")]))


@pytest.mark.parametrize("parsed", [True, False])
def test_snapshot_history(repo, cfg, fixture, tmp_path, parsed):
    from dataclasses import replace
    url = "https://news.test/a"
    repo.create_plan("x", cfg, windows(cfg, "甲")[:1])
    repo.commit_index_page(1, IndexPageResult(1, [IndexRecordInput("1", "标题", original_url=url)]))
    data = fixture("brief")
    snap = Snapshot(HtmlArchive(tmp_path).write_bytes(data), decode_html(data), 200, url, "article", True)
    sid = repo.commit_fetch_result(1, FetchResult("succeeded", 1, [snap]))
    if parsed:
        repo.commit_parse_result(sid, ParseResult("test", "1", body_text="正文", quality_status="accepted"))
    before = repo.db.execute("SELECT * FROM snapshots").fetchone()
    bad = replace(snap, status_code=503, final_url=url+"2", page_class="transient_error", tls_insecure_fallback=False)
    repo.commit_fetch_result(1, FetchResult("failed", 1, [bad], "error"))
    assert repo.db.execute("SELECT * FROM snapshots").fetchall() == [before]
    assert repo.db.execute("SELECT status_code FROM attempts WHERE stage='fetch'").fetchone()[0] == 503



def test_schema_error_closes(monkeypatch, tmp_path):
    from newscollector.db import schema
    db = sqlite3.connect(tmp_path / "bad.sqlite")
    monkeypatch.setattr(schema.sqlite3, "connect", lambda *a, **kw: db)
    monkeypatch.setattr(schema, "SCHEMA", "bad sql")
    with pytest.raises(sqlite3.OperationalError):
        schema.connect(tmp_path / "bad.sqlite")
    with pytest.raises(sqlite3.ProgrammingError):
        db.execute("SELECT 1")



@pytest.mark.parametrize("last", [False, True])
@pytest.mark.parametrize("prior,reported,confirmed", [(None,None,False), (None,13,True), (13,0,True)])
def test_reject_empty(repo, cfg, last, prior, reported, confirmed):
    repo.create_plan("a", cfg, windows(cfg, "甲")[:1])
    repo.db.execute("UPDATE windows SET reported_hits=?", (prior,))
    with pytest.raises(ValueError):
        repo.commit_index_page(1, IndexPageResult(1, [], last, reported_hits=reported, empty_confirmed=confirmed))
    assert repo.list_pending_windows(1)[0]["next_page_no"] == 1
    assert not repo.db.execute("SELECT * FROM index_pages").fetchall()



def test_shared_target_replay_adds_plan_evidence(repo, cfg):
    import json

    first = repo.create_plan("first", cfg, [windows(cfg, "first")[0]])
    second = repo.create_plan("second", cfg, [windows(cfg, "second")[0]])
    a, b = [repo.list_pending_windows(pid)[0]["window_id"] for pid in (first, second)]
    url = "https://example.org/story"
    repo.commit_index_page(a, IndexPageResult(1, [IndexRecordInput("x", "first", original_url=url)], True))
    repo.commit_index_page(b, IndexPageResult(1, [IndexRecordInput("x", "second")], True))
    page = IndexPageResult(1, [IndexRecordInput("x", "second", original_url=url)], True)
    repo.commit_index_page(b, page)
    repo.commit_index_page(b, page)
    links = repo.db.execute("SELECT link_source FROM record_targets").fetchall()
    assert len(links) == 1
    plans = json.loads(links[0][0])["plans"]
    for pid, name in ((first, "first"), (second, "second")):
        assert plans[str(pid)]["keywords"] == [name]
        row = dict(repo.export_queries(pid))["index_records"].fetchone()
        assert row["title_raw"] == name and row["original_url"] == url
