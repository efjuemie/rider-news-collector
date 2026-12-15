from importlib.metadata import version

import trafilatura

from .base import ParseResult
from .evidence import engine_html

VERSION = version("trafilatura")


def extract(text: str, url: str) -> ParseResult:
    # The pipeline reads publication metadata only from explicit DOM evidence.
    doc = trafilatura.bare_extraction(engine_html(text), include_comments=False,
                                      include_tables=True, with_metadata=True, deduplicate=False)
    result = ParseResult("trafilatura", VERSION)
    if doc is not None:
        fields = doc if isinstance(doc, dict) else doc.as_dict()
        result.title = fields.get("title") or None
        result.author_raw = fields.get("author") or None
        result.set_body(fields.get("text") or fields.get("raw_text") or "")
    return result
