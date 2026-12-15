import shutil
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from newscollector import cli


@pytest.mark.skipif(not shutil.which("powershell"), reason="Windows PowerShell")
@pytest.mark.parametrize("case,code_expected", [("valid",0), ("foreign",3), ("unknown",3),
    ("outside",3), ("sibling",3), ("badurl",3), ("startup",0), ("timeout",4)])
def test_script(case,code_expected,tmp_path):
    script = Path("scripts/launch_chrome_win.ps1").resolve()
    code = r"""
    $e=$null
    [void][System.Management.Automation.Language.Parser]::ParseFile($argsPath,[ref]$null,[ref]$e)
    if ($e) {exit 9}
    $target = Join-Path (Split-Path (Split-Path $argsPath)) '.local\chrome-profile'
    $global:tries = 0
    function Invoke-RestMethod {
        $global:tries++
        if ($case -eq 'timeout' -or ($case -eq 'startup' -and $global:tries -lt 3)) {throw 'offline'}
        @{ Browser='synthetic' }
    }
    function Get-NetTCPConnection { [pscustomobject]@{OwningProcess=71} }
    function Get-CimInstance {
        if ($case -eq 'unknown') { throw 'unavailable' }
        $dir = $target
        if ($case -eq 'foreign') { $dir += '-other' }
        @{Name='chrome.exe';CommandLine=('chrome.exe --user-data-dir="' + $dir + '"')}
    }
    function Start-Process { if ($case -notin 'startup','timeout') {throw 'unexpected launch'} }
    function Start-Sleep {}
    function New-Item {}
    function Test-Path {param($LiteralPath,$PathType) return $LiteralPath -like '*chrome.exe'}
    if ($case -eq 'sibling') { $target += '-other'; & $argsPath -ProfileDir $target -CheckOnly }
    elseif ($case -eq 'outside') { & $argsPath -ProfileDir (Split-Path $argsPath) }
    elseif ($case -eq 'badurl') { & $argsPath -Url 'file:///bad' }
    elseif ($case -in 'startup','timeout') { & $argsPath }
    else { & $argsPath -CheckOnly }
    exit $LASTEXITCODE
    """
    result = subprocess.run(["powershell", "-NoProfile", "-Command",
                             "$case='" + case + "';$argsPath='" + str(script).replace("'", "''") + "';" + code],
                            capture_output=True)
    assert result.returncode == code_expected, (result.stdout,result.stderr)
    if not code_expected:
        assert b"running" in result.stdout


@pytest.mark.parametrize("check", [True, False])
def test_missing_chrome(monkeypatch, check):
    monkeypatch.setattr(cli, "verify_cdp", lambda url: None)
    monkeypatch.setattr(cli.subprocess, "run", lambda *a, **kw: MagicMock(returncode=2))
    manager = MagicMock()
    monkeypatch.setattr(cli, "async_playwright", lambda: manager)
    launch = AsyncMock()
    manager.__aenter__.return_value.chromium.launch_persistent_context = launch
    launch.return_value.pages = [AsyncMock()]
    if check:
        with pytest.raises(cli.typer.Exit) as exc:
            cli.browser_launch(9321, "https://example.org", True)
        assert exc.value.exit_code == 2
        launch.assert_not_called()
    else:
        cli.browser_launch(9321, "https://example.org", False)
        assert "--remote-debugging-port=9321" in launch.call_args.kwargs["args"]
        assert Path(launch.call_args.args[0]).name == "chrome-profile"


@pytest.mark.parametrize("url", ["javascript:bad", "https://", "https://a/ x"])
async def test_fallback_rejects_url(monkeypatch,url):
    monkeypatch.setattr(cli,"async_playwright",lambda: pytest.fail("unexpected browser"))
    with pytest.raises(ValueError):
        await cli._fallback(9222,url)


async def test_unverified_cdp(monkeypatch):
    from newscollector.index import ringdata_cdp as rd
    monkeypatch.setattr(rd,"async_playwright",lambda: pytest.fail("unexpected attachment"))
    monkeypatch.setattr(subprocess,"run",lambda *a,**k: MagicMock(returncode=3))
    for endpoint in ("http://127.0.0.1:9222","http://example.org:9222"):
        with pytest.raises(ValueError):
            async with rd._session(endpoint,None,None,1):
                pytest.fail("unexpected attachment")


async def test_fallback_requires_verified_listener(monkeypatch):
    manager = MagicMock()
    launch = AsyncMock()
    page = AsyncMock()
    launch.return_value.pages = [page]
    manager.__aenter__.return_value.chromium.launch_persistent_context = launch
    monkeypatch.setattr(cli, "async_playwright", lambda: manager)

    def reject(url):
        raise ValueError("foreign listener")

    monkeypatch.setattr(cli, "verify_cdp", reject)
    with pytest.raises(ValueError, match="foreign"):
        await cli._fallback(9222, "https://example.org")
    page.goto.assert_not_called()


async def test_fallback_rejects_linked_profile(monkeypatch, tmp_path):
    monkeypatch.setattr(cli, "async_playwright", lambda: pytest.fail("unexpected browser"))
    monkeypatch.setattr(Path, "resolve", lambda self: tmp_path)
    with pytest.raises(ValueError):
        await cli._fallback(9222, "https://example.org")
