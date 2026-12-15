from gne import GeneralNewsExtractor, NoContentException, __version__

from .base import ParseResult
from .evidence import NOISE_XPATHS, engine_html


def extract(text: str, url: str) -> ParseResult:
    result = ParseResult("gne", __version__)
    try:
        fields = GeneralNewsExtractor().extract(engine_html(text), normalize=False, with_body_html=True,
                                                noise_node_list=NOISE_XPATHS)
    except NoContentException:
        return result
    result.title = fields.get("title") or None
    result.author_raw = fields.get("author") or None
    result.images = [{"url": src, "caption": None} for src in fields.get("images") or []]
    result.body_html = fields.get("body_html") or None
    result.set_body(fields.get("content") or "")
    return result
