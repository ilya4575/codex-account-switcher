# Creates a Startup shortcut so the switcher (window + tray) launches at Windows logon.
# The manager then starts Codex with the debugging port and injects the account panel.
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$script = Join-Path $root 'run_switcher.py'
$cmd = Get-Command pythonw.exe -ErrorAction SilentlyContinue
if ($cmd) {
    $pyw = $cmd.Source
} else {
    $pyw = $null
    foreach ($ver in @('Python313', 'Python312', 'Python311', 'Python310', 'Python39')) {
        $cand = Join-Path $env:LOCALAPPDATA (Join-Path 'Programs\Python' (Join-Path $ver 'pythonw.exe'))
        if (Test-Path -LiteralPath $cand) { $pyw = $cand; break }
    }
}
if (-not $pyw) { throw 'pythonw.exe not found (Python 3.9-3.13 required). Install Python and retry.' }
if (-not (Test-Path -LiteralPath $script)) { throw "run_switcher.py not found at $script" }
$startup = [Environment]::GetFolderPath([Environment+SpecialFolder]::Startup)
$lnk = Join-Path $startup 'Codex Account Switcher.lnk'
$ws = New-Object -ComObject WScript.Shell
$s = $ws.CreateShortcut($lnk)
$s.TargetPath = $pyw
$s.Arguments = '"' + $script + '"'
$s.WorkingDirectory = $root
$s.WindowStyle = 7
$s.Description = 'Codex Account Switcher (window + tray, starts Codex with the account panel)'
$s.Save()
Write-Output "Startup shortcut created: $lnk"
