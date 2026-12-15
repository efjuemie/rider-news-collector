import re
from difflib import SequenceMatcher

from lxml import etree, html

from . import gne_engine, template_engine, trafilatura_engine
from .base import ParseResult
from .evidence import SUMMARY, clean_page, clean_source, metadata

BRIEF = re.compile(r"简讯|快讯|短讯|简报|本报讯|新华社.{0,12}电")
NAV = re.compile(r"网站地图|返回首页|上一页\s*下一页|首页[\s|>]+(?:新闻|国内|国际)|设为首页|加入收藏")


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
    if index_title and title and title not in index_title and index_title not in title:
        if SequenceMatcher(None, title, index_title).ratio() < 0.35:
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


def parse_html(text: str, url: str, index_title: str | None = None,
               templates: list[dict] | None = None, encoding_warnings: list[str] | None = None) -> ParseResult:
    try:
        root = html.document_fromstring(re.sub(r"^\s*<\?xml[^>]*\?>", "", text))
    except (etree.ParserError, ValueError):
        return ParseResult("trafilatura", trafilatura_engine.VERSION, quality_warnings=["empty", *(encoding_warnings or [])])
    text, warnings = clean_page(root)
    warnings.extend(encoding_warnings or [])
    if not text:
        status = "needs_review" if "summary_only" in warnings else "unavailable"
        return ParseResult("trafilatura", trafilatura_engine.VERSION, quality_status=status, quality_warnings=warnings)
    date, source = metadata(root)
    headings = {node.text_content().strip() for node in root.xpath("//title|//h1")}
    best, score = ParseResult("trafilatura", trafilatura_engine.VERSION), (-1, 0)
    for name, engine, args in (("template", template_engine, (templates or [],)),
                               ("trafilatura", trafilatura_engine, ()), ("gne", gne_engine, ())):
        try:
            candidate = engine.extract(text, url, *args)
        except Exception:
            warnings.append(name + "_error")
            continue
        if candidate is None:
            continue
        if "template_miss" in candidate.quality_warnings:
            best = candidate
            break
        grade = _grade(candidate, index_title, headings)
        if grade > score:
            best, score = candidate, grade
        if candidate.quality_status == "accepted" or candidate.carrier == "newspaper":
            break
    best.quality_warnings.extend(warnings)
    if best.quality_status == "accepted" and {"encoding_ambiguous", "high_mojibake", "high_replacement_rate"}.intersection(warnings):
        best.quality_status = "needs_review"
    best.published_at_raw = best.published_at_raw or date
    best.source_raw = clean_source(best.source_raw) or source
    return best
