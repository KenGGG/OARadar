#Requires -RunAsAdministrator
param([Parameter(Mandatory=$true)][int]$ExpectedProcessId)
$ErrorActionPreference = 'Stop'
$oaRoot = Split-Path $PSScriptRoot -Parent
$kenRoot = [IO.Path]::GetFullPath((Join-Path (Split-Path $oaRoot -Parent) 'KenPulse'))
$health = Invoke-RestMethod -Uri 'http://127.0.0.1:9377/health' -TimeoutSec 10
if ($health.pid -ne $ExpectedProcessId -or -not $health.ok) { throw 'Supervisor identity changed.' }
$process = Get-CimInstance Win32_Process -Filter ('ProcessId = ' + $ExpectedProcessId)
if (-not $process -or $process.Name -ne 'python.exe' -or
    -not $process.ExecutablePath.StartsWith(($kenRoot + '\'),[StringComparison]::OrdinalIgnoreCase) -or
    $process.CommandLine -notmatch 'kenpulse\.py(?:"|\s|$)') {
    throw 'Process is not the KenPulse supervisor.'
}
$listener = @(Get-NetTCPConnection -LocalPort 9377 -State Listen)
if (-not $listener.Count -or @($listener | Where-Object OwningProcess -ne $ExpectedProcessId).Count) {
    throw 'Supervisor listener identity changed.'
}
# Do not enumerate or terminate children: they are the live business services.
Stop-Process -Id $ExpectedProcessId -ErrorAction Stop
@{status='supervisor_stopped';pid=$ExpectedProcessId;children_stopped=$false} | ConvertTo-Json |
    Set-Content -Encoding UTF8 (Join-Path $oaRoot 'runtime\kenpulse-adaptation\reload-result.json')
