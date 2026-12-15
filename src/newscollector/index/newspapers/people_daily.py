import asyncio
import hashlib
import json
import re
from dataclasses import dataclass, replace
from datetime import date, timedelta
from urllib.parse import urljoin, urlsplit

import httpx
from lxml import html
from playwright.async_api import async_playwright

from ...archive import HtmlArchive, decompress_http_body
from ...config import load_config
from ...parse.pipeline import parse_html
from ..base import IndexRecordInput, PaginationDrift, validate_page_count
from ..planner import Window
from ..ringdata_cdp import AuthRequiredError
from .base import CarrierType, DetailResult, PageResult, ProbeResult, SourceCapabilities

ORIGIN = "https://data.people.com.cn"
CANONICAL = re.compile(r"""href\s*=\s*["']/rmrb/(\d{8}/\d+/[\w-]+)_page["']""")
LIST_INFO = re.compile(r"(\d{4})年(\d+)月(\d+)日\s*第\s*(\d+)\s*版")
AUTH_SCRIPT = re.compile(
    r"\bnoaccess\s*\(|\blocation\.(?:replace|assign)\s*\([^)]*/member/login"
    r"|\blocation(?:\.href)?\s*=\s*[^;\n]*/member/login"
)


@dataclass(frozen=True)
class PeopleDailyCapabilities(SourceCapabilities):
    source_id: str = "people_daily"
    default_sort: str = "date_desc"
    direct_fulltext: bool = True


def build_qs(keyword: str, window: Window) -> dict:
    def clause(field, value, relation, highlight=False):
        return dict(fld=field, cdr=relation, hlt=highlight, vlr="AND", qtp="DEF", val=value)

    end = window.end_exclusive - timedelta(days=1)
    fields = ("title", "subTitle", "introTitle", "authors", "contentText")
    return {
        "cds": [
            clause("dataTime.start", window.start_date.isoformat(), "AND"),
            clause("dataTime.end", end.isoformat(), "AND"),
            {"cdr": "AND", "cds": [
                clause(field, keyword, "OR", field in ("title", "authors", "contentText"))
                for field in fields
            ]},
        ],
        "obs": [{"fld": "dataTime", "drt": "DESC"}],
    }


def _check_auth(root):
    if root.xpath('//title[contains(.,"未登录")] | //body[contains(@onload,"noaccess")] | '
                  '//form[contains(@action,"login") or @id="loginForm" or .//input[@type="password"]]'):
        raise AuthRequiredError()
    for script in root.xpath("//script/text()"):
        if AUTH_SCRIPT.search(script):
            raise AuthRequiredError()


def _clean(root):
    for node in root.xpath('//script|//style|//noscript|//nav|//*[@role="navigation"]'):
        node.drop_tree()
    for node in root.xpath('//font|//em|//b|//span[contains(concat(" ",normalize-space(@class)," ")," highlight ")]'):
        node.drop_tag()


def _publisher(item, url):
    # Mentions in the headline or snippet are not publisher evidence.
    metadata = "".join(item.xpath(
        './/text()[not(ancestor::h3 or ancestor::p or ancestor::*['
        'contains(concat(" ",normalize-space(@class)," ")," summary ") or '
        'contains(concat(" ",normalize-space(@class)," ")," abstract ") or '
        'contains(concat(" ",normalize-space(@class)," ")," open_detail_link ")])]'
    ))
    contrary = re.search(r"人民日报\s*海外版|海外版|人民网", metadata)
    if contrary:
        return contrary[0]
    labels = item.find_class("publisher") or item.find_class("source")
    if labels and labels[0].text_content().strip():
        return labels[0].text_content().strip()
    if "人民日报" in metadata or urlsplit(url).path.startswith("/rmrb/"):
        return "人民日报"
    return None


class PeopleDailyAdapter:
    source_id = "people_daily"

    def __init__(self, *, config=None, archive=None, transport=None, cdp_url=None):
        cfg = config or load_config()
        self.settings = cfg.newspapers[self.source_id]
        self.templates = cfg.templates
        self.html_dir = cfg.paths.html_dir
        self.archive = archive
        self.transport = transport
        self.cdp_url = cdp_url
        self.cookies = httpx.Cookies()

    def capabilities(self):
        return PeopleDailyCapabilities(supports_date_filter=True, supports_sort=True,
                                       page_size=self.settings["page_size"], supports_direct_fulltext=True)

    async def _sync_cookies(self):
        async with async_playwright() as pw:
            browser = await pw.chromium.connect_over_cdp(self.cdp_url)
            for cookie in await browser.contexts[0].cookies([self.settings["search_url"], ORIGIN + "/rmrb/pd.html"]):
                self.cookies.set(cookie["name"], cookie["value"], domain="data.people.com.cn", path=cookie["path"])

    async def _get(self, url, *, params=None, probe=False):
        if self.cdp_url:
            await self._sync_cookies()
        headers = {
            "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                           "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"),
            "Accept-Language": "zh-CN,zh;q=0.9",
            "Accept-Encoding": "identity",
            "Referer": self.settings["search_url"],
        }
        async with httpx.AsyncClient(transport=self.transport, cookies=self.cookies) as client:
            async with client.stream("GET", url, params=params, headers=headers) as response:
                if response.is_stream_consumed:
                    raw, coding = response.content, "identity"
                else:
                    raw = b"".join([chunk async for chunk in response.aiter_raw()])
                    coding = response.headers.get("Content-Encoding", "identity")
        if not probe:
            archive = self.archive or HtmlArchive(self.html_dir / "index" if params is not None else self.html_dir)
            await asyncio.to_thread(archive.write_bytes, raw, coding)
        if response.status_code == 401 or "/member/login" in response.headers.get("location", ""):
            raise AuthRequiredError()
        if response.status_code == 403:
            text = decompress_http_body(raw, coding).decode("utf-8-sig", errors="replace")
            if text.strip():
                _check_auth(html.document_fromstring(text))
        response.raise_for_status()
        self.cookies.update(response.cookies)
        text = decompress_http_body(raw, coding).decode("utf-8-sig")
        root = html.document_fromstring(text)
        _check_auth(root)
        return root, raw, coding, response

    def validate_carrier(self, record: IndexRecordInput) -> CarrierType:
        publisher = (record.publisher_raw or "").strip()
        if record.carrier == "website" or "海外版" in publisher or "人民网" in publisher:
            return "website"
        parts = urlsplit(record.original_url or record.detail_url or "")
        host = parts.hostname or ""
        if parts.scheme not in ("http", "https") or not host.endswith(".people.com.cn"):
            return "unknown"
        if "rmrbhwb" in parts.path or host not in ("data.people.com.cn", "paper.people.com.cn"):
            return "website"
        if parts.path.startswith("/rmrb/") and publisher in ("", "人民日报"):
            return "newspaper"
        return "unknown"

    def _record(self, item):
        links = item.find_class("open_detail_link")
        info = item.find_class("listinfo")
        match = LIST_INFO.search(info[0].text_content()) if info else None
        if not links or not links[0].get("href") or not match:
            raise ValueError("Incomplete People Daily search item")
        year, month, day, number = map(int, match.groups())
        published = date(year, month, day).isoformat()
        edition = f"{number:02d}版"
        title = links[0].text_content().strip()
        canonical = CANONICAL.search(" ".join(c.text or "" for c in item.xpath(".//h3//comment()")))
        if canonical:
            provider_id = "rmrb:" + canonical[1]
        else:
            key = f"{published}|{edition}|{title}"
            provider_id = "rmrb:hash:" + hashlib.sha256(key.encode()).hexdigest()[:16]
        summary = item.find_class("summary") or item.find_class("abstract") or item.xpath(".//p")
        url = urljoin(ORIGIN, links[0].get("href"))
        record = IndexRecordInput(
            provider_id, title, provider=self.source_id, source_id=self.source_id,
            publisher_raw=_publisher(item, url), date_raw=published, edition_raw=edition,
            detail_url=url,
            summary_raw=summary[0].text_content().strip() if summary else None,
        )
        return replace(record, carrier=self.validate_carrier(record))

    async def _search(self, keyword, window, state, *, probe=False):
        number = state.get("page_no", 1)
        if number < 1:
            raise ValueError("Invalid page number")
        qs = json.dumps(build_qs(keyword, window), ensure_ascii=False, separators=(",", ":"))
        params = dict(type=1, qs=qs, tr="A", pageNo=number, pageSize=self.settings["page_size"])
        root, *_ = await self._get(self.settings["search_url"], params=params, probe=probe)
        scripts = "\n".join(root.xpath("//script/text()"))

        def value(name):
            match = re.search(rf"\b{name}\s*=\s*(\d+)", scripts)
            if not match:
                raise ValueError(f"Missing search field {name}")
            return int(match[1])

        total, size = value("totalRecords"), value("pageSize")
        if size <= 0 or value("pageNo") != number:
            raise PaginationDrift("Unexpected search pagination")
        count = (total + size - 1) // size
        cursor = dict(raw_total=total, page_count=count, page_size=size)
        if number > max(1, count) or any(state.get(k, v) != v for k, v in cursor.items()):
            raise PaginationDrift("Search pagination changed during resume")
        _clean(root)
        items = root.find_class("sreach_li")
        last = number >= count
        validate_page_count(number, len(items), total, size, last)
        return PageResult(number, [self._record(item) for item in items], last, total, size,
                          total == 0, None if last else dict(cursor, page_no=number + 1))

    async def probe(self, keyword: str, window: Window) -> ProbeResult:
        try:
            page = await self._search(keyword, window, {}, probe=True)
        except AuthRequiredError as exc:
            return ProbeResult(None, None, 0, False, False, "page", status=exc.status)
        return ProbeResult(page.reported_hits, page.page_size, len(page.records), page.is_last,
                           page.empty_confirmed, "page").with_plan(window, self.capabilities())

    async def fetch_page(self, keyword: str, window: Window, page_state=None) -> PageResult:
        return await self._search(keyword, window, page_state or {})

    def _parse(self, root, record):
        _clean(root)
        parsed = parse_html(html.tostring(root, encoding="unicode"), record.detail_url,
                            record.title_raw, self.templates)
        # Some bylines have no date span separating the source from the year.
        for info in root.find_class("div_detail"):
            labels = info.find_class("sha_left")
            if labels and (match := re.match(r"\s*【\s*(.+?)\s*\d{4}年", labels[0].text_content(), re.S)):
                parsed.source_raw = match[1]
                break
        publisher = parsed.source_raw or record.publisher_raw
        parsed.carrier = self.validate_carrier(replace(record, publisher_raw=publisher))
        published = parsed.published_at_raw or ""
        if re.fullmatch(r"\d{4}-\d{1,2}-\d{1,2}", published):
            parsed.published_at_raw = date(*map(int, published.split("-"))).isoformat()
        if parsed.edition and parsed.edition.isdecimal():
            parsed.edition = f"{int(parsed.edition):02d}版"
        return parsed

    def parse_article_html(self, html_text, url, index_title=None):
        root = html.document_fromstring(html_text)
        _check_auth(root)
        return self._parse(root, IndexRecordInput("", index_title or "", detail_url=url))

    async def resolve_detail(self, record: IndexRecordInput) -> DetailResult:
        url = record.detail_url
        parts = urlsplit(url or "")
        if (parts.hostname != "data.people.com.cn" or parts.path != "/rmrb/pd.html"
                or parts.scheme != "https" or self.validate_carrier(record) != "newspaper"):
            raise ValueError("Expected a People Daily database detail")
        root, raw, coding, response = await self._get(url)
        parsed = self._parse(root, record)
        return DetailResult(url, None, raw, coding, response.status_code, str(response.url), parsed)
