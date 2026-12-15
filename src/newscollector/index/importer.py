import csv
import io
import json
import re
from dataclasses import replace
from html import unescape
from urllib.parse import parse_qsl, unquote, urlsplit
from pathlib import Path

from .base import IndexPageResult, IndexRecordInput

ALIASES = {
    "provider_id": ("id", "新闻ID"),
    "title_raw": ("title", "标题"),
    "publisher_raw": ("publisher", "media", "媒体"),
    "date_raw": ("date", "publish_time", "发布时间"),
    "summary_raw": ("summary", "摘要"),
    "detail_url": ("详情链接",),
    "original_url": ("url", "原文链接"),
}


def _rows(path: Path):
    kind = path.suffix.lower()
    if kind == ".csv":
        try:
            text = path.read_bytes().decode("utf-8-sig")
        except UnicodeDecodeError:
            text = path.read_bytes().decode("gb18030")
        return csv.DictReader(io.StringIO(text, newline=""))
    text = path.read_text("utf-8-sig")
    if kind == ".jsonl":
        return (json.loads(line) for line in text.split("\n") if line.strip())
    if kind == ".json":
        data = json.loads(text)
        if isinstance(data, dict):
            data = next((data[k] for k in ("records", "data", "items")
                         if isinstance(data.get(k), list)), None)
        if isinstance(data, list):
            return data
    raise ValueError("Expected CSV, JSON record array or JSONL")


def ensure_window(repo, plan, window):
    row = repo.get_plan(plan)
    if not row or not window:
        raise ValueError("Existing plan and window parameters required")
    repo.upsert_windows(row["plan_id"], [window])
    return repo.db.execute("""SELECT window_id FROM windows WHERE plan_id=? AND keyword=?
        AND start_date=? AND end_exclusive=? AND sort_order=? AND source_id=?""",
        (row["plan_id"], window.keyword, window.start_date.isoformat(),
         window.end_exclusive.isoformat(), window.sort_order, window.source_id)).fetchone()[0]


PEOPLE_PARAMS = frozenset("""
    qs tr pageNo pageSize position type id articleId article_id docId doc_id contentId content_id newsId news_id
""".split())
AUTH_KEY = re.compile(
    r"(?:[\w.-]*(?:secret|token|session|ticket|cookie|password|passwd|credential|oauth|signature|"
    r"auth[\w.-]*code|api[_-]?key|access[_-]?key)[\w.-]*|[\w.-]+[_-]key|"
    r"(?:[\w.-]+[_-])?sig(?:[_-][\w.-]+)?|auth(?:orization)?)", re.I)


def business_params(parts):
    return not parts.fragment and ";" not in parts.query and all(
        key in PEOPLE_PARAMS for key, _ in parse_qsl(parts.query, keep_blank_values=True))


AUTH_PARAM = re.compile(r"[?&#;](?:key|" + AUTH_KEY.pattern + r")\s*=", re.I)
AUTH_DIAGNOSTIC = re.compile(r"\b" + AUTH_KEY.pattern + r"""["']?\s*[:=]""", re.I)


def safe_diagnostic(value):
    if value and (AUTH_DIAGNOSTIC.search(value) or has_credentials(value)):
        return "Sensitive diagnostic omitted"
    return value


def has_credentials(value):
    if not value:
        return False
    value = value.replace(r"\u0026", "&").replace(r"\u003f", "?").replace(r"\u003d", "=")
    decoded = unquote(unescape(value))
    if AUTH_PARAM.search(decoded):
        return True
    if "data.people.com.cn" in value.lower():
        for url in re.findall(r"""(?:https?:)?//data\.people\.com\.cn\.?(?=[:/?#]|$)[^\s<>"']*""", value.replace("&amp;", "&"), re.I):
            if not business_params(urlsplit(url)):
                return True
    if "@" in decoded:
        try:
            parts = urlsplit(value)
            if parts.username is not None or parts.password is not None:
                return True
        except ValueError:
            pass
        return bool(re.search(r"""//[^\s/?#<>"']*@""", decoded))
    return False


_SCRIPT = re.compile(r"(<script\b[^>]*>)(.*?)(</script>)", re.I | re.S)
# Consume comments and quoted literals as whole tokens, including escaped quotes.
JS_NONCODE = (r"""//[^\r\n]*|/\*[\s\S]*?(?:\*/|\Z)|"""
              r""""(?:\\[\s\S]|[^"\\])*(?:"|\Z)|'(?:\\[\s\S]|[^'\\])*(?:'|\Z)|"""
              r"""\x60(?:\\[\s\S]|[^\x60\\])*(?:\x60|\Z)""")
_COOKIE = re.compile(JS_NONCODE + r"""|(?P<separator>(?:^|(?<=["')}\s;]));\s*)"""
                     r"""(?:window\.)?document\.cookie\s*=(?=\s*["'])""")


def has_embedded_sensitive_url(text):
    def mask_assignment(script):
        body = _COOKIE.sub(lambda m: m["separator"] + " " if m["separator"] else m[0], script[2])
        return script[1] + body + script[3]

    return has_credentials(_SCRIPT.sub(mask_assignment, text))


def safe_inspect_url(value):
    return value if valid_url(value) and business_params(urlsplit(value)) else None


def valid_url(value):
    if not isinstance(value, str) or has_credentials(value) or re.search(r'[\s\\\x00-\x1f"<>]', value):
        return False
    try:
        parts = urlsplit(value)
        if (parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None
                or parts.password is not None
                or parts.port == 0 or parts.netloc.endswith(":")):
            return False
        if parts.hostname.rstrip(".") == "data.people.com.cn" and not business_params(parts):
            return False
        host = parts.hostname.encode("idna").decode().rstrip(".")
        return ":" in host or (len(host) <= 253 and all(
            re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label, re.I)
            for label in host.split(".")))
    except ValueError:
        return False


def import_index(repo, path, *, window_id=None, plan=None, window=None,
                 provider="ringdata", source_id=None, field_map=None):
    """Map canonical field names to source columns. One file is one complete window."""
    if source_id in (None, "ringdata"):
        source_id = provider if provider != "ringdata" or window is None else window.source_id
    if provider not in ("ringdata", source_id):
        raise ValueError("Import provider conflicts with source_id")
    provider = source_id
    if window is not None:
        window = replace(window, source_id=source_id)
    columns = {k: (field_map[k],) if field_map and k in field_map else (k, *aliases)
               for k, aliases in ALIASES.items()}
    records, errors, duplicates = {}, [], 0
    for number, row in enumerate(_rows(Path(path)), 1):
        if not isinstance(row, dict):
            row = {}
        values = {}
        for field, keys in columns.items():
            values[field] = next((str(row[k]) for k in keys if type(row.get(k)) in (str, int, float)
                                  and str(row[k]).strip()), None)
        missing = [k for k in ("provider_id", "title_raw") if not values[k]]
        if missing:
            errors.append(dict(record=number, missing=missing))
            continue
        invalid = next((key for key in ("original_url", "detail_url")
                        if values[key] and not valid_url(values[key])), None)
        if invalid:
            errors.append(dict(record=number, invalid=f"{invalid} must be an absolute HTTP(S) URL with a valid host"))
            continue
        key = values["provider_id"]
        if key in records:
            duplicates += 1
            continue
        records[key] = IndexRecordInput(provider=provider, source_id=source_id, **values)
    if errors:
        return dict(window_id=window_id, accepted=0, skipped=len(errors) + duplicates,
                    duplicates=duplicates, errors=errors)
    records = list(records.values())
    if records:
        if window_id is None:
            window_id = ensure_window(repo, plan, window)
        repo.commit_index_page(window_id, IndexPageResult(1, records, is_last=True,
                                                          reported_hits=len(records)))
    return dict(window_id=window_id, accepted=len(records), skipped=duplicates, duplicates=duplicates, errors=[])
