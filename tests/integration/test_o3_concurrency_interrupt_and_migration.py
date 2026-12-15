"""Synthetic responses, real WAL files and gzip archives. No live adapters."""
import asyncio
import hashlib
import json
import sqlite3
from collections import Counter
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone

import httpx
import pyarrow.parquet as pq
import pytest

from newscollector.archive import HtmlArchive
from newscollector.config import load_config
from newscollector.db.repository import Repository
from newscollector.db.schema import SCHEMA, connect
from newscollector.export import export_plan
from newscollector.index.base import IndexPageResult, IndexRecordInput
from newscollector.index.planner import full_range_window
from newscollector.parse.base import ParseResult
from newscollector.runner import run_plan

WORKER, PEOPLE = "workercn_grrb", "people_daily"
STAMP = "2023-01-01T08:00:00+08:00"


@pytest.fixture
def local(tmp_path):
    cfg = load_config()
    return replace(cfg, paths=replace(cfg.paths, db_path=tmp_path / "old.sqlite", html_dir=tmp_path / "html"),
                   fetch=replace(cfg.fetch, per_host_concurrency=3, per_host_min_interval_seconds=0))


class Adapter:
    def parse_article_html(self, text, url, title):
        return ParseResult("synthetic", "1", body_text=text, paragraphs=[text], carrier="newspaper",
                           quality_status="accepted")


def response(request):
    return httpx.Response(200, text=f"<p>synthetic {request.url.path}</p>")


@pytest.mark.parametrize("fault", ["stop", "precommit"])
async def test_interrupt_resume(local, tmp_path, monkeypatch, fault):
    stop, ready = asyncio.Event(), asyncio.Event()
    calls = Counter()
    archive = HtmlArchive(local.paths.html_dir)
    records = [IndexRecordInput(str(i), str(i), original_url=f"https://test.invalid/{i}", carrier="newspaper")
               for i in range(9)]
    with closing(Repository(local.paths.db_path)) as repo:
        assert repo.db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        pid = repo.create_plan("p", local, [full_range_window("word", local.search.start_date,
                                                             local.search.end_date, WORKER)])
        repo.commit_index_page(1, IndexPageResult(1, records, True))

        async def serve(request):
            calls[request.url.path] += 1
            if len(calls) == 3:
                assert repo.db.execute("SELECT count(*) FROM url_targets WHERE fetch_status='running'").fetchone()[0] == 3
                if fault == "stop":
                    stop.set()
                ready.set()
            await asyncio.wait_for(ready.wait(), 5)
            return response(request)

        if fault == "precommit":
            commit = repo._commit_fetch_result

            def interrupt(*args):
                sid = commit(*args)
                path = repo.db.execute("SELECT raw_path FROM snapshots WHERE snapshot_id=?", (sid,)).fetchone()[0]
                assert repo.db.in_transaction and b"synthetic" in archive.read_bytes(path)
                raise sqlite3.OperationalError("disk I/O error")

            monkeypatch.setattr(repo, "_commit_fetch_result", interrupt)
        first = await run_plan(repo, local, pid, stop_event=stop, adapter_factory=lambda _: Adapter(),
                               downloader_transport=httpx.MockTransport(serve))
        assert first["stop_reason"] == ("stopped" if fault == "stop" else "storage_error")
        assert len(calls) == 3 and stop.is_set()
        assert repo.db.execute("SELECT count(*) FROM snapshots").fetchone()[0] == (3 if fault == "stop" else 0)
        assert not list(archive.temp.iterdir())

    def resume_response(request):
        calls[request.url.path] += 1
        return response(request)

    with closing(Repository(local.paths.db_path)) as repo:
        result = await run_plan(repo, local, pid, resume=True, adapter_factory=lambda _: Adapter(),
                                downloader_transport=httpx.MockTransport(resume_response))
        assert result["status"] == "succeeded"
        assert bool(result["orphan_archives"]) == (fault == "precommit")
        assert calls == Counter({f"/{i}": 2 if i < 3 and fault == "precommit" else 1 for i in range(9)})
        for table in ("articles", "snapshots", "url_targets"):
            assert tuple(repo.db.execute(f"SELECT count(*),count(DISTINCT target_id) FROM {table}").fetchone()) == (9, 9)
        assert repo.db.execute("SELECT count(*) FROM articles WHERE quality_status='accepted'").fetchone()[0] == 9
        assert not archive.find_orphan_files(r[0] for r in repo.db.execute("SELECT raw_path FROM snapshots"))
        assert not any(p.is_file() and (p.suffix == ".tmp" or p.parent.name == ".tmp")
                       for p in tmp_path.rglob("*"))
        export_plan(repo, "p", tmp_path / "out", "newspaper")
        table = pq.read_table(tmp_path / "out/articles.parquet")
        assert table.shape == (9, 26)
        assert set(table["provider_id"].to_pylist()) == {str(i) for i in range(9)}
        for row in table.to_pylist():
            assert archive.read_bytes(row["raw_html_path"]).decode() == row["content_raw"] == (
                f"<p>synthetic /{row['provider_id']}</p>")


def legacy_database(cfg):
    # SCHEMA excludes migrate()'s identity and link columns. Remove the inline O1 additions
    # before inserting any data, reproducing the 6b63ca4 layout.
    body = "旧稿Ａ区，“骑手说‘你好’。”"
    path = HtmlArchive(cfg.paths.html_dir).write_bytes(f"<p>synthetic {body}</p>".encode())
    with closing(sqlite3.connect(cfg.paths.db_path)) as db, db:
        db.executescript("PRAGMA journal_mode=WAL; PRAGMA foreign_keys=ON;" + SCHEMA + """
            ALTER TABLE windows DROP COLUMN next_retry_at;
            ALTER TABLE windows DROP COLUMN retry_count;
            ALTER TABLE index_records DROP COLUMN next_retry_at;
            ALTER TABLE index_records DROP COLUMN detail_retry_count;
            ALTER TABLE url_targets DROP COLUMN retry_count;""")
        db.execute("INSERT INTO plans VALUES(1,'p',?,?,?,'retry_wait')", (cfg.config_json, cfg.config_hash, STAMP))
        for wid, source in enumerate((WORKER, PEOPLE), 1):
            db.execute("""INSERT INTO windows(window_id,plan_id,keyword,start_date,end_exclusive,next_page_no,
                status,updated_at,source_id) VALUES(?,1,'word','2020-01-01','2023-01-02',2,'succeeded',?,?)""",
                       (wid, STAMP, source))
            db.execute("""INSERT INTO index_pages VALUES(?,?,1,?,'synthetic','1',?,'succeeded',?)""",
                       (wid, wid, 3-wid, str(3-wid), STAMP))
        for target, status in enumerate(("succeeded", "retry_wait"), 1):
            url = f"https://test.invalid/{target}"
            db.execute("""INSERT INTO url_targets(target_id,original_url,canonical_url,domain,fetch_status,
                attempts,next_retry_at,updated_at) VALUES(?,?,?,'test.invalid',?,1,?,?)""",
                       (target, url, url, status, STAMP if target == 2 else None, STAMP))
        for pk, wid, source, target in [(1, 1, WORKER, 1), (2, 1, WORKER, 2), (3, 2, PEOPLE, 1)]:
            db.execute("""INSERT INTO index_records(index_pk,provider,provider_id,title_raw,detail_status,
                first_seen_at,last_seen_at,source_id,carrier) VALUES(?,?,?,'title','succeeded',?,?,?,'newspaper')""",
                       (pk, source, str(pk), STAMP, STAMP, source))
            db.execute("INSERT INTO query_hits VALUES(?,1,?,'word',?,?,NULL)", (wid, pk, target, STAMP))
            db.execute("INSERT INTO record_targets VALUES(?,?,'original_url')", (pk, target))
        db.execute("""INSERT INTO snapshots(snapshot_id,target_id,content_hash,raw_path,status_code,final_url,
            page_class,parse_status,fetched_at) VALUES(1,1,?,?,200,'https://test.invalid/1','article','succeeded',?)""",
                   (path.name.split(".")[0], path.as_posix(), STAMP))
        db.execute("""INSERT INTO articles(target_id,snapshot_id,parser_name,parser_version,content_raw,
            paragraphs_json,body_hash,quality_status,warnings_json,updated_at,carrier,source_id)
            VALUES(1,1,'synthetic','1',?,?,?,'accepted','[]',?,'newspaper',?)""",
                   (body, json.dumps([body]), hashlib.sha256(body.encode()).hexdigest(), STAMP, WORKER))
        tables = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        return {name: db.execute(f"SELECT * FROM {name} ORDER BY rowid").fetchall() for name in tables}


async def test_wal_upgrade_twice(local, tmp_path):
    original = legacy_database(local)
    assert len(original) == 11
    for _ in range(2):
        with closing(connect(local.paths.db_path)) as db:
            assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
            assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert db.execute("PRAGMA foreign_key_check").fetchall() == []
            assert {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")} == original.keys()
            assert ("target_id", "parser_name", "parser_version") in [
                tuple(r[2] for r in db.execute("SELECT * FROM pragma_index_info(?)", (idx[1],)))
                for idx in db.execute("PRAGMA index_list(articles)") if idx[2]]
            for name, rows in original.items():
                for actual, old in zip(db.execute(f"SELECT * FROM {name} ORDER BY rowid"), rows, strict=True):
                    expected = list(old)
                    if name == "url_targets" and old[0] == 2:
                        expected[actual.keys().index("next_retry_at")] = "2023-01-01T00:00:00.000000+00:00"
                        assert actual["retry_count"] == 1
                    assert list(actual)[:len(old)] == expected
    calls = []

    def serve(request):
        calls.append(request.url.path)
        return response(request)

    with closing(Repository(local.paths.db_path)) as repo:
        assert [r["source_id"] for r in dict(repo.export_queries(1))["articles"]] == [WORKER]
        result = await run_plan(repo, local, 1, resume=True, sources=[WORKER], adapter_factory=lambda _: Adapter(),
                                clock=lambda: datetime(2023, 1, 1, tzinfo=timezone.utc),
                                downloader_transport=httpx.MockTransport(serve))
        assert calls == ["/2"] and result["status"] == "succeeded"
        article = repo.db.execute("SELECT * FROM articles WHERE article_id=1").fetchone()
        assert tuple(article) == (*original["articles"][0], "[]")
        assert article["images_json"] == "[]"
        export_plan(repo, "p", tmp_path / "out", "newspaper")
        table = pq.read_table(tmp_path / "out/articles.parquet")
        assert table.shape == (2, 26) and table["source_id"].to_pylist() == [WORKER, WORKER]
