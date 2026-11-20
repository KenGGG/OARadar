$ErrorActionPreference = 'Stop'
$projectRoot = [IO.Path]::GetFullPath((Split-Path $PSScriptRoot -Parent))
$pythonPath = Join-Path $projectRoot '.venv\Scripts\python.exe'
$configPath = Join-Path $projectRoot 'config.yaml'
Push-Location $projectRoot
try {
    $webPort = [int](& $pythonPath -X utf8 -c "from pathlib import Path; from oa_knowledge.config import load_settings; print(load_settings(Path('config.yaml')).web.port)")
    if ($LASTEXITCODE -ne 0) { throw 'Could not read the configured Web port.' }
} finally { Pop-Location }
# Only reload this project's web UI. Leave browser and collection workers running.
$processes = @(Get-CimInstance Win32_Process -Filter "name = 'python.exe'")
$webProcesses = @($processes | Where-Object {
    $_.CommandLine -match '-m\s+oa_knowledge\.cli\s+web\s' -and
    $_.CommandLine.Replace('/', '\').IndexOf($projectRoot, [StringComparison]::OrdinalIgnoreCase) -ge 0
})
$listenerIds = @(Get-NetTCPConnection -LocalPort $webPort -State Listen -ErrorAction SilentlyContinue |
    Where-Object { $_.LocalAddress -in @('127.0.0.1', '::1') } |
    Select-Object -ExpandProperty OwningProcess -Unique)
foreach ($listenerId in $listenerIds) {
    $listener = $processes | Where-Object { $_.ProcessId -eq $listenerId }
    if (-not $listener -or $listener.CommandLine -notmatch '-m\s+oa_knowledge\.cli\s+web(?:\s|$)') {
        throw 'The configured port belongs to a different process; refusing to stop it.'
    }
    # Windows venv launchers can leave a child whose executable and relative
    # config argument omit the project path. The listener is authoritative.
    $webProcesses += $listener
}
$oldIds = @($webProcesses | Select-Object -ExpandProperty ProcessId -Unique)
foreach ($webProcessId in $oldIds) {
    Stop-Process -Id $webProcessId -Force -ErrorAction SilentlyContinue
}
Start-Sleep -Seconds 2
Start-Process -FilePath $pythonPath -ArgumentList @('-X','utf8','-m','oa_knowledge.cli','web','--config',('"' + $configPath + '"')) -WorkingDirectory $projectRoot -WindowStyle Hidden -RedirectStandardOutput (Join-Path $projectRoot 'runtime\web-refresh.stdout.log') -RedirectStandardError (Join-Path $projectRoot 'runtime\web-refresh.stderr.log')
for ($attempt = 0; $attempt -lt 20; $attempt++) {
    Start-Sleep -Milliseconds 500
    $newListeners = @(Get-NetTCPConnection -LocalPort $webPort -State Listen -ErrorAction SilentlyContinue |
        Where-Object { $_.OwningProcess -notin $oldIds -and $_.LocalAddress -in @('127.0.0.1','::1') })
    if ($newListeners.Count -gt 0) { Write-Output 'A new Web listener is running.'; return }
}
throw 'Web did not acquire its configured port after restart.'
