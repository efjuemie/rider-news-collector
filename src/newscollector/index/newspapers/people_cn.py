import re
from dataclasses import replace
from datetime import datetime, time, timedelta, timezone
from urllib.parse import urlsplit

from lxml import etree, html

from ...parse.pipeline import parse_html
from ..base import IndexRecordInput, PaginationDrift, compute_page_fingerprint
from ..importer import valid_url
from .base import SourceCapabilities
from .web_common import (WebNewsAdapter, WebPage, detect_restriction, stable_provider_id,
                         strip_html_tags, verify_web_article)

# Asia/Shanghai has been UTC+8 throughout the collection period, including on Windows without tzdata.
BJT = timezone(timedelta(hours=8), "Asia/Shanghai")


def _midnight_ms(day):
    return int(datetime.combine(day, time.min, BJT).timestamp() * 1000)


def classify_people_cn_provenance(publisher_raw, original_source, url, belongs_name=None):
    if belongs_name:
        belongs_name = belongs_name.partition("#")[0].strip()
    if not belongs_name and publisher_raw and publisher_raw.endswith("频道"):
        belongs_name = publisher_raw
    for value in (original_source, publisher_raw):
        label = re.sub(r"^来源[:：]", "", re.sub(r"\s+", "", value or ""))
        if label in ("", "-", "未知", "不详", "来源不明", "暂无"):
            continue
        name = re.sub(r"^人民网[－—\-·:：]", "", label)
        if name in ("人民日报海外版", "《人民日报海外版》", "《人民日报》海外版"):
            return "peoples_daily_overseas"
        if name in ("人民日报", "《人民日报》"):
            return "peoples_daily_main"
        if label.endswith("频道") and (label == belongs_name or label.startswith("人民网")):
            return "people_cn_local"
        if label in ("人民网", "人民网原创", "人民网主站"):
            if belongs_name and re.fullmatch(r"(?:人民网[－—\-]?)?.+频道", belongs_name):
                return "people_cn_local"
            return "people_cn_main"
        return "external_repost"
    return "people_cn_local" if belongs_name and belongs_name.endswith("频道") else "unknown_source"


def _classify_waf(status_code, text, content_type, retry_after=None):
    if status_code != 403 and text.lstrip().startswith(("{", "[")) and "html" not in content_type.lower():
        return None
    if re.search(r"验证码|滑动验证|安全验证|人机验证|captcha", text, re.I):
        return "waiting_auth", f"captcha_required: HTTP {status_code}"
    if re.search(r"登录|login|sign in", text, re.I):
        return "waiting_auth", f"login_expired: HTTP {status_code}"
    rule = re.search(r"""\brule_id["']?\s*[:=]\s*["']?([\w.-]+)""", text, re.I)
    if (rule or re.search(r"疑似黑客攻击|创宇盾拦截", text)
            or re.search(r"访问受限|访问已?被(?:限制|拒绝)|拒绝访问|禁止访问|access denied|forbidden", text, re.I)
            or (re.search(r"Knownsec CloudWAF", text, re.I) and re.search(r"\bblocked\b", text, re.I))
            or (status_code != 403 and detect_restriction(status_code, text, content_type) == "waiting_auth")):
        suffix = f" rule_id={rule[1]}" if rule and rule[1].isdigit() else ""
        return "waiting_auth", f"access_denied: cloudwaf{suffix} (HTTP {status_code})"
    if (re.search(r"""error_403_type["']?\s*[:=]\s*["']cli_ip["']""", text, re.I)
            or ("请稍后重试" in text and re.search(r"创宇盾|Knownsec CloudWAF|error_403", text, re.I))):
        return "retry_wait", f"waf_rate_limit: cli_ip (HTTP {status_code})", retry_after or "15"


def _restricted_page(response, number, payload=None):
    code = response.status_code
    content_type = response.headers.get("content-type", "")
    retry_after = response.headers.get("Retry-After")
    if waf := _classify_waf(code, response.text, content_type, retry_after):
        status, message = waf[:2]
        if status == "retry_wait":
            retry_after = waf[2]
    else:
        status = detect_restriction(code, payload if isinstance(payload, (dict, list))
                                    else response.text, content_type)
        if not status:
            return None
        message = f"{status}: HTTP {code}"
    return WebPage(number, [], status=status, error_msg=message,
                   headers={"Retry-After": retry_after} if retry_after else {})


def _provider_article_id(pid):
    if match := re.fullmatch(r"[12]0000(\d{8})", pid):
        return match[1]
    return pid if pid.isdigit() else None


def _meta_article_id(value):
    match = re.fullmatch(r"(?:L_)?(\d+)", value)
    return match[1] if match else None


class PeopleCnAdapter(WebNewsAdapter):
    source_id = "people_cn"
    _bootstrapped = False

    def _search_headers(self):
        return {
            **super()._search_headers(),
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                          "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            "Accept-Language": "zh-CN,zh;q=0.9",
        }

    async def _ensure_session(self, *, probe=False):
        if self.client is None or not self._bootstrapped:
            self._bootstrapped = False
            response = await self.search_request("GET", url="http://search.people.cn/s/", timeout=5, probe=probe)
            if restricted := _restricted_page(response, 1):
                return restricted
            self._bootstrapped = True

    def allowed_url(self, url):
        return super().allowed_url(url) and urlsplit(url).hostname != "data.people.com.cn"

    def capabilities(self):
        settings = self.settings
        options = dict(settings["capabilities"])
        for key in ("max_pages", "display_cap"):
            if key in settings:
                options[key] = settings[key]
        return SourceCapabilities(page_size=settings["page_size"], **options)

    def validate_carrier(self, record):
        url = record.original_url or record.detail_url
        if self.allowed_url(url) and record.edition_raw and re.search(r"\d+\s*版|版次[:：]?\s*\d+", record.edition_raw):
            parts = urlsplit(url)
            if parts.hostname == "paper.people.com.cn" and parts.path.startswith(("/rmrb/", "/rmrbhwb/")):
                return "newspaper"
        return "website"

    def _record(self, item, window):
        # Import here because the downloader imports the newspaper registry during startup.
        from ...fetch.downloader import canonicalize_url

        url = item["url"].strip()
        title = strip_html_tags(item["title"])
        stamp = str(item.get("displayTime") if item.get("displayTime") is not None else item.get("inputTime"))
        if not valid_url(url) or not title or not re.fullmatch(r"[1-9][0-9]{12}", stamp):
            raise PaginationDrift("Malformed search record")
        day = datetime.fromtimestamp(int(stamp) / 1000, BJT).date()
        native = item.get("id")
        if native is None or not str(native).strip():
            native = item.get("contentId")
        provider_id = stable_provider_id(self.source_id, canonicalize_url(url), native)
        if not self.allowed_url(url):
            return provider_id, None
        if not window.start_date <= day < window.end_exclusive:
            return provider_id, None
        publisher = (item.get("originName") or "").strip() or item.get("originalName")
        channel = (item.get("belongsName") or "").partition("#")[0].strip()
        if publisher in (None, "", "人民网", "人民网原创", "人民网主站") and channel.endswith("频道"):
            publisher = channel
        record = IndexRecordInput(
            provider_id, title, provider=self.source_id, source_id=self.source_id,
            publisher_raw=publisher,
            date_raw=day.isoformat(), summary_raw=strip_html_tags(item.get("content")),
            original_url=url, author_raw=item.get("author"), intro_title=strip_html_tags(item.get("pretitle")),
            subtitle=strip_html_tags(item.get("subtitle")))
        return provider_id, replace(record, carrier=self.validate_carrier(record))

    async def fetch_page(self, keyword, window, page_state=None, *, probe=False):
        state = page_state or {}
        number = state.get("page_no", 1)
        if number < 1 or state.get("keyword", keyword) != keyword:
            raise PaginationDrift("Invalid search cursor")
        cfg = self.settings
        if self.transport is None:
            if restricted := await self._ensure_session(probe=probe):
                return replace(restricted, page_no=number)
        response = await self.search_request("POST", probe=probe, headers={
            "Content-Type": "application/json;charset=UTF-8",
            "Accept": "application/json, text/plain, */*",
            "Origin": "http://search.people.cn",
            "Referer": "http://search.people.cn/s",
        }, json={
            "key": keyword, "page": number, "limit": cfg["page_size"], "hasTitle": True,
            "hasContent": True, "isFuzzy": cfg["is_fuzzy"], "type": cfg["search_type"],
            "sortType": cfg["sort_type"], "startTime": _midnight_ms(window.start_date),
            "endTime": _midnight_ms(window.end_exclusive) - 1, "belongsId": [],
        })
        try:
            payload = response.json()
        except ValueError:
            payload = None
        if restricted := _restricted_page(response, number, payload):
            return restricted
        try:
            if str(payload["code"]) != "0":
                return WebPage(number, [], status="needs_review", error_msg="Search API error")
            return self._page(payload["data"], keyword, window, number, state)
        except PaginationDrift:
            raise
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError, OSError):
            return WebPage(number, [], status="needs_review", error_msg="Invalid search response")

    def _page(self, data, keyword, window, number, state):
        total, size, pages, current, items = (data[k] for k in ("total", "size", "pages", "current", "records"))
        if (not isinstance(items, list) or any(type(n) is not int or n < 0 for n in (total, size, pages, current))
                or not size or len(items) > size):
            raise ValueError("Invalid page metadata")
        if current != number or state.get("total", total) != total or state.get("size", size) != size:
            raise PaginationDrift("Search page or count changed")
        if not total:
            if items or pages or number != 1:
                raise ValueError("Contradictory empty result")
            return WebPage(number, [], True, total, size, empty_confirmed=True)
        if not items:
            if number > 1 and pages > 0 and (number - 1) * size >= total:
                return WebPage(number, [], True, total, size)
            raise ValueError("Missing records")
        if not pages or number > pages:
            raise PaginationDrift("Invalid page range")
        raw, records = [], []
        for item in items:
            key, record = self._record(item, window)
            if key in raw:
                raise PaginationDrift("Duplicate provider ID within page")
            raw.append(key)
            if record:
                records.append(record)
        fingerprint = compute_page_fingerprint(raw)
        if fingerprint == state.get("previous"):
            raise PaginationDrift("Repeated search page")
        last = number >= pages
        observed_cap = pages * size if pages * size < total else None
        cursor = None if last else dict(keyword=keyword, page_no=number + 1, previous=fingerprint,
                                        total=total, size=size)
        return WebPage(number, records, last and not observed_cap, total, size, next_page_state=cursor,
                       raw_ids=tuple(raw), observed_cap=observed_cap)

    def parse_article_html(self, html_text, url, index_title=None, *, record=None):
        title = index_title or (record.title_raw if record else None)
        parsed = parse_html(html_text, url, title, templates=self.config.templates, source_id=self.source_id)
        host = urlsplit(url).hostname
        try:
            root = html.document_fromstring(html_text)
        except (etree.ParserError, ValueError):
            root = html.Element("html")
        ids = []
        original = (record.original_url or record.detail_url) if record else None
        for link in (url, original):
            if link and (match := re.search(r"/c\d+-(\d+)\.html$", urlsplit(link).path)):
                ids.append(match[1])
        if record and (pid := _provider_article_id(record.provider_id)):
            ids.append(pid)
        for value in root.xpath('//meta[@name="contentid"]/@content'):
            if content_id := _meta_article_id(value.strip()):
                ids.append(content_id)
        markers = " ".join(root.xpath("//@class | //@id")).lower()
        video = re.search(r"video[-_]?(?:player|intro)|vplay|player[-_]?only", markers)
        gallery = re.search(r"(?:photo|pic)[-_]?slider|gallery|caption", markers)
        if host == "v.people.com.cn" or (host != "pic.people.com.cn" and video):
            parsed.quality_warnings.append("video_only")
        elif host == "pic.people.com.cn" or gallery or root.xpath("//figcaption"):
            parsed.quality_warnings.append("image_only")
        elif root.xpath("//video") and sum(len(p) >= 35 for p in parsed.paragraphs) < 2:
            parsed.quality_warnings.append("video_only")
        evidence = IndexRecordInput("", "", original_url=url,
                                    edition_raw=parsed.edition or (record.edition_raw if record else None))
        parsed.carrier = self.validate_carrier(evidence)
        return verify_web_article(parsed, source_id=self.source_id, index_title=title,
                                  index_date=record.date_raw if record else None, final_url=url,
                                  allowed_domains=self.settings["allowed_domains"], article_ids=ids,
                                  summary=record.summary_raw if record else None)
