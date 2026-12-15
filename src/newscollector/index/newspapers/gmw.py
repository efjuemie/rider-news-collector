import asyncio
import json
import re
from contextlib import AsyncExitStack
from dataclasses import dataclass, replace
from datetime import date
from html import unescape
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
from playwright.async_api import Error as PlaywrightError, async_playwright

from ...archive import HtmlArchive, decompress_http_body
from ...config import load_config
from ...parse.pipeline import parse_html
from ..base import IndexRecordInput, PaginationDrift, validate_page_count
from ..planner import Window
from .base import CarrierType, DetailResult, PageResult, ProbeResult, SourceCapabilities


@dataclass(frozen=True)
class GmwCapabilities(SourceCapabilities):
    source_id: str = "gmw_gmrb"
    default_sort: str = "date_desc"
    direct_fulltext: bool = False


@dataclass(frozen=True)
class GmwProbe(ProbeResult):
    raw_total: int | None = None
    raw_page: int = 1
    page_count: int | None = None


@dataclass(frozen=True)
class GmwPage(PageResult):
    status: str = "succeeded"


def parse_jsonp(raw: str | dict) -> dict:
    if isinstance(raw, str):
        match = re.fullmatch(r"\s*[\w$.]+\s*\((.*)\)\s*;?\s*", raw, re.S)
        raw = json.loads(match[1] if match else raw)
    if not isinstance(raw, dict):
        raise ValueError("Expected search object")
    return raw


def _blocked(data):
    return data.get("isBlock") is True or data.get("token") == "wait"


def _plain(text):
    return unescape(re.sub(r"</?b\b[^>]*>", "", text, flags=re.I)) if text else text


def _provider_id(url):
    parts = urlsplit(url)
    match = re.fullmatch(r"/gmrb/html/(?:content/)?(\d{4}-?\d{2}/\d{2}/[^/]+)\.html?", parts.path)
    if parts.hostname == "epaper.gmw.cn" and match:
        return "gmrb:" + match[1]
    return (parts.hostname or "") + parts.path


class GmwAdapter:
    source_id = "gmw_gmrb"
    max_scan_pages = 30

    def __init__(self, page_fetcher=None, *, config=None, archive=None, transport=None,
                 cdp_url=None, headless=True):
        cfg = config or load_config()
        self.settings = cfg.newspapers[self.source_id]
        self.templates = cfg.templates
        self.html_dir = cfg.paths.html_dir
        self.archive = archive
        self.transport = transport
        self.page_fetcher = page_fetcher
        self.archive_fetcher = config is not None or archive is not None
        self.cdp_url = cdp_url
        self.headless = headless
        self.page = None
        self.stack = None

    def capabilities(self):
        return GmwCapabilities(page_size=self.settings["page_size"], requires_browser=True)

    async def __aenter__(self):
        self.stack = AsyncExitStack()
        return self

    async def __aexit__(self, *exc):
        self.page = None
        stack, self.stack = self.stack, None
        await stack.aclose()

    async def _save(self, raw, coding="identity", *, detail=False):
        archive = self.archive or HtmlArchive(self.html_dir if detail else self.html_dir / "index")
        await asyncio.to_thread(archive.write_bytes, raw, coding)

    async def _open(self):
        pw = await self.stack.enter_async_context(async_playwright())
        if self.cdp_url:
            browser = await pw.chromium.connect_over_cdp(self.cdp_url)
            context = browser.contexts[0]
        else:
            try:
                browser = await pw.chromium.launch(channel="chrome", headless=self.headless)
            except PlaywrightError:
                browser = await pw.chromium.launch(headless=self.headless)
            self.stack.push_async_callback(browser.close)
            context = await browser.new_context()
            self.stack.push_async_callback(context.close)
        self.page = await context.new_page()
        self.stack.push_async_callback(self.page.close)
        self.keyword = None

    async def _browser_search(self, keyword, number, probe):
        if self.page is None:
            await self._open()
        responses = asyncio.Queue()

        def capture(response):
            url = urlsplit(response.url)
            if url.hostname != "zhonghua.gmw.cn":
                return
            if url.path == "/service/getToken.do":
                responses.put_nowait((True, response))
            elif url.path == "/service/search.do":
                params = parse_qs(url.query)
                if params.get("cp") == [str(number)] and params.get("q") == [keyword]:
                    responses.put_nowait((False, response))

        self.page.on("response", capture)
        try:
            if self.keyword == keyword and number > 1:
                await self.page.evaluate("([word, n]) => { searchPage(word, n) }", [keyword, number])
            else:
                params = dict(q=keyword, c=self.settings["category"], adv="true", cp=number,
                              limitTime="-", beginTime="", endTime="", tt="false", fm="false",
                              editor="", sourceName="", siteflag="")
                await self.page.goto(self.settings["search_url"] + "?" + urlencode(params),
                                     wait_until="domcontentloaded")
                self.keyword = keyword
            while True:
                token, response = await responses.get()
                raw = await response.body()
                if not probe:
                    await self._save(raw)
                if not response.ok:
                    raise ValueError("Search HTTP error")
                data = parse_jsonp(raw.decode("utf-8-sig"))
                if not token or _blocked(data):
                    return data
        finally:
            self.page.remove_listener("response", capture)

    async def _search(self, keyword, number, *, probe=False, state=None):
        if self.page_fetcher:
            raw = await self.page_fetcher(keyword, number)
            if not probe and self.archive_fetcher:
                await self._save((raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False)).encode())
            data = parse_jsonp(raw)
        else:
            try:
                async with asyncio.timeout(45):
                    data = await self._browser_search(keyword, number, probe)
            except (PlaywrightError, TimeoutError):
                return None
        if _blocked(data):
            return None
        try:
            page, result = data["page"], data["result"]
            items = result["list"]
            total, size = int(page["totalCount"]), int(page["numPerPage"])
            count = int(page["pageCount"])
            for field in ("total", "count"):
                value = result.get(field)
                if isinstance(value, str):
                    value = int(re.sub(r"[,\s]", "", value))
                if value is not None and value != total:
                    raise ValueError("Conflicting search totals")
            if int(page["currentPage"]) != number or total < 0 or size <= 0 or not isinstance(items, list):
                raise ValueError("Unexpected search pagination")
            expected = (total + size - 1) // size
            if count not in (0, expected) and not (total == 0 and count == 1):
                raise ValueError("Unexpected page count")
            count = count or expected
            if state and state.get("raw_total", total) != total:
                raise PaginationDrift("Search total drifted during pagination")
            if state and state.get("page_count", count) != count:
                raise PaginationDrift("Search page count drifted during pagination")
            if number > max(1, count):
                raise ValueError("Unexpected search pagination")
            validate_page_count(number, len(items), total, size, number >= count)
            return total, size, count, items
        except (KeyError, TypeError) as exc:
            raise ValueError("Malformed search response") from exc

    def validate_carrier(self, record: IndexRecordInput) -> CarrierType:
        if record.carrier == "website":
            return "website"
        parts = urlsplit(record.original_url or record.detail_url or "")
        host = parts.hostname or ""
        if parts.scheme not in ("http", "https") or not host.endswith(".gmw.cn"):
            return "unknown"
        if host != "epaper.gmw.cn" or not parts.path.startswith("/gmrb/"):
            return "website"
        publisher = (record.publisher_raw or "").strip()
        if not publisher or ("光明日报" in publisher and not re.search("中华读书报|文摘报|光明网", publisher)):
            return "newspaper"
        return "unknown"

    def _record(self, item):
        url = item["url"]
        record = IndexRecordInput(
            _provider_id(url), _plain(item["title"]), provider=self.source_id, source_id=self.source_id,
            publisher_raw=item.get("master"), date_raw=item["pubtime"], detail_url=url,
            summary_raw=_plain(item.get("synopsis")),
        )
        return replace(record, carrier=self.validate_carrier(record))

    async def probe(self, keyword: str, window: Window) -> GmwProbe:
        if not self.page_fetcher and self.stack is None:
            async with self:
                return await self.probe(keyword, window)
        result = await self._search(keyword, 1, probe=True)
        if result is None:
            return GmwProbe(None, None, 0, False, False, "page", status="retry_wait")
        total, size, count, items = result
        return GmwProbe(total, size, len(items), count <= 1, total == 0, "page",
                        raw_total=total, page_count=count).with_plan(window, self.capabilities())

    async def fetch_page(self, keyword: str, window: Window, page_state=None) -> GmwPage:
        if not self.page_fetcher and self.stack is None:
            async with self:
                return await self.fetch_page(keyword, window, page_state)
        state = page_state or {}
        number = state.get("page_no", 1)
        raw = state.get("raw_page", number)
        if number < 1 or raw < 1:
            raise ValueError("Invalid page number")
        for _ in range(self.max_scan_pages):
            result = await self._search(keyword, raw, state=state)
            if result is None:
                return GmwPage(number, [], next_page_state=dict(state, raw_page=raw), status="retry_wait")
            total, size, count, items = result
            records = []
            last = raw >= count
            for item in items:
                day = date.fromisoformat(item["pubtime"].partition(" ")[0])
                if day < window.start_date:
                    last = True
                    break
                if day < window.end_exclusive:
                    records.append(self._record(item))
            state = dict(page_no=number, raw_page=raw + 1, raw_total=total, page_count=count)
            if records or last:
                state["page_no"] = number + 1
                empty = not records
                return GmwPage(number, records, last, 0 if empty and number == 1 else None,
                               size, empty, None if last else state)
            raw += 1
        return GmwPage(number, [], next_page_state=state, status="retry_wait")

    def parse_article_html(self, html_text, url, index_title=None):
        return parse_html(html_text, url, index_title, self.templates)

    async def resolve_detail(self, record: IndexRecordInput) -> DetailResult:
        if self.validate_carrier(record) != "newspaper":
            raise ValueError("Expected a paper detail URL")
        url = record.original_url or record.detail_url
        async with httpx.AsyncClient(transport=self.transport) as client:
            async with client.stream("GET", url, headers={"Accept-Encoding": "identity"}) as response:
                if response.is_stream_consumed:
                    raw, coding = response.content, "identity"
                else:
                    raw = b"".join([chunk async for chunk in response.aiter_raw()])
                    coding = response.headers.get("Content-Encoding", "identity")
                await self._save(raw, coding, detail=True)
                response.raise_for_status()
        text = decompress_http_body(raw, coding).decode("utf-8-sig")
        parsed = self.parse_article_html(text, url, record.title_raw)
        return DetailResult(record.detail_url or url, record.original_url, raw, coding,
                            response.status_code, str(response.url), parsed)
