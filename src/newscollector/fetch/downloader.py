import asyncio
import ssl
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import unquote_plus, urlsplit

import httpx

from ..archive import HtmlArchive, decompress_http_body
from ..config import Fetch
from ..db.schema import TaskStatus
from .classifier import classify_page
from .encoding import Decoded, decode_html

TRACKING = set("spm from isappinstalled fbclid gclid vd_source share_token".split())


def canonicalize_url(url: str) -> str:
    parts = urlsplit(url)
    kept = []
    for pair in parts.query.split("&"):
        key = unquote_plus(pair.partition("=")[0]).lower()
        if key not in TRACKING and not key.startswith("utm_"):
            kept.append(pair)
    return parts._replace(query="&".join(kept), fragment="").geturl()


def _cooldown(value: str) -> float:
    try:
        return max(0, int(value))
    except ValueError:
        try:
            return max(0, (parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds())
        except (TypeError, ValueError, OverflowError):
            return 60


def _tls_error(exc: BaseException) -> bool:
    while exc:
        if isinstance(exc, ssl.SSLError):
            return True
        exc = exc.__cause__ or (None if exc.__suppress_context__ else exc.__context__)
    return False


@dataclass
class Snapshot:
    raw_path: Path
    decoded: Decoded
    status_code: int
    final_url: str
    page_class: str
    tls_insecure_fallback: bool
    decode_error: str | None = None


@dataclass
class FetchResult:
    fetch_status: TaskStatus = TaskStatus.FAILED
    attempts: int = 0
    snapshots: list[Snapshot] = field(default_factory=list)
    error: str | None = None
    next_retry_at: str | None = None

    @property
    def latest(self) -> Snapshot | None:
        return self.snapshots[-1] if self.snapshots else None

    @property
    def page_class(self) -> str:
        if self.fetch_status == TaskStatus.FAILED or self.latest is None:
            return "transient_error"
        return self.latest.page_class


class Host:
    def __init__(self, concurrency):
        self.slots = asyncio.Semaphore(concurrency)
        self.gate = asyncio.Lock()
        self.ready = 0.0


class AsyncDownloader:
    def __init__(self, config: Fetch, archive: HtmlArchive, transport=None):
        self.config = config
        self.archive = archive
        self.slots = asyncio.Semaphore(config.global_concurrency)
        self.hosts: dict[str, Host] = {}
        self.options = dict(transport=transport, http2=True, headers={
            "Accept-Encoding": "gzip, deflate",
            "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                           "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")},
                            timeout=httpx.Timeout(
            config.read_timeout_seconds, connect=config.connect_timeout_seconds))
        self.client = httpx.AsyncClient(**self.options)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        await self.client.aclose()

    async def _request(self, url: str, insecure: bool):
        loop = asyncio.get_running_loop()
        domain = urlsplit(url).hostname
        if domain not in self.hosts:
            self.hosts[domain] = Host(self.config.per_host_concurrency)
        host = self.hosts[domain]
        async with host.slots:
            async with host.gate:
                while True:
                    await asyncio.sleep(max(0, host.ready - loop.time()))
                    await self.slots.acquire()
                    if loop.time() >= host.ready:
                        break
                    self.slots.release()
                host.ready = loop.time() + self.config.per_host_min_interval_seconds
            try:
                context = httpx.AsyncClient(verify=False, **self.options) if insecure else nullcontext(self.client)
                async with context as client, client.stream("GET", url) as response:
                    if response.status_code == 429:
                        delay = _cooldown(response.headers.get("Retry-After", "60"))
                        host.ready = max(host.ready, loop.time() + delay)
                    # Mock transports can supply a pre-buffered, already decoded response.
                    if response.is_stream_consumed:
                        return response, response.content, "", None
                    chunks = []
                    error = None
                    try:
                        async for chunk in response.aiter_raw():
                            chunks.append(chunk)
                    except httpx.HTTPError as exc:
                        error = f"{type(exc).__name__}: {exc}"
                    return response, b"".join(chunks), response.headers.get("Content-Encoding", "").lower().strip(), error
            finally:
                self.slots.release()

    async def download(self, url: str) -> FetchResult:
        result = FetchResult()
        current = url
        insecure = used_fallback = False
        redirects = 0
        while result.attempts < self.config.max_attempts:
            result.attempts += 1
            try:
                response, raw, coding, error = await self._request(current, insecure)
            except (httpx.HTTPError, ssl.SSLError) as exc:
                result.error = str(exc)
                if insecure:
                    break
                if _tls_error(exc):
                    if used_fallback or urlsplit(current).scheme != "https":
                        break
                    insecure = used_fallback = True
                continue
            path = await asyncio.to_thread(self.archive.write_bytes, raw, coding)
            try:
                data = decompress_http_body(raw, coding)
            except ValueError as exc:
                error = f"{coding} decode error: {exc}"
                data = b""
            decoded = decode_html(data, response.headers.get("Content-Type", ""))
            code = response.status_code
            kind = classify_page(url, str(response.url), code, decoded.text)
            if error and kind not in ("redirect", "rate_limited"):
                kind = "transient_error"
            result.snapshots.append(Snapshot(path, decoded, code, str(response.url), kind, insecure, error))
            result.error = error
            insecure = False
            if response.next_request:
                redirects += 1
                if redirects > 10:
                    result.error = "Too many redirects"
                    break
                current = str(response.next_request.url)
                result.attempts -= 1
                continue
            if kind in ("rate_limited", "transient_error"):
                result.error = error or kind
                if kind == "rate_limited":
                    ready = self.hosts[urlsplit(current).hostname].ready
                    delay = max(0, ready - asyncio.get_running_loop().time())
                    result.next_retry_at = datetime.fromtimestamp(
                        datetime.now(timezone.utc).timestamp() + delay, timezone.utc).isoformat()
                    result.fetch_status = TaskStatus.RETRY_WAIT
                    break
                continue
            result.fetch_status = {
                "article": TaskStatus.SUCCEEDED, "js_shell": TaskStatus.NEEDS_BROWSER,
                "redirect": TaskStatus.UNAVAILABLE,
                "home_redirect": TaskStatus.UNAVAILABLE, "not_found": TaskStatus.UNAVAILABLE,
                "blocked_or_paywall": TaskStatus.BLOCKED_OR_PAYWALL,
            }[kind]
            break
        return result
