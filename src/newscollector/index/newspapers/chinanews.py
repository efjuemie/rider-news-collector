import asyncio
import hashlib
import json
import posixpath
import re
from dataclasses import replace
from datetime import datetime, timedelta
from html import unescape
from urllib.parse import urljoin, urlsplit

from lxml import etree, html

from ...fetch.encoding import Decoded, decode_html
from ...parse.pipeline import parse_html
from ..base import IndexRecordInput, PaginationDrift, compute_page_fingerprint, validate_page_count
from ..importer import valid_url
from .base import SourceCapabilities
from .web_common import (WebNewsAdapter, WebPage, detect_restriction, extract_iso_date,
                         stable_provider_id, strip_html_tags, verify_web_article)


def classify_chinanews_provenance(publisher_raw, original_source):
    for value in (original_source, publisher_raw):
        name = re.sub(r"^来源[:：]", "", re.sub(r"\s+", "", value or ""))
        if name in ("", "-", "未知", "不详", "来源不明", "暂无"):
            continue
        if name in ("中新社", "中国新闻社"):
            return "cns_agency"
        if name in ("中国新闻网", "中新网"):
            return "chinanews_web"
        return "external_repost"
    return "unknown_source"


def _scalar_str(value, *, optional=False):
    if isinstance(value, str):
        return value
    if isinstance(value, list) and len(value) == 1 and isinstance(value[0], str):
        return value[0]
    if optional and value is None:
        return None
    raise ValueError("Malformed scalar field")


def _native(value):
    return re.sub(r"^(?:\d+-)+(?=\d+$)", "", str(value).strip()) if value is not None else ""


def _url_id(url):
    match = re.search(r"/([0-9]+)(?:_[0-9]+)?\.shtml$", urlsplit(url).path)
    return match[1] if match else ""


def _restriction(code, text):
    # Locate the JSON boundary before decoding escapes inside script strings.
    if match := re.search(r"\bdocArr\s*=\s*(?=\[)", text):
        try:
            _, end = json.JSONDecoder().raw_decode(text, match.end())
        except ValueError:
            pass  # Keep malformed responses available for restriction detection.
        else:
            text = text[:match.end()] + text[end:]
    # Decode escapes without applying a byte codec to Chinese text.
    decoded = re.sub(r"\\+(?:u([\da-fA-F]{4})|x([\da-fA-F]{2}))",
                     lambda m: chr(int(m[1] or m[2], 16)), unescape(text))
    # Preserve script contents even when the visible part of the page is empty.
    strings = re.findall(r"""["']([^"'\r\n]+)["']""", decoded)
    signals = "\n".join(["response " + text, decoded, strip_html_tags(decoded), *map(unescape, strings)])
    if status := detect_restriction(code, signals):
        return status
    if re.search(r"waf\s*防护", signals, re.I):
        return "waiting_auth"
    if "限流" in signals:
        return "retry_wait"


def _payload(text):
    root = html.document_fromstring(text)
    script = "\n".join(root.xpath("//script/text()"))
    data = {}
    decoder = json.JSONDecoder()
    assignment = r"(?:^|[;,])\s*(?:(?:var|let|const)\s+)?(pageNum|totalNum|pageSize|docArr|q)\s*=\s*(?!=)"
    for match in re.finditer(assignment, script, re.M):
        key = match[1]
        value, end = decoder.raw_decode(script, match.end())
        if key in data or not re.match(r"[ \t]*(?:[,;]|\r?\n|$)", script[end:]):
            raise ValueError("Ambiguous search variable")
        data[key] = value
    _remove_hidden(root)
    for node in root.xpath("//head"):
        node.drop_tree()
    visible = root.text_content().strip()
    if re.fullmatch(r"(?:正在)?加载中[.…]*|loading[.…]*", visible, re.I):
        raise ValueError("Search still loading")
    return data, "没有找到相关内容" in visible, "没有找到相关内容" in script


def _remove_hidden(root):
    for node in root.xpath("//*[not(self::html)]"):
        if (node.tag in ("script", "style", "noscript", "template")
                or "hidden" in node.attrib or node.get("aria-hidden", "").lower() == "true"
                or re.search(r"display\s*:\s*none|visibility\s*:\s*hidden", node.get("style", ""), re.I)
                or re.search(r"hide|hidden|sr-only", node.get("class", ""), re.I)):
            node.drop_tree()


def _article(text):
    try:
        root = html.document_fromstring(text)
    except (etree.ParserError, ValueError):
        return html.document_fromstring("<body></body>")
    _remove_hidden(root)
    for node in root.xpath("//body//*[self::aside or self::footer or @class or @id]"):
        marker = f"{node.get('class', '')} {node.get('id', '')}"
        if node.tag in ("aside", "footer") or re.search(
                r"(?:^|[\s_-])(?:news_source|sidebar|side|footer|recommend|related|news_list|xgxw|"
                r"rank|hot|aside|right)(?:$|[\s_-])", marker, re.I):
            node.drop_tree()
    return root


PAGER = '//*[@id="function_code_page" or contains(concat(" ",normalize-space(@class)," ")," page_nav ")]'
MAX_ARTICLE_PAGES = 20  # Local safety bound, independent of search capacity.


def _clean(root):
    for node in root.xpath('//nav | //*[@class or @id]'):
        marker = f"{node.get('class', '')} {node.get('id', '')}"
        if (node.tag == "nav" or node.get("id") == "function_code_page"
                or re.search(r"(?:^|[\s_-])nav(?:$|[\s_-])", marker, re.I)):
            node.drop_tree()
    bodies = root.find_class("left_zw")
    for body in bodies:
        for node in body.xpath(".//p"):
            if re.match(r"^\s*(?:相关阅读|延伸阅读)\s*[:：]", node.text_content()):
                node.drop_tree()
    return bodies


def merge_chinanews_pages(html_pages, *, article_id=None):
    """Combine ordered, URL-verified pages, keeping only the first article header."""
    first = None
    seen = set()
    ids = {article_id} if article_id else set()
    dates, titles = set(), set()
    for text in html_pages:
        root = _article(text)
        bodies = _clean(root)
        ids.update(_native(v) for v in root.xpath('/html/head/meta[@name="contentid"]/@content') if v.strip())
        page_dates, _ = _metadata(root)
        dates.update(page_dates)
        heading = root.xpath("string((//h1)[1])").strip() or root.xpath("string(/html/head/title)").strip()
        if heading:
            titles.add(re.sub(r"\s+", "", heading))
        if len(ids) > 1:
            raise ValueError("article_id_mismatch")
        if len(dates) > 1:
            raise ValueError("date_mismatch")
        if len(titles) > 1:
            raise ValueError("title_mismatch")
        if len(bodies) != 1 or not bodies[0].text_content().strip():
            raise ValueError("Missing or ambiguous article body")
        content = bodies[0].text_content().strip()
        if content in seen:
            raise ValueError("Repeated article page")
        seen.add(content)
        if first is None:
            first, body = root, bodies[0]
        else:
            bodies[0].tail = None
            bodies[0].classes.discard("left_zw")
            body.append(bodies[0])
    if first is None:
        raise ValueError("Missing article pages")
    for node in first.xpath("//meta[@charset or @http-equiv]"):
        node.drop_tree()
    return html.tostring(first, encoding="unicode")


def _metadata(root):
    header = []
    for name in ("content_left_time", "left-t", "left-time"):
        for node in root.find_class(name):
            if node.xpath('ancestor-or-self::p | ancestor-or-self::*[contains(concat(" ",normalize-space(@class)," ")," left_zw ")]'):
                continue
            header.append("".join(node.xpath(".//text()[not(ancestor::p)]")).strip())
    dates = [day for line in header for value in re.findall(r"\d{4}[-年/.]\d{1,2}[-月/.]\d{1,2}", line)
             if (day := extract_iso_date(value))]

    def clean_source(value):
        return re.split(r"参与互动|大字体|小字体|分享到|打印本页|字号[:：]", value)[0].strip()

    source = None
    for line in header:
        if match := re.search(r"来源\s*[:：]\s*(.+)", line, re.S):
            source = clean_source(match[1])
            if source:
                break
    for meta in root.xpath("/html/head/meta[@content]"):
        name = meta.get("name", "").lower()
        value = meta.get("content")
        if (name in ("publishdate", "pubdate", "pubtime", "article:published_time")
                or meta.get("property", "").lower() == "article:published_time"):
            if day := extract_iso_date(value):
                dates.append(day)
        if name == "source" and not source:
            source = clean_source(value)
    return dates, source or None


def _media(root, url, bodies):
    path = urlsplit(url).path.lower()
    if re.search(r"/(?:shipin|zb|live)/", path):
        return "video_only"
    if "/tp/" in path:
        return "image_only"
    body = bodies[0] if bodies else root
    markers = " ".join(body.xpath("@class | @id | .//@class | .//@id")).lower()
    frames = " ".join(body.xpath(".//iframe/@src | .//iframe/@class | .//iframe/@id")).lower()
    if (body.xpath(".//video") or re.search(r"video[-_]?(player|intro)|vplay|player[-_]?only", markers)
            or re.search(r"video|player", frames)
            or re.search(r"视频介绍\s*[:：]|视频简介|本视频|本期节目", body.text_content())):
        return "video_only"
    caption = r"^(图集|图说|图注|图为|图中|照片中|图片说明|[上下左右]图)|中新社记者.*摄|(?:摄|供图)[。）)]?$"
    captions = bool(body.xpath(".//figure|.//figcaption|.//img")
                    or re.search(r"gallery|caption|(?:photo|pic)[-_]?slider", markers)
                    or re.search(caption, body.text_content().strip()))
    prose = 0
    credits = paragraphs = 0
    for p in body.xpath(".//p"):
        line = p.text_content().strip()
        attributes = " ".join(p.xpath("ancestor-or-self::*/@class | ancestor-or-self::*/@id")).lower()
        if (p.xpath("ancestor-or-self::figure|ancestor-or-self::figcaption")
                or re.search(r"caption|gallery", attributes)
                or re.search(caption, line)):
            captions = True
            credits += bool(re.search(r"(?:摄|供图)[。）)]?$", line))
        else:
            if len(line) >= 80:
                return None
            paragraphs += bool(line)
            prose += len(line)
    if captions and (prose < 80 or credits >= paragraphs):
        return "image_only"


class ChinaNewsAdapter(WebNewsAdapter):
    source_id = "chinanews"

    def capabilities(self):
        options = dict(self.settings["capabilities"])
        for key in ("max_pages", "display_cap"):
            if key in self.settings:
                options[key] = self.settings[key]
        return SourceCapabilities(page_size=self.settings["page_size"], **options)

    def validate_carrier(self, record):
        return "website"

    def _record(self, item, window, *, number=1, pos=1, isolated=None):
        from ...fetch.downloader import canonicalize_url

        def isolate(reason, host=None):
            if isolated is not None:
                isolated.append(dict(page_no=number, position=pos, reason=reason, host=host))
            fields = (item.get("unique_id"), item.get("url"), item.get("title"), item.get("pubtime"))
            digest = hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()[:16]
            return f"isolated:{reason}:{pos}:{digest}", None

        try:
            if item.get("title") is None:
                return isolate("missing_title")
            if item.get("url") is None:
                return isolate("missing_url")
            url = _scalar_str(item["url"]).strip()
            if url.startswith("//"):
                url = "https:" + url
            elif url.startswith("/"):
                url = "https://www.chinanews.com.cn" + url
            title = strip_html_tags(_scalar_str(item["title"]))
            day = datetime.fromisoformat(_scalar_str(item["pubtime"])).date()
            unique_id = item.get("unique_id")
            if isinstance(unique_id, list):
                if len(unique_id) != 1 or type(unique_id[0]) not in (str, int):
                    raise ValueError("Malformed unique_id")
                unique_id = unique_id[0]
            elif unique_id is not None and type(unique_id) not in (str, int):
                raise ValueError("Malformed unique_id")
            native = _native(unique_id)
            if not valid_url(url) or not title:
                raise ValueError
            summary = strip_html_tags(_scalar_str(item.get("content_without_tag"), optional=True))
            parts = urlsplit(url)
            if ".." in parts.path.split("/"):
                raise ValueError
            ident = _url_id(url)
            if not self.allowed_url(url):
                return isolate("external_host", parts.hostname)
            # Gallery URLs carry a photo ID separate from the CMS news ID.
            gallery = posixpath.normpath(parts.path).lower().startswith("/tp/")
            if not gallery and ident and native.isdigit() and native != ident:
                raise ValueError
            provider_id = (native or ident) if gallery else (ident or native)
            key = stable_provider_id(self.source_id, canonicalize_url(url), provider_id)
        except (ValueError, TypeError, AttributeError, KeyError) as exc:
            raise PaginationDrift("Malformed China News record") from exc
        if not window.start_date <= day < window.end_exclusive:
            return key, None
        return key, IndexRecordInput(key, title, provider=self.source_id, source_id=self.source_id,
                                     date_raw=day.isoformat(), summary_raw=summary, original_url=url, carrier="website")

    async def fetch_page(self, keyword, window, page_state=None, *, probe=False):
        state = page_state or {}
        number = state.get("page_no", 1)
        if type(number) is not int or number < 1 or state.get("keyword", keyword) != keyword:
            raise PaginationDrift("Invalid search cursor")
        response = await self.search_request("POST", probe=probe, headers={
            "Origin": "https://sou.chinanews.com.cn", "Referer": "https://sou.chinanews.com.cn/search.do",
        }, data={
            "q": keyword, "searchField": "all", "sortType": "time", "dateType": "custom",
            "startDate": window.start_date.isoformat(), "endDate": (window.end_exclusive - timedelta(days=1)).isoformat(),
            "channel": "all", "editor": "", "shouQiFlag": "show", "pageNum": str(number),
        })
        text = decode_html(response.content, response.headers.get("content-type", "")).text
        if status := _restriction(response.status_code, text):
            return WebPage(number, [], status=status, headers={"Retry-After": response.headers.get("Retry-After", "")})
        try:
            data, visible_empty, script_empty = _payload(text)
            return self._page(data, visible_empty, script_empty, keyword, window, number, state)
        except PaginationDrift:
            raise
        except (ValueError, KeyError, etree.ParserError):
            return WebPage(number, [], status="needs_review", error_msg="Invalid China News search response")

    def _page(self, data, visible_empty, script_empty, keyword, window, number, state):
        current, total, size, items = (data[k] for k in ("pageNum", "totalNum", "pageSize", "docArr"))
        if (not isinstance(items, list) or any(type(n) is not int or n < 0 for n in (current, total, size))
                or size != self.settings["page_size"]):
            raise ValueError("Invalid page metadata")
        if current != number or state.get("total", total) != total or state.get("size", size) != size:
            raise PaginationDrift("Search page or count changed")
        if not total:
            query = data.get("q")
            confirmed = (visible_empty and (query is None or query == keyword)) or (script_empty and query == keyword)
            if items or not confirmed or number != 1:
                raise ValueError("Unconfirmed empty result")
            return WebPage(number, [], True, total, size, empty_confirmed=True)
        if visible_empty:
            raise PaginationDrift("Contradictory empty marker")
        caps = self.capabilities()
        limit = min(total, caps.display_cap or total, caps.max_pages * size if caps.max_pages else total)
        cap = limit if limit < total else None
        offset = (number - 1) * size
        if offset >= limit:
            raise PaginationDrift("Page beyond accessible results")
        # A display limit can return either a truncated page or the full boundary page.
        count_total = limit if len(items) == limit - offset else total
        validate_page_count(number, len(items), count_total, size, False)
        raw, records, isolated = [], [], []
        for pos, item in enumerate(items, 1):
            key, record = self._record(item, window, number=number, pos=pos, isolated=isolated)
            if key in raw:
                raise PaginationDrift("Duplicate provider ID within page")
            raw.append(key)
            if record:
                records.append(record)
        fingerprint = compute_page_fingerprint(raw)
        seen = state.get("seen_fingerprints", [])
        if fingerprint in seen or fingerprint == state.get("previous"):
            raise PaginationDrift("Repeated search page")
        cursor = None
        if offset + len(items) < limit:
            cursor = dict(keyword=keyword, page_no=number + 1, total=total, size=size,
                          previous=fingerprint, seen_fingerprints=[*seen, fingerprint])
        return WebPage(number, records, cursor is None and not cap, total, size, next_page_state=cursor,
                       raw_ids=tuple(raw), observed_cap=cap, isolated_records=tuple(isolated))

    def _links(self, text, url):
        if not self.allowed_url(url) or not _url_id(url):
            return {}
        base = urlsplit(url)
        stem = re.sub(r"(?:_\d+)?\.shtml$", "", base.path)
        links = {}
        for href in _article(text).xpath(PAGER + "//a/@href"):
            link = urljoin(url, href)
            if not self.allowed_url(link):
                continue
            parts = urlsplit(link)
            match = re.fullmatch(re.escape(stem) + r"_(\d{1,6})\.shtml", parts.path)
            if match and parts.hostname == base.hostname and parts.port == base.port and int(match[1]) > 1:
                links[int(match[1])] = parts._replace(fragment="").geturl()
        return links

    async def complete_article(self, fetched, downloader, archive):
        first = fetched.latest
        url = first.final_url
        links = self._links(first.decoded.text, url)
        if not links:
            return
        pages = [first]
        first.page_class = "article_part"
        while links:
            number = len(pages) + 1
            if number > MAX_ARTICLE_PAGES or number not in links:
                fetched.fetch_status, fetched.error = "needs_review", "incomplete_article_pages"
                return
            link = links.pop(number)
            expected = urlsplit(link)

            def allowed(candidate):
                parts = urlsplit(candidate)
                return (self.allowed_url(candidate) and parts.hostname == expected.hostname
                        and parts.port == expected.port and parts.path == expected.path)

            result = await downloader.download(link, allowed_url=allowed, defer=True)
            fetched.snapshots.extend(result.snapshots)
            fetched.attempts += result.attempts
            fetched.requests_sent += result.requests_sent
            if result.fetch_status != "succeeded":
                fetched.fetch_status, fetched.error = result.fetch_status, result.error
                fetched.next_retry_at = result.next_retry_at
                return
            page = result.latest
            page.page_class = "article_part"
            if not allowed(page.final_url) or _url_id(page.final_url) != _url_id(url):
                fetched.fetch_status, fetched.error = "needs_review", "article_id_mismatch"
                return
            pages.append(page)
            links.update({n: u for n, u in self._links(page.decoded.text, page.final_url).items() if n > number})
        try:
            merged = merge_chinanews_pages((p.decoded.text for p in pages), article_id=_url_id(url))
        except ValueError as exc:
            reason = str(exc)
            fetched.fetch_status = "needs_review"
            if reason not in ("article_id_mismatch", "date_mismatch", "title_mismatch"):
                reason = "invalid_article_pages"
            fetched.error = reason
            return
        path = await asyncio.to_thread(archive.write_bytes, merged.encode("utf8"))
        decoded = Decoded(merged, "utf-8", [w for p in pages for w in p.decoded.warnings], "utf-8")
        fetched.snapshots.append(replace(first, raw_path=path, decoded=decoded, page_class="article",
                                         tls_insecure_fallback=any(p.tls_insecure_fallback for p in pages)))

    def parse_article_html(self, html_text, url, index_title=None, *, record=None):
        title = index_title or (record.title_raw if record else None)
        root = _article(html_text)
        bodies = _clean(root)
        parsed = parse_html(html.tostring(root, encoding="unicode"), url, title,
                            templates=self.config.templates, source_id=self.source_id)
        parsed.carrier = "website"
        dates, parsed.source_raw = _metadata(root)
        stamp = parsed.published_at_raw = dates[0] if dates else None
        original = (record.original_url or record.detail_url) if record else None
        final_id = _url_id(url)
        ids = [final_id, _url_id(original) if original else ""]
        if record and _native(record.provider_id).isdigit():
            ids.append(_native(record.provider_id))
        ids.extend(_native(v) for v in root.xpath('/html/head/meta[@name="contentid"]/@content'))
        if original and ((not final_id and urlsplit(original).path != urlsplit(url).path)
                         or (re.search(r"/\d+\.shtml$", urlsplit(original).path)
                             and re.search(r"/\d+_\d+\.shtml$", urlsplit(url).path))):
            parsed.quality_warnings.append("article_id_mismatch")
        if len(bodies) != 1 or parsed.parser_name != "template":
            parsed.quality_warnings.append("invalid_article_body")
        if warning := _media(root, url, bodies):
            parsed.quality_warnings.append(warning)
        verify_web_article(parsed, source_id=self.source_id, index_title=title,
                           index_date=record.date_raw if record else None, final_url=url,
                           allowed_domains=self.settings["allowed_domains"], article_ids=list(filter(None, ids)),
                           summary=record.summary_raw if record else None)
        if len(set(dates)) > 1 or (stamp and record and stamp != extract_iso_date(record.date_raw)):
            if "date_mismatch" not in parsed.quality_warnings:
                parsed.quality_warnings.append("date_mismatch")
        if {"invalid_article_body", "date_mismatch", "article_id_mismatch"}.intersection(parsed.quality_warnings):
            parsed.quality_status = "needs_review"
        return parsed
