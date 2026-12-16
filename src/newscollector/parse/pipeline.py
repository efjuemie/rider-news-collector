import re
import unicodedata
from html import unescape
from difflib import SequenceMatcher

from lxml import etree, html

from ..fetch.encoding import is_blocking_encoding_warning
from . import gne_engine, template_engine, trafilatura_engine
from .base import ParseResult
from .evidence import SUMMARY, clean_page, clean_source, metadata

BRIEF = re.compile(r"简讯|快讯|短讯|简报|本报讯|新华社.{0,12}电")
NAV = re.compile(r"网站地图|返回首页|上一页\s*下一页|首页[\s|>]+(?:新闻|国内|国际)|设为首页|加入收藏")


def _title_key(value):
    text = unicodedata.normalize("NFKC", unescape(value or "")).strip()
    text = re.sub(r"\s+", "", text)
    punctuation = r"[。!?;、‘’“”\"'….,:]"
    return re.sub(rf"(?<!\d){punctuation}|{punctuation}(?!\d)", "", text)


def _titles_match(result, index_title):
    expected, main = _title_key(index_title), _title_key(result.title)
    website = result.source_id in ("people_cn", "xinhua_net", "chinanews", "cctv_web")
    if website and re.findall(r"\d+", expected) != re.findall(r"\d+", main):
        return False
    prefix = r"^【(?:一线|观察|快讯|评论|工会服务|娘家人暖心事|人文茶座|人民论坛|今日谈|民生观)】(?=.*\w.*\w)"
    if bool(re.match(prefix, expected)) != bool(re.match(prefix, main)):
        expected, main = re.sub(prefix, "", expected), re.sub(prefix, "", main)
    if not expected or not main:
        return False
    if any(expected == intro + main + subtitle
           for intro in ("", _title_key(result.intro_title))
           for subtitle in ("", _title_key(result.subtitle))):
        return True
    # Numbered paper URLs can point to an adjacent story with similar wording.
    if (website or result.source_id in ("workercn_grrb", "gmw_gmrb")
            or "【" in expected or "【" in main
            or re.findall(r"\d+", expected) != re.findall(r"\d+", main)):
        return False
    return (result.title in index_title or index_title in result.title
            or SequenceMatcher(None, result.title, index_title).ratio() >= 0.35)


def _grade(result: ParseResult, index_title: str | None, headings: set[str]) -> tuple[int, int]:
    title, body = result.title or "", result.body_text
    warnings = result.quality_warnings
    if not body:
        warnings.append("empty")
        return 0, 0
    titles = headings | {title, index_title}
    prose = "\n".join(line for line in body.splitlines() if line.strip() not in titles)
    if SUMMARY.match(prose):
        result.set_body("")
        warnings.append("summary_only")
        result.quality_status = "needs_review"
        return 0, 0
    if len(re.findall(r"\w", prose)) < 4:
        warnings.append("insufficient_body")
        result.quality_status = "needs_review"
        return 0, 0
    if NAV.search(body):
        warnings.append("navigation")
    if index_title and (title or result.carrier == "newspaper") and not _titles_match(result, index_title):
        warnings.append("title_mismatch")
    if len(body) < 80 and not BRIEF.search(title + (index_title or "") + body[:25]):
        warnings.append("too_short")
    if "navigation" in warnings or "title_mismatch" in warnings:
        result.quality_status = "needs_review"
        return 1, len(body)
    if "too_short" in warnings:
        result.quality_status = "low_quality"
        return 2, len(body)
    result.quality_status = "accepted"
    return 3, len(body)


def check_replacement_chars(result: ParseResult) -> None:
    if "\ufffd" in (result.body_text or "") or "\ufffd" in (result.title or ""):
        if "replacement_char_body" not in result.quality_warnings:
            result.quality_warnings.append("replacement_char_body")
        result.quality_status = "needs_review"


def parse_html(text: str, url: str, index_title: str | None = None,
               templates: list[dict] | None = None, encoding_warnings: list[str] | None = None,
               *, source_id: str | None = None) -> ParseResult:
    try:
        root = html.document_fromstring(re.sub(r"^\s*<\?xml[^>]*\?>", "", text))
    except (etree.ParserError, ValueError):
        return ParseResult("trafilatura", trafilatura_engine.VERSION, quality_warnings=["empty", *(encoding_warnings or [])])
    text, warnings = clean_page(root)
    warnings.extend(encoding_warnings or [])
    if not text:
        status = "needs_review" if "summary_only" in warnings else "unavailable"
        return ParseResult("trafilatura", trafilatura_engine.VERSION, quality_status=status, quality_warnings=warnings)
    date, source = metadata(root, source_id=source_id)
    headings = {node.text_content().strip() for node in root.xpath("//title|//h1")}
    best, score = ParseResult("trafilatura", trafilatura_engine.VERSION), (-1, 0)
    for name, engine, args in (("template", template_engine, (templates or [], source_id)),
                               ("trafilatura", trafilatura_engine, ()), ("gne", gne_engine, ())):
        try:
            candidate = engine.extract(text, url, *args)
        except Exception:
            warnings.append(name + "_error")
            continue
        if candidate is None:
            continue
        if source_id:
            candidate.source_id = source_id
        if {"template_miss", "image_only"}.intersection(candidate.quality_warnings):
            best = candidate
            break
        grade = _grade(candidate, index_title, headings)
        if grade > score:
            best, score = candidate, grade
        if candidate.quality_status == "accepted" or candidate.carrier == "newspaper":
            break
    best.quality_warnings.extend(warnings)
    if best.quality_status == "accepted" and any(is_blocking_encoding_warning(w) for w in warnings):
        best.quality_status = "needs_review"
    check_replacement_chars(best)
    if source_id == "people_cn":
        best.published_at_raw, best.source_raw = date, source
    else:
        best.published_at_raw = best.published_at_raw or date
        best.source_raw = clean_source(best.source_raw, preserve_spaces=False) or source
    return best
