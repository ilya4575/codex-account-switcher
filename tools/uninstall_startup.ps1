# Removes the Startup shortcut created by install_startup.ps1.
$startup = [Environment]::GetFolderPath([Environment+SpecialFolder]::Startup)
$lnk = Join-Path $startup 'Codex Account Switcher.lnk'
if (Test-Path -LiteralPath $lnk) {
    Remove-Item -LiteralPath $lnk -Force
    Write-Output "Startup shortcut removed: $lnk"
} else {
    Write-Output 'Startup shortcut not found.'
}
