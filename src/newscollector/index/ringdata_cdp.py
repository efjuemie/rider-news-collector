"""Observe browser traffic only. Never replay requests or persist raw CDP responses."""
import asyncio
import json
import os
import random
import re
import stat
import subprocess
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import parse_qsl, quote, unquote, urljoin, urlsplit

from playwright.async_api import Error, TimeoutError as PlaywrightTimeout, async_playwright

from ..config import load_config
from .base import IndexPageResult, IndexRecordInput
from .importer import safe_inspect_url, valid_url

CDP = "http://127.0.0.1:9222"
OUT = Path("data/diagnostics/ringdata_inspect.json")
MISSING = "需先运行 inspect-ringdata 并填充实测配置"
SENSITIVE = re.compile(
    r"cookie|authorization|bearer|token|session|passw|passwd|secret|credential|api.?key|"
    r"phone|mobile|e.?mail|user|student|account|学号|手机|邮箱|密码|姓名|用户名|身份证|"
    r"\bsid\b|\buid\b|[\w.+-]+@|(?:\d[ -]?){6,}|[A-Za-z0-9_-]{32,}", re.I)
LOGIN = re.compile(r"carsi|(?:^|[./?#=&_-])(?:login|sign-?in|sso)(?:[./?#=&_-]|$)", re.I)
AUTH_MESSAGE = re.compile(r"未登录|请先登录|登录.{0,4}(失效|过期)|unauthorized|not logged in|login required", re.I)


class AuthRequiredError(RuntimeError):
    status = "waiting_auth"

    def __init__(self, message="waiting_auth 请在独立 Chrome 完成登录", *,
                 reason: str = "login_expired", status_code: int | None = None,
                 inspect_url: str | None = None, article_title: str | None = None):
        super().__init__(message)
        self.reason = reason
        self.status_code = status_code
        self.inspect_url = safe_inspect_url(inspect_url)
        self.inspect_url_rejected = inspect_url is not None and self.inspect_url is None
        self.article_title = article_title


class PageDriftError(RuntimeError):
    status = "needs_review"


class LocationError(RuntimeError):
    pass


DIAGNOSTIC_FIELDS = set("""
    status url failure_count http_status last_error captured_xhr_urls errors late_responses
    first second detail comparison pagination_changes before after dom responses
    reported_hits links rows paragraphs external_links text_length article_body pagination format
    original_url_present metadata_present reference_content_present
    paths arrays path length keys url_candidates long_text_candidates start_observed
    end_observed count_candidates
""".split())
MESSAGES = {"succeeded", "needs_review", "waiting_auth", "html", str(AuthRequiredError()),
            "页面定位连续失败两次", "响应异常", "body_timeout", "body_error", "capture_timeout"}
STRUCTURE = {"paths", "path", "keys", "url_candidates", "long_text_candidates"}


def redact_diagnostic_payload(obj, field=""):
    if isinstance(obj, dict):
        if any(SENSITIVE.search(str(obj.get(k, ""))) for k in ("name", "key", "header")):
            return "[redacted]"
        clean = {}
        for k, value in obj.items():
            if not isinstance(k, str) or SENSITIVE.search(k):
                continue
            if field in ("pagination", "before", "after", "count_candidates"):
                if not re.fullmatch(r"from|page(?:size|no|num|number|index)?|size|limit|offset|start|current|total(?:count|hits)?|count|hits", k, re.I):
                    continue
                if type(value) is not int:
                    continue
            elif k not in DIAGNOSTIC_FIELDS:
                continue
            clean[k] = redact_diagnostic_payload(value, k)
        return clean
    if isinstance(obj, (list, tuple)):
        if (field != "captured_xhr_urls" and len(obj) == 2 and isinstance(obj[0], str)
                and SENSITIVE.search(unquote(obj[0]))):
            return "[redacted]"
        return [redact_diagnostic_payload(x, field) for x in obj[:20]]
    if isinstance(obj, str):
        if field in ("url", "captured_xhr_urls"):
            return _safe_url(obj)
        if (field in STRUCTURE and not SENSITIVE.search(obj)
                and re.fullmatch(r"[A-Za-z][a-zA-Z0-9.\[\]]{0,95}", obj.replace("<dynamic_key>", "x"))):
            return obj
        return obj if obj in MESSAGES else "[redacted]"
    return obj if obj is None or isinstance(obj, int) and abs(obj) < 1000000 else "[redacted]"


def _safe_url(url):
    try:
        parts = urlsplit(url)
    except ValueError:
        return "[redacted]"
    if parts.scheme not in ("http", "https") or not parts.hostname or SENSITIVE.search(parts.hostname):
        return "[redacted]"
    segments = unquote(parts.path).split("/")
    identities = {"profile", "user", "users", "account", "member"}
    for i, segment in enumerate(segments):
        if i and segments[i - 1].lower() in identities:
            segments[i] = "<redacted>"
        elif segment.lower() not in identities:
            if SENSITIVE.search(segment):
                return "[redacted]"
            if not re.fullmatch(r"[a-zA-Z._-]*", segment):
                segments[i] = "_"
    path = "/".join(segments)
    return f"{parts.scheme}://{parts.hostname or ''}{path}"[:180]


def _search(keyword, start, end):
    return (f"https://www.ringdata.com/news/result?keywords={quote(keyword)}&featureDatabase=&media="
            f"&startTime={start}&endTime={end}&sortType=1")


def _get(data, path):
    if path is None:
        return None
    for key in path.split(".") if path else ():
        if isinstance(data, dict):
            data = data.get(key)
        elif isinstance(data, list) and key.isdigit() and int(key) < len(data):
            data = data[int(key)]
        else:
            return None
    return data


def _params(response):
    params = dict(parse_qsl(urlsplit(response.url).query))
    body = response.request.post_data
    if body:
        try:
            fields = json.loads(body)
        except ValueError:
            fields = dict(parse_qsl(body))
        if isinstance(fields, dict):
            params.update(fields)
    return params


def browser_profile(root, profile, port=None):
    local = root / ".local"
    path = Path(os.path.abspath(root / profile))
    if local not in path.parents:
        raise ValueError("Browser profile must be inside the project .local directory")
    legacy = local / "chrome-profile"
    if legacy in path.parents:
        raise ValueError("Browser profile cannot be inside the legacy profile")
    if path != legacy and port == 9222:
        raise ValueError("Port 9222 is reserved for the legacy browser profile")
    current = root
    for part in path.relative_to(root).parts:
        current /= part
        try:
            info = current.lstat()
        except FileNotFoundError:
            break
        if (not stat.S_ISDIR(info.st_mode) or
                getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise ValueError("Linked or invalid browser profile")
    if path.resolve() != path:
        raise ValueError("Linked browser profile")
    return path


def profile_args(root, profile, port=None):
    if profile is None:
        return []
    path = browser_profile(root, profile, port)
    if path == root / ".local/chrome-profile":
        return []
    return ["-ProfileDir", str(path), "-AllowCustomProfile"]


def verify_cdp(url, profile=None):
    match = re.fullmatch(r"http://127\.0\.0\.1:(\d{1,5})/?", url)
    if not match or not 1 <= int(match[1]) <= 65535:
        raise ValueError("Expected project CDP on http://127.0.0.1:<port>")
    root = Path(__file__).resolve().parents[3]
    script = root / "scripts/launch_chrome_win.ps1"
    flags = profile_args(root, profile, int(match[1]))
    try:
        result = subprocess.run(["powershell.exe", "-NoProfile", "-File", str(script),
                                 "-Port", match[1], "-RequireRunning", *flags],
                                capture_output=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        raise ValueError("Cannot verify project CDP ownership") from None
    if result.returncode:
        raise ValueError("Project CDP unavailable or profile ownership unverified")


@asynccontextmanager
async def _session(cdp_url, browser, page, timeout):
    async with AsyncExitStack() as stack:
        if page is None:
            if browser is None:
                await asyncio.to_thread(verify_cdp, cdp_url)
                pw = await stack.enter_async_context(async_playwright())
                browser = await pw.chromium.connect_over_cdp(cdp_url)
            page = await browser.contexts[0].new_page()
            stack.push_async_callback(page.close)
        capture = Capture(page, timeout)
        page.on("response", capture.receive)
        stack.callback(page.remove_listener, "response", capture.receive)
        yield capture


class ResponseError(RuntimeError):
    pass


def _check_payload(data, root=True):
    if isinstance(data, str) and AUTH_MESSAGE.search(data):
        raise AuthRequiredError()
    if isinstance(data, list):
        for item in data:
            _check_payload(item, False)
    if isinstance(data, dict):
        for key, value in data.items():
            # News prose may itself quote login notices. Check the error envelope separately.
            if (key in ("content", "title", "ctHighLight") and isinstance(value, str)
                    and ("pub_time" in data or "url" in data or "mediaName" in data)):
                continue
            if isinstance(value, (dict, list, str)):
                _check_payload(value, False)
            if re.search("code|status|error|message|msg|reason", key, re.I):
                if (str(value) == "401" or AUTH_MESSAGE.search(str(value))
                        or re.fullmatch("not[_-]?login|unauthenticated|login[_-]?required", str(value), re.I)):
                    raise AuthRequiredError()
        if root and any(str(v).lower() not in ("0", "200", "ok", "success", "succeeded", "true")
                        for k, v in data.items() if k.lower() in ("code", "status", "statuscode")):
            raise ResponseError("响应异常")
        if (data.get("success") is False or data.get("error") or
                any(re.fullmatch(r"[45][0-9]{2}|-\d+(?:\.\d+)?|failed|error", str(v), re.I) for k, v in data.items()
                    if k.lower() in ("code", "status", "statuscode"))):
            raise ResponseError("响应异常")


class Capture:
    def __init__(self, page, timeout):
        self.page = page
        self.timeout = timeout * 1000
        self.responses = asyncio.Queue()
        self.errors = []
        self.all_errors = []
        self.late_responses = 0
        self.probes = {}
        self.advanced = False
        self.budget = timeout
        self.body_timeout = min(3, timeout / 3)
        self.samples = []
        self.urls = []
        self.failed = 0
        self.http_status = None
        self.evidence = {}
        self.listed_urls = set()
        self.pagination = {}
        self.auth = False

    def receive(self, response):
        resource = response.request.resource_type
        if resource == "document":
            frame = getattr(response, "frame", None)
            main_frame = getattr(self.page, "main_frame", None)
            if frame is not None and main_frame is not None and frame != main_frame:
                return
            if LOGIN.search(response.url.split("?")[0]):
                self.auth = True
        if response.status == 401:
            self.http_status = 401
            self.auth = True
        if resource in ("xhr", "fetch", "document"):
            self.responses.put_nowait(response)
            if resource != "document":
                self.urls.append(_safe_url(response.url))

    async def check_auth(self):
        if (self.auth or LOGIN.search(self.page.url.split("?")[0])
                or await self.page.locator('input[type="password"]').first.is_visible()):
            raise AuthRequiredError()

        authenticated = self.probes.get("authenticated")
        if authenticated and not await self.page.locator(authenticated).first.is_visible():
            raise AuthRequiredError()

    async def require_results(self):
        ready = self.probes.get("results_ready")
        empty = self.probes.get("no_results")
        if ready and not await self.page.locator(ready).first.is_visible():
            if not empty or not await self.page.locator(empty).first.is_visible():
                raise LocationError("结果未就绪")

    async def perform(self, action):
        if not self.responses.empty():
            previous = len(self.samples)
            await self.collect()
            self.late_responses += len(self.samples) - previous
        self.samples.clear()
        self.all_errors.extend(self.errors)
        self.errors.clear()
        self.http_status = None
        result = await action()
        if result is not None and not self.auth:
            self.http_status = result.status
            if result.status == 401:
                raise AuthRequiredError()
            if result.status >= 400:
                raise ResponseError("响应异常")
        if self.auth:
            raise AuthRequiredError()
        await self.page.wait_for_timeout(400)
        with suppress(PlaywrightTimeout):
            await self.page.wait_for_load_state("networkidle", timeout=self.timeout)
        await self.collect()

    async def _consume(self):
        while True:
            try:
                response = await asyncio.wait_for(self.responses.get(), min(0.06, self.budget / 5))
            except TimeoutError:
                return
            if self.auth or response.status == 401:
                raise AuthRequiredError()
            if response.status >= 400:
                self.http_status = response.status
                raise ResponseError("响应异常")
            html = "html" in response.headers.get("content-type", "").lower()
            try:
                if html:
                    if response.request.resource_type != "document":
                        text = await asyncio.wait_for(response.text(), self.body_timeout)
                        if re.search(r"""<input\b[^>]*type\s*=\s*['"]?password\b""", text, re.I):
                            raise AuthRequiredError()
                    data = None
                else:
                    data = await asyncio.wait_for(response.json(), self.body_timeout)
            except AuthRequiredError:
                raise
            except TimeoutError:
                self.errors.append("body_timeout")
                continue
            except Exception:
                # Browser/decoder exceptions may include private response content.
                self.errors.append("body_error")
                continue
            _check_payload(data)
            self.samples.append((response, data))

    async def collect(self):
        async def drain():
            await self._consume()
            await self.check_auth()
            if not self.responses.empty():
                await self._consume()
        try:
            await asyncio.wait_for(drain(), self.budget)
        except TimeoutError:
            self.errors.append("capture_timeout")
            if self.auth:
                raise AuthRequiredError()
            # Never allow a flooded queue to bypass the login probe.
            await asyncio.wait_for(self.check_auth(), min(1, self.budget))

    async def locate(self, operation):
        for attempt in (1, 2):
            try:
                value = await operation()
                self.failed = 0
                return value
            except (Error, TimeoutError, LocationError):
                if self.auth or LOGIN.search(self.page.url.split("?")[0]):
                    raise AuthRequiredError()
                self.failed = attempt
                if attempt == 2:
                    raise LocationError("页面定位连续失败两次") from None

    async def diagnostic(self, status, message):
        return redact_diagnostic_payload(dict(
            status=status, url=self.page.url, errors=self.all_errors + self.errors, failure_count=self.failed,
            late_responses=self.late_responses + self.responses.qsize(),
            http_status=self.http_status, last_error=message, captured_xhr_urls=self.urls[-12:]))

    def goto(self, url):
        return self.perform(lambda: self.page.goto(url, timeout=self.timeout, wait_until="domcontentloaded"))

    async def advance(self, selector):
        if self.advanced:
            await self.collect()
            return
        button = (self.page.locator(selector) if selector else
                  self.page.get_by_text(re.compile(r"^\s*(下一页|下页|Next|›|»)\s*$", re.I)))

        async def click():
            # A timeout can occur after dispatch. Only resample this page on retry.
            self.advanced = True
            with suppress(PlaywrightTimeout, TimeoutError):
                await button.first.click(timeout=self.timeout)
        await self.perform(click)


def _emit(report):
    text = json.dumps(report, ensure_ascii=False, separators=(",", ":"))
    print(text)
    return text


def _link(base, value, internal=False):
    if not isinstance(value, str) or not value.strip():
        return None
    url = urljoin(base, value)
    parts = urlsplit(url)
    host = parts.hostname or ""
    if parts.scheme not in ("http", "https") or not host or parts.username:
        return None
    if internal and not (host == "ringdata.com" or host.endswith(".ringdata.com")):
        return None
    return url


def _matches(response, mapping, pattern="url_pattern"):
    return (mapping.get(pattern) and re.search(mapping[pattern], response.url)
            and (not mapping.get("method") or response.request.method == mapping["method"]))


def _detail_link(row, mapping):
    fields = mapping.get("fields") or {}
    provider_id = _get(row, fields.get("provider_id"))
    template = mapping.get("detail_url_template")
    if template and provider_id is not None and str(provider_id).strip():
        return template.format(id=quote(str(provider_id), safe=""))
    return _get(row, fields.get("detail_url"))


async def _search_page(cap, url, mapping, selectors):
    await cap.goto(url)
    await cap.require_results()
    option = selectors.get("page_size_option")
    if not option:
        return
    for response, data in reversed(cap.samples):
        if not _matches(response, mapping):
            continue
        size = _number(_params(response).get(mapping["page_size_param"]))
        total = _number(_get(data, mapping["total_path"]))
        if not size or size >= mapping["max_page_size"] or not total or total <= size:
            return
        dropdown = cap.page.locator(selectors["page_size_select"]).first
        if not await dropdown.is_visible():
            return
        await dropdown.click(timeout=cap.timeout)
        choice = cap.page.get_by_text(option, exact=True).filter(visible=True).first
        await cap.perform(lambda: choice.click(timeout=cap.timeout))
        await cap.require_results()
        return


def _record(values, base):
    if not all(str(values.get(k) if values.get(k) is not None else "").strip()
               for k in ("provider_id", "title_raw")):
        raise LocationError("缺少记录标识或标题")
    fields = {k: str(v) for k, v in values.items() if v is not None}
    fields["original_url"] = _link(base, fields.get("original_url"))
    fields["detail_url"] = _link(base, fields.get("detail_url"), True)
    return IndexRecordInput(**fields)


async def _dom_value(node, spec, link=False):
    if not spec:
        return None
    selector = spec if isinstance(spec, str) else spec.get("selector")
    attr = ("href" if link else None) if isinstance(spec, str) else spec.get("attribute")
    item = node.locator(selector).first if selector else node
    if attr:
        return await item.get_attribute(attr, timeout=3000)
    return await item.inner_text(timeout=3000)


def _number(value):
    if value is not None:
        match = re.search(r"\d+", str(value).replace(",", ""))
        if match:
            return int(match[0])


class RingDataCdpClient:
    """Use as an async context manager. Fetch consecutive pages from page 1.

    xhr: url_pattern (regex), records_path, fields (canonical -> dotted path),
    total_path, page_param, page_size_param, detail_url_pattern, original_url_path.
    selectors: result_rows, fields (canonical -> CSS or {selector, attribute}),
    reported_hits, next_page, original_url. No implicit provider selectors.
    """
    def __init__(self, config=None, *, cdp_url=CDP, browser=None, page=None, sleep=asyncio.sleep):
        cfg = config or load_config()
        self.xhr, self.dom, self.index = cfg.xhr or {}, cfg.selectors, cfg.index
        self.probes = cfg.probes
        self.use_xhr = (self.xhr.get("url_pattern") and self.xhr.get("records_path") is not None
                        and self._mapped(self.xhr))
        self.use_dom = self.dom.get("result_rows") and self._mapped(self.dom)
        if not self.use_xhr and not self.use_dom:
            raise ValueError(MISSING)
        self.sleep = sleep
        self.session_args = cdp_url, browser, page, self.index.page_timeout_seconds
        self.previous = None
        self.detail = None

    @staticmethod
    def _mapped(mapping):
        return all((mapping.get("fields") or {}).get(k) for k in ("provider_id", "title_raw"))

    async def __aenter__(self):
        self.stack = AsyncExitStack()
        self.capture = await self.stack.enter_async_context(_session(*self.session_args))
        self.capture.probes = self.probes
        return self

    async def __aexit__(self, *args):
        await self.stack.aclose()

    async def _extract(self, number):
        cap, x, dom = self.capture, self.xhr, self.dom
        page = cap.page
        if number > 1:
            await cap.require_results()
        if self.use_xhr:
            for response, data in reversed(cap.samples):
                if not _matches(response, x):
                    continue
                rows = _get(data, x["records_path"])
                if not isinstance(rows, list):
                    continue
                total = _number(_get(data, x.get("total_path")))
                params = _params(response)
                size = _number(params.get(x.get("page_size_param")))
                try:
                    records = []
                    for i, row in enumerate(rows):
                        values = {k: _get(row, path) for k, path in x["fields"].items()}
                        values["detail_url"] = _detail_link(row, x)
                        title = (dom.get("fields") or {}).get("title_raw")
                        if not values.get("title_raw") and title and dom.get("result_rows"):
                            items = page.locator(dom["result_rows"])
                            if await items.count() == len(rows):
                                values["title_raw"] = await _dom_value(items.nth(i), title)
                        records.append(_record(values, page.url))
                except LocationError:
                    continue
                if not records:
                    if total != 0 or cap.errors or not 200 <= response.status < 300:
                        continue
                    if dom.get("result_rows") and await page.locator(dom["result_rows"]).count():
                        raise LocationError("列表与零命中响应冲突")
                elif total == 0:
                    raise LocationError("零命中响应包含记录")
                result = self._result(number, records, total, size)
                actual = _number(params.get(x.get("page_param")))
                if actual is not None and actual != number and not self._duplicate(result):
                    raise PageDriftError("响应页码与请求不符")
                return result
        if self.use_dom:
            rows = await page.locator(dom["result_rows"]).all()
            records = []
            for row in rows:
                fields = dict(dom["fields"])
                if dom.get("detail_link"):
                    fields.setdefault("detail_url", dom["detail_link"])
                values = {k: await _dom_value(row, spec, k.endswith("_url"))
                          for k, spec in fields.items() if spec}
                records.append(_record(values, page.url))
            if records:
                total = _number(await _dom_value(page, dom.get("reported_hits")))
                return self._result(number, records, total, _number(dom.get("page_size")))
        empty = self.probes.get("no_results")
        if not self.use_xhr and empty and not cap.errors and await page.locator(empty).first.is_visible():
            return self._result(number, [], 0, None)
        raise LocationError("列表不可解析")

    def _result(self, number, records, total, size):
        if not records and number > 1:
            raise PageDriftError("后续页意外为空")
        size = size or (self.previous.page_size if self.previous else len(records))
        last = total is not None and (number - 1) * size + len(records) >= total
        return IndexPageResult(number, records, last, total, size, not records)

    def _duplicate(self, result):
        return self.previous and self.previous.page_fingerprint == result.page_fingerprint

    async def resolve_detail(self, record):
        if record.original_url or not record.detail_url:
            return record
        x, dom = self.xhr, self.dom
        if not (x.get("detail_url_pattern") and x.get("original_url_path") or dom.get("original_url")):
            raise ValueError(MISSING)
        if not self.detail:
            if self.session_args[2] is not None:
                self.detail = self.capture
            else:
                browser = self.capture.page.context.browser
                self.detail = await self.stack.enter_async_context(
                    _session(None, browser, None, self.index.page_timeout_seconds))
        cap = self.detail

        async def read():
            await self.sleep(random.uniform(*self.index.detail_delay_seconds))
            await cap.goto(record.detail_url)
            for response, data in cap.samples:
                if _matches(response, x, "detail_url_pattern"):
                    url = _get(data, x.get("original_url_path"))
                    if valid_url(url) and not _link(cap.page.url, url, internal=True):
                        return replace(record, original_url=url)
                    if isinstance(data, dict) and not dom.get("original_url"):
                        return record
            url = _link(cap.page.url, await _dom_value(cap.page, dom.get("original_url"), True))
            if not url:
                raise LocationError("详情页缺少原文链接")
            return replace(record, original_url=url)

        try:
            return await cap.locate(read)
        except LocationError:
            _emit(await cap.diagnostic("needs_review", "页面定位连续失败两次"))
            raise

    async def fetch_page(self, keyword, start, end_exclusive, page_no=1, *, detail_limit=None):
        """Accept the repository's half-open range, converting only at the UI boundary."""
        end = date.fromisoformat(str(end_exclusive))
        if end <= date.fromisoformat(str(start)):
            raise ValueError("Empty search window")
        if self.xhr.get("date_inclusive", True):
            end -= timedelta(days=1)
        cap = self.capture
        if page_no == 1:
            self.previous = None
        elif not self.previous or page_no != self.previous.page_no + 1:
            raise ValueError("请按顺序从第 1 页开始")
        elif not self.dom.get("next_page"):
            raise ValueError(MISSING)

        cap.advanced = False

        async def read():
            await self.sleep(random.uniform(*self.index.page_delay_seconds))
            if page_no == 1:
                await _search_page(cap, _search(keyword, start, end), self.xhr, self.dom)
            else:
                await cap.advance(self.dom["next_page"])
            return await self._extract(page_no)

        try:
            result = await cap.locate(read)
            if self._duplicate(result):
                result = await cap.locate(read)
                if self._duplicate(result):
                    raise PageDriftError("重试后相邻页指纹仍相同")
        except LocationError:
            _emit(await cap.diagnostic("needs_review", "页面定位连续失败两次"))
            raise
        records = [await self.resolve_detail(r) if detail_limit is None or i < detail_limit else r
                   for i, r in enumerate(result.records)]
        self.previous = replace(result, records=records)
        return self.previous


# Generic diagnostic vocabulary only. Never use these names as collection mappings.
RECORD_FIELDS = set("""
    id key title headline label name date time publisher media source summary description
    author abstract text content body link url href detail original more articleId newsId
    detailUrl originalUrl publishTime publishedAt
""".split())


def _structure(data, record_arrays=None):
    paths, arrays, links, texts = [], [], [], []

    def walk(value, path, depth, raw_path="", record=False):
        if depth > 7 or len(paths) >= 40:
            return
        paths.append(path)
        if isinstance(value, dict):
            for k, v in list(value.items())[:40]:
                field = k if record and k in RECORD_FIELDS and not SENSITIVE.search(k) else "<dynamic_key>"
                walk(v, f"{path}.{field}" if path else field, depth + 1,
                     f"{raw_path}.{k}" if raw_path else k)
        elif isinstance(value, list):
            row = value[0] if value and isinstance(value[0], dict) else {}
            keys = [k if k in RECORD_FIELDS and not SENSITIVE.search(k) else "<dynamic_key>" for k in row]
            arrays.append(dict(path=path, length=len(value), keys=list(dict.fromkeys(keys))[:20]))
            if row and record_arrays is not None:
                record_arrays[raw_path] = value
            if value:
                walk(value[0], path + "[]", depth + 1, raw_path + "[]", record=True)
        elif isinstance(value, str):
            if value.startswith(("https://", "http://")):
                links.append(path)
            elif len(value) >= 200:
                texts.append(path)

    walk(data, "", 0)
    return dict(paths=list(dict.fromkeys(paths)), arrays=arrays, url_candidates=links, long_text_candidates=texts)


def _article_evidence(data, listed_urls):
    if not isinstance(data, dict):
        return False
    fields = {k.lower().replace("_", ""): v for k, v in data.items() if isinstance(v, str) and v.strip()}
    if (fields.keys() & {"title", "headline"} and
            fields.keys() & {"publishedat", "publishtime", "author", "publisher", "source"}):
        return True
    for key, value in fields.items():
        if key in ("body", "articlebody", "content", "fulltext") and len(value.strip()) >= 80:
            return True
        if value.startswith(("https://", "http://")) and (
                key in ("originalurl", "sourceurl", "articleurl") or value in listed_urls):
            return True
    return any(_article_evidence(v, listed_urls) for v in data.values() if isinstance(v, dict))


def _pagination(response):
    return {k: int(v) for k, v in _params(response).items()
            if re.fullmatch(r"(?:from|page\w*|size|limit|offset|start|current)", k, re.I)
            and re.fullmatch(r"\d{1,5}", str(v))}


def _boundary_dates(data, start, end):
    """Presence provides evidence, absence on a sample cannot establish exclusion."""
    text = json.dumps(data, ensure_ascii=False)
    return dict(start_observed=str(start) in text, end_observed=str(end) in text)


async def _sample(cap, cfg, start, end):
    dom = await cap.page.evaluate(r"""() => {
        const links = [...document.links];
        const candidates = links.filter(a => a.origin === location.origin &&
            a.pathname !== location.pathname && !a.closest('nav,header,footer') &&
            /\/detail(?:[./_-]|\d|$)/i.test(a.pathname));
        return {links: links.length, rows: document.querySelectorAll('tr,li').length,
            external_links: links.filter(a => a.origin !== location.origin).length,
            paragraphs: document.querySelectorAll('p').length,
            text_length: document.body.innerText.length,
            article_body: [...document.querySelectorAll('article p,[itemprop="articleBody"]')]
                .some(node => node.innerText.trim().length >= 80),
            detail: candidates[0]?.href, detail_links: candidates.slice(0,100).map(a => a.pathname+a.search)}
    }""")
    dom = dict(dom)
    detail = dom.pop("detail", None)
    links = dom.pop("detail_links", [])
    if links:
        cap.evidence["dom"] = set(links)
    samples, totals = [], []
    if cfg.selectors.get("reported_hits"):
        totals.append(_number(await _dom_value(cap.page, cfg.selectors["reported_hits"])))
    if not cap.responses.empty():
        await cap.collect()
    x = cfg.xhr or {}
    for response, data in cap.samples:
        sample = dict(url=_safe_url(response.url), status=response.status,
                      pagination=_pagination(response))
        if data is not None:
            record_arrays = {}
            sample.update(_structure(data, record_arrays), **_boundary_dates(data, start, end))
            endpoint = response.url.split("?")[0]
            if _matches(response, x):
                # Mapped evidence must not depend on the diagnostic traversal limit.
                rows = _get(data, x.get("records_path"))
                if isinstance(rows, list) and rows:
                    record_arrays[x["records_path"]] = rows
            for path, rows in record_arrays.items():
                if x.get("url_pattern"):
                    if not _matches(response, x) or path != x.get("records_path"):
                        continue
                    identity = (x.get("fields") or {}).get("provider_id")
                else:
                    identity = next((k for k in ("id", "key", "articleId", "newsId", "title", "headline")
                                     if k in rows[0]), None)
                ids = {v for row in rows if isinstance(v := _get(row, identity), (int, str))}
                if ids:
                    key = endpoint, path
                    cap.pagination[key] = sample["pagination"]
                    cap.evidence[key] = ids
                    for row in rows:
                        if isinstance(row, dict) and detail and detail in row.values():
                            cap.listed_urls.update(v for v in row.values() if isinstance(v, str)
                                                   and v != detail and v.startswith(("https://", "http://")))
            if _matches(response, x):
                totals.append(_number(_get(data, x.get("total_path"))))
                rows = _get(data, x.get("records_path"))
                if rows and isinstance(rows, list):
                    detail = _detail_link(rows[0], x) or detail
            elif isinstance(data, dict):
                # Generic count candidates are evidence only, never production mappings.
                sample["count_candidates"] = {k: v for k, v in data.items()
                    if re.fullmatch(r"total\w*|count|hits", k, re.I) and type(v) is int}
        else:
            sample["format"] = "html"
        samples.append(sample)
    return dict(dom=dom, responses=samples[-10:], reported_hits=next(
        (v for v in totals if v is not None), None)), _link(cap.page.url, detail, True)


def _detail_url(url, configured):
    if not url or LOGIN.search(url):
        return False
    path = urlsplit(url).path.rstrip("/")
    if not path or re.search(r"/(?:about\w*|home|index|result|news)(?:\.\w+)?$", path, re.I):
        return False
    return configured or re.search(r"/detail(?:[./_-]|\d|$)", path, re.I)


async def inspect_ringdata(keyword, start, end, *, cdp_url=CDP, out=OUT,
                           check_containment_keyword=None, browser=None, page=None, config=None):
    cfg = config or load_config()
    report = {}
    async with _session(cdp_url, browser, page, cfg.index.page_timeout_seconds) as cap:
        cap.probes = cfg.probes

        async def search(word):
            await _search_page(cap, _search(word, start, end), cfg.xhr or {}, cfg.selectors)
            return await _sample(cap, cfg, start, end)

        async def advance():
            await cap.advance(cfg.selectors.get("next_page"))
            await cap.require_results()
            cap.evidence = {}
            cap.pagination = {}
            second, link = await _sample(cap, cfg, start, end)
            changes = []
            for key in first_pagination.keys() & cap.pagination.keys():
                a, b = first_pagination[key], cap.pagination[key]
                if any(b[k] > a[k] for k in a.keys() & b.keys()
                       if k.lower() not in ("size", "pagesize", "limit")):
                    changes.append(dict(url=_safe_url(key[0]), before=a, after=b))
            report["pagination_changes"] = changes
            report["second"] = second
            common = cap.evidence.keys() & first_evidence.keys()
            comparable = common - {"dom"} or common
            if not any(cap.evidence[k] != first_evidence[k] for k in comparable):
                raise LocationError("翻页缺少变化证据")
            return link

        visited = False

        async def visit():
            nonlocal visited
            configured = cfg.selectors.get("detail_link")
            if not visited:
                url = candidate
                if configured and not url:
                    href = await _dom_value(cap.page, configured, True)
                    url = _link(cap.page.url, href, True)
                if not _detail_url(url, configured):
                    raise LocationError("未发现详情链接")
                await cap.goto(url)
                visited = True
            final = _link(cap.page.url, cap.page.url, True)
            if not _detail_url(final, configured) or not cap.http_status or not 200 <= cap.http_status < 300:
                raise LocationError("详情页访问未确认")
            sample, _ = await _sample(cap, cfg, start, end)
            xhr = cfg.xhr or {}
            details = [data for resp, data in cap.samples if _matches(resp, xhr, "detail_url_pattern")]
            fields = xhr.get("detail_fields", {})
            sample["original_url_present"] = any(valid_url(_get(data, xhr.get("original_url_path")))
                                                  for data in details)
            sample["metadata_present"] = any(
                all(_get(data, fields.get(k)) for k in ("title", "publisher", "published_at"))
                for data in details)
            sample["reference_content_present"] = any(
                bool(_get(data, fields.get("reference_content"))) for data in details)
            if not (sample["original_url_present"] or sample["metadata_present"]
                    or sample["reference_content_present"] or sample["dom"].get("article_body") is True
                    or (not xhr.get("detail_fields") and any(
                        _article_evidence(data, listed_urls) for _, data in cap.samples))):
                raise LocationError("详情页内容未确认")
            return sample

        try:
            report["first"], first_link = await cap.locate(lambda: search(keyword))
            first_evidence, first_pagination = cap.evidence, cap.pagination
            candidate = await cap.locate(advance) or first_link
            listed_urls = cap.listed_urls.copy()
            report["detail"] = await cap.locate(visit)
            if check_containment_keyword:
                report["comparison"], _ = await cap.locate(lambda: search(check_containment_keyword))
            report.update(await cap.diagnostic("succeeded", None))
        except AuthRequiredError as exc:
            report.update(await cap.diagnostic(exc.status, str(exc)))
        except (LocationError, ResponseError) as exc:
            report.update(await cap.diagnostic("needs_review", str(exc)))
    report = redact_diagnostic_payload(report)
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
    _emit({k: v for k, v in report.items() if k not in ("first", "second", "detail", "comparison")})
    return report
