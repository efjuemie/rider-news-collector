import asyncio
import json
import os
import re
from contextlib import AsyncExitStack
from datetime import date, datetime
from urllib.parse import parse_qs, quote, urlsplit

import httpx
from lxml import etree, html
from playwright.async_api import TimeoutError as PlaywrightTimeout, async_playwright

from ...archive import HtmlArchive
from ...parse.pipeline import parse_html
from ..base import IndexRecordInput, PaginationDrift, compute_page_fingerprint, validate_page_count
from ..importer import valid_url
from ..ringdata_cdp import verify_cdp
from .base import SourceCapabilities
from .web_common import (WebNewsAdapter, WebPage, detect_restriction, extract_iso_date,
                         stable_provider_id, strip_html_tags, verify_web_article)

_SYNDICATED_ID = re.compile(r"^20\d{6}[0-9a-f]{32}_[0-9a-f]{32}_[1-9]\d*$", re.I)


def classify_xinhua_provenance(publisher_raw, original_source):
    for value in (original_source, publisher_raw):
        name = re.sub(r"^来源[:：]", "", re.sub(r"\s+", "", value or ""))
        if name in ("", "-", "未知", "不详", "来源不明", "暂无"):
            continue
        if name in ("新华社", "新华社通稿", "新华社客户端"):
            return "xinhua_agency"
        if name in ("新华网", "新华网原创", "新华网采编"):
            return "xinhua_net"
        return "external_repost"
    return "unknown_source"


def _native_id(value):
    return re.sub(r"^20\d{6}(?=[0-9a-f]{32}$)", "", str(value).strip(), flags=re.I).lower()


def _comparable_id(value):
    # Search may append a second hash that is absent from article URLs and metadata.
    match = re.fullmatch(r"(?:20\d{6})?([0-9a-f]{32})(?:_[0-9a-f]{32})?", str(value).strip(), re.I)
    return match[1].lower() if match else _native_id(value)


def _url_id(url):
    path = urlsplit(url).path
    match = re.search(r"/20\d{6}/([0-9a-f]{32})/c\.html$|/c_(\d+)\.html?$", path, re.I)
    return (match[1] or match[2]).lower() if match else None


def _syndicated_date_matches(record, url, actual):
    pid = str(record.provider_id).strip()
    if not _SYNDICATED_ID.fullmatch(pid):
        return False
    try:
        day = date(int(pid[:4]), int(pid[4:6]), int(pid[6:8]))
    except ValueError:
        return False
    for link in (record.original_url or "", url):
        path = urlsplit(link).path
        # A legacy c_<number>.htm ID can also have exactly 32 digits.
        if not path.lower().endswith("/c.html"):
            return False
        match = re.search(r"/(20\d{6})/", path)
        if not match or match[1] != pid[:8]:
            return False
    return day.isoformat() == extract_iso_date(record.date_raw) == actual


def _header(root, name):
    nodes = root.xpath('//*[contains(concat(" ",normalize-space(@class)," "),$token)]'
                       '[not(ancestor-or-self::p or ancestor-or-self::*[@id="detail" or @id="p-detail"'
                       ' or contains(concat(" ",normalize-space(@class)," ")," main-aticle ")])]',
                       token=f" {name} ")
    return next((node.text_content().strip() for node in nodes if node.text_content().strip()), "")


def _metadata(root, parsed):
    # This tree is separate from the parser's original article text.
    for node in root.xpath('/html/body//*[self::aside or self::nav or self::footer'
                           ' or @hidden or @aria-hidden or @style or @class or @id]'):
        if (node.tag in ("aside", "nav", "footer")
                or re.search(r"side|footer|nav|recommend|related|rank|(?<!p)hot",
                             f'{node.get("class", "")} {node.get("id", "")}', re.I)
                or 'hidden' in node.attrib or node.get("aria-hidden", "").lower() == "true"
                or re.search(r"display\s*:\s*none|visibility\s*:\s*hidden", node.get("style", ""), re.I)
                or re.search(r"hide|hidden|sr-only", node.get("class", ""), re.I)):
            node.drop_tree()
    parsed.title = parsed.title or _header(root, "h-title") or None
    info = _header(root, "h-info")
    source = _header(root, "source")
    if not source and info:
        match = re.search(r"来源\s*[:：]\s*[^|\r\n]+", info)
        source = match[0].strip() if match else ("" if extract_iso_date(info) else info)
    parsed.source_raw = source or root.xpath('string(/html/head/meta[@name="source"]/@content)').strip() or None
    stamp = root.xpath('string(/html/head/meta[@name="publishdate"]/@content)').strip()
    header = _header(root, "header-time") or _header(root, "h-time") or info
    header = re.sub(r"(\d{4})\s+(\d{1,2})/(\d{1,2})", r"\1-\2-\3", header)
    visible_date = extract_iso_date(header)
    parsed.published_at_raw = stamp or visible_date
    if stamp and visible_date and extract_iso_date(stamp) != visible_date:
        parsed.quality_warnings.append("date_mismatch")


def _media_warning(root, url):
    parts = urlsplit(url)
    containers = (root.xpath('//*[@id="detail" or @id="p-detail"]')
                  or root.xpath('//*[contains(concat(" ",normalize-space(@class)," ")," main-aticle ")]')
                  or root.xpath('//article') or root.xpath('//main'))
    body = containers[0] if containers else html.Element("div")
    markers = " ".join(body.xpath(".//@class | .//@id")).lower()
    text = body.text_content()
    if (body.xpath(".//video") or re.search(r"视频简介|本视频|本期节目", text)
            or parts.hostname == "v.news.cn" or re.search(r"/(?:video|shipin)/", parts.path)
            or re.search(r"video[-_]?(player|intro)|vplay|player[-_]?only", markers)):
        return "video_only"
    if (parts.hostname == "photo.news.cn" or re.search(r"/(?:photo|poster)/", parts.path)
            or re.search(r"gallery|(?:photo|pic)[-_]?slider|poster[-_]?(?:only|wrap)?\b", markers)):
        return "image_only"
    caption = r"^(?:图集|图说|图注|图为|图中|照片中|图片说明|[上下左右]图)|新华社记者.*摄|(?:摄|供图)[。）)]?$"
    captions = len(body.xpath(".//figcaption"))
    prose = 0
    for p in body.xpath(".//p[not(ancestor::figcaption or .//figcaption)]"):
        line = p.text_content().strip()
        if p.xpath("ancestor::figure") or re.search(caption, line, re.S):
            captions += 1
        elif len(line) >= 80:
            return None
        elif len(line) >= 20:
            prose += 1
    # Photo descriptions and their credits may occupy alternating paragraphs.
    if captions and captions >= prose:
        return "image_only"
    if prose < 2 and (body.xpath(".//figure") or re.search(caption, text.strip())):
        return "image_only"
    if body.xpath(".//img") and not text.strip():
        return "image_only"


class XinhuaNetAdapter(WebNewsAdapter):
    source_id = "xinhua_net"

    def __init__(self, *, page=None, browser=None, **kwargs):
        super().__init__(**kwargs)
        self.page = page
        self.browser = browser
        self.stack = AsyncExitStack()

    async def aclose(self):
        try:
            await self.stack.aclose()
        finally:
            await super().aclose()

    def capabilities(self):
        options = dict(self.settings["capabilities"])
        for key in ("page_size", "max_pages", "display_cap"):
            if key in self.settings:
                options[key] = self.settings[key]
        return SourceCapabilities(**options)

    def validate_carrier(self, record):
        return "website"

    async def _capture(self, params, probe):
        profile = self.config.paths.chrome_profile_dir
        if (not profile or urlsplit(self.cdp_url).port == 9222
                or any(os.path.normcase(part).casefold() == "chrome-profile" for part in profile.resolve().parts)):
            raise ValueError("Xinhua requires an isolated CDP profile and port")
        await asyncio.to_thread(verify_cdp, self.cdp_url, profile=profile)
        if self.page is None:
            if self.browser is None:
                pw = await self.stack.enter_async_context(async_playwright())
                self.browser = await pw.chromium.connect_over_cdp(self.cdp_url)
            self.page = await self.browser.contexts[0].new_page()
            self.stack.push_async_callback(self.page.close)

        def matches(response):
            if getattr(getattr(response, "request", None), "method", "").upper() != "GET":
                return False
            url = urlsplit(response.url)
            query = parse_qs(url.query)
            return (url._replace(query="", fragment="").geturl() == self.settings["search_url"]
                    and all(query.get(k) == [v] for k, v in params.items()))

        route = f"https://so.news.cn/#search/0/{quote(params['keyword'], safe='')}/{params['curPage']}/0"
        # Hash-only navigation does not trigger a fresh getNews request.
        current_url = getattr(self.page, "url", "") or ""
        if (urlsplit(current_url).hostname or "").lower() == "so.news.cn":
            await self.page.goto("about:blank")
        async with self.page.expect_response(matches) as event:
            await self.page.goto(route, wait_until="domcontentloaded")
        response = await event.value
        body = await response.body()
        if not probe:
            archive = HtmlArchive(self.config.paths.html_dir / "index")
            await asyncio.to_thread(archive.write_bytes, body)
        return httpx.Response(response.status, content=body, headers={
            "Content-Type": response.headers.get("content-type", ""),
            "Retry-After": response.headers.get("retry-after", ""),
        })

    async def fetch_page(self, keyword, window, page_state=None, *, probe=False):
        state = page_state or {}
        number = state.get("page_no", 1)
        raw = state.get("raw_page", number)
        if number < 1 or raw < number or state.get("keyword", keyword) != keyword:
            raise PaginationDrift("Invalid search cursor")
        params = dict(lang="cn", curPage=str(raw), searchFields="0", sortField="0", keyword=keyword)
        if self.cdp_url and self.transport is None:
            if (self.stop_event and self.stop_event.is_set()) or (self.abort_check and self.abort_check()):
                raise asyncio.CancelledError
            try:
                response = await self._capture(params, probe)
            except PlaywrightTimeout:
                return WebPage(number, [], status="needs_review", error_msg="Missing getNews response")
        else:
            response = await self.search_request("GET", params=params, probe=probe)
        try:
            payload = response.json()
        except ValueError:
            payload = None
        # A news headline about a CAPTCHA is not a challenge from the search service.
        evidence = payload if isinstance(payload, dict) else {}
        content = evidence.get("content")
        if isinstance(content, dict):
            evidence = dict(evidence, content={k: v for k, v in content.items() if k != "results"})
        status = response.status_code
        if status == 200 and re.fullmatch(r"401|403|429|5\d\d", str(evidence.get("code"))):
            status = int(evidence["code"])
        restriction = detect_restriction(status, evidence if evidence else response.text,
                                         response.headers.get("content-type", ""))
        if not restriction and re.search(r'(?:HTTP\s*|")(?:403|429)\b|访问限制|限流|稍后重试|rate[-_]limit',
                                         json.dumps(evidence, ensure_ascii=False), re.I):
            restriction = "needs_review"
        if restriction:
            return WebPage(number, [], status=restriction,
                           headers={"Retry-After": response.headers.get("Retry-After", "")})
        try:
            if evidence.get("code") != 200:
                raise ValueError("Search API error")
            return self._page(content, keyword, window, number, raw, state)
        except PaginationDrift:
            raise
        except (ValueError, TypeError, KeyError, AttributeError):
            return WebPage(number, [], status="needs_review", error_msg="Invalid search response")

    def _record(self, item):
        from ...fetch.downloader import canonicalize_url

        url = item["url"].strip()
        title = strip_html_tags(item["title"])
        stamp = item["pubtime"].strip()
        if not valid_url(url) or not title or not re.fullmatch(r"\d{4}-\d\d-\d\d( \d\d:\d\d:\d\d)?", stamp):
            raise PaginationDrift("Malformed search record")
        day = datetime.fromisoformat(stamp).date()
        native = item.get("contentId")
        if native is None or not str(native).strip():
            native = _url_id(url)
        if native is not None:
            native = _native_id(native)
        key = stable_provider_id(self.source_id, canonicalize_url(url), native)
        return day, IndexRecordInput(
            key, title, provider=self.source_id, source_id=self.source_id, carrier="website",
            original_url=url, publisher_raw=strip_html_tags(item.get("sitename")),
            date_raw=day.isoformat(), summary_raw=strip_html_tags(item.get("des")))

    def _page(self, content, keyword, window, number, raw, state):
        total, pages, items = (content[k] for k in ("resultCount", "pageCount", "results"))
        caps = self.capabilities()
        size = caps.page_size
        if not isinstance(items, list) or any(type(n) is not int or n < 0 for n in (total, pages)):
            raise ValueError("Invalid page metadata")
        if (state.get("total", total) != total or state.get("pages", pages) != pages
                or state.get("size", size) != size or content.get("curPage", raw) != raw):
            raise PaginationDrift("Search page or count changed")
        if not total:
            if pages or items or raw != 1:
                raise ValueError("Contradictory empty result")
            return WebPage(number, [], True, total, size, empty_confirmed=True)
        if raw > pages or (pages - 1) * size >= total:
            raise PaginationDrift("Invalid page range")
        accessible = min(total, pages * size, (caps.max_pages or pages) * size, caps.display_cap or total)
        offset = (raw - 1) * size
        capped = accessible < total and offset < accessible <= raw * size
        # A display limit determines the last request, not the API's final batch size.
        if capped and items:
            accessible = min(total, offset + len(items))
        validate_page_count(raw, len(items), accessible, size, False)
        rows = [self._record(item) for item in items]
        ids = tuple(record.provider_id for _, record in rows)
        fingerprint = compute_page_fingerprint(ids)
        seen = state.get("seen_fingerprints", [state["previous"]] if state.get("previous") else [])
        if len(set(ids)) != len(ids) or fingerprint in seen:
            raise PaginationDrift("Duplicate provider ID or repeated search page")
        records = [record for day, record in rows if window.start_date <= day < window.end_exclusive
                   and self.allowed_url(record.original_url)]
        days = [day for day, _ in rows]
        if state.get("last_date"):
            days.insert(0, date.fromisoformat(state["last_date"]))
        earliest = min(state.get("earliest", days[0].isoformat()), min(days).isoformat())
        # After disorder, require two ordered pages including their boundary.
        ordered = all(a >= b for a, b in zip(days, days[1:]))
        streak = state.get("descending_streak", 0) + 1 if ordered else 0
        stable = streak >= 2 or (raw == 1 and ordered)
        crossed = caps.supports_sort and stable and len(days) >= 2 and days[-2] < window.start_date
        if capped and (not crossed or len(items) < size):
            return WebPage(number, records, False, total, size, raw_ids=ids,
                           status="partial_capacity", observed_cap=accessible,
                           error_msg=f"Search capacity reached at page {raw}, earliest={earliest}")
        if crossed or raw == pages:
            return WebPage(number, records, True, total, size, raw_ids=ids)
        skip = not records
        cursor = dict(keyword=keyword, page_no=number if skip else number + 1, raw_page=raw + 1,
                      total=total, pages=pages, size=size, seen_fingerprints=[*seen, fingerprint],
                      descending_streak=streak,
                      last_date=days[-1].isoformat(), earliest=earliest)
        return WebPage(number, records, False, total, size, raw_ids=ids, next_page_state=cursor,
                       status="scan_continue" if skip else "succeeded")

    def parse_article_html(self, html_text, url, index_title=None, *, record=None):
        title = index_title or (record.title_raw if record else None)
        parsed = parse_html(html_text, url, title, templates=self.config.templates, source_id=self.source_id)
        parsed.carrier = "website"
        try:
            root = html.document_fromstring(html_text)
        except (etree.ParserError, ValueError):
            root = html.Element("html")
        _metadata(root, parsed)
        actual = extract_iso_date(parsed.published_at_raw)
        original = (record.original_url or record.detail_url) if record else None
        original_id, final_id = _url_id(original) if original else None, _url_id(url)
        ids = [key for key in (original_id, final_id) if key]
        meta_ids = [_comparable_id(v) for v in root.xpath('/html/head/meta[@name="contentid"]/@content') if v.strip()]
        if record and record.provider_id and not str(record.provider_id).startswith(self.source_id + ":"):
            if not (re.fullmatch(r"[0-9a-f]{32}", original_id or "")
                    and re.fullmatch(r"[0-9a-f]{32}", final_id or "")
                    and _syndicated_date_matches(record, url, actual) and meta_ids
                    and len({original_id, final_id, *meta_ids}) == 1):
                ids.append(_comparable_id(record.provider_id))
        ids.extend(meta_ids)
        if original and final_id is None and urlsplit(original).path != urlsplit(url).path:
            parsed.quality_warnings.append("article_id_mismatch")
        warning = _media_warning(root, url)
        if warning:
            parsed.quality_warnings.append(warning)
        verify_web_article(parsed, source_id=self.source_id, index_title=title,
                           index_date=record.date_raw if record else None, final_url=url,
                           allowed_domains=self.settings["allowed_domains"], article_ids=ids,
                           summary=record.summary_raw if record else None)
        # Xinhua supplies local calendar dates, so even a one-day discrepancy matters.
        if (record and actual and extract_iso_date(record.date_raw) != actual
                and "date_mismatch" not in parsed.quality_warnings):
            parsed.quality_warnings.append("date_mismatch")
        if {"date_mismatch", "article_id_mismatch"}.intersection(parsed.quality_warnings):
            parsed.quality_status = "needs_review"
        return parsed
