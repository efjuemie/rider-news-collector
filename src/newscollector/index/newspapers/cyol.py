import asyncio
import re
from dataclasses import dataclass, replace
from datetime import date, timedelta
from pathlib import PurePosixPath
from urllib.parse import urlencode, urljoin, urlsplit

import httpx
from lxml import html

from ...archive import HtmlArchive, decompress_http_body
from ...config import load_config
from ...fetch.classifier import verification_wall
from ...fetch.encoding import decode_html
from ...parse.pipeline import parse_html
from ..base import IndexRecordInput, PaginationDrift, compute_page_fingerprint, validate_page_count
from ..planner import Window
from .base import CarrierType, DetailResult, PageResult, ProbeResult, SourceCapabilities

ARTICLE = re.compile(r"/(?:(?:pc|pad)/content/(\d{6})|html/(\d{4}-\d{2}))/(\d{2})/([^/]+)$")
PUBLISHER = re.compile(r"\s+-\s*(中国青年报|青年参考|青年作家报|中青在线)$")
ROWS = ("//tr[contains(concat(' ',normalize-space(@class),' '),' TableBody1 ') or "
        "contains(concat(' ',normalize-space(@class),' '),' TableBody2 ')]")


@dataclass(frozen=True, kw_only=True)
class CyolPage(PageResult):
    raw_total: int
    raw_ids: tuple[str, ...]

    @property
    def page_fingerprint(self):
        # Adjacent pages may legitimately list the same IDs in opposite layouts.
        return compute_page_fingerprint(self.raw_ids)


class CyolAdapter:
    source_id = "cyol_zgqnb"

    def __init__(self, *, config=None, archive=None, transport=None):
        cfg = config or load_config()
        self.settings = cfg.newspapers[self.source_id]
        self.templates = cfg.templates
        self.html_dir = cfg.paths.html_dir
        self.archive = archive
        self.transport = transport

    def capabilities(self):
        return SourceCapabilities(supports_date_filter=True, supports_sort=True,
                                  pagination_type="post", page_size=self.settings["page_size"],
                                  supports_direct_fulltext=True)

    async def _request(self, url, *, form=None, probe=False):
        headers = {
            "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                           "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"),
            "Accept-Language": "zh-CN,zh;q=0.9",
            "Accept-Encoding": "identity",
            "Referer": self.settings["search_url"],
        }
        content = None
        if form is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
            content = urlencode(form, encoding=self.settings["request_encoding"]).encode("ascii")
        async with httpx.AsyncClient(transport=self.transport) as client:
            async with client.stream("POST" if form else "GET", url, headers=headers, content=content) as response:
                if response.is_stream_consumed:
                    raw, coding = response.content, "identity"
                else:
                    raw = b"".join([chunk async for chunk in response.aiter_raw()])
                    coding = response.headers.get("Content-Encoding", "identity")
        if not probe:
            archive = self.archive or HtmlArchive(self.html_dir / "index" if form is not None else self.html_dir)
            await asyncio.to_thread(archive.write_bytes, raw, coding)
        response.raise_for_status()
        decoded = decode_html(decompress_http_body(raw, coding), response.headers.get("Content-Type", ""))
        return decoded, raw, coding, response

    def validate_carrier(self, record: IndexRecordInput) -> CarrierType:
        publisher = (record.publisher_raw or "").strip()
        if (record.carrier == "website" or "青年参考" in publisher or "青年作家报" in publisher
                or ("中青在线" in publisher and "中国青年报" not in publisher)):
            return "website"
        parts = urlsplit(record.original_url or record.detail_url or "")
        host = parts.hostname or ""
        if parts.scheme not in ("http", "https") or not host.endswith(".cyol.com"):
            return "unknown"
        if host == "zqb.cyol.com" and parts.path.startswith(("/pc/content/", "/pad/content/", "/html/")):
            return "newspaper" if not publisher or "中国青年报" in publisher else "unknown"
        return "website"

    def _record(self, row):
        links = row.xpath(".//div[contains(concat(' ',normalize-space(@class),' '),' jsg1 ')]//a[@href]")
        if not links or not links[0].get("href").strip():
            raise ValueError("Missing CYOL result link")
        link = links[0]
        title = re.sub(r"^[\s\u200b]+|[\s\u200b]+$", "", link.text_content())
        publisher = PUBLISHER.search(title)
        if publisher:
            title = title[:publisher.start()].rstrip(" \t\n\r\u200b")
        summary = row.find_class("jsg2")
        parts = urlsplit(urljoin(self.settings["search_url"], link.get("href").strip()))
        path = parts.path
        layout = "other"
        published = None
        provider_id = f"cyol:{parts.hostname}{path}"
        if match := ARTICLE.fullmatch(path):
            month, day = match[1] or match[2], match[3]
            published = date(int(month[:4]), int(month[-2:]), int(day)).isoformat()
            if parts.hostname == "zqb.cyol.com":
                provider_id = f"zgqnb:{month}/{day}/{PurePosixPath(match[4]).stem}"
                layout = path.split("/")[1]
                path = path.replace("/pad/content/", "/pc/content/", 1)
        url = parts._replace(path=path).geturl()
        record = IndexRecordInput(provider_id, title, provider=self.source_id, source_id=self.source_id,
                                  publisher_raw=publisher[1] if publisher else None, date_raw=published,
                                  summary_raw=summary[0].text_content().strip() if summary else None,
                                  original_url=url, detail_url=url)
        return replace(record, carrier=self.validate_carrier(record)), layout

    async def _search(self, keyword, window, state, *, probe=False):
        size = self.settings["page_size"]
        number = state.get("page_no", 1)
        offset = (number - 1) * size
        query = dict(op="adv", paper_name="中国青年报", date_from=window.start_date.isoformat(),
                     date_end=(window.end_exclusive - timedelta(days=1)).isoformat(), sort="date")
        if number < 1 or state.get("offset", offset) != offset:
            raise PaginationDrift("Inconsistent CYOL POST cursor")
        if state and any(state.get(k) != v for k, v in query.items()):
            raise PaginationDrift("Inconsistent CYOL POST cursor")
        form = dict(op=query["op"], isall="1", allContentKey=keyword, paperName=query["paper_name"],
                    dateFrom=query["date_from"], dateEnd=query["date_end"], sort=query["sort"],
                    siteID="", nodeID="0", pageNo=str(number))
        form["pager.offset"] = str(offset)
        decoded, *_ = await self._request(self.settings["search_url"], form=form, probe=probe)
        if not decoded.text.strip():
            raise ValueError("Blank CYOL result")
        root = html.document_fromstring(decoded.text)
        auth_path = r"(?:captcha|validate|verify|verification|login|sign[-_]?in|oauth|/sso|验证|登录)"
        redirect = re.compile(
            r"(?:location\s*(?:\.\s*href\s*=|=|\.\s*(?:assign|replace)\s*\()|window\.open\s*\()"
            r"[^;]*" + auth_path, re.I | re.S)
        if (any(redirect.search(script) for script in root.xpath("//script/text()"))
                or any(meta.get("http-equiv", "").strip().lower() == "refresh"
                       and re.search(auth_path, meta.get("content", ""), re.I) for meta in root.xpath("//meta"))):
            raise ValueError("CYOL authentication redirect")
        for node in root.xpath("//script|//style|//noscript"):
            node.drop_tree()
        rows = root.xpath(ROWS)
        text = root.text_content()
        counts = re.findall(r"约有\s*(\d+)\s*项符合", text)
        ranges = re.findall(r"以下是第\s*(\d+)\s*[-–—~至]\s*(\d+)\s*项", text)
        legacy = re.findall(r"找不到和您的查询(.*?)相符", text, re.S)
        for match in legacy:
            term = match.strip().lstrip(":：").strip().strip("‘’“”'\"").strip()
            if term and term != keyword:
                raise ValueError("CYOL result keyword mismatch")
        if len(counts) > 1 or not (counts or legacy):
            raise ValueError("Missing or conflicting CYOL result count")
        total = int(counts[0]) if counts else 0
        empty = total == 0
        if empty:
            banner = re.search(r"约有\s*0\s*项符合\s*(.*?)\s*的查询结果", text, re.S)
            tokens = banner[1].split() if banner else []
            if counts and {token.lower() for token in tokens} != {keyword.lower()}:
                raise ValueError("CYOL result keyword mismatch")
            lists = root.xpath('//*[@id="result_list"]')
            modern = (len(lists) == 1 and "中青在线全文检索系统" in text and counts == ["0"]
                      and ranges == [("0", "0")] and not lists[0].xpath(".//a[@href]"))
            if modern:
                labels = ["".join(row.text_content().split()) for row in lists[0].xpath(".//tr")]
                modern = (len(labels) == 2 and any("约有0项符合" in label and "以下是第0-0项" in label
                                                   and "没有找到相应的记录" not in label for label in labels)
                          and "没有找到相应的记录" in labels)
            links = any(re.search(r"(?:^|/)(?:(?:pc/content|pad/content|html)/|(?:content_|nw\.)[^/]+\.html?$)",
                                  urlsplit(href.strip()).path, re.I)
                        for href in root.xpath("//a/@href"))
            if (rows or links or not (modern if lists else legacy) or verification_wall(root)
                    or re.search("验证码|安全验证|人机验证|完成验证|captcha", text, re.I)
                    or root.xpath('//*[@id="captcha"]|//input[@type="password"]')):
                raise ValueError("Unconfirmed empty CYOL result")
        count = (total + size - 1) // size
        if (state.get("raw_total", total) != total or state.get("page_count", count) != count
                or number > max(1, count)):
            raise PaginationDrift("CYOL result count changed during resume")
        last = number >= count
        validate_page_count(number, len(rows), total, size, last)
        expected = (offset + 1, offset + len(rows)) if total else (0, 0)
        if any(tuple(map(int, span)) != expected for span in ranges):
            raise PaginationDrift("Unexpected CYOL result range")

        records = {}
        seen = state.get("seen_layouts", {}).copy()
        raw_ids = []
        for row in rows:
            record, layout = self._record(row)
            key = record.provider_id
            raw_ids.append(f"{layout}:{key}")
            if layout in ("pc", "pad"):
                prior = seen.setdefault(key, layout)
                if prior != layout:
                    seen[key] = "both"
            if key not in records or layout == "pc":
                records[key] = record
        if len(set(raw_ids)) != len(raw_ids):
            raise PaginationDrift("Repeated CYOL result in the same layout")
        pairs = sum(layout == "both" for layout in seen.values())
        cursor = None if last else dict(query, keyword=keyword, page_no=number + 1, offset=number * size,
                                        raw_total=total, page_count=count, seen_layouts=seen, had_pad_dedup=bool(pairs))
        hits = total if probe else (total - pairs if last else None)
        return CyolPage(number, list(records.values()), last, hits, size, empty, cursor,
                        raw_total=total, raw_ids=tuple(raw_ids))

    async def probe(self, keyword: str, window: Window) -> ProbeResult:
        page = await self._search(keyword, window, {}, probe=True)
        return ProbeResult(page.reported_hits, page.page_size, len(page.records), page.is_last,
                           page.empty_confirmed, "post").with_plan(window, self.capabilities())

    async def fetch_page(self, keyword: str, window: Window, page_state=None) -> PageResult:
        if page_state is not None and page_state.get("keyword") != keyword:
            raise PaginationDrift("Search keyword drifted during resume")
        return await self._search(keyword, window, page_state or {})

    def _parse(self, html_text, url, index_title, warnings=None):
        parsed = parse_html(html_text, url, index_title, self.templates, warnings)
        for field in ("title", "intro_title", "subtitle"):
            value = getattr(parsed, field)
            if value:
                setattr(parsed, field, value.strip("\u200b\ufeff"))
        return parsed

    def parse_article_html(self, html_text, url, index_title=None):
        parsed = self._parse(html_text, url, index_title)
        parsed.carrier = self.validate_carrier(IndexRecordInput(
            "", index_title or "", original_url=url, publisher_raw=parsed.source_raw))
        return parsed

    async def resolve_detail(self, record: IndexRecordInput) -> DetailResult:
        url = record.original_url or record.detail_url
        if self.validate_carrier(record) != "newspaper":
            raise ValueError("Expected a China Youth Daily article")
        decoded, raw, coding, response = await self._request(url)
        parsed = self._parse(decoded.text, url, record.title_raw, decoded.warnings)
        parsed.carrier = self.validate_carrier(replace(record, publisher_raw=parsed.source_raw or record.publisher_raw))
        return DetailResult(url, url, raw, coding, response.status_code, str(response.url), parsed)
