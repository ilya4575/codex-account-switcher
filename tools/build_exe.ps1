# Build a single-file CodexAccountSwitcher.exe (PyInstaller one-file, windowed).
# Run from anywhere: powershell -ExecutionPolicy Bypass -File tools\build_exe.ps1
$ErrorActionPreference = "Stop"

$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

python -m pip show pyinstaller *> $null
if ($LASTEXITCODE -ne 0) {
    Write-Host "Installing PyInstaller..."
    python -m pip install --user pyinstaller
}

python -m pip show pywebview *> $null
if ($LASTEXITCODE -ne 0) {
    Write-Host "Installing pywebview..."
    python -m pip install --user pywebview
}

python -m PyInstaller `
    --noconfirm --clean --onefile --windowed `
    --name CodexAccountSwitcher `
    --icon "app\assets\icon.ico" `
    --add-data "app\switcher_ui.js;app" `
    --add-data "app\login_autofill.js;app" `
    --add-data "app\gui.html;app" `
    --add-data "app\assets\icon.ico;app\assets" `
    --hidden-import app.tray `
    --hidden-import app.gui `
    --hidden-import webview.platforms.winforms `
    --hidden-import webview.platforms.edgechromium `
    --collect-all webview `
    --collect-all pythonnet `
    --collect-all clr_loader `
    run_switcher.py
if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed" }

Remove-Item -Recurse -Force build -ErrorAction SilentlyContinue
Remove-Item -Force CodexAccountSwitcher.spec -ErrorAction SilentlyContinue

$exe = Join-Path $root "dist\CodexAccountSwitcher.exe"
if (Test-Path $exe) {
    $mb = [math]::Round((Get-Item $exe).Length / 1MB, 2)
    Write-Host "Built: $exe ($mb MB)"
} else {
    throw "EXE not found at $exe"
}
