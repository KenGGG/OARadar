$ErrorActionPreference = 'Stop'
$projectRoot = [IO.Path]::GetFullPath((Split-Path $PSScriptRoot -Parent))
$pythonPath = Join-Path $projectRoot '.venv\Scripts\python.exe'
$configPath = Join-Path $projectRoot 'config.yaml'
Push-Location $projectRoot
try {
    $infoText = @'
from pathlib import Path
import json
from oa_knowledge.config import load_settings
from oa_knowledge.archive_classification import CLASSIFIER_REVISION
from oa_knowledge.source_library import CLASSIFIER_IMPLEMENTATION_SHA256
from oa_knowledge.code_revision import package_fingerprint
s=load_settings(Path('config.yaml'))
print(json.dumps({'runtime':str(s.runtime_root),'port':s.web.port,'revision':CLASSIFIER_REVISION,'implementation':CLASSIFIER_IMPLEMENTATION_SHA256,'package':package_fingerprint()}))
'@ | & $pythonPath -X utf8 -
    if ($LASTEXITCODE -ne 0) { throw 'Could not read local service configuration.' }
    $info = $infoText | ConvertFrom-Json
    $resultPath = Join-Path $info.runtime 'classification-services-reload-result.json'
    try {
        function Verified-Process([int]$processId, [string]$pattern) {
            $candidate = Get-CimInstance Win32_Process -Filter "ProcessId = $processId"
            if (-not $candidate -or $candidate.Name -ne 'python.exe') { throw 'Service process identity mismatch.' }
            if ([string]::IsNullOrWhiteSpace($candidate.CommandLine)) {
                throw [UnauthorizedAccessException]::new('Windows requires administrator access to verify the service process.')
            }
            if ($candidate.CommandLine -notmatch $pattern -or
                $candidate.CommandLine.Replace('/', '\').IndexOf($projectRoot, [StringComparison]::OrdinalIgnoreCase) -lt 0) {
                throw 'Service command does not identify this project and module.'
            }
            return $candidate
        }
        $statePath = Join-Path $info.runtime 'local-delivery-worker.json'
        $state = Get-Content -LiteralPath $statePath -Raw | ConvertFrom-Json
        if (([DateTimeOffset]::UtcNow - [DateTimeOffset]::Parse($state.heartbeat_at)).TotalSeconds -gt 45) { throw 'Classification worker heartbeat is stale.' }
        $workerPid = [int]$state.pid
        $null = Verified-Process $workerPid '-m\s+oa_knowledge\.local_delivery_worker(?:\s|$)'
        $webIds = @(Get-NetTCPConnection -LocalPort ([int]$info.port) -State Listen |
            Where-Object { $_.LocalAddress -in @('127.0.0.1','::1') } |
            Select-Object -ExpandProperty OwningProcess -Unique)
        if ($webIds.Count -ne 1) { throw 'Expected one local Web listener.' }
        $webPid = [int]$webIds[0]
        $null = Verified-Process $webPid '-m\s+oa_knowledge\.cli\s+web(?:\s|$)'
        $guardText = @'
from pathlib import Path
import sys,json
from oa_knowledge.config import load_settings
from oa_knowledge.db.engine import create_db_engine
from oa_knowledge.worker_reload import reload_status
s=load_settings(Path('config.yaml'));e=create_db_engine(s.database_path)
r=reload_status(e,int(sys.argv[1]));print(json.dumps(r))
e.dispose()
raise SystemExit(0 if r['can_reload'] else 1)
'@ | & $pythonPath -X utf8 - $workerPid
        if ($LASTEXITCODE -ne 0) { throw 'A local operation is active; no services were stopped.' }
        $guard = $guardText | ConvertFrom-Json
        # Only these two verified local services. The desktop OA collector,
        # browser, credentials, scheduled tasks and parser processes are untouched.
        Stop-Process -Id $workerPid -Force
        Stop-Process -Id $webPid -Force
        foreach ($oldId in @($workerPid,$webPid)) { Wait-Process -Id $oldId -Timeout 10 -ErrorAction SilentlyContinue }
        $oldCachePrefix = $env:PYTHONPYCACHEPREFIX
        try {
            $env:PYTHONPYCACHEPREFIX = Join-Path $info.runtime ('code-cache\' + $info.package.Substring(0,16))
            Start-Process -FilePath $pythonPath -ArgumentList @('-X','utf8','-m','oa_knowledge.local_delivery_worker',('"'+$configPath+'"')) -WorkingDirectory $projectRoot -WindowStyle Hidden -RedirectStandardOutput (Join-Path $info.runtime 'classification-reloaded.stdout.log') -RedirectStandardError (Join-Path $info.runtime 'classification-reloaded.stderr.log')
            Start-Process -FilePath $pythonPath -ArgumentList @('-X','utf8','-m','oa_knowledge.cli','web','--config',('"'+$configPath+'"')) -WorkingDirectory $projectRoot -WindowStyle Hidden -RedirectStandardOutput (Join-Path $info.runtime 'classification-web-reloaded.stdout.log') -RedirectStandardError (Join-Path $info.runtime 'classification-web-reloaded.stderr.log')
        } finally { $env:PYTHONPYCACHEPREFIX = $oldCachePrefix }
        for ($attempt=0; $attempt -lt 60; $attempt++) {
            Start-Sleep -Milliseconds 500
            $current = Get-Content -LiteralPath $statePath -Raw | ConvertFrom-Json
            $workerReady = [int]$current.pid -ne $workerPid -and
                $current.classifier_revision -eq $info.revision -and
                $current.classifier_implementation_sha256 -eq $info.implementation -and
                $current.loaded_code_sha256 -eq $info.package -and
                (Get-Process -Id ([int]$current.pid) -ErrorAction SilentlyContinue)
            if (-not $workerReady) { continue }
            try { $health = Invoke-RestMethod -Uri ('http://127.0.0.1:'+$info.port+'/api/service-health') -TimeoutSec 3 }
            catch { continue }
            if ($health.server_code.classifier_revision -eq $info.revision -and
                $health.server_code.classifier_implementation_sha256 -eq $info.implementation -and
                $health.server_code.loaded_code_sha256 -eq $info.package) {
                @{status='completed';worker_pid=[int]$current.pid;classifier_revision=$info.revision;implementation_sha256=$info.implementation;web_code_verified=$true;inventory_checkpoints_recovered=$guard.expired_inventory_checkpoints} |
                    ConvertTo-Json | Set-Content -LiteralPath $resultPath -Encoding utf8
                try { & (Join-Path $PSScriptRoot 'clean_code_cache.ps1') -Apply }
                catch { Write-Warning ("Bytecode cache cleanup deferred: " + $_.Exception.Message) }
                return
            }
        }
        throw 'Replacement service code could not be verified before the observation deadline.'
    } catch {
        $resultStatus = if ($_.Exception -is [UnauthorizedAccessException]) { 'permission_required' } else { 'failed' }
        @{status=$resultStatus;reason=$_.Exception.Message} | ConvertTo-Json | Set-Content -LiteralPath $resultPath -Encoding utf8
        throw
    }
} finally { Pop-Location }
