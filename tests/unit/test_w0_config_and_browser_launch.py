import io
import json
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
import yaml
from typer.testing import CliRunner

from newscollector import cli, runner
from newscollector.config import load_config
from newscollector.index import ringdata_cdp
from newscollector.index.planner import full_range_window

SITE = "config/rider_four_websites.yaml"
PAPER = "config/rider_four_newspapers.yaml"


@pytest.fixture
def root(tmp_path, monkeypatch):
    shutil.copytree("config", tmp_path / "config")
    monkeypatch.setattr(cli, "ROOT", tmp_path)
    monkeypatch.chdir(tmp_path)
    return tmp_path


def invoke(*args):
    result = CliRunner().invoke(cli.app, list(args))
    assert result.exit_code == 0, (result.output, result.exception)
    return result


def test_website_config(root):
    cfg = load_config(SITE)
    legacy = load_config(PAPER)
    assert cfg.plan_name == "rider-four-websites-2020-2026"
    assert cfg.enabled_sources() == ["people_cn", "xinhua_net", "chinanews", "cctv_web"]
    assert cfg.keywords == {
        "primary": "外卖骑手 外卖员 外卖小哥 送餐员 网约配送员 外卖配送员 外卖送餐员 送餐小哥 外卖配送人员 外卖师傅 跑外卖 送外卖".split(),
        "expanded": "网络配送员 即时配送员 配送骑手 众包骑手 专送骑手 美团骑手 饿了么骑手 京东外卖骑手 蓝骑士".split(),
    }
    assert cfg.export.default_carrier == "all"
    assert legacy.export.default_carrier == load_config().export.default_carrier == "newspaper"
    assert legacy.keywords == yaml.safe_load(Path("config/keywords.yaml").read_text("utf-8"))
    assert cfg.templates == legacy.templates and cfg.newspapers == legacy.newspapers
    assert cfg.paths.chrome_profile_dir == root / ".local/websites-chrome-profile"
    assert legacy.paths.chrome_profile_dir == root / ".local/chrome-profile"
    assert cfg.paths.db_path == root / "data/websites/db/collector.sqlite3"
    assert all(p.is_relative_to(root / "data/websites") for k, p in vars(cfg.paths).items()
               if k != "chrome_profile_dir")
    shutil.copytree("config", "other/config")
    assert cfg.config_hash == load_config(root / "other" / SITE).config_hash


def test_keywords_and_limits(root):
    Path("config/keywords.yaml").write_text("primary: [legacy]\n", "utf-8")
    Path("config/keywords_websites.yaml").write_text("primary: [isolated]\n", "utf-8")
    path = Path(SITE)
    raw = yaml.safe_load(path.read_text("utf-8"))
    default = Path("config/default.yaml")
    settings = yaml.safe_load(default.read_text("utf-8"))
    settings["search"]["reported_display_cap"] = 9999
    settings["search"].pop("split_threshold")
    default.write_text(yaml.safe_dump(settings), "utf-8")
    for value in ("keywords_websites.yaml", str(root / "config/keywords_websites.yaml"), None):
        raw["keywords_file"] = value
        path.write_text(yaml.safe_dump(raw), "utf-8")
        cfg = load_config(path)
        assert cfg.search.reported_display_cap == 9999 and cfg.search.split_threshold == 8500
        assert cfg.keywords == {"primary": ["legacy" if value is None else "isolated"]}
        assert json.loads(cfg.config_json).get("keywords_file") in (None, "keywords_websites.yaml", "config/keywords_websites.yaml")
    raw["export"]["default_carrier"] = "invalid"
    path.write_text(yaml.safe_dump(raw), "utf-8")
    with pytest.raises(ValueError, match="default_carrier"):
        load_config(path)


@pytest.mark.parametrize("value", [
    "https://user:synthetic-secret@example.org/list", "https://example.org/list",
    "list?token=synthetic-secret", 42,
    "", "   ", "file:/C:/synthetic/keywords.yaml",
])
def test_invalid_keywords_file(root, monkeypatch, value):
    path = root / SITE
    raw = yaml.safe_load(path.read_text("utf-8"))
    raw["keywords_file"] = value
    path.write_text(yaml.safe_dump(raw), "utf-8")
    probe = MagicMock(return_value=False)
    monkeypatch.setattr(Path, "is_file", probe)
    with pytest.raises(ValueError) as exc:
        load_config(path)
    assert "synthetic-secret" not in str(exc.value)
    assert "synthetic/keywords.yaml" not in str(exc.value)
    probe.assert_not_called()


def test_export_section(root):
    path = root / SITE
    raw = yaml.safe_load(path.read_text("utf-8"))
    raw["export"] = None
    path.write_text(yaml.safe_dump(raw), "utf-8")
    export = load_config(path).export
    assert export.default_carrier == "newspaper" and not export.explicit
    raw["export"] = []
    path.write_text(yaml.safe_dump(raw), "utf-8")
    with pytest.raises(ValueError, match="Invalid export section"):
        load_config(path)


@pytest.mark.parametrize("config,source,override,expected", [
    (SITE, "people_cn", None, "all"), (SITE, "people_cn", "website", "website"),
    (PAPER, "people_daily", None, "newspaper"), (PAPER, "ringdata", None, None),
    (SITE, "ringdata", None, "all"),
])
def test_export(root, monkeypatch, config, source, override, expected):
    cfg = load_config(config)
    with cli._open(cfg) as repo:
        repo.create_plan("p", cfg, [full_range_window("word", cfg.search.start_date, cfg.search.end_date, source)])
    export = MagicMock()
    monkeypatch.setattr("newscollector.export.export_plan", export)
    invoke("export", "--config", config, "--plan", "p", *(["--carrier", override] if override else []))
    assert export.call_args.kwargs["carrier"] == expected


@pytest.mark.parametrize("options,port,name", [
    ([], "9222", None), (["--config", SITE], "9232", "websites-chrome-profile"),
    (["--config", SITE, "--profile", ".local/custom", "--port", "9345"], "9345", "custom"),
    (["--profile", ".local/sub/custom"], "9232", "sub/custom"),
    (["--profile", ".local/chrome-profile"], "9222", None),
    (["--config", PAPER], "9222", None),
])
def test_launch(root, monkeypatch, options, port, name):
    run = MagicMock(return_value=MagicMock(returncode=0))
    monkeypatch.setattr(subprocess, "run", run)
    invoke("browser-launch", *options)
    args = run.call_args.args[0]
    assert args[args.index("-Port") + 1] == port
    if name:
        assert "-AllowCustomProfile" in args
        assert args[args.index("-ProfileDir") + 1] == str(root / ".local" / name)
    else:
        assert "-AllowCustomProfile" not in args and "-ProfileDir" not in args


@pytest.fixture
def no_browser(root, monkeypatch):
    monkeypatch.setattr(ringdata_cdp, "__file__", str(root / "src/newscollector/index/ringdata_cdp.py"))
    blocked = MagicMock(side_effect=AssertionError("unexpected browser operation"))
    monkeypatch.setattr(subprocess, "run", blocked)
    monkeypatch.setattr(cli, "async_playwright", blocked)
    monkeypatch.setattr(cli, "verify_cdp", blocked)
    yield
    blocked.assert_not_called()


@pytest.mark.parametrize("options", [
    ["--config", SITE, "--port", "9222"],
    ["--profile", ".local/custom-profile", "--port", "9222"],
    ["--config", SITE, "--profile", ".local/chrome-profile"],
    ["--config", SITE, "--profile", ".local/custom/../chrome-profile", "--port", "9232"],
    ["--profile", ".local/chrome-profile/sub"],
    ["--config", SITE, "--profile", ".local/chrome-profile/sub"],
])
def test_rejected_launch(no_browser, options):
    result = CliRunner().invoke(cli.app, ["browser-launch", *options])
    assert result.exit_code == 2


@pytest.mark.parametrize("port,profile", [(9222, ".local/custom"), (9232, ".local/chrome-profile/sub")])
async def test_rejected_browser_helpers(no_browser, port, profile):
    with pytest.raises(ValueError):
        await cli._fallback(port, "https://example.org", profile)
    with pytest.raises(ValueError):
        ringdata_cdp.verify_cdp(f"http://127.0.0.1:{port}", profile)


def test_invalid_profiles(root, monkeypatch):
    monkeypatch.setattr(subprocess, "run", lambda *_: pytest.fail("unexpected launch"))
    for profile in (".local", ".local-other/sub", ".local/../outside", str(root.parent)):
        assert CliRunner().invoke(cli.app, ["browser-launch", "--profile", profile]).exit_code == 2
    link = root / ".local/link"
    link.parent.mkdir()
    outside = root / "outside"
    outside.mkdir()
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError:
        # Windows accounts without symlink privilege still support junctions.
        subprocess.check_call(["cmd.exe", "/c", "mklink", "/J", str(link), str(outside)])
    assert CliRunner().invoke(cli.app, ["browser-launch", "--profile", ".local/link/sub"]).exit_code == 2


@pytest.mark.skipif(not shutil.which("powershell"), reason="Windows PowerShell")
@pytest.mark.parametrize("case,expected", [
    ("valid", 0), ("foreign", 3), ("outside", 3), ("root", 3), ("linked", 3),
    ("protected", 3), ("legacy", 3), ("descendant", 3),
])
def test_custom_script(tmp_path, case, expected):
    script = tmp_path / "scripts/launch_chrome_win.ps1"
    script.parent.mkdir()
    shutil.copyfile("scripts/launch_chrome_win.ps1", script)
    code = r"""
    $localRoot = Join-Path (Split-Path (Split-Path $script)) '.local'
    $target = Join-Path $localRoot 'custom\nested'
    $options = @{}
    if ($case -eq 'protected') { $options.Port = 9222 }
    if ($case -eq 'legacy') { $target = Join-Path $localRoot 'chrome-profile'; $options.Port = 9232 }
    if ($case -eq 'descendant') { $target = Join-Path $localRoot 'chrome-profile\sub' }
    if ($case -eq 'outside') { $target = $localRoot + '-other\custom' }
    if ($case -eq 'root') { $target = $localRoot }
    function Test-Path { param($LiteralPath) $case -eq 'linked' -and $LiteralPath.EndsWith('custom') }
    function Get-Item { @{Attributes=[IO.FileAttributes]::ReparsePoint} }
    $global:probes = 0
    function Invoke-RestMethod {
        param($Uri)
        $global:probes++
        if ($Uri -ne 'http://127.0.0.1:9232/json/version') { throw 'wrong port' }
        @{Browser='synthetic'}
    }
    function Get-NetTCPConnection { [pscustomobject]@{OwningProcess=71} }
    function Get-CimInstance {
        $actual = $target
        if ($case -eq 'foreign') { $actual += '-other' }
        @{Name='chrome.exe';CommandLine=('chrome.exe --user-data-dir="' + $actual + '"')}
    }
    & $script -ProfileDir $target -AllowCustomProfile -RequireRunning @options
    if ($case -notin 'valid','foreign' -and $global:probes) { exit 9 }
    exit $LASTEXITCODE
    """
    prefix = "$case='" + case + "';$script='" + str(script).replace("'", "''") + "';"
    result = subprocess.run(["powershell", "-NoProfile", "-Command", prefix + code], capture_output=True)
    assert result.returncode == expected, (result.stdout, result.stderr)


async def test_custom_fallback(root, monkeypatch):
    monkeypatch.setattr(ringdata_cdp, "__file__", str(root / "src/newscollector/index/ringdata_cdp.py"))
    run = MagicMock(return_value=MagicMock(returncode=0))
    monkeypatch.setattr(subprocess, "run", run)
    manager = MagicMock()
    launch = AsyncMock()
    manager.__aenter__.return_value.chromium.launch_persistent_context = launch
    launch.return_value.pages = [AsyncMock()]
    monkeypatch.setattr(cli, "async_playwright", lambda: manager)
    profile = root / ".local/custom"
    await cli._fallback(9232, "https://example.org", profile)
    assert launch.call_args.args[0] == profile
    assert run.call_args.args[0][-4:] == ["-RequireRunning", "-ProfileDir", str(profile), "-AllowCustomProfile"]


def test_startup_paths(root, monkeypatch):
    monkeypatch.setattr(runner, "run_plan", AsyncMock(return_value={"status": "ok"}))
    for args in (["init"], ["plan", "create", "--name", "p", "--source", "ringdata"],
                 ["run", "--plan", "p"], ["resume", "--plan", "p"]):
        stream = io.StringIO()
        monkeypatch.setattr(sys, "__stderr__", stream)
        result = invoke(*args, "--config", SITE)
        diagnostics = result.stderr + stream.getvalue()
        assert f"db_path={root / 'data/websites/db/collector.sqlite3'}" in diagnostics
        assert f"chrome_profile_dir={root / '.local/websites-chrome-profile'}" in diagnostics
        if args[0] in ("run", "resume"):
            assert json.loads(result.stdout) == {"status": "ok"}
