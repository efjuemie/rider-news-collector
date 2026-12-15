import asyncio
import html
import ssl
import socket
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import unquote_plus, urlsplit

import httpx

from ..archive import HtmlArchive, decompress_http_body
from ..config import Fetch
from ..db.schema import TaskStatus, utc_stamp
from ..index.importer import AUTH_DIAGNOSTIC, has_credentials
from ..index.newspapers.people_daily import checked_document
from ..index.ringdata_cdp import AuthRequiredError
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


def utc_now():
    return datetime.now(timezone.utc)


def _cooldown(value, current, fallback):
    value = value.strip()
    try:
        if value.isascii() and value.isdigit():
            return current + timedelta(seconds=int(value))
        deadline = parsedate_to_datetime(value)
        return max(current, deadline.replace(tzinfo=deadline.tzinfo or timezone.utc).astimezone(timezone.utc))
    except (TypeError, ValueError, OverflowError):
        return current + timedelta(seconds=fallback) if fallback is not None else None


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
    requests_sent: int = 0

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
        self.cooldown = None


class DownloadAborted(Exception):
    pass


class AsyncDownloader:
    def __init__(self, config: Fetch, archive: HtmlArchive, transport=None, *, clock=utc_now, abort_check=None):
        self.abort_check = abort_check
        self.clock = clock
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

    def cooling_until(self, url):
        host = self.hosts.get(urlsplit(url).hostname)
        if host and host.cooldown and host.cooldown > self.clock():
            return host.cooldown

    def cool(self, url, value="", fallback=60):
        domain = urlsplit(url).hostname
        if domain not in self.hosts:
            self.hosts[domain] = Host(self.config.per_host_concurrency)
        host = self.hosts[domain]
        deadline = _cooldown(value, self.clock(), fallback)
        if deadline is None:
            return None
        host.cooldown = max(host.cooldown or deadline, deadline)
        return utc_stamp(host.cooldown)

    def _check_abort(self):
        if self.abort_check is not None and self.abort_check():
            raise DownloadAborted()

    def _archive(self, raw, coding):
        # The executor may have queued this write before another source failed.
        self._check_abort()
        return self.archive.write_bytes(raw, coding)

    async def _request(self, url: str, insecure: bool, fallback, defer, result):
        loop = asyncio.get_running_loop()
        domain = urlsplit(url).hostname
        if domain not in self.hosts:
            self.hosts[domain] = Host(self.config.per_host_concurrency)
        host = self.hosts[domain]
        async with host.slots:
            async with host.gate:
                while True:
                    self._check_abort()
                    deadline = self.cooling_until(url)
                    if deadline and defer:
                        return None
                    delay = (deadline - self.clock()).total_seconds() if deadline else 0
                    await asyncio.sleep(max(0, host.ready - loop.time(), delay))
                    await self.slots.acquire()
                    if loop.time() >= host.ready and not self.cooling_until(url):
                        break
                    self.slots.release()
                host.ready = loop.time() + self.config.per_host_min_interval_seconds
            try:
                self._check_abort()
                context = httpx.AsyncClient(verify=False, **self.options) if insecure else nullcontext(self.client)
                result.requests_sent += 1
                async with context as client, client.stream("GET", url) as response:
                    code = response.status_code
                    header = response.headers.get("Retry-After", "")
                    if code == 429 or (header and (code in (408, 418) or code >= 500)):
                        response.extensions["retry_at"] = self.cool(url, header, fallback if code == 429 else None)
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

    async def download(self, url: str, *, fallback=60, defer=False, allowed_url=None) -> FetchResult:
        if has_credentials(url):
            raise ValueError("Sensitive URL")
        result = FetchResult()
        current = url
        insecure = used_fallback = False
        redirects = 0
        while result.attempts - redirects < self.config.max_attempts:
            self._check_abort()
            if allowed_url and not allowed_url(current):
                result.fetch_status = TaskStatus.NEEDS_REVIEW
                result.error = "external_host_redirect"
                break
            result.attempts += 1
            try:
                received = await self._request(current, insecure, fallback, defer, result)
                if received is None:
                    result.attempts -= 1
                    result.fetch_status = TaskStatus.RETRY_WAIT
                    result.next_retry_at = utc_stamp(self.hosts[urlsplit(current).hostname].cooldown)
                    return result
                response, raw, coding, error = received
            except (httpx.HTTPError, ssl.SSLError, ConnectionError, TimeoutError, socket.gaierror) as exc:
                result.error = str(exc)
                if not _tls_error(exc):
                    result.fetch_status = TaskStatus.RETRY_WAIT
                if insecure:
                    break
                if _tls_error(exc):
                    if used_fallback or urlsplit(current).scheme != "https":
                        break
                    insecure = used_fallback = True
                continue
            self._check_abort()
            external = False
            if allowed_url and response.next_request:
                destination = response.next_request.url
                external = not allowed_url(str(destination.copy_with(username=None, password=None, query=None, fragment=None)))
            if has_credentials(str(response.url)) or (not external and has_credentials(response.headers.get("location"))):
                result.fetch_status = TaskStatus.WAITING_AUTH
                result.error = "Sensitive URL"
                break
            try:
                data = decompress_http_body(raw, coding)
            except ValueError as exc:
                error = f"{coding} decode error: {exc}"
                data = b""
            decoded = decode_html(data, response.headers.get("Content-Type", ""))
            code = response.status_code
            if external:
                result.fetch_status = TaskStatus.NEEDS_REVIEW
                result.error = "external_host_redirect"
                # The response belongs to the last official URL. Never persist Location.
                secrets = [destination.username, destination.password]
                secrets.extend(value for key, value in destination.params.multi_items()
                               if has_credentials("?" + key + "="))
                bodies = (decoded.text, html.unescape(decoded.text))
                echoed = any(has_credentials(body) or AUTH_DIAGNOSTIC.search(body)
                             or any(value and value in body for value in secrets) for body in bodies)
                if not error and not echoed:
                    path = await asyncio.to_thread(self._archive, raw, coding)
                    result.snapshots.append(Snapshot(path, decoded, code, str(response.url), "redirect", insecure))
                break
            if response.url.host == "data.people.com.cn":
                try:
                    if code == 401:
                        raise AuthRequiredError()
                    await asyncio.to_thread(checked_document, data.decode("utf-8-sig", errors="replace"))
                except AuthRequiredError:
                    result.fetch_status = TaskStatus.WAITING_AUTH
                    result.error = "waiting_auth"
                    break
            path = await asyncio.to_thread(self._archive, raw, coding)
            self._check_abort()
            kind = classify_page(url, str(response.url), code, decoded.text)
            if error and kind in ("article", "js_shell"):
                kind = "transient_error"
            result.snapshots.append(Snapshot(path, decoded, code, str(response.url), kind, insecure, error))
            result.error = error
            insecure = False
            if response.next_request:
                redirects += 1
                if redirects > 10:
                    result.fetch_status = TaskStatus.UNAVAILABLE
                    result.error = "Too many redirects"
                    break
                current = str(response.next_request.url)
                continue
            if kind in ("rate_limited", "transient_error"):
                result.error = error or kind
                result.fetch_status = TaskStatus.RETRY_WAIT
                if kind == "rate_limited" or response.extensions.get("retry_at"):
                    result.next_retry_at = response.extensions.get("retry_at") or self.cool(
                        current, response.headers.get("Retry-After", ""), fallback)
                    break
                continue
            result.fetch_status = {
                "waiting_auth": TaskStatus.WAITING_AUTH,
                "captcha": TaskStatus.WAITING_AUTH,
                "article": TaskStatus.SUCCEEDED, "js_shell": TaskStatus.NEEDS_BROWSER,
                "redirect": TaskStatus.UNAVAILABLE,
                "home_redirect": TaskStatus.UNAVAILABLE, "not_found": TaskStatus.UNAVAILABLE,
                "blocked_or_paywall": TaskStatus.BLOCKED_OR_PAYWALL,
            }[kind]
            break
        return result
