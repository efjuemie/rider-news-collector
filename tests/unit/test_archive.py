import gzip
import hashlib
import os
from pathlib import Path

import pytest

from newscollector.archive import HtmlArchive
from newscollector.index.importer import has_credentials


def test_archived_comment_recovery(tmp_path):
    archive = HtmlArchive(tmp_path)
    raw = b'<meta charset="utf-8"><!-- synthetic \xc8\xce\xb5\xcf-->'
    path = archive.write_bytes(raw)
    field = ("ptcp154;warn=decode_failed:utf-8,encoding_ambiguous,high_mojibake,"
             "high_replacement_rate,replacement_char:utf-8,encoding_conflict")
    restored = archive.read_decoded(path, field)
    assert restored.encoding == "utf-8"
    assert restored.warnings == ["high_replacement_rate", "replacement_char:utf-8", "encoding_conflict"]
    probe = "ptcp154;warn=decode_failed:utf-8,encoding_ambiguous,high_mojibake"
    assert archive.read_decoded(path, probe).warnings == []
    assert archive.read_decoded(path, "cp932;warn=encoding_ambiguous").warnings == ["encoding_ambiguous"]
    bad = archive.write_bytes(raw + b"<p>\xff</p>")
    assert "high_replacement_rate" in archive.read_decoded(bad, field).warnings


def test_archived_independent_warnings(tmp_path, fixture):
    from newscollector.parse.pipeline import parse_html

    archive = HtmlArchive(tmp_path)
    path = archive.write_bytes(fixture("utf8"))
    field = ("utf-8;warn=decode_failed:utf-8,encoding_ambiguous,high_replacement_rate,"
             "replacement_char_fallback,encoding_conflict")
    restored = archive.read_decoded(path, field)
    assert restored.warnings == ["high_replacement_rate", "replacement_char_fallback", "encoding_conflict"]
    parsed = parse_html(restored.text, "https://news.test/article", encoding_warnings=restored.warnings)
    assert parsed.quality_status == "needs_review"


@pytest.mark.parametrize("body", [
    '{"url":"https://a.test/?access_token=synthetic"}',
    "https://a.test/;cookie=synthetic",
    '<a href="/app;jsessionid=synthetic">',
    '<a href="/login?token=synthetic">',
    "https://user:pass@a.test/",
    "https://data.people.com.cn/rmrb/detail?foo=1",
    "//data.people.com.cn/detail?nonbusiness=1",
    r"/p\u003fid=1\u0026key\u003dsynthetic",
    "/p?id=1&amp;token=synthetic", "/p%3Bcookie%3Dsynthetic",
    "/p#token =synthetic", "//user%40a.test/", "/p;token=synthetic",
    "https://a.test/p;document.cookie=synthetic",
    "/p?access_token=x", "/p;jsessionid=x", "/p;cookie=x", "/p;document.cookie=x",
    "/p+;cookie=x", "/p;jsessionid%20=x", ";jsessionid=x",
    '<script>var u="/p;document.cookie=x";</script>',
    '<script>a=1;document.cookie="https://a.test/?access_token=x";</script>',
    '<script>a="x";document.cookie="https://a.test/?access_token=x";</script>',
    """<script>var u='/p);document.cookie="x"';</script>""",
    'a="x";document.cookie="synthetic";',
])
def test_sensitive_response(tmp_path, body):
    with pytest.raises(ValueError, match="Sensitive URL in response"):
        HtmlArchive(tmp_path).write_bytes(body.encode())


@pytest.mark.parametrize("body", [
    b'<script>document.cookie="a=1; path=/";document.cookie = "HBB_HC=synthetic";</script>',
    b'<SCRIPT>a="x";window.document.cookie="synthetic";</SCRIPT>',
    (Path(__file__).parents[1] / "fixtures/websites/cctv_web_inline_cookie.html").read_bytes(),
])
def test_cookie_assignment_is_not_a_url(tmp_path, body):
    archive = HtmlArchive(tmp_path)
    assert archive.read_bytes(archive.write_bytes(body)) == body
    assert has_credentials("https://a.test/p;document.cookie =synthetic")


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

