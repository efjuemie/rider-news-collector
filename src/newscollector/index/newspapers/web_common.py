import asyncio
import hashlib
import ipaddress
import json
import re
from dataclasses import dataclass
from datetime import date
from html import unescape
from urllib.parse import unquote_plus, urlsplit

import httpx

from ...archive import HtmlArchive
from ...config import load_config
from ...parse.pipeline import _titles_match
from ..base import compute_page_fingerprint
from ..importer import has_credentials
from .base import DetailResult, PageResult, ProbeResult


def validate_official_url(url, allowed_domains, *, exact_hosts=()):
    if not isinstance(url, str) or re.search(r"[\s\\\x00-\x1f]", url):
        return False
    try:
        parts = urlsplit(url)
        host = parts.hostname
        if (parts.scheme not in ("http", "https") or not host or parts.username is not None or has_credentials(url)
                or parts.port == 0 or not re.fullmatch(r"[\w-]+(?:\.[\w-]+)*", host, re.ASCII)):
            return False
    except ValueError:
        return False
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        if re.fullmatch(r"(?:0x[\da-f]+|\d+)(?:\.(?:0x[\da-f]+|\d+))*", host):
            return False
    else:
        if not address.is_global or address.is_multicast or address.is_reserved:
            return False
    return host in exact_hosts or any(host == d or host.endswith("." + d) for d in allowed_domains)


def stable_provider_id(source_id, canonical_url, native_id=None):
    native = str(native_id).strip() if native_id is not None else ""
    if native:
        return native
    parts = urlsplit(canonical_url)
    kept = []
    for pair in parts.query.split("&"):
        key = unquote_plus(pair.partition("=")[0]).lower()
        if key not in ("_", "t", "timestamp", "spm", "from", "isappinstalled") and not key.startswith("utm_"):
            kept.append(pair)
    canonical_url = parts._replace(query="&".join(kept), fragment="").geturl()
    return f"{source_id}:{hashlib.sha256(canonical_url.encode()).hexdigest()[:24]}"


def strip_html_tags(value):
    return unescape(re.sub(r"</?[a-zA-Z][^>]*>", "", value or "")).strip()


def extract_iso_date(value):
    match = re.search(r"(\d{4})[-年/.](\d{1,2})[-月/.](\d{1,2})", str(value or ""))
    if match:
        try:
            return date(*map(int, match.groups())).isoformat()
        except ValueError:
            pass
    return None


def detect_restriction(status_code, text, content_type=""):
    if status_code in (401, 403):
        return "waiting_auth"
    if status_code == 429 or status_code >= 500:
        return "retry_wait"
    if isinstance(text, (dict, list)):
        # Search records can themselves be news about access restrictions.
        if isinstance(text, dict) and isinstance(text.get("data"), dict):
            text = dict(text, data={k: v for k, v in text["data"].items() if k != "records"})
        text = json.dumps(text, ensure_ascii=False)
    elif text.lstrip().startswith(("{", "[", '"')):
        try:
            payload = json.loads(text)
        except ValueError:
            return "needs_review"
        return detect_restriction(status_code, payload, content_type)
    if status_code != 200 or not text.strip():
        return "needs_review"
    if re.search(r"验证码|滑动验证|安全验证|人机验证|访问受限|访问已?被(?:限制|拒绝)|拒绝访问|禁止访问|"
                 r"captcha|\bwaf\b|waf\s*拦截|access denied|forbidden", text, re.I):
        return "waiting_auth"
    if re.search(r"(访问|操作|请求)((过于|太)?频繁|频率过高|次数超过限制)|系统繁忙|当前用户较多|稍后再试|"
                 r"too many requests|rate limit", text, re.I):
        return "retry_wait"
    if "html" in content_type or text.lstrip().startswith("<"):
        visible = strip_html_tags(re.sub(r"<(script|style|head)\b.*?</\1>", "", text, flags=re.I | re.S))
        if not visible or re.fullmatch(r"(?:正在)?加载中[.…]*|loading[.…]*", visible, re.I):
            return "needs_review"
    return None


def verify_web_article(parsed, *, source_id, index_title, index_date, final_url, allowed_domains,
                       exact_hosts=(), article_ids=(), summary=None):
    parsed.source_id = source_id
    suffix = f"+{source_id}"
    if not parsed.parser_version.endswith(suffix):
        parsed.parser_version += suffix

    def reject(reason):
        parsed.quality_status = "needs_review"
        if reason not in parsed.quality_warnings:
            parsed.quality_warnings.append(reason)

    if not validate_official_url(final_url, allowed_domains, exact_hosts=exact_hosts):
        reject("external_host_redirect")
    if index_title is not None and not _titles_match(parsed, index_title):
        reject("title_mismatch")
    expected, actual = extract_iso_date(index_date), extract_iso_date(parsed.published_at_raw)
    if len(set(article_ids)) > 1:
        reject("article_id_mismatch")
    if not actual:
        reject("missing_publish_date")
    elif expected and abs((date.fromisoformat(actual) - date.fromisoformat(expected)).days) > 1:
        reject("date_mismatch")
    if not parsed.body_text.strip():
        reject("empty")
    elif summary:
        snippet = re.sub(r"\s+", "", strip_html_tags(summary)).rstrip(".…")
        body = re.sub(r"\s+", "", unescape(parsed.body_text)).rstrip(".…")
        # Allow for a short credit or boilerplate appended to the search snippet.
        extra = len(body) - len(snippet)
        if snippet and (body in snippet or (snippet in body and extra <= max(12, len(snippet) // 10))):
            reject("summary_only")
    if {"summary_only", "image_only", "video_only"}.intersection(parsed.quality_warnings):
        parsed.quality_status = "needs_review"
    return parsed


@dataclass(frozen=True)
class WebPage(PageResult):
    observed_cap: int | None = None
    status: str = "succeeded"
    error_msg: str | None = None
    raw_ids: tuple[str, ...] = ()
    headers: dict | None = None
    isolated_records: tuple[dict, ...] = ()

    @property
    def page_fingerprint(self):
        return compute_page_fingerprint(self.raw_ids) if self.raw_ids else super().page_fingerprint


class WebNewsAdapter:
    def __init__(self, *, config=None, cdp_url=None, stop_event=None, abort_check=None, transport=None):
        self.config = config or load_config()
        self.settings = self.config.newspapers[self.source_id]
        self.cdp_url = cdp_url or self.settings.get("cdp_url")
        self.stop_event = stop_event
        self.abort_check = abort_check
        self.transport = transport
        self.client = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        await self.aclose()

    async def aclose(self):
        if self.client is not None:
            await self.client.aclose()
            self.client = None

    def allowed_url(self, url):
        return validate_official_url(url, self.settings["allowed_domains"],
                                     exact_hosts=self.settings.get("exact_hosts", ()))

    def _search_headers(self):
        return {"Accept-Encoding": "identity"}

    async def search_request(self, method, *, probe=False, url=None, **kwargs):
        if (self.stop_event and self.stop_event.is_set()) or (self.abort_check and self.abort_check()):
            raise asyncio.CancelledError
        if self.client is None:
            self.client = httpx.AsyncClient(transport=self.transport, headers=self._search_headers())
        response = await self.client.request(method, url or self.settings["search_url"], **kwargs)
        if not probe:
            archive = HtmlArchive(self.config.paths.html_dir / "index")
            await asyncio.to_thread(archive.write_bytes, response.content)
        return response

    async def probe(self, keyword, window):
        page = await self.fetch_page(keyword, window, probe=True)
        return ProbeResult(page.reported_hits, page.page_size, len(page.records), page.is_last,
                           page.empty_confirmed, self.capabilities().pagination_type, page.status)

    async def resolve_detail(self, record):
        if not self.allowed_url(record.original_url):
            raise ValueError("Missing official article URL")
        return DetailResult(record.detail_url or record.original_url, record.original_url)
