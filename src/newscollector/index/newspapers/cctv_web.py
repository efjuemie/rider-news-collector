import json
import re
from datetime import date, datetime
from html import unescape
from urllib.parse import parse_qs, urlsplit

from lxml import etree, html

from ...parse.pipeline import BRIEF, parse_html
from ..base import IndexRecordInput, PaginationDrift, compute_page_fingerprint
from ..importer import JS_NONCODE
from .base import SourceCapabilities
from .web_common import (WebNewsAdapter, WebPage, detect_restriction, extract_iso_date,
                         stable_provider_id, validate_official_url, verify_web_article)


def classify_cctv_provenance(publisher_raw, original_source):
    for value in (original_source, publisher_raw):
        name = re.sub(r"^来源[:：]", "", re.sub(r"\s+", "", value or ""))
        if name in ("", "-", "未知", "不详", "来源不明", "暂无"):
            continue
        if name == "央视网":
            return "cctv_web"
        if name in ("央视新闻客户端", "央视新闻", "总台央视新闻", "中央广播电视总台"):
            return "cctv_news_app"
        return "external_repost"
    return "unknown_source"


def unwrap_cctv_link(href):
    url = (href or "").strip()
    try:
        parts = urlsplit(url)
        if parts.path.split("/")[-1] == "link_p.php":
            if (parts.scheme or parts.netloc) and not validate_official_url(url, ("cctv.com", "cntv.cn")):
                return None
            targets = parse_qs(parts.query, keep_blank_values=True).get("targetpage", [])
            url = targets[0] if len(targets) == 1 else ""
        if validate_official_url(url, ("cctv.com", "cntv.cn")) and urlsplit(url).path.strip("/"):
            return url
    except ValueError:
        return None


def _native(value):
    key = str(value).strip().upper()
    return (key.lstrip("0") or "0") if key.isdecimal() else key


_PATH_ID = re.compile(r"/((?:ARTI|VIDE|PHOA|TOPC)[a-z0-9]+|\d+)(?:\.s?html?)?$", re.I)


def _url_id(url):
    parts = urlsplit(url)
    values = {_native(v) for k, group in parse_qs(parts.query, keep_blank_values=True).items()
              if k.lower() in ("id", "contentid") for v in group}
    if len(values) > 1:
        raise PaginationDrift("Ambiguous CCTV article ID")
    match = _PATH_ID.search(parts.path)
    if match:
        return _native(match[1])
    value = next(iter(values), "")
    if re.fullmatch(r"(?:ARTI|VIDE)[A-Z0-9]+|\d+", value):
        return value


def _identity(url):
    from ...fetch.downloader import canonicalize_url

    parts = urlsplit(canonicalize_url(url))
    return stable_provider_id("cctv_web", parts._replace(scheme="", netloc="").geturl())


def _restriction(code, root):
    # Keep JS challenge messages, but never inspect the removed news items.
    chrome = unescape(html.tostring(root, encoding="unicode"))
    decoded = re.sub(r"\\+(?:u([\da-fA-F]{4})|x([\da-fA-F]{2}))",
                     lambda m: chr(int(m[1] or m[2], 16)), chrome)
    signals = "response " + decoded + "\n" + root.text_content()
    if status := detect_restriction(code, signals):
        return status
    codes = re.findall(r"""(?:\bHTTP(?:/\d\.\d)?\s+|\b(?:status|code|statusCode|httpStatus)["']?\s*[:=]\s*["']?)"""
                       r"(401|403|429|5\d\d)\b", decoded, re.I)
    # Legacy challenges can send the entire response message as a status.
    messages = ["".join(root.xpath("/html/body/text()")).strip(), *root.xpath("//script/text()")]
    for message in messages:
        match = re.fullmatch(r"""\s*(?:msg\s*=\s*["'])?(401|403|429|5\d\d)["']?;?\s*""", message)
        if match:
            codes.append(match[1])
    if {"401", "403"}.intersection(codes) or re.search(r"waf\s*(?:防护|拦截)|已阻止访问|访问限制", signals, re.I):
        return "waiting_auth"
    if codes or re.search(r"限流|稍后重试|rate[-_]limit", signals, re.I):
        return "retry_wait"


def _publication_day(item):
    fields = []

    def collect(node):
        # Keep nested labels with their values, separating complete sibling fields.
        if not isinstance(node.tag, str):
            return ""
        before = len(fields)
        text = (node.text or "") + "".join(collect(child) + (child.tail or "") for child in node)
        if (len(fields) == before and "发布时间" not in text
                and {"tim", "src-tim"}.intersection(node.get("class", "").split())):
            text = "发布时间：" + text
        if node is item or re.search(r"发布时间\s*[:：]\s*\S", text):
            fields.append(text)
            return "|"
        return text

    collect(item)
    stamps = set()
    for field in fields:
        parts = re.split(r"(?:^|[\s|｜])发布时间\s*[:：]\s*", field)
        for value in parts[1:]:
            value = re.split(r"[|｜]|\s+来源\s*[:：]", value)[0].strip()
            if not re.fullmatch(r"\d{4}-\d\d-\d\d(?:\s+\d\d:\d\d:\d\d)?", value):
                raise PaginationDrift("Malformed CCTV publication time")
            try:
                stamps.add(datetime.fromisoformat(value))
            except ValueError as exc:
                raise PaginationDrift("Invalid publication date") from exc
    if len(stamps) != 1:
        raise PaginationDrift("Missing or conflicting CCTV publication time")
    return stamps.pop().date()


def _record(item, site):
    from ...fetch.downloader import canonicalize_url

    anchors = item.xpath(".//a[@href]")
    anchor = next((a for a in anchors if a.text_content().strip()), None)
    if anchor is None:
        raise PaginationDrift("Missing search title")
    title = anchor.text_content().strip()
    url = unwrap_cctv_link(anchor.get("href"))
    anchor.drop_tree()
    summaries = item.xpath('.//p|.//*[contains(concat(" ",normalize-space(@class)," ")," bre ") or '
                           'contains(concat(" ",normalize-space(@class)," ")," desc ")]')
    snippet = "".join(node.text_content() for node in summaries if not any(a in summaries for a in node.iterancestors()))
    for node in summaries:
        node.drop_tree()
    if not url:
        raise PaginationDrift("Malformed CCTV search result")
    day = _publication_day(item)
    text = item.text_content().strip()
    source = re.search(r"来源\s*[:：]\s*([^|\r\n]*?)(?=发布时间|[|\r\n]|$)", text)
    snippet = (snippet or re.split(r"(?:来源|发布时间)\s*[:：]", text)[0]).strip()
    key = stable_provider_id(site, canonicalize_url(url), _url_id(url))
    return day, IndexRecordInput(key, title, provider=site, source_id=site, carrier="website",
                                 date_raw=day.isoformat(), original_url=url, summary_raw=snippet or None,
                                 publisher_raw=source[1].strip() if source else None)


class CctvWebAdapter(WebNewsAdapter):
    source_id = "cctv_web"

    def capabilities(self):
        options = dict(self.settings["capabilities"])
        for key in ("page_size", "max_pages", "display_cap"):
            if key in self.settings:
                options[key] = self.settings[key]
        return SourceCapabilities(**options)

    def validate_carrier(self, record):
        return "website"

    async def fetch_page(self, keyword, window, page_state=None, *, probe=False):
        state = page_state or {}
        number = state.get("page_no", 1)
        raw = state.get("raw_page", number)
        if number < 1 or raw < number or state.get("keyword", keyword) != keyword:
            raise PaginationDrift("Invalid search cursor")
        params = dict(qtext=keyword, type="web", sort="date", datepid=1, channel="", vtime=-1, page=raw)
        response = await self.search_request("GET", params=params, probe=probe)
        try:
            root = html.document_fromstring(response.content.decode("utf8") or "<html/>")
        except (etree.ParserError, ValueError):
            return WebPage(number, [], status=detect_restriction(response.status_code, "") or "needs_review")
        for node in root.xpath("//template"):
            node.drop_tree()
        items = root.xpath('//*[contains(concat(" ",normalize-space(@class)," ")," outer ") or '
                           'contains(concat(" ",normalize-space(@class)," ")," tuwenjg ")]//li')
        for item in items:
            item.drop_tree()
        if status := _restriction(response.status_code, root):
            return WebPage(number, [], status=status, headers={"Retry-After": response.headers.get("Retry-After", "")})
        for node in root.xpath("//script|//style|//head"):
            node.drop_tree()
        text = root.text_content()
        count = re.search(r"共\s*(\d+(?:,\d{3})*)\s*条", text)
        total = int(count[1].replace(",", "")) if count else None
        caps = self.capabilities()
        size = caps.page_size
        empty = re.search(r"抱歉，\s*没有找到“.*?”的相关网页结果", text, re.S)
        if empty and not items and not total and raw == 1:
            return WebPage(number, [], True, 0, size, empty_confirmed=True)
        if empty or not items or total is None:
            return WebPage(number, [], status="needs_review", error_msg="Invalid CCTV result page")
        offset = (raw - 1) * size
        boundary = offset + len(items)
        if (state.get("total", total) != total or state.get("size", size) != size
                or len(items) > size or boundary > total):
            raise PaginationDrift("Search page or count changed")
        rows = [_record(item, self.source_id) for item in items]
        ids = tuple(record.provider_id for _, record in rows)
        fingerprint = compute_page_fingerprint(ids)
        seen = state.get("seen_fingerprints", [])
        if len(set(ids)) != len(ids) or fingerprint in seen:
            raise PaginationDrift("Duplicate provider ID or repeated search page")
        records = [r for day, r in rows if window.start_date <= day < window.end_exclusive]
        days = [day for day, _ in rows]
        if state.get("last_date"):
            days.insert(0, date.fromisoformat(state["last_date"]))
        earliest = min(state.get("earliest", days[0].isoformat()), min(days).isoformat())
        ordered = all(a >= b for a, b in zip(days, days[1:]))
        streak = state.get("descending_streak", 0) + 1 if ordered else 0
        # After disorder require two clean pages, including their boundaries.
        stable = streak >= 2 or (raw == 1 and ordered)
        truncated = len(items) < size and boundary < total
        if not truncated and caps.supports_sort and stable and len(days) >= 2 and days[-2] < window.start_date:
            return WebPage(number, records, True, total, size, raw_ids=ids)
        more = any("下一页" in a.text_content() or str(raw + 1) in parse_qs(urlsplit(a.get("href")).query).get("page", [])
                   for a in root.xpath("//a[@href]"))
        if (not more or boundary == total or truncated or (caps.max_pages and raw >= caps.max_pages)
                or (caps.display_cap and raw * size >= caps.display_cap)):
            return WebPage(number, records, False, total, size, raw_ids=ids, status="partial_capacity",
                           observed_cap=boundary, error_msg=f"Search ended at page {raw}, earliest={earliest}")
        cursor = dict(keyword=keyword, page_no=number + bool(records), raw_page=raw + 1,
                      total=total, size=size, seen_fingerprints=[*seen, fingerprint],
                      descending_streak=streak, last_date=days[-1].isoformat(), earliest=earliest)
        return WebPage(number, records, False, total, size, raw_ids=ids, next_page_state=cursor,
                       status="succeeded" if records else "scan_continue")

    def parse_article_html(self, html_text, url, index_title=None, *, record=None):
        title = index_title or (record.title_raw if record else None)
        try:
            root = html.document_fromstring(html_text)
        except (etree.ParserError, ValueError):
            root = html.Element("html")
        _hydrate_contentdate(root)
        _clean(root)
        bodies = [node for tpl in self.config.templates if tpl.get("only_source") == self.source_id
                  for node in root.xpath(tpl["body_xpath"])]
        body = next((b for b in bodies if b.text_content().strip()), bodies[0] if bodies else html.Element("div"))
        original = (record.original_url or record.detail_url) if record else None
        url_warning = _url_warning(url) or (original and _url_warning(original))
        warning = url_warning or _media_warning(body)
        # Keep third-party fallback extraction inside the same article boundary.
        article = html.Element("article")
        if bodies:
            body.tail = None
            article.append(body)
        for other in bodies:
            if other is not body and root in other.iterancestors():
                other.drop_tree()
        source, dates, ids = _metadata(root)
        headings = root.xpath("//h1[not(ancestor::p)]")
        if headings:
            headings[0].tail = None
            article.insert(0, headings[0])
        parsed = parse_html(html.tostring(article, encoding="unicode"), url, title,
                            templates=self.config.templates, source_id=self.source_id)
        parsed.carrier = "website"
        parsed.source_raw = source
        parsed.published_at_raw = dates[0] if dates else None
        if not url_warning and warning == "non_text_page" and BRIEF.search(
                (parsed.title or "") + (title or "") + parsed.body_text[:25]):
            warning = None
        if parsed.parser_name != "template" and parsed.paragraphs and parsed.paragraphs[0] == parsed.title:
            parsed.set_body("\n".join(parsed.paragraphs[1:]))
        try:
            final_id = _url_id(url)
            original_id = _url_id(original) if original else None
        except PaginationDrift:
            parsed.quality_warnings.append("article_id_mismatch")
        else:
            ids.extend(key for key in (final_id, original_id) if key)
            path = urlsplit(url).path
            if original and ((urlsplit(original).path != path and not _PATH_ID.search(path))
                             or (not (original_id and final_id) and _identity(original) != _identity(url))):
                parsed.quality_warnings.append("article_id_mismatch")
        if record and record.provider_id is not None and not str(record.provider_id).startswith(self.source_id + ":"):
            ids.append(_native(record.provider_id))
        if warning:
            parsed.quality_warnings.append(warning)
        verify_web_article(parsed, source_id=self.source_id, index_title=title,
                           index_date=record.date_raw if record else None, final_url=url,
                           allowed_domains=self.settings["allowed_domains"], article_ids=ids,
                           summary=record.summary_raw if record else None)
        days = {extract_iso_date(d) for d in dates}
        if record:
            days.add(extract_iso_date(record.date_raw))
        if (len(days) > 1 or None in days) and "date_mismatch" not in parsed.quality_warnings:
            parsed.quality_warnings.append("date_mismatch")
        if warning or {"date_mismatch", "article_id_mismatch"}.intersection(parsed.quality_warnings):
            parsed.quality_status = "needs_review"
        return parsed


_NOISE = re.compile(r"(?:^|[\s_-])(?:side|sidebar|aside|footer|nav|navigation|recommend(?:ation)?s?|related|"
                    r"rank|hot|video[-_]?list|subtitles?|program[-_]?subtitle|editor|hide|hidden|sr-only)(?=$|[\s_-])", re.I)


_SCRIPT_TOKEN = re.compile(
    JS_NONCODE + r"""|(?:^|;)\s*var\s+contentdate\s*=\s*(['"])((?:\\[^\r\n]|(?!\1)[^\\\r\n])*)\1\s*(?=;|$)""",
    re.M)


def _is_noise(node):
    markers = f'{node.get("class", "")} {node.get("id", "")}'
    return (node.tag in ("aside", "nav", "footer", "style", "noscript") or _NOISE.search(markers)
            or "hidden" in node.attrib or node.get("aria-hidden", "").lower() == "true"
            or re.search(r"display\s*:\s*none|visibility\s*:\s*hidden", node.get("style", ""), re.I))


def _hydrate_contentdate(root):
    for node in root.xpath("//template"):
        node.drop_tree()
    area = next((node for node in root.xpath('//*[@id="content_area"]')
                 if not _is_noise(node) and not any(map(_is_noise, node.iterancestors()))), None)
    if area is None:
        return
    if area.text_content().strip() or area.xpath(".//p|.//img|.//video|.//figure|.//iframe|.//audio"):
        return

    # Convert JS-only escapes and bare double quotes to JSON, one token at a time.
    def json_escape(match):
        token = match[0]
        if token.startswith(r"\x"):
            return r"\u00" + token[2:]
        return {r"\'": "'", '"': r'\"'}.get(token, token)

    for script in area.xpath("../script[not(@src)]"):
        if _is_noise(script) or script.get("type", "").strip().lower() not in {
                "", "text/javascript", "application/javascript", "application/x-javascript", "text/ecmascript"}:
            continue
        match = next((token for token in _SCRIPT_TOKEN.finditer(script.text or "") if token[1]), None)
        if not match:
            continue
        literal = re.sub(r'\\x[0-9a-fA-F]{2}|\\.|"', json_escape, match[2])
        try:
            fragment = json.loads('"' + literal + '"', strict=False)
            nodes = html.fragments_fromstring(fragment)
        except (ValueError, etree.ParserError):
            continue
        if nodes:
            if isinstance(nodes[0], str):
                area.text = nodes.pop(0)
            area.extend(nodes)
            return


def _clean(root):
    for node in root.xpath("//template"):
        node.drop_tree()
    for node in root.xpath("/html/body//*"):
        if (node.tag == "script" or _is_noise(node)
                or (node.tag in ("div", "p", "span") and re.match(r"^\s*(?:责任编辑|编辑|节目字幕)\s*[:：]",
                                                                  node.text_content().strip()))):
            node.drop_tree()


def _metadata(root):
    dates, ids = [], []
    source = None
    for meta in root.xpath("/html/head/meta[@content]"):
        key = (meta.get("name") or meta.get("property") or meta.get("itemprop") or "").lower()
        value = meta.get("content").strip()
        if key == "contentid" and value:
            ids.append(_native(value))
        elif key == "source" and value:
            source = value
        elif re.fullmatch(r"pub(?:lish(?:ed)?)?[-_]?(?:date|time)|datepublished|article:published_time|date", key):
            if value:
                dates.append(value)
    for node in root.xpath('//*[contains(concat(" ",normalize-space(@class)," ")," info ") or '
                           'contains(concat(" ",normalize-space(@class)," ")," info1 ")][not(ancestor-or-self::p)]'):
        text = "".join(node.xpath(".//text()[not(ancestor::p)]"))
        dates.extend(re.findall(r"\d{4}[-年/.]\d{1,2}[-月/.]\d{1,2}日?(?:\s+\d\d?:\d\d(?::\d\d)?)?", text))
        match = re.search(r"来源\s*[:：]\s*(.+?)(?=[|｜\r\n]|\d{4}[-年/.]|$)", text)
        if match and match[1].strip():
            source = match[1].strip()
    dates.extend(root.xpath('//time[@itemprop="datePublished"]/@datetime'))
    return source, dates, ids


def _url_warning(url):
    parts = urlsplit(url)
    host = (parts.hostname or "").split(".")[0]
    path = parts.path.lower()
    if host == "photo" or "/phoa" in path:
        return "image_only"
    if host in ("tv", "live") or "/vide" in path:
        return "video_only"
    if host == "audio" or re.search(r"/(?:topc|special/|zt/)", path):
        return "non_text_page"


def _media_warning(body):
    players = body.xpath(".//video|.//iframe|.//audio")
    for player in players:
        player.drop_tree()
    photos = body.xpath(".//img|.//figure|.//figcaption")
    for node in body.xpath(".//figcaption|.//*[@class]|.//p"):
        line = node.text_content().strip()
        if (node.tag == "figcaption" or "caption" in node.get("class", "").lower().split()
                or node.tag == "p" and re.search(
                    r"^(?:图为|图中|图注|图片说明|摄影(?:记者)?\s*[:：])|"
                    r"^(?:新华社|央视网|总台)?记者[^。！？]{0,20}(?<!拍)摄[）)]?$|^（[^）]{0,20}摄）$", line)):
            photos.append(node)
            node.drop_tree()
        elif players and node.tag == "p" and line in ("视频简介", "视频介绍"):
            return "video_only"
    text = re.sub(r"\s+", "", body.text_content())
    if re.search(r"视频(?:简介|介绍)[:：]|^(?:央视网消息[:：])?本期节目主要内容|本期节目主要内容[:：]", text):
        return "video_only"
    if re.search(r"一起去看看[。！!]?$", text) and (len(text) < 80 or len(body.xpath(".//p[normalize-space()]")) < 2):
        return "video_only"
    if players and re.match(r"(?:央视网消息[:：])?(?:本视频|本期节目|点击观看)", text):
        return "video_only"
    if len(text) < 80:
        if photos:
            return "image_only"
        if not text or players:
            return "video_only"
        return "non_text_page"
