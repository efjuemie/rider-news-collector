import codecs
import re
from dataclasses import dataclass

from charset_normalizer import from_bytes

CHARSET = re.compile(r"""\bcharset\s*=\s*["']?\s*([\w.-]+)""", re.I)
BOMS = [(codecs.BOM_UTF32_LE, "utf-32"), (codecs.BOM_UTF32_BE, "utf-32"),
        (codecs.BOM_UTF8, "utf-8-sig"), (codecs.BOM_UTF16_LE, "utf-16"),
        (codecs.BOM_UTF16_BE, "utf-16")]
_SUPERSEDED_PROBE_WARNINGS = frozenset({"encoding_ambiguous", "high_mojibake"})


@dataclass
class Decoded:
    text: str
    encoding: str
    warnings: list[str]
    http_charset: str | None = None

    def encoding_field(self) -> str:
        field = self.encoding
        if self.http_charset:
            field += ";http=" + self.http_charset
        if self.warnings:
            field += ";warn=" + ",".join(self.warnings)
        return field


def is_blocking_encoding_warning(warning: str) -> bool:
    return (warning in ("encoding_ambiguous", "high_mojibake", "high_replacement_rate")
            or warning.startswith(("replacement_char", "decode_failed:")))


def decode_archived(data: bytes, field: str | None) -> Decoded:
    # A legacy bare codec name records a result, not proof of an HTTP declaration.
    parts = (field or "").split(";")
    metadata = dict(part.split("=", 1) for part in parts[1:] if "=" in part)
    header = "charset=" + metadata["http"] if "http" in metadata else ""
    decoded = decode_html(data, header)
    saved = [w for w in metadata.get("warn", "").split(",") if w]
    if (any(w.startswith("decode_failed:") for w in saved)
            and not any(is_blocking_encoding_warning(w) for w in decoded.warnings)):
        saved = [w for w in saved if not w.startswith("decode_failed:") and w not in _SUPERSEDED_PROBE_WARNINGS]
    decoded.warnings = list(dict.fromkeys([*saved, *decoded.warnings]))
    return decoded


def _gb2312_candidate(data: bytes) -> str | None:
    if not re.fullmatch(rb"(?:[\x00-\x7f]++|[\xa1-\xa9\xb0-\xf7][\xa1-\xfe])++", data):
        return None
    try:
        return data.decode("gb18030")
    except UnicodeDecodeError:
        return None


def _html_comment_spans(data: bytes) -> list[tuple[int, int]]:
    spans = []
    pos = 0
    comment_end = re.compile(rb"--!?>")
    tag = re.compile(rb"<(?:(script|style)(?=[\s>/])|[a-z!/])", re.I)
    while (start := data.find(b"<", pos)) != -1:
        if data.startswith(b"<!--", start):
            if data.startswith(b"<!-->", start):
                pos = start + 5
            elif data.startswith(b"<!--->", start):
                pos = start + 6
            elif closing := comment_end.search(data, start + 4):
                pos = closing.end()
            else:
                break
            spans.append((start, pos))
            continue
        pos = start + 1
        match = tag.match(data, start)
        if not match:
            continue
        while pos < len(data):
            char = data[pos]
            pos += 1
            if char in b"'\"":
                end = data.find(bytes([char]), pos)
                if end == -1:
                    return spans
                pos = end + 1
            elif char == ord(">"):
                break
        if match[1]:
            closing = re.compile(rb"</" + match[1] + rb"\s*>", re.I).search(data, pos)
            if not closing:
                break
            pos = closing.end()
    return spans


def _decode_utf8_comments(data, name, spans, *, visible_only=False):
    chunks = []
    pos = 0
    for start, end in [*spans, (len(data), len(data))]:
        codec = name if pos == 0 else "utf-8"
        chunks.append(data[pos:start].decode(codec, errors="replace" if visible_only else "strict"))
        if not visible_only:
            chunks.append(data[start:end].decode("utf-8", errors="replace"))
        pos = end
    return "".join(chunks)


def decode_html(data: bytes, content_type: str = "") -> Decoded:
    warnings = []
    header = CHARSET.search(content_type)
    bom = next((name for marker, name in BOMS if data.startswith(marker)), None)
    candidates = [header[1] if header else None, bom]
    for tag in re.findall(r"<meta\b[^>]*>", data[:8192].decode("latin1"), re.I):
        if match := CHARSET.search(tag):
            candidates.append(match[1])
    names = []
    declarations = set()
    for candidate in filter(None, candidates):
        try:
            name = codecs.lookup(candidate).name
        except LookupError:
            warnings.append(f"unknown_charset:{candidate}")
            continue
        declarations.add(name.removesuffix("-sig"))
        if name in ("gb2312", "gbk"):
            name = "gb18030"
        if name == "utf-8" and bom == "utf-8-sig":
            name = bom
        if name not in names:
            names.append(name)
    if len(declarations) > 1:
        warnings.append("encoding_conflict")
    failed = []
    used_replacement = False
    spans = None
    for name in names:
        try:
            text = data.decode(name)
            break
        except (UnicodeError, LookupError):
            if name in ("utf-8", "utf-8-sig") and b"<!--" in data:
                spans = _html_comment_spans(data)
                try:
                    text = _decode_utf8_comments(data, name, spans)
                    break
                except UnicodeDecodeError:
                    pass
            failed.append(f"decode_failed:{name}")
    else:
        warnings.extend(failed)
        try:
            text, name = data.decode("utf-8"), "utf-8"
        except UnicodeDecodeError:
            gb = _gb2312_candidate(data)
            if gb is not None:
                text, name = gb, "gb18030"
                if len(data) < 512:
                    warnings.append("encoding_ambiguous")
            else:
                best = from_bytes(data).best()
                # A weak guess can hide invalid bytes outside verified comments.
                if spans is not None and best and best.coherence < 0.2:
                    best = None
                name = best.encoding if best else "utf-8"
                text = data.decode(name, errors="replace")
                used_replacement = True
                if not best or len(data) < 512 or best.coherence < 0.2 or name.lower().startswith("big5"):
                    warnings.append("encoding_ambiguous")
                if best and best.chaos > 0.1:
                    warnings.append("high_mojibake")
    if "\ufffd" in text:
        if spans is not None and name in ("utf-8", "utf-8-sig"):
            visible_html = _decode_utf8_comments(data, name, spans, visible_only=True)
        else:
            utf8 = text.encode("utf-8")
            visible_html = _decode_utf8_comments(utf8, "utf-8", _html_comment_spans(utf8), visible_only=True)
        if used_replacement and "\ufffd" in visible_html:
            warnings.append(f"replacement_char:{name}")
        if visible_html.count("\ufffd") > len(visible_html) * 0.01:
            warnings.append("high_mojibake")
    return Decoded(text, name, warnings, header[1] if header else None)
