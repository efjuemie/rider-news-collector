import json
from datetime import date

import pytest
import pyarrow.parquet as pq

from newscollector.config import load_config
from newscollector.db.repository import Repository
from newscollector.export import export_plan
from newscollector.index.importer import import_index
from newscollector.index.planner import Window


@pytest.fixture
def repo(tmp_path):
    db = Repository(tmp_path / "test.sqlite")
    db.create_plan("test", load_config())
    yield db
    db.close()


window = Window("测试", date(2026, 1, 1), date(2026, 1, 3))


@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-8", "gb18030"])
def test_csv(repo, tmp_path, encoding):
    path = tmp_path / "索引.csv"
    path.write_text("新闻ID,标题,媒体,原文链接\n01,Ａ“引语”,报,http://example.org/a", encoding)
    result = import_index(repo, path, plan="test", window=window)
    import_index(repo, path, window_id=result["window_id"])
    for table in ("index_pages", "index_records", "query_hits", "record_targets", "url_targets"):
        assert repo.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 1
    out = tmp_path / "out"
    export_plan(repo, "test", out)
    row = pq.read_table(out / "index_records.parquet").to_pylist()[0]
    assert (row["title_raw"], row["provider_id"]) == ("Ａ“引语”", "01")


@pytest.mark.parametrize("key", ["records", "data", "items", None, "jsonl"])
def test_json(repo, tmp_path, key):
    rows = [{"id": 0, "custom": "标题"}, {"id": 2}, {"custom": "bad"}]
    path = tmp_path / ("a.jsonl" if key == "jsonl" else "a.json")
    path.write_text("\n".join(map(json.dumps, rows)) if key == "jsonl"
                    else json.dumps({key: rows} if key else rows), "utf8")
    result = import_index(repo, path, plan="test", window=window, field_map={"title_raw": "custom"})
    assert result["accepted"] == 0 and result["skipped"] == 2
    assert result["errors"][0]["missing"] == ["title_raw"]
    assert result["errors"][1]["missing"] == ["provider_id"]
    assert not repo.db.execute("SELECT * FROM windows").fetchone()
    assert not repo.db.execute("SELECT * FROM index_records").fetchone()
    path.write_text(json.dumps(rows[0] if key == "jsonl" else rows[:1]), "utf8")
    assert import_index(repo, path, plan="test", window=window,
                        field_map={"title_raw": "custom"})["accepted"] == 1
    assert repo.db.execute("SELECT provider_id FROM index_records").fetchone()[0] == "0"


def test_import_cli(tmp_path, monkeypatch):
    from dataclasses import replace
    from typer.testing import CliRunner
    from newscollector import cli

    cfg = load_config()
    cfg = replace(cfg, paths=replace(cfg.paths, db_path=tmp_path / "index.sqlite"))
    monkeypatch.setattr(cli, "load_config", lambda: cfg)
    with cli._open(cfg) as db:
        db.create_plan("demo", cfg)
    path = tmp_path / "news.json"
    path.write_text('[{"id":1,"title":"测试"},{"title":"无编号"}]', "utf8")
    args = ["import-index", "--plan", "demo", "--file", str(path),
            "--keyword", "test", "--start", "2026-01-01", "--end", "2026-01-02"]
    result = CliRunner().invoke(cli.app, args)
    assert result.exit_code == 1 and json.loads(result.output)["accepted"] == 0
    with cli._open(cfg) as db:
        assert not db.db.execute("SELECT * FROM windows").fetchone()
    path.write_text('[{"id":1,"title":"test","url":"/invalid"}]', "utf8")
    result = CliRunner().invoke(cli.app, args)
    assert result.exit_code == 1 and "original_url" in result.output
    path.write_text('[{"id":1,"title":"test"},{"id":2,"title":"fixed"},{"id":2,"title":"dup"}]', "utf8")
    result = CliRunner().invoke(cli.app, args)
    assert result.exit_code == 0 and json.loads(result.output)["accepted"] == 2
    assert CliRunner().invoke(cli.app, args).exit_code == 0
    with cli._open(cfg) as db:
        assert db.db.execute("SELECT end_exclusive FROM windows").fetchone()[0] == "2026-01-03"


@pytest.mark.parametrize("url", ["/relative", "file:///a", "https://", "https://bad host", "https://[",
                                 "https://a:bad", "http://-wrong.org", "http://a..b"])
def test_invalid_url(repo, tmp_path, url):
    path = tmp_path / "bad.json"
    path.write_text(json.dumps([{"id":1, "title":"ok", "url":url}]), "utf8")
    result = import_index(repo, path, plan="test", window=window)
    assert not result["accepted"] and "original_url" in str(result["errors"])
    assert not repo.db.execute("SELECT * FROM windows").fetchone()


def test_unicode_lines_and_duplicates(repo, tmp_path):
    path = tmp_path / "news.jsonl"
    title = "A\u2028B\u2029C"
    row = json.dumps({"id":1, "title":title}, ensure_ascii=False)
    path.write_bytes((row + "\r\n" + row + "\n").encode())
    result = import_index(repo, path, plan="test", window=window)
    assert result["accepted"] == result["duplicates"] == 1
    assert repo.db.execute("SELECT title_raw FROM index_records").fetchone()[0] == title
    assert repo.db.execute("SELECT record_count FROM index_pages").fetchone()[0] == 1
