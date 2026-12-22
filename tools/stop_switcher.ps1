# Stops the Codex Account Switcher manager process (the Codex app itself keeps running).
$procs = @(Get-CimInstance Win32_Process -Filter "Name='pythonw.exe' OR Name='python.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -and $_.CommandLine -like '*run_switcher.py*' })
if ($procs.Count -eq 0) {
    Write-Output 'Codex Account Switcher is not running.'
    return
}
foreach ($p in $procs) {
    Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue
    Write-Output ("Stopped manager pid " + $p.ProcessId)
}
