"""Synthetic offline regressions for shared snapshots and website evidence."""
import gzip
import json
import re
from dataclasses import replace
from html import unescape

import httpx
import pytest

from newscollector import runner
from newscollector.index.base import IndexPageResult, IndexRecordInput
from newscollector.index.newspapers.people_cn import PeopleCnAdapter
from newscollector.index.newspapers.web_common import detect_restriction
from newscollector.parse import gne_engine, trafilatura_engine
from newscollector.runner import run_plan
from test_website_people_cn import ARTICLE, SITE, TITLE, URL, WINDOW, db, local, offline, subset


async def test_shared_snapshot_ringdata_reparse(local, db, monkeypatch):
    site = db.create_plan("website", local, [WINDOW])
    await run_plan(db, local, site, **offline(local, lambda req: httpx.Response(200, json=subset())
                   if req.method == "POST" else httpx.Response(200, text=ARTICLE)))
    assert db.db.execute("SELECT source_id FROM articles").fetchone()[0] == SITE
    pid = db.create_plan("ring", local, [replace(WINDOW, source_id="ringdata")])
    window = db.list_pending_windows(pid)[0]["window_id"]
    db.commit_index_page(window, IndexPageResult(1, [IndexRecordInput("r1", TITLE, original_url=URL)], True))
    row, = db.snapshots_for_parse(pid, "ringdata")
    assert row["source_id"] == "ringdata"
    monkeypatch.setattr(runner, "get_adapter", lambda *a, **kw: pytest.fail("Unexpected adapter"))
    assert runner.reparse(db, local, pid) == 1
    assert db.db.execute("SELECT 1 FROM articles WHERE source_id='ringdata' AND template_id IS NULL").fetchone()
    assert db.db.execute("SELECT 1 FROM articles WHERE source_id='people_cn' AND quality_status='accepted'").fetchone()


@pytest.mark.parametrize("parser", ["trafilatura", "gne"])
async def test_generic_shared_snapshot_ringdata_reparse(local, db, monkeypatch, parser):
    local = replace(local, templates=[])
    other = gne_engine if parser == "trafilatura" else trafilatura_engine
    monkeypatch.setattr(other, "extract", lambda text, url: None)
    site = db.create_plan("website", local, [WINDOW])
    await run_plan(db, local, site, **offline(local, lambda req: httpx.Response(200, json=subset())
                   if req.method == "POST" else httpx.Response(200, text=ARTICLE)))
    pid = db.create_plan("ring", local, [replace(WINDOW, source_id="ringdata")])
    window = db.list_pending_windows(pid)[0]["window_id"]
    db.commit_index_page(window, IndexPageResult(1, [IndexRecordInput("r1", TITLE, original_url=URL)], True))
    assert runner.reparse(db, local, pid) == 1
    rows = db.db.execute("SELECT source_id, parser_name, parser_version, snapshot_id FROM articles ORDER BY source_id")
    website, ring = map(tuple, rows)
    assert ring[:2] == ("ringdata", parser)
    assert not ring[2].endswith(f"+{SITE}")
    assert website == (SITE, parser, f"{ring[2]}+{SITE}", ring[3])


@pytest.mark.parametrize("message", [
    "访问已被限制", "访问被限制", "访问被拒绝", "访问受限", "拒绝访问", "access denied", "forbidden",
    "请求过于频繁", "请稍后再试", "rate limit", "too many requests",
])
def test_restriction_variants(message):
    payload = {"message": message}
    for text in (message, json.dumps(message), json.dumps(payload), payload):
        assert detect_restriction(200, text) in ("waiting_auth", "retry_wait")


@pytest.mark.parametrize("marker,warning", [
    ("gallery-container", "image_only"), ("caption", "image_only"),
    ("video-intro", "video_only"), ("video-player", "video_only"), ("player-only", "video_only"),
])
def test_long_media_descriptions(local, marker, warning):
    text = re.sub(r"<p>(.{5}).*?</p>", lambda m: f"<p>{m[1] * 8}</p>", ARTICLE)
    text = text.replace("rm_txt_con", f"rm_txt_con {marker}")
    parsed = PeopleCnAdapter(config=local).parse_article_html(text, URL)
    assert parsed.quality_status == "needs_review" and warning in parsed.quality_warnings


async def test_duplicate_zero_atomic(local, db):
    payload = subset(2)
    for record in payload["data"]["records"]:
        record.update(id=0)
    pid = db.create_plan("duplicate-zero", local, [WINDOW])
    await run_plan(db, local, pid, max_articles=0, **offline(local, lambda _: httpx.Response(200, json=payload)))
    assert db.window_stats(pid) == {"needs_review": 1}
    for table in ("index_records", "index_pages", "query_hits", "url_targets"):
        assert not db.db.execute(f"SELECT 1 FROM {table}").fetchone()


@pytest.mark.parametrize("location", [
    "https://outside.test/a?token=secret", "https://user:secret@outside.test/a", "https://secret@outside.test/a",
])
async def test_entity_redirect_echo(local, db, location):
    pid = db.create_plan("entity-echo", local, [WINDOW])
    redirect = httpx.Response(302, text="Redirecting with s&#101;cret", headers={"Location": location})
    await run_plan(db, local, pid, **offline(local, lambda req: httpx.Response(200, json=subset())
                   if req.method == "POST" else redirect))
    assert db.db.execute("SELECT last_error FROM url_targets").fetchone()[0] == "external_host_redirect"
    for path in local.paths.html_dir.rglob("*.gz"):
        assert "secret" not in unescape(gzip.decompress(path.read_bytes()).decode())
