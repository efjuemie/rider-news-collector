import asyncio
import hashlib
import json
import re
import unicodedata
from contextlib import AsyncExitStack, suppress
from dataclasses import dataclass, replace
from datetime import date, timedelta
from html import unescape
from http.cookiejar import Cookie
from urllib.parse import parse_qs, urljoin, urlsplit

import httpx
from lxml import etree, html
from playwright.async_api import async_playwright

from ...archive import HtmlArchive, decompress_http_body
from ...config import load_config
from ...fetch.classifier import BODY_XPATH, has_news_body, verification_wall
from ...parse.base import ParseResult
from ...parse.pipeline import parse_html
from ..base import IndexRecordInput, PaginationDrift, validate_page_count
from ..importer import AUTH_KEY, has_credentials, safe_inspect_url
from ..planner import Window
from ..ringdata_cdp import AuthRequiredError
from .base import CarrierType, DetailResult, PageResult, ProbeResult, SourceCapabilities

ORIGIN = "https://data.people.com.cn"
VERIFICATION = "Verification required: validateCode"
CANONICAL = re.compile(r"""href\s*=\s*["']/rmrb/(\d{8}/\d+/[\w-]+)_page["']""")
PAPER_DATE = re.compile(r"(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日")
PAPER_EDITION = re.compile(r"(?:第\s*)?([\d一二三四五六七八九十]+)\s*版")
AUTH_FIELD = re.compile(r"""(?:["']""" + AUTH_KEY.pattern + r"""["']|[{,]\s*""" + AUTH_KEY.pattern + r")\s*:", re.I)
AUTH_SCRIPT = re.compile(
    r"\bnoaccess\s*\(|\blocation\s*(?:\.\s*(?:replace|assign)\s*\(|(?:\.\s*href)?\s*=)"
    r"""\s*(?:[\w.]+\s*\+\s*)?["'][^"']*(?:/login\b|/sign[-_]?in\b|/oauth\b|/sso\b)""", re.I)


def _check_response(text):
    if has_credentials(text) or AUTH_FIELD.search(unescape(text)):
        raise AuthRequiredError()
    if not text.lstrip().startswith(("{", "[")):
        return

    def check_object(fields):
        for key, value in fields:
            if AUTH_KEY.fullmatch(key) or (isinstance(value, str) and has_credentials(value)):
                raise AuthRequiredError()
            if key.lower() in ("code", "status", "error", "errcode") and str(value).lower() in (
                    "401", "unauthorized", "login_required", "not_logged_in", "invalid_token"):
                raise AuthRequiredError()
            if key.lower() in ("message", "msg", "error") and value in ("未登录", "请先登录", "登录已过期"):
                raise AuthRequiredError()
            if key.lower() in ("loggedin", "islogin", "authenticated") and value is False:
                raise AuthRequiredError()
        return dict(fields)

    try:
        json.loads(text, object_pairs_hook=check_object)
    except json.JSONDecodeError:
        if re.search(r'"' + AUTH_KEY.pattern + r'"\s*:', text, re.I):
            raise AuthRequiredError() from None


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


def _executable(script):
    # Treat quoted strings as units so braces and comment markers inside them are inert.
    tokens = re.finditer(
        r"""(["'\x60])(?:\\.|(?!\1).)*\1|//[^\r\n]*|/\*.*?\*/|"""
        r"\bfunction\s+(?P<decl>[$\w]+)\s*\([^)]*\)\s*\{|"
        r"\b(?:const|let|var)\s+(?P<arrow>[$\w]+)\s*=\s*(?:\([^)]*\)|[$\w]+)\s*=>\s*\{|[{}]",
        script, re.S)
    start = depth = 0
    parts, functions = [], {}
    for match in tokens:
        token = match[0]
        function = match["decl"] or match["arrow"]
        if depth:
            if token == "{" or function:
                depth += 1
            elif token == "}":
                depth -= 1
                if not depth:
                    functions[name] = script[start:match.start()]
                    start = match.end()
        elif token.startswith("/") or function:
            parts.append(script[start:match.start()])
            if function:
                name = function
                depth = 1
            start = match.end()
    parts.append(script[start:])
    executable = " ".join(parts)
    for name in set(re.findall(r"([\w$]+)\s*\(", executable)) & functions.keys():
        executable += " " + _executable(functions[name])
    return executable


def _check_auth(root):
    shell = "".join(root.xpath("//body//text()[not(ancestor::script or ancestor::style)]")).strip()
    standalone = not has_news_body(root) and not root.find_class("sreach_li")
    title = " ".join(root.xpath("//title/text()"))
    challenge = verification_wall(root)
    if standalone and challenge and (any(t.lower() == "password" for t in root.xpath("//form//input/@type"))
                                   or any("login" in a.lower() for a in root.xpath("//form/@action"))):
        # The shared classifier also treats a bare login_form ID as a verification signal.
        markers = root.xpath("//form/@action | //input/@name | //input/@id | //img/@src")
        challenge = bool(re.search(r"validatecode|captcha|verifycode|验证码|人机验证|安全验证",
                                   " ".join([title, shell, *markers]), re.I))
    if challenge or (standalone and title.strip() == "验证码") or (standalone and re.search(
            r"校验验证码|请填写验证码|请输入验证码|人机验证|validateCodeServlet|/member/validateCode|captcha", title + shell, re.I)):
        raise AuthRequiredError(VERIFICATION, reason="captcha_required")
    denied = r"403\s*Forbidden|访问被拒绝|拒绝访问|无权访问|账号无法正常使用|账号受限|Access Denied"
    if re.fullmatch(denied, title.strip(), re.I) or (
            standalone and re.search(denied, shell, re.I)):
        raise AuthRequiredError("Access denied", reason="access_denied")
    for field in root.xpath("//input[@name and @value]"):
        if (field.get("type", "").lower() == "hidden" and AUTH_KEY.fullmatch(field.get("name"))
                and field.get("value").strip()):
            raise AuthRequiredError()
    for form in root.xpath("//form"):
        if ("login" in form.get("action", "").lower()
                or any(t.lower() == "password" for t in form.xpath(".//input/@type"))):
            raise AuthRequiredError()
    for body in root.xpath(BODY_XPATH):
        visible = "".join(body.xpath(".//text()[not(ancestor::script or ancestor::style)]"))
        if re.fullmatch(r"(?:(?:您)?(?:尚)?未登录[，,。！!]?)?(?:请先登录|请登录|未登录|登录已过期|"
                        r"(?:请先|请)?登录后(?:方可|才能|可)?(?:查看|阅读)全文)[！!。]*(?:(?:立即|点击)?登录)?",
                        re.sub(r"\s+", "", visible)):
            raise AuthRequiredError()
    for refresh in root.xpath('//meta[@http-equiv]/@content'):
        if re.search(r"url\s*=.*(?:login|oauth|sso|token=|ticket=)", refresh, re.I):
            raise AuthRequiredError()
    scripts = root.xpath("//script/text() | //body/@onload")
    script = "\n".join(scripts)
    if re.search(r"\bdocument\s*\.\s*cookie\s*=(?!=)", script) or AUTH_SCRIPT.search(_executable(script)):
        raise AuthRequiredError()

    if standalone:
        if re.search(r"未登录|请先登录|请登录后|登录已过期", shell) or shell in ("登录", "请登录"):
            raise AuthRequiredError()
        if root.xpath('//title[normalize-space(.)="登录" or contains(.,"用户登录") or contains(.,"未登录")]'):
            raise AuthRequiredError()


def checked_document(text):
    _check_response(text)
    try:
        root = html.document_fromstring(text)
    except (etree.ParserError, ValueError):
        root = html.document_fromstring("<html></html>")
    _check_auth(root)
    return root


def _title(value):
    text = re.sub(r"</?(?:em|b|font|span|strong|mark)\b[^>]*>", "", unescape(value or ""), flags=re.I)
    return re.sub(r"[\s\u200b-\u200f\u2060\ufeff]", "", unicodedata.normalize("NFKC", text))


def _titles_match(record, parsed):
    expected, main = _title(record.title_raw), _title(parsed.title)
    if not expected or not main:
        return False

    def variants(title):
        result = {title}
        for match in re.finditer(r"^【([^】]+)】|\(([^()]+)\)$", title):
            label = match[1] or match[2]
            if re.search(r"[上下中]篇?$|版$|[一二三四五六七八九十\d]", label):
                continue
            if label == _title(parsed.section) or label in {"人文茶座", "人民论坛", "今日谈", "民生观"}:
                result.add(title[:match.start()] + title[match.end():])
        return result - {""}

    intro, sub = _title(parsed.intro_title), _title(parsed.subtitle)
    expected_titles = variants(expected)
    return any(left + title + right in expected_titles
               for left in ("", intro) for right in ("", sub) for title in variants(main))


def _date(value):
    match = re.search(r"(\d{4})[-年./]?(\d{1,2})[-月./]?(\d{1,2})", re.sub(r"\s+", "", value))
    return date(*map(int, match.groups())).isoformat() if match else value


def _edition(value):
    number = re.sub(r"\s+", "", value).removeprefix("第").removesuffix("版")
    if number.isdecimal():
        return int(number) or None
    digits = "一二三四五六七八九"
    if len(number) == 1 and number in digits:
        return digits.index(number) + 1
    if re.fullmatch(f"[{digits}]?十[{digits}]?", number):
        tens, units = number.split("十")
        return (digits.index(tens) + 1 if tens else 1) * 10 + (digits.index(units) + 1 if units else 0)
    return None


def _url_ids(url):
    parts = urlsplit(url)
    ids = {value for key, values in parse_qs(parts.query).items()
           if key.replace("_", "").lower() in ("id", "articleid", "docid", "contentid", "newsid")
           for value in values}
    match = re.fullmatch(r"/rmrb/(\d{8}/\d+/([\w-]+))_page/?", parts.path)
    if match:
        ids.add(match[2])
    return ids, match[1] if match else None


def _article_scope(root):
    # A legacy .article may be a body inside the detail, never a sibling or another story.
    candidates = root.find_class("div_detail") or root.xpath("//main") or root.xpath("//article") or root.find_class("article")
    if len(candidates) != 1:
        return None
    scope = candidates[0]
    bodies = root.xpath(BODY_XPATH)
    for node in set(root.xpath("//article | //main") + root.find_class("article")):
        if node is scope or node in scope.iterancestors():
            continue
        if (scope not in node.iterancestors() or node.xpath(".//h1|.//h2|.//h3") or node.find_class("title")
                or node.find_class("sha_left") or node.tag != "div" or bodies):
            return None
        bodies.append(node)
    if len(bodies) != 1 or scope not in bodies[0].iterancestors():
        return None
    body = bodies[0]
    if "article" in scope.classes and "article" in body.classes:
        return None
    if any(parent.tag in ("aside", "footer", "nav") for parent in body.iterancestors()):
        return None
    titles = scope.find_class("title") or [node for node in scope.xpath(".//h1|.//h2|.//h3")
                                          if not {"intro_title", "subtitle", "sub_title"}.intersection(node.classes)]
    labels = scope.find_class("sha_left")
    if len(titles) != 1 or not labels or any(
            node is body or body in node.iterancestors() or node in body.iterancestors() for node in titles + labels):
        return None
    return scope, body


def _identity_errors(root, scope, body, record, parsed, final_url, index_url):
    labels = [node.text_content() for node in root.find_class("sha_left")]
    # Aggregate inline markup in datelines without treating article quotations as metadata.
    metadata = [node.text_content() for node in body.xpath("preceding::* | following::*")]
    metadata.extend(body.xpath("ancestor::*/text()"))
    for label in metadata:
        text = re.sub(r"^来源[：:]\s*", "", label.strip())
        if re.match(r"[【《]?\s*[\u4e00-\u9fff]+报\s*[》】]?\s*\d{4}\s*年", text):
            labels.append(text)
    for label in labels:
        prefix = re.split(r"\d{4}\s*年", label, 1)[0].strip(" 【】《》\t\r\n")
        if prefix and prefix not in ("人民日报", "人民数据") and (
                PAPER_DATE.search(label) or re.search(r"报|网|刊|社|新闻|海外版", prefix)):
            yield "publisher_mismatch"
        for match in PAPER_DATE.finditer(label):
            if record.date_raw and date(*map(int, match.groups())).isoformat() != _date(record.date_raw):
                yield "date_mismatch"
        for number in PAPER_EDITION.findall(label):
            if record.edition_raw and _edition(number) != _edition(record.edition_raw):
                yield "edition_mismatch"
    for meta in root.xpath("//meta[@content]"):
        keys = {meta.get(attr, "").strip().lower() for attr in ("name", "property")}
        value = meta.get("content").strip("《》 ")
        if keys.intersection(("source", "publisher", "og:site_name", "article:publisher", "paper")):
            if value and value not in ("人民日报", "人民数据"):
                yield "publisher_mismatch"
    if any(re.search(r"海外版|人民网|[【《]\s*(?!人民日报)[\u4e00-\u9fff]+报", label) for label in labels):
        yield "publisher_mismatch"
    if not _titles_match(record, parsed):
        yield "title_mismatch"
    for name, expected, actual, normalize in (
        ("date", record.date_raw, parsed.published_at_raw, _date),
        ("edition", record.edition_raw, parsed.edition, _edition),
    ):
        if not expected or not actual or not normalize(actual):
            yield name + "_mismatch"
        elif expected and actual and normalize(expected) != normalize(actual):
            yield name + "_mismatch"
    if (parsed.carrier != "newspaper" or parsed.source_raw != "人民日报"
            or (record.publisher_raw or "").strip() not in ("", "人民日报")):
        yield "publisher_mismatch"
    expected, path = _url_ids(record.detail_url)
    if index_url:
        original_ids, original_path = _url_ids(index_url)
        expected.update(original_ids)
        path = path or original_path
    if record.provider_id.startswith("rmrb:") and not record.provider_id.startswith("rmrb:hash:"):
        path = record.provider_id[5:]
    if path:
        expected.add(path.rsplit("/", 1)[-1])

    if not expected and record.provider_id and not record.provider_id.startswith("rmrb:hash:"):
        expected.add(record.provider_id)
    links = root.xpath('//meta[@property="og:url"]/@content')
    links.extend(link.get("href") for link in root.xpath("//link[@href and @rel]")
                 if "canonical" in link.get("rel").lower().split())
    for comment in root.xpath("//head//comment() | //body/comment() | /comment() | "
                              "//*[contains(concat(' ',normalize-space(@class),' '),' div_detail ')]/comment()"):
        text = comment.text or ""
        if not re.search("上一篇|下一篇|推荐|导航", text) and (match := CANONICAL.search(text)):
            links.append("/rmrb/" + match[1] + "_page")
    actual = set(scope.xpath("ancestor-or-self::*[self::main or self::article]/@data-article-id | @data-article-id"))
    actual.update(node.get("data-article-id") for node in root.xpath(BODY_XPATH) + root.find_class("article")
                  if "data-article-id" in node.attrib)
    for meta in root.xpath("//meta[@content]"):
        key = (meta.get("name") or meta.get("property") or "").lower()
        if key in ("articleid", "article-id", "article:id", "docid", "doc-id"):
            actual.add(meta.get("content"))
    for link in links:
        absolute = urljoin(ORIGIN, link)
        parts = urlsplit(absolute)
        if parts.hostname not in ("data.people.com.cn", "paper.people.com.cn") or not parts.path.startswith("/rmrb/"):
            yield "publisher_mismatch"
        ids, current_path = _url_ids(absolute)
        if path and current_path and path != current_path:
            yield "id_mismatch"
        actual.update(ids)
    final_ids, final_path = _url_ids(final_url)
    if urlsplit(final_url).hostname not in ("data.people.com.cn", "paper.people.com.cn"):
        yield "publisher_mismatch"
    if (path and final_path and path != final_path) or len(expected | actual | final_ids) > 1 or (
            not expected.intersection(actual)):
        yield "id_mismatch"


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

    def __init__(self, *, config=None, archive=None, transport=None, cdp_url=None, abort_check=None,
                 cdp_fetch_mode=None):
        cfg = config or load_config()
        self.settings = cfg.newspapers[self.source_id]
        self.templates = cfg.templates
        self.html_dir = cfg.paths.html_dir
        self.archive = archive
        self.transport = transport
        self.cdp_url = cdp_url
        mode = self.settings.get("cdp_fetch_mode", "browser") if cdp_fetch_mode is None else cdp_fetch_mode
        if mode not in ("browser", "cookies"):
            raise ValueError("Expected browser or cookies for cdp_fetch_mode")
        self.cdp_fetch_mode = mode if cdp_url and transport is None else "cookies"
        self._stack = AsyncExitStack()
        self._page = None
        self._keep_page_open = False
        self.client = None
        self.cookie_generation = 0
        self.failed_generation = None
        self.cookie_lock = asyncio.Lock()
        self.abort_check = abort_check
        self.defer_detail_archive = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        await self.aclose()

    async def aclose(self):
        if self._page is not None and not self._keep_page_open:
            with suppress(Exception):
                await self._page.close()
        self._page = None
        self._keep_page_open = False
        await self._stack.aclose()
        if self.client is not None:
            await self.client.aclose()
            self.client = None
            self.cookie_generation = 0
            self.failed_generation = None

    def _check_abort(self):
        if self.abort_check and self.abort_check():
            raise RuntimeError("People Daily request aborted")

    def _archive(self, raw, coding, index):
        self._check_abort()
        archive = self.archive or HtmlArchive(self.html_dir / "index" if index else self.html_dir)
        archive.write_bytes(raw, coding)

    def capabilities(self):
        return PeopleDailyCapabilities(supports_date_filter=True, supports_sort=True,
                                       page_size=self.settings["page_size"], supports_direct_fulltext=True)

    async def _sync_cookies(self):
        try:
            async with async_playwright() as pw:
                browser = await pw.chromium.connect_over_cdp(self.cdp_url)
                cookies = await browser.contexts[0].cookies([self.settings["search_url"], ORIGIN + "/rmrb/pd.html"])
        except Exception:
            raise AuthRequiredError("CDP connection failed", reason="cdp_connect_failed") from None
        jar = self.client.cookies.jar
        jar.clear()
        for c in cookies:
            domain = c["domain"]
            if domain not in ("data.people.com.cn", ".data.people.com.cn", ".people.com.cn"):
                continue
            jar.set_cookie(Cookie(0, c["name"], c["value"], None, False, domain,
                                  domain.startswith("."), domain.startswith("."), c["path"], True,
                                  c.get("secure", False), None, True, None, None, {}))

    async def _refresh(self, generation):
        async with self.cookie_lock:
            self._check_abort()
            if self.cookie_generation == generation:
                if self.failed_generation == generation:
                    raise AuthRequiredError("CDP connection failed", reason="cdp_connect_failed")
                try:
                    await self._sync_cookies()
                except AuthRequiredError:
                    self.failed_generation = generation
                    raise
                self.cookie_generation += 1

    @staticmethod
    def _check_disconnect(exc):
        if type(exc).__name__ == "TargetClosedError" or re.search(
                r"TargetClosedError|\b(?:connection|browser|context|target|page)\s+"
                r"(?:(?:has been|was|is)\s+)?(?:closed|disconnected)\b", str(exc), re.I):
            raise AuthRequiredError("CDP connection failed", reason="cdp_connect_failed") from None

    async def _navigate(self, url):
        if self._page is None:
            try:
                pw = await self._stack.enter_async_context(async_playwright())
                browser = await pw.chromium.connect_over_cdp(self.cdp_url)
                self._page = await browser.contexts[0].new_page()
            except Exception:
                raise AuthRequiredError("CDP connection failed", reason="cdp_connect_failed") from None
        try:
            result = await self._page.goto(url, wait_until="domcontentloaded")
            if result is None:
                raise ValueError("Missing navigation response")
            try:
                raw = await result.body()
            except Exception as exc:
                self._check_disconnect(exc)
                raw = None
            dom = await self._page.content()
            if not raw:
                raw = dom.encode("utf-8")
            final = self._page.url if isinstance(self._page.url, str) else result.url
            response = httpx.Response(result.status, headers=result.headers, request=httpx.Request("GET", final))
            return response, raw, "identity", dom
        except AuthRequiredError:
            raise
        except Exception as exc:
            self._check_disconnect(exc)
            raise httpx.RequestError("Chrome navigation failed", request=httpx.Request("GET", url)) from None

    async def _get(self, url, *, params=None, probe=False, single=False):
        self._check_abort()
        for candidate in (url, self.settings["search_url"]):
            if not safe_inspect_url(candidate):
                raise AuthRequiredError(inspect_url=candidate)
        if urlsplit(url).hostname != "data.people.com.cn":
            raise ValueError("Unexpected People Daily host")
        full_url = str(httpx.URL(url, params=params)) if params else url
        if not safe_inspect_url(full_url):
            raise AuthRequiredError(inspect_url=full_url)
        try:
            if self.cdp_fetch_mode == "browser":
                return await self._checked(url, params, probe, *await self._navigate(full_url))
            return await self._http_get(url, params, probe, single)
        except AuthRequiredError as exc:
            exc.inspect_url = full_url
            if self._page is not None and exc.reason != "cdp_connect_failed":
                self._keep_page_open = True
                with suppress(Exception):
                    await self._page.bring_to_front()
            raise

    async def _http_get(self, url, params, probe, single):
        if self.client is None:
            self.client = httpx.AsyncClient(transport=self.transport)
        if self.cdp_url and not self.cookie_generation:
            await self._refresh(0)
        generation = self.cookie_generation
        try:
            return await self._request(url, params, probe)
        except AuthRequiredError as exc:
            # Only the legacy probe supports a cookie refresh and replay.
            if not probe or single or not self.cdp_url or exc.reason != "login_expired":
                raise
            await self._refresh(generation)
            return await self._request(url, params, probe)

    async def _request(self, url, params, probe):
        self._check_abort()
        headers = {
            "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                           "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"),
            "Accept-Language": "zh-CN,zh;q=0.9",
            "Accept-Encoding": "identity",
            "Referer": self.settings["search_url"],
        }
        async with self.client.stream("GET", url, params=params, headers=headers) as response:
            if response.is_stream_consumed:
                raw, coding = response.content, "identity"
            else:
                raw = b"".join([chunk async for chunk in response.aiter_raw()])
                coding = response.headers.get("Content-Encoding", "identity")
        return await self._checked(url, params, probe, response, raw, coding)

    async def _checked(self, url, params, probe, response, raw, coding, dom=None):
        self._check_abort()
        code = response.status_code
        location = response.headers.get("location", "")
        final = str(response.url)
        transient = code in (408, 418, 429) or code >= 500
        try:
            redirect = location + " " + response.url.path
            if re.search(r"validatecode|captcha", redirect, re.I):
                raise AuthRequiredError(VERIFICATION, reason="captcha_required")
            if code == 403:
                raise AuthRequiredError("HTTP 403", reason="access_denied")
            if has_credentials(final) or has_credentials(location):
                raise AuthRequiredError()
            if code == 401 or re.search(r"login|sign[-_]?in|oauth|sso|token=|ticket=", redirect, re.I):
                raise AuthRequiredError("HTTP 401" if code == 401 else "Login redirect")
            if response.is_redirect:
                response.raise_for_status()
            if dom is not None:
                checked_document(dom)
            try:
                data = decompress_http_body(raw, coding)
            except ValueError:
                if response.is_error:
                    response.raise_for_status()
                raise
            text = data.decode("utf-8-sig", errors="replace")
            root = checked_document(text)
        except AuthRequiredError as exc:
            if transient:
                raise httpx.HTTPStatusError("Temporary HTTP error", request=httpx.Request("GET", url),
                                            response=response) from None
            exc.status_code = code
            raise
        if not probe and params is None and self.defer_detail_archive and response.is_error:
            response.extensions["detail_result"] = DetailResult(
                url, None, raw, coding, response.status_code, str(response.url))
        elif not probe and (params is not None or not self.defer_detail_archive):
            await asyncio.to_thread(self._archive, raw, coding, params is not None)
        response.raise_for_status()
        if "\ufffd" in text:
            if params is not None or probe or not self.defer_detail_archive:
                data.decode("utf-8-sig")
            else:
                root = html.document_fromstring("<html></html>")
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
        label = info[0].text_content() if info else ""
        match, number = PAPER_DATE.search(label), PAPER_EDITION.search(label)
        if not links or not links[0].get("href") or not match or not number:
            raise ValueError("Incomplete People Daily search item")
        year, month, day = map(int, match.groups())
        published = date(year, month, day).isoformat()
        page = _edition(number[1])
        if not page:
            raise ValueError("Invalid paper edition")
        edition = f"{page:02d}版"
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

    async def _search(self, keyword, window, state, *, probe=False, single=False):
        number = state.get("page_no", 1)
        if number < 1:
            raise ValueError("Invalid page number")
        qs = json.dumps(build_qs(keyword, window), ensure_ascii=False, separators=(",", ":"))
        params = dict(type=1, qs=qs, tr="A", pageNo=number, pageSize=self.settings["page_size"])
        root, *_ = await self._get(self.settings["search_url"], params=params, probe=probe, single=single)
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

    async def check_access(self, target, page_no=1, *, index_url=None):
        """Validate one page without archiving, refreshing cookies or advancing a cursor."""
        if isinstance(target, Window):
            await self._search(target.keyword, target, {"page_no": page_no}, probe=True, single=True)
        else:
            result = await self.resolve_detail(target, index_url=index_url, check_only=True)
            if result.parse_result.quality_status != "accepted":
                raise ValueError("Unconfirmed People Daily article")
            return result

    def _parse(self, root, record, final_url=None, index_url=None):
        direct = urlsplit(record.detail_url).path == "/rmrb/pd.html"
        _clean(root)
        scope = root
        if direct:
            selected = _article_scope(root)
            if not selected:
                return ParseResult("template", "1", quality_status="needs_review", quality_warnings=["template_miss"])
            scope, body = selected
        fragment = html.tostring(scope, encoding="unicode", with_tail=False)
        parsed = parse_html(fragment, record.detail_url, None if direct else record.title_raw, self.templates)
        containers = [scope] if direct else root.find_class("div_detail") or [root]
        if direct:
            if "template_miss" in parsed.quality_warnings and (
                    body.get("id") == "articleContent" or "article" in body.classes):
                # The scoped fragment has exactly one candidate. Keep its original HTML.
                selector = ('//*[@id="articleContent"]' if body.get("id") == "articleContent" else
                            '//div[contains(concat(" ",normalize-space(@class)," ")," article ")]')
                fallback = [dict(tpl, match_xpath=selector, body_xpath=selector) for tpl in self.templates
                            if tpl["id"] == "people_daily_variant"]
                if fallback:
                    parsed = parse_html(fragment, record.detail_url, None, fallback)
            for field, name in (("intro_title", "intro_title"), ("subtitle", "subtitle"),
                                ("author_raw", "author"), ("title", "title")):
                nodes = scope.find_class(name)
                if not nodes and field == "title":
                    nodes = [n for tag in ("h1", "h2", "h3") for n in scope.iter(tag)
                             if not {"intro_title", "subtitle", "sub_title"}.intersection(n.classes)]
                if nodes and not getattr(parsed, field):
                    setattr(parsed, field, nodes[0].text_content().strip())
        for info in containers:
            labels = info.find_class("sha_left")
            if not labels:
                continue
            label = " ".join(node.text_content() for node in labels)
            if "海外版" in label:
                parsed.source_raw = "人民日报海外版" if "人民日报" in label else "海外版"
            elif "人民网" in label:
                parsed.source_raw = "人民网"
            elif re.match(r"\s*[【《]?\s*人民日报\s*[》】]?\s*\d{4}\s*年", label):
                parsed.source_raw = "人民日报"
            elif match := re.match(r"\s*【\s*(.+?)\s*(?=\d{4}\s*年)", label, re.S):
                parsed.source_raw = match[1].strip()
            if match := PAPER_DATE.search(label):
                parsed.published_at_raw = date(*map(int, match.groups())).isoformat()
            if match := re.search(r"第\s*([^版】]+)版", label) or PAPER_EDITION.search(label):
                number = _edition(match[1])
                parsed.edition = f"{number:02d}版" if number else match[0]
                section = label[match.end():].strip(" 】）)")
                if section:
                    parsed.section = section
            elif "版" in label and record.edition_raw:
                parsed.edition = label
            break
        publisher = parsed.source_raw or record.publisher_raw
        parsed.carrier = self.validate_carrier(replace(record, publisher_raw=publisher))
        published = parsed.published_at_raw or ""
        if re.fullmatch(r"\d{4}-\d{1,2}-\d{1,2}", published):
            parsed.published_at_raw = date(*map(int, published.split("-"))).isoformat()
        if parsed.edition and parsed.edition.isdecimal():
            parsed.edition = f"{int(parsed.edition):02d}版"
        if direct:
            errors = list(dict.fromkeys(_identity_errors(root, scope, body, record, parsed,
                                                        final_url or record.detail_url, index_url)))
            if record.summary_raw and _title(parsed.body_text) == _title(record.summary_raw):
                errors.append("summary_only")
            if errors or not parsed.body_text.strip() or parsed.quality_status != "accepted":
                parsed.quality_status = "needs_review"
                parsed.quality_warnings.extend(errors)
        return parsed

    def parse_article_html(self, html_text, url, index_title=None, *, record=None, index_url=None):
        root = checked_document(html_text)
        return self._parse(root, record or IndexRecordInput("", index_title or "", detail_url=url), url, index_url)

    async def resolve_detail(self, record: IndexRecordInput, *, index_url=None, check_only=False) -> DetailResult:
        url = record.detail_url
        parts = urlsplit(url or "")
        if (parts.hostname != "data.people.com.cn" or parts.path != "/rmrb/pd.html"
                or parts.scheme != "https" or self.validate_carrier(record) != "newspaper"):
            raise ValueError("Expected a People Daily database detail")
        root, raw, coding, response = await self._get(url, probe=check_only, single=check_only)
        try:
            parsed = await asyncio.to_thread(self._parse, root, record, str(response.url), index_url)
        except (OSError, MemoryError):
            raise
        except Exception as exc:
            parsed = ParseResult("people_daily", "1", quality_status="needs_review",
                                 quality_warnings=["parse_error", type(exc).__name__])
        return DetailResult(url, None, raw, coding, response.status_code, str(response.url), parsed)
