import gzip
import hashlib
import os

import pytest

from newscollector.archive import HtmlArchive


def test_atomic(tmp_path, monkeypatch):
    archive = HtmlArchive(tmp_path)
    data = "中文".encode()
    digest = hashlib.sha256(data).hexdigest()
    replace = os.replace
    calls = []

    def check(src, dst):
        assert src.parent == tmp_path / ".tmp"
        assert gzip.decompress(src.read_bytes()) == data
        calls.append(dst)
        replace(src, dst)

    monkeypatch.setattr(os, "replace", check)
    path = archive.write_bytes(data)
    assert path.as_posix() == f"{digest[:2]}/{digest}.html.gz"
    assert calls == [tmp_path / path]
    assert archive.read_bytes(path) == data
    assert archive.find_orphan_files([]) == [path]
    assert not archive.find_orphan_files([path.as_posix()])
    (archive.temp / "old.gz").touch()
    assert archive.cleanup_temp_files() == 1


def test_replace_failure(tmp_path, monkeypatch):
    archive = HtmlArchive(tmp_path)

    def fail(*args):
        raise OSError

    monkeypatch.setattr(os, "replace", fail)
    with pytest.raises(OSError):
        archive.write_bytes(b"test")
    assert not list(tmp_path.rglob("*.gz"))


@pytest.mark.parametrize("coding", ["gzip", "deflate", "identity"])
def test_legacy_no_filename(tmp_path, coding):
    import zlib
    body = b"test body"
    raw = {"gzip": gzip.compress(body), "deflate": zlib.compress(body), "identity": body}[coding]
    archive = HtmlArchive(tmp_path)
    (tmp_path / "legacy.gz").write_bytes(gzip.compress(raw))
    assert archive.read_http_body("legacy.gz") == body


def test_explicit_identity(tmp_path):
    archive = HtmlArchive(tmp_path)
    raw = gzip.compress(b"opaque")
    path = archive.write_bytes(raw, content_encoding="identity")
    assert archive.read_http_body(path) == raw



def test_content_encoding_paths(tmp_path, monkeypatch):
    archive = HtmlArchive(tmp_path)
    raw = gzip.compress(b"article")
    digest = hashlib.sha256(raw).hexdigest()
    encoded = archive.write_bytes(raw, "gzip")
    identity = archive.write_bytes(raw, "identity")
    assert encoded.as_posix() == f"{digest[:2]}/{digest}.gzip.html.gz"
    assert identity.as_posix() == f"{digest[:2]}/{digest}.html.gz"
    assert archive.read_http_body(encoded) == b"article"
    assert archive.read_http_body(identity) == raw
    assert archive.read_bytes(identity) == archive.read_bytes(encoded) == raw
    monkeypatch.setattr(os, "replace", lambda *a: pytest.fail("existing archive overwritten"))
    assert archive.write_bytes(raw, "GZIP") == encoded
    assert archive.write_bytes(raw) == identity


def test_declared_vs_legacy_encoding(tmp_path):
    from newscollector.fetch.encoding import decode_html

    archive = HtmlArchive(tmp_path)
    raw = "驿站，驿站！".encode("gbk")
    path = archive.write_bytes(raw)
    declared = decode_html(raw, "text/html; charset=gbk")
    restored = archive.read_decoded(path, declared.encoding_field())
    assert restored == declared and not restored.warnings
    legacy = archive.read_decoded(path, "cp932")
    assert legacy.text == declared.text and "encoding_ambiguous" in legacy.warnings

