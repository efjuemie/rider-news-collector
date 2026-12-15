"""Offline regressions for shared targets, detail resolution and audit history."""
import json
from dataclasses import replace
from pathlib import Path

import httpx
import pyarrow.parquet as pq
import pytest

from newscollector.archive import HtmlArchive
from newscollector.export import export_plan
from newscollector.fetch.downloader import AsyncDownloader
from newscollector.index.base import IndexPageResult, IndexRecordInput
from newscollector.index.newspapers import get_adapter
from newscollector.index.newspapers.base import DetailResult
from newscollector.index.planner import full_range_window
from newscollector.monitor import plan_audit_summary, plan_status_summary
from newscollector.parse.base import ParseResult
from newscollector.runner import reparse, run_plan

PEOPLE = "people_daily"
WORKER = "workercn_grrb"
DETAIL = "https://data.people.com.cn/rmrb/pd.html?qs=sample&position=0"
PUBLIC = "https://www.workercn.cn/papers/grrb/2026/11/30/5/news-1.html"
PAPER = IndexRecordInput("one", "驿站里的对话", carrier="newspaper", detail_url=DETAIL)
HTML = (Path(__file__).parents[1] / "fixtures/newspapers/workercn_article_2026.html").read_bytes()


@pytest.fixture
def local(cfg, tmp_path):
    return replace(cfg, paths=replace(cfg.paths, html_dir=tmp_path / "html"),
                   fetch=replace(cfg.fetch, per_host_min_interval_seconds=0))


def index(repo, cfg, name, records, source=PEOPLE):
    window = full_range_window(name, cfg.search.start_date, cfg.search.end_date, source)
    pid = repo.create_plan(name, cfg, [window])
    repo.commit_index_page(repo.list_pending_windows(pid)[0]["window_id"], IndexPageResult(1, records, True))
    return pid


def parsed(text):
    return ParseResult("synthetic", "1", body_text=text, paragraphs=[text], quality_status="accepted",
                       carrier="newspaper")


class Details:
    def __init__(self):
        self.calls = []

    async def resolve_detail(self, record):
        self.calls.append(record)
        if record.carrier == "website":
            raise ValueError("unsupported detail")
        body = f"正文“{record.provider_id}”"
        return DetailResult(record.detail_url, None, body.encode(), "identity", 200,
                            record.detail_url, parsed(body))

    def parse_article_html(self, html, url, title):
        return parsed(html)


async def collect(repo, cfg, pid, adapter, requests=None, **kwargs):
    def serve(request):
        if requests is None:
            pytest.fail("unexpected download")
        requests.append(str(request.url))
        return httpx.Response(200, content=HTML)

    return await run_plan(repo, cfg, pid, adapter_factory=lambda _: adapter,
                          downloader_transport=httpx.MockTransport(serve), **kwargs)


async def test_position_url_is_not_article_identity(repo, local):
    for key in ("one", "two"):
        pid = index(repo, local, key, [replace(PAPER, provider_id=key)])
        await collect(repo, local, pid, Details())
    rows = repo.db.execute("SELECT canonical_url,original_url FROM url_targets").fetchall()
    assert len({r[0] for r in rows}) == 2 and all(r[1] == DETAIL for r in rows)
    assert repo.db.execute("SELECT count(*) FROM articles").fetchone()[0] == 2
    for pid, key in enumerate(("one", "two"), 1):
        row, = dict(repo.export_queries(pid))["articles"].fetchall()
        assert row["content_raw"] == f"正文“{key}”"
        assert row["detail_url"] == row["final_url"] == DETAIL


async def test_newspaper_provider_reuses_query_variants(repo, local):
    requests = []
    for word, ref in [("骑手", 1), ("外卖员", 2)]:
        window = full_range_window(word, local.search.start_date, local.search.end_date, WORKER)
        if ref == 1:
            pid = repo.create_plan("paper", local, [window])
        else:
            repo.upsert_windows(pid, [window])
        record = replace(PAPER, original_url=f"{PUBLIC}?ref={ref}")
        repo.commit_index_page(ref, IndexPageResult(1, [record], True))
        await collect(repo, local, pid, Details(), requests)
    assert requests == [PUBLIC + "?ref=1"]
    row, = dict(repo.export_queries(pid))["articles"].fetchall()
    assert set(json.loads(row["matched_keywords"])) == {"骑手", "外卖员"}


@pytest.mark.parametrize("manual", [False, True])
async def test_revalidate_shared_ringdata_archive(repo, local, manual):
    record = replace(PAPER, original_url=PUBLIC, detail_url=None, carrier="unknown")
    index(repo, local, "ring", [record], "ringdata")
    transport = httpx.MockTransport(lambda _: httpx.Response(200, content=HTML))
    async with AsyncDownloader(local.fetch, HtmlArchive(local.paths.html_dir), transport) as client:
        sid = repo.commit_fetch_result(1, await client.download(PUBLIC))
    repo.commit_parse_result(sid, replace(parsed("old"), carrier="unknown"))
    pid = index(repo, local, "worker", [replace(record, carrier="newspaper")], WORKER)
    if manual:
        assert reparse(repo, local, source=WORKER) == 1
    else:
        await collect(repo, local, pid, get_adapter(WORKER, config=local))
    row, = dict(repo.export_queries(pid, "newspaper"))["articles"].fetchall()
    assert row["source_id"] == WORKER and "Ａ区" in row["content_raw"]
    assert repo.db.execute("SELECT attempts FROM url_targets").fetchone()[0] == 1


async def test_external_first_does_not_hide_another_plans_detail(repo, local):
    first = index(repo, local, "public", [replace(PAPER, original_url=PUBLIC, detail_url=None)])
    second = index(repo, local, "direct", [PAPER])
    assert plan_status_summary(repo, second)["sources"][PEOPLE]["pending"] == 1
    adapter = Details()
    await collect(repo, local, second, adapter)
    assert adapter.calls[0].original_url is None and adapter.calls[0].detail_url == DETAIL
    public = dict(repo.export_queries(first))
    assert public["articles"].fetchall() == []
    assert public["index_records"].fetchone()["original_url"] == PUBLIC
    direct = dict(repo.export_queries(second))
    assert direct["index_records"].fetchone()["original_url"] is None
    assert direct["articles"].fetchone()["detail_url"] == DETAIL


async def test_detail_can_resolve_to_public_url(repo, local):
    class Resolver(Details):
        async def resolve_detail(self, record):
            return DetailResult(record.detail_url, PUBLIC)

    pid = index(repo, local, "resolve", [PAPER])
    requests = []
    await collect(repo, local, pid, Resolver(), requests)
    assert requests == [PUBLIC]
    assert tuple(repo.db.execute("SELECT original_url,detail_status FROM index_records").fetchone()) == (
        PUBLIC, "succeeded")
    row, = dict(repo.export_queries(pid))["articles"].fetchall()
    assert row["article_url"] == PUBLIC and row["detail_url"] == DETAIL


async def test_detail_only_hit_merges_keywords_after_url_resolution(repo, local, tmp_path):
    class Resolver(Details):
        async def resolve_detail(self, record):
            self.calls.append(record)
            return DetailResult(record.detail_url, PUBLIC)

    pid = index(repo, local, "first", [PAPER])
    adapter, requests = Resolver(), []
    await collect(repo, local, pid, adapter, requests)
    second = full_range_window("second", local.search.start_date, local.search.end_date, PEOPLE)
    repo.upsert_windows(pid, [second])
    hit = replace(PAPER, detail_url=DETAIL.replace("sample", "second"))
    repo.commit_index_page(repo.list_pending_windows(pid)[0]["window_id"], IndexPageResult(1, [hit], True))
    await collect(repo, local, pid, adapter, requests, resume=True)
    assert requests == [PUBLIC] and len(adapter.calls) == 1
    export_plan(repo, "first", tmp_path)
    row, = pq.read_table(tmp_path / "articles.parquet").to_pylist()
    assert set(row["matched_keywords"]) == {"first", "second"}
    assert row["article_url"] == PUBLIC and row["detail_url"] == DETAIL
    other = index(repo, local, "other", [hit])
    assert dict(repo.export_queries(other))["articles"].fetchall() == []


@pytest.mark.parametrize("first_carrier", ["newspaper", "unknown"])
async def test_revalidation_budget_resumes_remaining_archive(repo, local, tmp_path, first_carrier):
    records = [replace(PAPER, provider_id=str(n), original_url=PUBLIC.replace("news-1", f"news-{n}"),
                       detail_url=None, carrier="unknown") for n in (1, 2)]
    if first_carrier == "unknown":
        records[0] = replace(records[0], original_url="https://archive.invalid/news-1.html")
    index(repo, local, "ring", records, "ringdata")
    transport = httpx.MockTransport(lambda _: httpx.Response(200, content=HTML))
    async with AsyncDownloader(local.fetch, HtmlArchive(local.paths.html_dir), transport) as client:
        for target, record in enumerate(records, 1):
            sid = repo.commit_fetch_result(target, await client.download(record.original_url))
            repo.commit_parse_result(sid, replace(parsed("old"), carrier="unknown"))
    pid = index(repo, local, "worker", [replace(r, carrier="newspaper") for r in records], WORKER)
    first = await collect(repo, local, pid, get_adapter(WORKER, config=local), max_articles=1)
    assert tuple(repo.db.execute("SELECT snapshot_id,carrier FROM articles WHERE source_id=?", (WORKER,)).fetchone()) == (
        1, first_carrier)
    assert (first["status"], first["stop_reason"]) == ("pending", "budget_reached")
    assert plan_status_summary(repo, pid)["sources"][WORKER]["stages"]["parse"]["pending"] == 1
    assert [r["snapshot_id"] for r in repo.snapshots_for_parse(pid, WORKER, pending=True)] == [2]
    second = await collect(repo, local, pid, get_adapter(WORKER, config=local), max_articles=1, resume=True)
    assert (second["status"], second["stop_reason"]) == ("succeeded", "completed")
    assert second["sources"][WORKER]["articles"] == 1
    assert not repo.snapshots_for_parse(pid, WORKER, pending=True).fetchall()
    assert list(map(tuple, repo.db.execute("""SELECT snapshot_id,carrier FROM articles
        WHERE source_id=? ORDER BY snapshot_id""", (WORKER,)))) == [(1, first_carrier), (2, "newspaper")]
    export_plan(repo, "worker", tmp_path, carrier="newspaper")
    expected = ["1", "2"] if first_carrier == "newspaper" else ["2"]
    assert sorted(pq.read_table(tmp_path / "articles.parquet")["provider_id"].to_pylist()) == expected


async def test_unsupported_website_does_not_block_paper(repo, local):
    website = replace(PAPER, provider_id="web", carrier="website")
    pid = index(repo, local, "mixed", [website, PAPER])
    adapter = Details()
    await collect(repo, local, pid, adapter)
    assert [r.provider_id for r in adapter.calls] == ["one"]
    state, diagnostic = repo.db.execute("SELECT detail_status,detail_error FROM index_records WHERE index_pk=1").fetchone()
    assert state == "unavailable" and diagnostic
    assert dict(repo.export_queries(pid))["articles"].fetchone()["provider_id"] == "one"


async def test_resume_reports_orphans_without_deletion(repo, local):
    pid = index(repo, local, "resume", [PAPER])
    await collect(repo, local, pid, Details())
    archive = HtmlArchive(local.paths.html_dir)
    orphan = archive.write_bytes(b"synthetic orphan")
    result = await collect(repo, local, pid, Details(), resume=True)
    stats = repo.db.execute("SELECT stats_json FROM executions WHERE execution_id=?", (result["execution_id"],))
    assert json.loads(stats.fetchone()[0])["orphan_archives"] == [orphan.as_posix()]
    assert result["orphan_archives"] == [orphan.as_posix()]
    assert archive.read_bytes(orphan) == b"synthetic orphan"


async def test_attempt_survives_resolution_but_stays_in_own_plan(repo, local):
    class Failing(Details):
        async def resolve_detail(self, record):
            httpx.Response(503, request=httpx.Request("GET", record.detail_url)).raise_for_status()

    local = replace(local, retry=replace(local.retry, max_idle_wait_seconds=0, jitter_ratio=0))
    pid = index(repo, local, "failure", [PAPER])
    await collect(repo, local, pid, Failing())
    assert repo.retry(pid, [PEOPLE], "detail", "transient") == 1
    await collect(repo, local, pid, Details(), resume=True)
    other = index(repo, local, "other", [PAPER])
    assert plan_audit_summary(repo, pid)["attempts"] == [
        dict(source_id=PEOPLE, stage="detail", error_type="HTTPStatusError", count=1)]
    assert plan_audit_summary(repo, other)["attempts"] == []


def test_explicit_all_preserves_ringdata_contract(repo, local, tmp_path):
    index(repo, local, "legacy", [PAPER], "ringdata")
    manifest = export_plan(repo, "legacy", tmp_path, carrier="all")
    assert set(manifest["counts"]) == {"articles", "index_records", "query_hits", "window_audit",
                                      "crawl_failures", "domain_metrics"}
    assert pq.read_schema(tmp_path / "articles.parquet").names == """
        article_id title subtitle content_raw paragraphs publication_date_index publication_date_page
        publisher_raw original_source author section edition article_url canonical_url final_url index_url
        matched_keywords parser_name parser_version quality_status relevance_status raw_html_path crawl_time""".split()



async def test_public_people_website_uses_downloader(repo, local):
    url = "https://news.people.com.cn/story"
    pid = index(repo, local, "website", [replace(PAPER, carrier="website", detail_url=url)])
    adapter, requests = Details(), []
    await collect(repo, local, pid, adapter, requests)
    assert adapter.calls == [] and requests == [url]
    row, = dict(repo.export_queries(pid, "website"))["articles"].fetchall()
    assert row["article_url"] == url


async def test_url_only_obeys_article_budget(repo, local):
    class Resolver(Details):
        async def resolve_detail(self, record):
            self.calls.append(record.provider_id)
            return DetailResult(record.detail_url, PUBLIC + "?id=" + record.provider_id)

    pid = index(repo, local, "budget", [PAPER, replace(PAPER, provider_id="two")])
    adapter, requests = Resolver(), []
    result = await collect(repo, local, pid, adapter, requests, max_articles=1)
    assert adapter.calls == ["one"] and requests == [PUBLIC + "?id=one"]
    assert result["status"] == "pending"

