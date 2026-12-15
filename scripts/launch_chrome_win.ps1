param(
    [ValidateRange(1,65535)][int]$Port = 9222,
    [string]$ProfileDir = (Join-Path (Split-Path $PSScriptRoot) '.local\chrome-profile'),
    [string]$Url = 'https://www.ringdata.com/news/aboutCND',
    [switch]$CheckOnly,
    [switch]$RequireRunning,
    [switch]$AllowCustomProfile
)
$ErrorActionPreference = 'Stop'
if ($AllowCustomProfile) {
    if (!$PSBoundParameters.ContainsKey('Port')) { $Port = 9232 }
    if ($Port -eq 9222) {
        Write-Output 'Port 9222 is reserved for the legacy browser profile'; exit 3
    }
}
function Find-ChromeExecutable {
    foreach ($root in @($env:ProgramFiles, [Environment]::GetEnvironmentVariable('ProgramFiles(x86)'), $env:LOCALAPPDATA)) {
        if ($root) {
            $exe = Join-Path $root 'Google\Chrome\Application\chrome.exe'
            if (Test-Path -LiteralPath $exe -PathType Leaf) { return $exe }
        }
    }
    foreach ($hive in 'HKCU:', 'HKLM:') {
        $key = Get-Item -LiteralPath "$hive\Software\Microsoft\Windows\CurrentVersion\App Paths\chrome.exe" -ErrorAction SilentlyContinue
        if ($key) {
            $exe = ([string]$key.GetValue('')).Trim('"')
            if ($exe -and (Test-Path -LiteralPath $exe -PathType Leaf)) { return $exe }
        }
    }
}

$localRoot = [IO.Path]::GetFullPath((Join-Path (Split-Path $PSScriptRoot) '.local'))
$profilePath = [IO.Path]::GetFullPath($ProfileDir).TrimEnd('\')
$expected = Join-Path $localRoot 'chrome-profile'
$custom = ![string]::Equals($profilePath, $expected, [StringComparison]::OrdinalIgnoreCase)
if ($custom -ne $AllowCustomProfile.IsPresent -or
    !$profilePath.StartsWith($localRoot + '\', [StringComparison]::OrdinalIgnoreCase) -or
    $profilePath.StartsWith($expected + '\', [StringComparison]::OrdinalIgnoreCase)) {
    Write-Output 'Invalid project profile directory'; exit 3
}
$dir = [IO.DirectoryInfo]::new($profilePath)
while ($dir.FullName.Length -ge $localRoot.Length) {
    if ((Test-Path -LiteralPath $dir.FullName) -and
        ((Get-Item -Force -LiteralPath $dir.FullName).Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        Write-Output 'Linked profiles are not allowed'; exit 3
    }
    $dir = $dir.Parent
}
$uri = $null
if ($Url -notmatch '^https?://[^"\s\\]+$' -or ![Uri]::TryCreate($Url, [UriKind]::Absolute, [ref]$uri) -or
    !$uri.Host -or $uri.UserInfo) { Write-Output 'Invalid URL'; exit 3 }

function Test-ProjectCdp {
    try {
        $version = Invoke-RestMethod -Uri "http://127.0.0.1:$Port/json/version" -TimeoutSec 1 -MaximumRedirection 0
    } catch { return $false }
    try {
        $owners = @(Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction Stop |
            Select-Object -ExpandProperty OwningProcess -Unique)
        if ($owners.Count -ne 1 -or !$version.Browser) { throw 'Unknown listener' }
        $process = Get-CimInstance Win32_Process -Filter "ProcessId=$($owners[0])" -ErrorAction Stop
        if ($process.Name -notin 'chrome.exe','chromium.exe') { throw 'Unknown process' }
        $flags = [regex]::Matches($process.CommandLine, '(?:^|\s)(?:"--user-data-dir=([^"]+)"|--user-data-dir="([^"]+)"|--user-data-dir=([^\s"]+))(?=\s|$)')
        if ($flags.Count -ne 1) { throw 'Ambiguous profile' }
        $groups = $flags[0].Groups
        $actual = $groups[1].Value + $groups[2].Value + $groups[3].Value
        if ($actual.TrimEnd('\') -ne $profilePath) { throw 'Foreign profile' }
    } catch {
        Write-Output 'CDP ownership unverified. Refusing connection.' | Out-Host
        exit 3
    }
    return $true
}

if (Test-ProjectCdp) { Write-Output "Project CDP running on $Port"; exit 0 }
if ($RequireRunning) { Write-Output 'Project CDP unavailable'; exit 4 }
$chrome = Find-ChromeExecutable
if (!$chrome) { Write-Output 'Chrome not found (Playwright fallback available)'; exit 2 }
if ($CheckOnly) { Write-Output 'CDP offline, Chrome found'; exit 0 }
New-Item -ItemType Directory -Path $profilePath -Force | Out-Null
Start-Process -FilePath $chrome -WindowStyle Normal -ArgumentList @(
    "--remote-debugging-port=$Port", "--user-data-dir=`"$profilePath`"",
    '--no-first-run', '--no-default-browser-check', "`"$Url`""
)
$timer = [Diagnostics.Stopwatch]::StartNew()
for ($i = 0; $i -lt 40 -and $timer.Elapsed.TotalSeconds -lt 10; $i++) {
    if (Test-ProjectCdp) { Write-Output "Project CDP running on $Port"; exit 0 }
    Start-Sleep -Milliseconds 250
}
Write-Output 'Chrome started but project CDP is not ready'
exit 4
