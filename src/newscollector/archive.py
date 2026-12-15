import gzip
import hashlib
import os
import re
import threading
import zlib
from collections.abc import Iterable
from contextvars import ContextVar
from pathlib import Path
from uuid import uuid4

from .fetch.encoding import Decoded, decode_archived
from .index.importer import has_embedded_sensitive_url

_publish_lock = threading.Lock()
# asyncio.to_thread copies the collection context, including for adapter-owned archives.
archive_abort_check = ContextVar("archive_abort_check", default=None)


def _check_abort():
    check = archive_abort_check.get()
    if check and check():
        raise RuntimeError("Archive aborted after storage failure")


def decompress_http_body(raw: bytes, content_encoding: str | None) -> bytes:
    """None denotes an older archive without a Content-Encoding marker."""
    if content_encoding is None:
        if raw.startswith(b"\x1f\x8b"):
            content_encoding = "gzip"
        elif (len(raw) >= 2 and raw[0] & 15 == 8 and raw[0] <= 0x78
              and int.from_bytes(raw[:2], "big") % 31 == 0):
            content_encoding = "deflate"
        else:
            return raw
    coding = content_encoding.strip().lower()
    if coding in ("", "identity"):
        return raw
    if coding not in ("gzip", "x-gzip", "deflate"):
        raise ValueError("unsupported content encoding")
    decoder = zlib.decompressobj(15 if coding == "deflate" else 31)
    try:
        data = decoder.decompress(raw, 32 * 1024 * 1024)
    except zlib.error as exc:
        raise ValueError(str(exc)) from exc
    if not decoder.eof or decoder.unused_data:
        raise ValueError("incomplete, oversized or trailing compressed data")
    return data


def _content_encoding(file) -> str | None:
    # RFC 1952: FNAME follows the fixed header and optional FEXTRA.
    header = file.read(10)
    if len(header) < 10 or not header[3] & 8:
        return None
    if header[3] & 4:
        file.seek(int.from_bytes(file.read(2), "little"), os.SEEK_CUR)
    name = file.read(256).partition(b"\0")[0]
    if name.startswith(b"ce:"):
        return name[3:].decode("latin1")
    return None


class HtmlArchive:
    def __init__(self, html_dir: Path):
        self.root = html_dir
        self.temp = html_dir / ".tmp"
        self.temp.mkdir(parents=True, exist_ok=True)

    def write_bytes(self, data: bytes, content_encoding: str = "identity") -> Path:
        _check_abort()
        coding = content_encoding.strip().lower() or "identity"
        try:
            body = decompress_http_body(data, coding)
        except ValueError:
            # Preserve malformed transport evidence when HTTP decoding fails.
            body = data
        if has_embedded_sensitive_url(body.decode("utf-8", errors="replace")):
            raise ValueError("Sensitive URL in response")
        digest = hashlib.sha256(data).hexdigest()
        if not re.fullmatch(r"[a-z0-9_-]{1,32}", coding):
            coding = "unknown-" + hashlib.sha256(coding.encode()).hexdigest()[:16]
        suffix = "" if coding == "identity" else "." + coding
        relative = Path(digest[:2]) / f"{digest}{suffix}.html.gz"
        target = self.root / relative
        if target.exists():
            return relative
        target.parent.mkdir(exist_ok=True)
        tmp = self.temp / f"{uuid4()}.gz"
        try:
            with tmp.open("xb") as file:
                with gzip.GzipFile(filename=f"ce:{coding}", fileobj=file, mode="wb", mtime=0) as compressed:
                    compressed.write(data)
                file.flush()
                os.fsync(file.fileno())
            # Two concurrent download tasks may have archived the same response.
            with _publish_lock:
                _check_abort()
                if not target.exists():
                    os.replace(tmp, target)
        finally:
            tmp.unlink(missing_ok=True)
        return relative

    def read_bytes(self, relative: str | Path) -> bytes:
        with gzip.open(self.root / relative) as file:
            return file.read()

    def read_http_body(self, relative: str | Path) -> bytes:
        with (self.root / relative).open("rb") as file:
            coding = _content_encoding(file)
            file.seek(0)
            with gzip.GzipFile(fileobj=file, mode="rb") as archive:
                return decompress_http_body(archive.read(), coding)

    def read_decoded(self, relative: str | Path, encoding: str | None = None) -> Decoded:
        return decode_archived(self.read_http_body(relative), encoding)

    def cleanup_temp_files(self) -> int:
        files = list(self.temp.glob("*.gz"))
        for file in files:
            file.unlink()
        return len(files)

    def find_orphan_files(self, known: Iterable[str | Path]) -> list[Path]:
        paths = {Path(p) for p in known}
        return sorted(p.relative_to(self.root) for p in self.root.glob("??/*.html.gz")
                      if p.relative_to(self.root) not in paths)
