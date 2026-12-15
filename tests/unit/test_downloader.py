import asyncio
import ssl
from collections import Counter, defaultdict
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from time import monotonic

import httpx
import pytest
import respx

from newscollector.archive import HtmlArchive
from newscollector.fetch.downloader import AsyncDownloader, DownloadAborted, canonicalize_url
from newscollector.index.base import IndexPageResult, IndexRecordInput
from newscollector.index.planner import monthly_windows

URL = "https://a.test/abc"


async def test_abort_during_host_wait(cfg, tmp_path, monkeypatch):
    fatal = asyncio.Event()

    async def stop_during_wait(delay):
        fatal.set()

    def serve(request):
        pytest.fail("request after fatal storage error")

    monkeypatch.setattr(asyncio, "sleep", stop_during_wait)
    fetch = replace(cfg.fetch, global_concurrency=1)
    async with AsyncDownloader(fetch, HtmlArchive(tmp_path), httpx.MockTransport(serve),
                               abort_check=fatal.is_set) as client:
        with pytest.raises(DownloadAborted):
            await client.download(URL)
        assert not client.slots.locked()


@pytest.mark.parametrize("code", [408, 418, 429, 503])
async def test_retry_after_skips_short_retry(cfg, tmp_path, code):
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    calls = []

    def serve(request):
        calls.append(request.url)
        return httpx.Response(code, headers={"Retry-After": "Thu, 01 Jan 2026 00:10:00 GMT"})

    async with AsyncDownloader(cfg.fetch, HtmlArchive(tmp_path), httpx.MockTransport(serve),
                               clock=lambda: start) as client:
        result = await client.download(URL, defer=True)
        assert result.fetch_status == "retry_wait" and result.attempts == len(calls) == 1
        assert result.next_retry_at == "2026-01-01T00:10:00.000000+00:00"
        assert client.cooling_until(URL + "/other") == start + timedelta(seconds=600)


def test_canonical():
    base = URL + "?id=1&content=%2F+a&page=3&div=2&id=4&x="
    assert canonicalize_url(base + "&utm_x=a&SPM=b&from=c#top") == base


async def test_limits(cfg, tmp_path, fixture):
    config = replace(cfg.fetch, global_concurrency=3, per_host_concurrency=2,
                     per_host_min_interval_seconds=0.05)
    active, peak, starts = Counter(), Counter(), defaultdict(list)

    async def handle(request):
        host = request.url.host
        starts[host].append(monotonic())
        for key in (host, "total"):
            active[key] += 1
            peak[key] = max(peak[key], active[key])
        await asyncio.sleep(0.15)
        active[host] -= 1
        active["total"] -= 1
        return httpx.Response(200, content=fixture("brief"))

    router = respx.Router()
    router.get().mock(side_effect=handle)
    async with AsyncDownloader(config, HtmlArchive(tmp_path), httpx.MockTransport(router.async_handler)) as dl:
        results = await asyncio.gather(*(dl.download(f"https://{h}.test/{i}") for i in range(4) for h in "ab"))
    assert all(r.fetch_status == "succeeded" for r in results)
    assert peak["total"] == 3 and max(peak["a.test"], peak["b.test"]) == 2
    for times in starts.values():
        # Allow one Windows clock tick at each scheduling/measurement boundary.
        assert all(b - a >= config.per_host_min_interval_seconds - 0.032
                   for a, b in zip(times, times[1:]))
        assert times[-1] - times[0] >= (len(times) - 1) * config.per_host_min_interval_seconds - 0.032


@respx.mock
async def test_rate(cfg, tmp_path, fixture):
    route = respx.get(URL).mock(side_effect=[httpx.Response(429, headers={"Retry-After": "1"}),
                                            httpx.Response(200, content=fixture("brief"))])
    config = replace(cfg.fetch, per_host_min_interval_seconds=0)
    async with AsyncDownloader(config, HtmlArchive(tmp_path)) as dl:
        start = monotonic()
        first = await dl.download(URL)
        assert first.fetch_status == "retry_wait" and first.next_retry_at
        assert first.latest.page_class == "rate_limited"
        assert (await dl.download(URL)).fetch_status == "succeeded"
        assert monotonic() - start >= 0.95
    assert route.call_count == 2


@respx.mock
async def test_tls(cfg, tmp_path, fixture, repo, monkeypatch):
    route = respx.get(URL).mock(side_effect=[ssl.SSLError("expired"), httpx.Response(200, content=fixture("utf8"))])
    real = httpx.AsyncClient
    options = []

    def client(**kwargs):
        assert kwargs["http2"] is True
        options.append(kwargs.get("verify", True))
        return real(**kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client)
    async with AsyncDownloader(replace(cfg.fetch, per_host_min_interval_seconds=0), HtmlArchive(tmp_path)) as dl:
        result = await dl.download(URL)
    assert route.call_count == 2 and result.latest.tls_insecure_fallback
    assert options == [True, False]
    repo.create_plan("a", cfg, monthly_windows("甲", cfg.search.start_date, cfg.search.end_date))
    repo.commit_index_page(1, IndexPageResult(1, [IndexRecordInput("1", "标题", original_url=URL)]))
    repo.commit_fetch_result(1, result)
    assert repo.db.execute("SELECT tls_insecure_fallback FROM snapshots").fetchone()[0] == 1


@respx.mock
@pytest.mark.parametrize("error", [ssl.SSLError("bad cert"), httpx.ReadTimeout("timeout")])
async def test_attempts(cfg, tmp_path, error):
    route = respx.get(URL).mock(side_effect=error)
    config = replace(cfg.fetch, per_host_min_interval_seconds=0, max_attempts=3)
    async with AsyncDownloader(config, HtmlArchive(tmp_path)) as dl:
        result = await dl.download(URL)
    assert result.fetch_status == ("failed" if isinstance(error, ssl.SSLError) else "retry_wait")
    assert result.page_class == "transient_error"
    assert route.call_count == (2 if isinstance(error, ssl.SSLError) else 3)


@respx.mock
async def test_redirect(cfg, tmp_path, fixture):
    respx.get(URL).respond(302, headers={"Location": "/"}, content=b"redirect")
    respx.get("https://a.test/").respond(200, content=fixture("home"))
    archive = HtmlArchive(tmp_path)
    async with AsyncDownloader(replace(cfg.fetch, per_host_min_interval_seconds=0), archive) as dl:
        result = await dl.download(URL)
    assert result.latest.page_class == "home_redirect"
    assert [archive.read_bytes(s.raw_path) for s in result.snapshots] == [b"redirect", fixture("home")]


@respx.mock
async def test_retry_archives_errors(cfg, tmp_path, fixture):
    respx.get(URL).mock(side_effect=[httpx.Response(503, content=b"unavailable"),
                                     httpx.Response(200, content=fixture("utf8"))])
    archive = HtmlArchive(tmp_path)
    async with AsyncDownloader(replace(cfg.fetch, per_host_min_interval_seconds=0), archive) as dl:
        result = await dl.download(URL)
    assert result.attempts == 2 and result.fetch_status == "succeeded"
    assert [s.page_class for s in result.snapshots] == ["transient_error", "article"]
    assert archive.read_bytes(result.snapshots[0].raw_path) == b"unavailable"


@pytest.mark.parametrize("outcome", ["timeout", "loop", "404", "wall"])
async def test_failed_redirect(cfg, tmp_path, repo, fixture, outcome):
    dest = URL + "/next"
    router = respx.Router()
    router.get(URL).respond(302, headers={"Location": dest}, content=fixture("brief"))
    if outcome == "timeout":
        router.get(dest).mock(side_effect=httpx.ReadTimeout("timeout"))
    elif outcome == "loop":
        router.get(dest).respond(302, headers={"Location": URL}, content=fixture("brief"))
    else:
        router.get(dest).respond(404 if outcome=="404" else 200, content=fixture(outcome))
    archive = HtmlArchive(tmp_path)
    async with AsyncDownloader(replace(cfg.fetch, per_host_min_interval_seconds=0), archive,
                               httpx.MockTransport(router.async_handler)) as dl:
        result = await dl.download(URL)
    assert result.fetch_status != "succeeded"
    assert all(s.page_class == "redirect" for s in result.snapshots if s.status_code == 302)
    assert archive.read_bytes(result.snapshots[0].raw_path) == fixture("brief")
    if outcome == "loop":
        assert result.error == "Too many redirects"
    repo.create_plan("a", cfg, monthly_windows("甲", cfg.search.start_date, cfg.search.end_date))
    repo.commit_index_page(1, IndexPageResult(1, [IndexRecordInput("1", "标题", original_url=URL)]))
    repo.commit_fetch_result(1, result)
    assert not repo.db.execute("SELECT * FROM snapshots WHERE parse_status='pending'").fetchall()


async def test_cooldown_before_body(cfg, tmp_path, fixture):
    started, release = asyncio.Event(), asyncio.Event()

    class Slow(httpx.AsyncByteStream):
        async def __aiter__(self):
            started.set()
            await release.wait()
            yield b"slow"

    router = respx.Router()
    router.get(URL).mock(return_value=httpx.Response(429, headers={"Retry-After": "1"}, stream=Slow()))
    next_route = router.get(URL+"2").respond(200, content=fixture("brief"))
    async with AsyncDownloader(replace(cfg.fetch, per_host_min_interval_seconds=0), HtmlArchive(tmp_path),
                               httpx.MockTransport(router.async_handler)) as dl:
        first = asyncio.create_task(dl.download(URL))
        await asyncio.wait_for(started.wait(), 2)
        second = asyncio.create_task(dl.download(URL+"2"))
        await asyncio.sleep(0.1)
        early = next_route.called
        release.set()
        a, b = await asyncio.gather(first, second)
        assert not early and a.fetch_status == "retry_wait" and b.fetch_status == "succeeded"


@respx.mock
async def test_no_tls_downgrade_on_read_error(cfg, tmp_path, fixture):
    respx.get(URL).mock(side_effect=[httpx.ReadError("certificate verify failed"),
                                    httpx.Response(200, content=fixture("utf8"))])
    async with AsyncDownloader(replace(cfg.fetch, per_host_min_interval_seconds=0), HtmlArchive(tmp_path)) as dl:
        assert not (await dl.download(URL)).latest.tls_insecure_fallback


@pytest.mark.parametrize("corrupt", [True, False])
async def test_raw_gzip(cfg, tmp_path, fixture, corrupt):
    import gzip
    raw = gzip.compress(fixture("utf8"))
    if corrupt:
        raw = raw[:-4]

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield raw[:8]
            yield raw[8:]

    router = respx.Router()
    router.get(URL).mock(return_value=httpx.Response(200, headers={"Content-Encoding":"gzip"}, stream=Body()))
    archive = HtmlArchive(tmp_path)
    async with AsyncDownloader(replace(cfg.fetch, max_attempts=1), archive,
                               httpx.MockTransport(router.async_handler)) as dl:
        result = await dl.download(URL)
    assert archive.read_bytes(result.latest.raw_path) == raw
    if corrupt:
        assert result.latest.page_class == "transient_error" and "gzip" in result.error
    else:
        assert result.latest.decoded.text == fixture("utf8").decode()
        assert result.fetch_status == "succeeded"


def test_preserve_context():
    suffix = "?ref=234&scene=a&chksm=x&srcid=y"
    assert canonicalize_url(URL + suffix + "&vd_source=1&share_token=2") == URL + suffix
    assert canonicalize_url(URL+"?ref=234") != canonicalize_url(URL+"?ref=567")



def test_tls_chain():
    from newscollector.fetch.downloader import _tls_error
    error = httpx.ConnectError("connect failed")
    assert not _tls_error(error)
    error.__cause__ = ssl.SSLCertVerificationError("expired")
    assert _tls_error(error)

