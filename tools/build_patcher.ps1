# Build a single-file CodexPatcher.exe (PyInstaller one-file, windowed).
# Run from anywhere: powershell -ExecutionPolicy Bypass -File tools\build_patcher.ps1
$ErrorActionPreference = "Stop"

$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

python -m pip show pyinstaller *> $null
if ($LASTEXITCODE -ne 0) {
    Write-Host "Installing PyInstaller..."
    python -m pip install --user pyinstaller
}

python -m pip show psutil *> $null
if ($LASTEXITCODE -ne 0) {
    Write-Host "Installing psutil..."
    python -m pip install --user psutil
}

python -m PyInstaller `
    --noconfirm --clean --onefile --windowed `
    --name CodexPatcher `
    --icon "app\assets\icon.ico" `
    --hidden-import psutil `
    --hidden-import app.patcher `
    run_patcher.py
if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed" }

Remove-Item -Recurse -Force build -ErrorAction SilentlyContinue
Remove-Item -Force CodexPatcher.spec -ErrorAction SilentlyContinue

$exe = Join-Path $root "dist\CodexPatcher.exe"
if (Test-Path $exe) {
    $mb = [math]::Round((Get-Item $exe).Length / 1MB, 2)
    Write-Host "Built: $exe ($mb MB)"
} else {
    throw "EXE not found at $exe"
}
