import asyncio
import codecs
import csv
import json
import shutil
import socket
from pathlib import Path

import httpx
import pyarrow.parquet as pq
import pytest
import respx
from typer.testing import CliRunner

from newscollector.archive import HtmlArchive
from newscollector.cli import app
from newscollector.config import load_config
from newscollector.export import export_plan
from newscollector.fetch.downloader import AsyncDownloader
from newscollector.index.base import IndexPageResult, IndexRecordInput
from newscollector.index.planner import monthly_windows
from newscollector.parse.pipeline import parse_html

FIELDS = """article_id title subtitle content_raw paragraphs publication_date_index publication_date_page
publisher_raw original_source author section edition article_url canonical_url final_url index_url
matched_keywords parser_name parser_version quality_status relevance_status raw_html_path crawl_time""".split()


async def test_offline(tmp_path, cfg, repo, fixture, monkeypatch):
    def reject(*args):
        pytest.fail("Real network connection attempted")

    monkeypatch.setattr(socket.socket, "connect", reject)
    monkeypatch.setattr(socket.socket, "connect_ex", reject)
    archive = HtmlArchive(tmp_path / "html")
    records = []
    router = respx.Router(assert_all_mocked=True)
    for name in ("utf8", "gb18030", "404"):
        url = f"https://{name}.test/story?id=7&utm_source=x"
        router.get(url).respond(404 if name == "404" else 200, content=fixture(name))
        records.append(IndexRecordInput(name, "索引标题", publisher_raw="测试报", date_raw="2026-11-02",
                                        detail_url=f"https://index.test/{name}", original_url=url))
    windows = [monthly_windows(k, cfg.search.start_date, cfg.search.end_date)[0] for k in ("外卖员", "骑手", "其他")]
    pid = repo.create_plan("main", cfg, windows[:2])
    repo.create_plan("second", cfg, windows[2:])
    repo.commit_index_page(1, IndexPageResult(1, records, True))
    repo.commit_index_page(2, IndexPageResult(1, records[:1], True))
    repo.commit_index_page(3, IndexPageResult(1, [records[0], IndexRecordInput("other", "其他")], True))
    targets = repo.db.execute("SELECT * FROM url_targets ORDER BY target_id").fetchall()
    async with AsyncDownloader(cfg.fetch, archive, httpx.MockTransport(router.async_handler)) as dl:
        results = await asyncio.gather(*(dl.download(t["original_url"]) for t in targets))
    assert len(router.calls) == 3
    for target, result in zip(targets, results, strict=True):
        sid = repo.commit_fetch_result(target["target_id"], result)
        if result.fetch_status == "succeeded":
            row = repo.db.execute("SELECT * FROM snapshots WHERE snapshot_id=?", (sid,)).fetchone()
            decoded = archive.read_decoded(row["raw_path"], row["encoding"])
            parsed = parse_html(decoded.text, row["final_url"], encoding_warnings=decoded.warnings)
            aid = repo.commit_parse_result(sid, parsed)
            assert repo.commit_parse_result(sid, parsed) == aid
    assert repo.window_stats(pid) == {"succeeded": 2}
    assert not archive.find_orphan_files(r[0] for r in repo.db.execute("SELECT raw_path FROM snapshots"))
    assert repo.db.execute("SELECT count(*) FROM snapshots WHERE parse_status='succeeded'").fetchone()[0] == 2
    out = tmp_path / "out"
    export_plan(repo, "main", out)
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf8"))
    assert manifest["counts"] == dict(articles=2, index_records=3, query_hits=4,
                                     window_audit=2, crawl_failures=1, domain_metrics=3)
    table = pq.read_table(out / "articles.parquet")
    assert table.column_names == FIELDS
    first, second = table.to_pylist()
    assert first["relevance_status"] == second["relevance_status"] == "unrated"
    assert first["author"] is first["publication_date_page"] is None
    assert first["publication_date_index"] == "2026-11-02"
    assert first["publisher_raw"] == "测试报"
    assert set(first["matched_keywords"]) == {"骑手", "外卖员"}
    assert first["canonical_url"] == "https://utf8.test/story?id=7"
    assert first["content_raw"] == "\n".join(first["paragraphs"])
    assert "“刚才有人对我说‘慢一点，路上小心’，听了心里很暖。”" in first["paragraphs"][-2]
    assert first["paragraphs"][-3].startswith("清晨") and first["paragraphs"][-1].startswith("大厅")
    assert "𠀀骑手" in second["content_raw"] and archive.read_bytes(second["raw_html_path"]) == fixture("gb18030")
    assert pq.read_table(out / "index_records.parquet").num_rows == 3
    assert pq.read_table(out / "query_hits.parquet").num_rows == 4
    for key in ("window_audit", "crawl_failures", "domain_metrics"):
        file = out / f"{key}.csv"
        assert file.read_bytes().startswith(codecs.BOM_UTF8)
        with file.open(encoding="utf-8-sig", newline="") as stream:
            rows = list(csv.DictReader(stream))
        assert len(rows) == manifest["counts"][key]
        if key == "crawl_failures":
            assert rows[0]["last_status_code"] == "404"


async def test_div_event_and_preview_export(tmp_path, cfg, repo, fixture):
    event = "https://event.test/story"
    preview = "https://preview.test/story"
    router = respx.Router()
    router.get(event).respond(200, content=fixture("div_event"))
    text = fixture("utf8").decode().replace("</article>", "<p>付费阅读全文</p></article>")
    router.get(preview).respond(200, text=text)
    repo.create_plan("test", cfg, monthly_windows("甲", cfg.search.start_date, cfg.search.end_date)[:1])
    records = [IndexRecordInput(url, "标题", original_url=url) for url in (event, preview)]
    repo.commit_index_page(1, IndexPageResult(1, records))
    async with AsyncDownloader(cfg.fetch, HtmlArchive(tmp_path), httpx.MockTransport(router.async_handler)) as dl:
        for target, url in enumerate((event, preview), 1):
            result = await dl.download(url)
            sid = repo.commit_fetch_result(target, result)
            if result.fetch_status == "succeeded":
                parsed = parse_html(result.latest.decoded.text, url)
                assert parsed.published_at_raw is None
                repo.commit_parse_result(sid, parsed)
            else:
                assert url == preview and result.fetch_status == "blocked_or_paywall"
    export_plan(repo, "test", tmp_path)
    row, = pq.read_table(tmp_path / "articles.parquet").to_pylist()
    assert row["article_url"] == event and row["publication_date_page"] is None
    assert repo.db.execute("SELECT page_class FROM snapshots WHERE target_id=2").fetchone()[0] == "blocked_or_paywall"


@pytest.mark.parametrize("shared", [True, False])
def test_fill_missing_metadata(tmp_path, cfg, repo, fixture, shared):
    from newscollector.fetch.downloader import FetchResult, Snapshot
    from newscollector.fetch.encoding import decode_html

    windows = monthly_windows("骑手", cfg.search.start_date, cfg.search.end_date)
    repo.create_plan("A", cfg, windows[:1] if shared else windows[:2])
    if shared:
        repo.create_plan("B", cfg, windows[1:2])
    repo.commit_index_page(1, IndexPageResult(1, [IndexRecordInput("1", "原题")]))
    url = "https://news.test/b"
    record = IndexRecordInput("1", "新题", publisher_raw="B独有", date_raw="2024", summary_raw="新摘要",
                              detail_url="/B", original_url=url)
    repo.commit_index_page(2, IndexPageResult(1, [record]))
    raw = fixture("utf8")
    snap = Snapshot(HtmlArchive(tmp_path).write_bytes(raw), decode_html(raw), 200, url, "article", False)
    sid = repo.commit_fetch_result(1, FetchResult("succeeded", 1, [snap]))
    repo.commit_parse_result(sid, parse_html(snap.decoded.text, url))
    export_plan(repo, "A", tmp_path / "A")
    row, = pq.read_table(tmp_path / "A" / "index_records.parquet").to_pylist()
    fields = ("publisher_raw", "date_raw", "detail_url", "detail_status", "summary_raw", "original_url")
    expected = (None, None, None, "pending", None, None) if shared else ("B独有", "2024", "/B", "succeeded", "新摘要", url)
    assert tuple(row[k] for k in fields) == expected
    stored = repo.db.execute("SELECT * FROM index_records").fetchone()
    assert stored["title_raw"] == "原题" and tuple(stored[k] for k in fields) == expected
    if shared:
        export_plan(repo, "B", tmp_path / "B")
        article, = pq.read_table(tmp_path / "B" / "articles.parquet").to_pylist()
        assert (article["publisher_raw"], article["publication_date_index"], article["index_url"]) == ("B独有", "2024", "/B")
        assert pq.read_table(tmp_path / "B" / "index_records.parquet")["detail_status"].to_pylist() == ["succeeded"]


def test_cli_and_config(tmp_path, cfg):
    directory = shutil.copytree(Path("config"), tmp_path / "config")
    path = directory / "default.yaml"
    path.write_text("# comment\n" + path.read_text(encoding="utf8"), encoding="utf8")
    local = load_config(path)
    assert local.config_hash == cfg.config_hash and local.paths.db_path.is_relative_to(tmp_path)
    path.write_text(path.read_text(encoding="utf8").replace("8500", "8501"), encoding="utf8")
    assert load_config(path).config_hash != cfg.config_hash
    shutil.copyfile("tests/fixtures/keywords.yaml", directory / "keywords.yaml")
    runner = CliRunner()
    out = tmp_path / "out"
    for args in (["init"], ["plan", "create", "--name", "demo"], ["export", "--plan", "demo", "--out", str(out)]):
        result = runner.invoke(app, [*args, "--config", str(path)])
        assert result.exit_code == 0, (result.stdout, result.exception)
    assert json.loads((out / "manifest.json").read_text(encoding="utf8"))["counts"]["window_audit"] == 332
    assert pq.read_schema(out / "articles.parquet").names == FIELDS


def test_scope_and_quality(tmp_path, repo, cfg, fixture):
    from newscollector.fetch.downloader import Snapshot, FetchResult
    from newscollector.fetch.encoding import decode_html
    from newscollector.parse.base import ParseResult
    from dataclasses import replace

    windows = [monthly_windows(k, cfg.search.start_date, cfg.search.end_date)[0] for k in ("甲","乙","丙")]
    repo.create_plan("A", cfg, windows[:2])
    repo.create_plan("B", cfg, windows[2:])
    url = "https://news.test/one"
    first = IndexRecordInput("1", "标题", publisher_raw="甲报", original_url=url)
    second = replace(first, provider_id="2", publisher_raw="乙报")
    repo.commit_index_page(1, IndexPageResult(1, [first, second]))
    repo.commit_index_page(2, IndexPageResult(1, [first]))
    repo.commit_index_page(3, IndexPageResult(1, [replace(first, original_url=url+"2"), second]))
    data = fixture("brief")
    path = HtmlArchive(tmp_path).write_bytes(data)
    for target in (1, 2):
        snap = Snapshot(path, decode_html(data), 200, url, "article", False)
        sid = repo.commit_fetch_result(target, FetchResult("succeeded", 1, [snap]))
        for i, quality in enumerate(("accepted", "accepted", "needs_review", "low_quality")):
            repo.commit_parse_result(sid, ParseResult("test", str(i), body_text=f"简讯{i}", quality_status=quality))
    for plan in ("A", "B"):
        out = tmp_path / plan
        manifest = export_plan(repo, plan, out)
        rows = pq.read_table(out / "articles.parquet").to_pylist()
        assert len(rows) == 2
        assert all(r["content_raw"] == "简讯1" for r in rows)
        by_media = {r["publisher_raw"]: r for r in rows}
        assert set(by_media["甲报"]["matched_keywords"]) == ({"甲","乙"} if plan=="A" else {"丙"})
        assert by_media["乙报"]["matched_keywords"] == (["甲"] if plan=="A" else ["丙"])
        expected = url if plan=="A" else url+"2"
        assert by_media["甲报"]["article_url"] == expected
        assert by_media["乙报"]["article_url"] == url
        records = pq.read_table(out / "index_records.parquet").to_pylist()
        assert {r["provider_id"]:r["original_url"] for r in records}["1"] == expected
        # Both accepted parser versions remain visible. Rejected versions stay in the audit only.
        assert manifest["quality_counts"] == {"accepted": 2 if plan == "A" else 4}
        audit = (out / "crawl_failures.csv").read_text(encoding="utf-8-sig")
        assert "needs_review" in audit and "low_quality" in audit



def test_init_recovery(tmp_path):
    from contextlib import closing
    from newscollector.db.repository import Repository
    from newscollector.lock import SingleInstanceLock

    path = shutil.copytree(Path("config"), tmp_path / "config") / "default.yaml"
    config = load_config(path)
    archive = HtmlArchive(config.paths.html_dir)
    orphan = archive.write_bytes(b"orphan")
    temp = archive.temp / "stale.gz"
    temp.touch()
    with closing(Repository(config.paths.db_path)) as db:
        db.create_execution(db.create_plan("x", config))
    args = ["init", "--config", str(path)]
    with SingleInstanceLock(config.paths.db_path.with_suffix(".lock")):
        assert CliRunner().invoke(app, args).exit_code != 0
        assert temp.exists()
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 0 and orphan.as_posix() in result.stdout
    assert not temp.exists() and archive.read_bytes(orphan) == b"orphan"
    with closing(Repository(config.paths.db_path)) as db:
        assert db.get_plan("x")["status"] == "pending"



@pytest.mark.parametrize("coding", ["gzip", "deflate"])
async def test_compressed_offline_roundtrip(tmp_path, repo, cfg, fixture, coding):
    import gzip
    import zlib

    url = "https://compressed.test/news"
    body = fixture("utf8")
    raw = (gzip.compress if coding == "gzip" else zlib.compress)(body)

    class Wire(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield raw

    router = respx.Router()
    router.get(url).mock(return_value=httpx.Response(200, stream=Wire(), headers={
        "Content-Encoding": coding, "Content-Type": "text/html; charset=utf-8"}))
    archive = HtmlArchive(tmp_path / "html")
    repo.create_plan("roundtrip", cfg, monthly_windows("甲", cfg.search.start_date, cfg.search.end_date)[:1])
    repo.commit_index_page(1, IndexPageResult(1, [IndexRecordInput("1", "标题", original_url=url)]))
    async with AsyncDownloader(cfg.fetch, archive, httpx.MockTransport(router.async_handler)) as dl:
        result = await dl.download(url)
    sid = repo.commit_fetch_result(1, result)
    row = repo.db.execute("SELECT * FROM snapshots WHERE snapshot_id=?", (sid,)).fetchone()
    path = row["raw_path"]
    assert archive.read_bytes(path) == raw
    assert (archive.root / path).read_bytes()[10:].split(b"\0", 1)[0] == f"ce:{coding}".encode()
    assert archive.read_http_body(path) == body
    decoded = archive.read_decoded(path, row["encoding"])
    assert decoded.text == result.latest.decoded.text == body.decode()
    parsed = parse_html(decoded.text, row["final_url"], encoding_warnings=decoded.warnings)
    repo.commit_parse_result(sid, parsed)
    article = repo.db.execute("SELECT * FROM articles").fetchone()
    assert article["quality_status"] == "accepted" and "‘慢一点，路上小心’" in article["content_raw"]



def test_historical_links(tmp_path, repo, cfg, fixture):
    from dataclasses import replace
    from newscollector.fetch.downloader import Snapshot, FetchResult
    from newscollector.fetch.encoding import decode_html
    from newscollector.parse.base import ParseResult

    wins = [monthly_windows(k, cfg.search.start_date, cfg.search.end_date)[0] for k in ("骑手","送餐","外卖","快递")]
    repo.create_plan("A", cfg, wins[:2])
    repo.create_plan("B", cfg, wins[2:])
    a = IndexRecordInput("1", "甲标题", publisher_raw="甲报", date_raw="2021", detail_url="/A",
                         original_url="https://news.test/a")
    b = replace(a, publisher_raw="乙报", date_raw="2022", detail_url="/B", original_url="https://news.test/b")
    data = fixture("brief")
    path = HtmlArchive(tmp_path).write_bytes(data)

    def publish(wid, record, target):
        repo.commit_index_page(wid, IndexPageResult(1, [record]))
        snap = Snapshot(path, decode_html(data), 200, record.original_url, "article", False)
        sid = repo.commit_fetch_result(target, FetchResult("succeeded", 1, [snap]))
        repo.commit_parse_result(sid, ParseResult("test", "1", body_text="正文", quality_status="accepted"))

    def read(plan):
        export_plan(repo, plan, tmp_path / plan)
        return [pq.read_table(tmp_path / plan / f"{name}.parquet").to_pylist()
                for name in ("articles","index_records")]

    publish(1, a, 1)
    publish(2, replace(a, original_url="https://news.test/c"), 2)
    before = read("A")
    publish(3, b, 3)
    repo.commit_index_page(4, IndexPageResult(1, [replace(b, original_url=a.original_url)]))
    after = read("A")
    assert before == after
    assert {r["article_url"]: r["matched_keywords"] for r in after[0]} == {
        a.original_url: ["骑手"], "https://news.test/c": ["送餐"]}
    for plan, record in (("A", a), ("B", b)):
        rows, index = read(plan)
        assert len(rows) == 2
        assert index[0]["publisher_raw"] == record.publisher_raw
        assert all((r["publisher_raw"], r["publication_date_index"], r["index_url"]) ==
                   (record.publisher_raw, record.date_raw, record.detail_url) for r in rows)
    assert repo.db.execute("SELECT publisher_raw FROM index_records").fetchone()[0] == "甲报"


@pytest.mark.parametrize("legacy", ["original_url", '{"source":"original_url","plans":{"1":"https://news.test/a"}}'])
def test_legacy_link(tmp_path, repo, cfg, legacy):
    repo.create_plan("A", cfg, monthly_windows("骑手", cfg.search.start_date, cfg.search.end_date)[:1])
    url = "https://news.test/a"
    repo.commit_index_page(1, IndexPageResult(1, [IndexRecordInput("1","标题",original_url=url)]))
    repo.db.execute("UPDATE record_targets SET link_source=?", (legacy,))
    export_plan(repo, "A", tmp_path)
    assert pq.read_table(tmp_path / "index_records.parquet").to_pylist()[0]["original_url"] == url



def test_persist_encoding_risk(tmp_path, repo, cfg, fixture):
    from newscollector.fetch.downloader import FetchResult, Snapshot
    from newscollector.fetch.encoding import Decoded

    url = "https://news.test/gb"
    repo.create_plan("risk", cfg, monthly_windows("甲", cfg.search.start_date, cfg.search.end_date)[:1])
    repo.commit_index_page(1, IndexPageResult(1, [IndexRecordInput("1", "标题", original_url=url)]))
    archive = HtmlArchive(tmp_path / "html")
    body = fixture("utf8")
    guess = Decoded("乱码", "cp932", ["encoding_ambiguous"])
    snap = Snapshot(archive.write_bytes(body), guess, 200, url, "article", False)
    repo.commit_fetch_result(1, FetchResult("succeeded", 1, [snap]))
    row = repo.db.execute("SELECT * FROM snapshots").fetchone()
    decoded = archive.read_decoded(row["raw_path"], row["encoding"])
    assert decoded.text == body.decode() and "encoding_ambiguous" in decoded.warnings
    parsed = parse_html(decoded.text, url, encoding_warnings=decoded.warnings)
    assert parsed.quality_status == "needs_review"
    repo.commit_parse_result(row["snapshot_id"], parsed)
    export_plan(repo, "risk", tmp_path / "out")
    assert pq.read_table(tmp_path / "out" / "articles.parquet").num_rows == 0
    assert "encoding_ambiguous" in (tmp_path / "out" / "crawl_failures.csv").read_text(encoding="utf-8-sig")


def test_no_url_preserves_metadata(tmp_path, repo, cfg):
    for i, plan in enumerate(("A", "B"), 1):
        repo.create_plan(plan, cfg, monthly_windows(plan, cfg.search.start_date, cfg.search.end_date)[:1])
        record = IndexRecordInput("1", plan+"标题", publisher_raw=plan+"报", date_raw=str(2020+i),
                                  summary_raw=plan+"摘要", detail_url="/"+plan)
        repo.commit_index_page(i, IndexPageResult(1, [record]))
    export_plan(repo, "A", tmp_path)
    row, = pq.read_table(tmp_path / "index_records.parquet").to_pylist()
    assert [row[k] for k in ("title_raw","publisher_raw","date_raw","summary_raw","detail_url","original_url")] == [
        "A标题","A报","2021","A摘要","/A",None]

