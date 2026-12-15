import asyncio
import json
import re
from contextlib import nullcontext
from dataclasses import replace
from datetime import date, timedelta
from html import unescape
from urllib.parse import urlsplit

import httpx

from ...archive import HtmlArchive, decompress_http_body
from ...config import load_config
from ...parse.pipeline import parse_html
from ..base import IndexRecordInput, validate_page_count
from ..planner import Window
from .base import CarrierType, DetailResult, PageResult, ProbeResult, SourceCapabilities

USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


def article_url(provider_id: str) -> str:
    match = re.fullmatch(r"([a-zA-Z0-9_]+)-([0-9]{8})-([0-9]+)-([0-9]+)", provider_id)
    if not match:
        raise ValueError("Invalid paper id")
    paper, day, edition, index = match.groups()
    path = date.fromisoformat(day).strftime("%Y/%m/%d")
    return f"https://www.workercn.cn/papers/{paper}/{path}/{edition}/news-{int(index) + 1}.html"


def _record_url(record: IndexRecordInput) -> str | None:
    if record.original_url or record.detail_url:
        return record.original_url or record.detail_url
    if re.fullmatch(r"grrb-[0-9]{8}-[0-9]+-[0-9]+", record.provider_id):
        return article_url(record.provider_id)
    return None


def _plain(text):
    return unescape(re.sub(r"</?(?:font|em|mark|b)\b[^>]*>", "", text, flags=re.I)) if text else text


class WorkerCNAdapter:
    source_id = "workercn_grrb"

    def __init__(self, client: httpx.AsyncClient | None = None, *, transport=None, config=None, archive=None):
        cfg = config or load_config()
        self.settings = cfg.newspapers[self.source_id]
        self.templates = cfg.templates
        self.client = client
        self.transport = transport
        self.archive = archive
        self.html_dir = cfg.paths.html_dir

    def capabilities(self) -> SourceCapabilities:
        return SourceCapabilities(supports_date_filter=True, supports_sort=True,
                                  page_size=self.settings["page_size"])

    async def _get(self, url, params=None, *, probe=False):
        headers = {"User-Agent": USER_AGENT, "Referer": self.settings["referer"], "Accept-Encoding": "identity"}
        context = nullcontext(self.client) if self.client is not None else httpx.AsyncClient(transport=self.transport)
        async with context as client, client.stream("GET", url, params=params, headers=headers,
                                                     follow_redirects=False) as response:
            if response.is_stream_consumed:  # Pre-buffered MockTransport response.
                raw, coding = response.content, "identity"
            else:
                raw = b"".join([chunk async for chunk in response.aiter_raw()])
                coding = response.headers.get("Content-Encoding", "identity")
            if not probe:
                archive = self.archive or HtmlArchive(self.html_dir / "index" if params is not None else self.html_dir)
                await asyncio.to_thread(archive.write_bytes, raw, coding)
            response.raise_for_status()
            return response, raw, coding

    def validate_carrier(self, record: IndexRecordInput) -> CarrierType:
        if record.carrier == "website":
            return "website"
        parts = urlsplit(_record_url(record) or "")
        host = parts.hostname or ""
        if parts.scheme not in ("http", "https") or not (host == "workercn.cn" or host.endswith(".workercn.cn")):
            return "unknown"
        if parts.path.startswith("/papers/grrb/") and record.paper_name in (None, "grrb"):
            return "newspaper"
        return "website"

    def _record(self, item):
        key = item["id"]
        url = article_url(key)
        record = IndexRecordInput(
            key, _plain(item["title"]), provider=self.source_id, source_id=self.source_id,
            publisher_raw="工人日报" if item.get("paperName") == "grrb" else item.get("paperName"),
            paper_name=item.get("paperName"), date_raw=item.get("paperDate"),
            edition_raw=key.split("-")[2], author_raw=item.get("author"),
            detail_url=url, summary_raw=_plain(item.get("content")),
            intro_title=_plain(item.get("headline")), subtitle=_plain(item.get("subTitle")),
        )
        return replace(record, carrier=self.validate_carrier(record))

    async def probe(self, keyword: str, window: Window) -> ProbeResult:
        page = await self._page(keyword, window, 1, probe=True)
        caps = self.capabilities()
        result = ProbeResult(page.reported_hits, page.page_size, len(page.records), page.is_last,
                             page.empty_confirmed, caps.pagination_type)
        return result.with_plan(window, caps)

    async def fetch_page(self, keyword: str, window: Window, page_state: dict | None = None) -> PageResult:
        return await self._page(keyword, window, (page_state or {}).get("page_no", 1))

    async def _page(self, keyword, window, number, *, probe=False):
        if number < 1:
            raise ValueError("Invalid page number")
        params = dict(siteID=self.settings["site_id"], query=keyword, pageIndex=number - 1,
                      pageSize=self.settings["page_size"], sort="date", startDate=window.start_date.isoformat(),
                      endDate=(window.end_exclusive - timedelta(days=1)).isoformat())
        _, raw, coding = await self._get(self.settings["search_url"], params, probe=probe)
        payload = json.loads(decompress_http_body(raw, coding))
        if not isinstance(payload, dict) or payload.get("status") != 1:
            raise ValueError("Paper search failed")
        data = payload["data"]
        total, size = int(data["total"]), int(data["pageSize"])
        if data["pageIndex"] != number - 1 or size <= 0 or total < 0:
            raise ValueError("Unexpected pagination")
        records = [self._record(item) for item in data["data"]]
        last = number * size >= total
        validate_page_count(number, len(records), total, size, last)
        state = None if last else {"page_no": number + 1, "page_index": number}
        return PageResult(number, records, last, total, size, total == 0 and not records, state)

    def parse_article_html(self, html_text: str, url: str, index_title: str | None = None):
        return parse_html(html_text, url, index_title, self.templates)

    async def resolve_detail(self, record: IndexRecordInput) -> DetailResult:
        detail_url = _record_url(record)
        if not detail_url or self.validate_carrier(record) != "newspaper":
            raise ValueError("Expected a paper detail URL")
        response, raw, coding = await self._get(detail_url)
        url = str(response.url)
        parsed = self.parse_article_html(decompress_http_body(raw, coding).decode("utf-8-sig"), url, record.title_raw)
        return DetailResult(record.detail_url or detail_url, original_url=record.original_url,
                            raw_bytes=raw, content_encoding=coding,
                            status_code=response.status_code, final_url=url, parse_result=parsed)
