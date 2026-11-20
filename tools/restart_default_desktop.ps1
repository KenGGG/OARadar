$ErrorActionPreference = 'Stop'
$projectRoot = [IO.Path]::GetFullPath((Split-Path $PSScriptRoot -Parent))
$pythonPath = Join-Path $projectRoot '.venv\Scripts\python.exe'
$configPath = Join-Path $projectRoot 'config.yaml'
Push-Location $projectRoot
try {
    $runtimePath = & $pythonPath -X utf8 -c "from pathlib import Path; from oa_knowledge.config import load_settings; print(load_settings(Path('config.yaml')).runtime_root)"
    if ($LASTEXITCODE -ne 0) { throw 'Could not read runtime configuration.' }
    $statePath = Join-Path $runtimePath 'desktop-collection.json'
    $resultPath = Join-Path $runtimePath 'desktop-restart-result.json'
    try {
        # Do not interrupt an active OA job or a browser lease.
        @'
from pathlib import Path
from datetime import datetime, timezone
from sqlalchemy import select
from sqlalchemy.orm import Session
from oa_knowledge.config import load_settings
from oa_knowledge.db.engine import create_db_engine
from oa_knowledge.db.models import OperationJob, ResourceLease
from oa_knowledge.done_collection import JOB_TYPES
s=load_settings(Path('config.yaml')); engine=create_db_engine(s.database_path)
with Session(engine) as db:
    busy=db.scalar(select(OperationJob.id).where(OperationJob.job_type.in_(JOB_TYPES),OperationJob.status.in_(['queued','running']))) is not None
    busy=busy or db.scalar(select(ResourceLease.id).where(ResourceLease.resource_key=='oa_browser',ResourceLease.expires_at>datetime.now(timezone.utc))) is not None
engine.dispose()
raise SystemExit(1 if busy else 0)
'@ | & $pythonPath -X utf8 -
        if ($LASTEXITCODE -ne 0) { throw 'Browser work is active or its status could not be verified.' }
        $state = Get-Content -LiteralPath $statePath -Raw | ConvertFrom-Json
        if (([DateTimeOffset]::UtcNow - [DateTimeOffset]::Parse($state.heartbeat_at)).TotalSeconds -gt 30) { throw 'Desktop heartbeat is stale.' }
        $oldPid = [int]$state.pid
        $process = Get-CimInstance Win32_Process -Filter "ProcessId = $oldPid"
        if (-not $process -or $process.Name -ne 'python.exe' -or $process.CommandLine -notmatch '-m\s+oa_knowledge\.desktop_collection(?:\s|$)') { throw 'Desktop process identity mismatch.' }
        if ($process.CommandLine.Replace('/', '\').IndexOf($projectRoot, [StringComparison]::OrdinalIgnoreCase) -lt 0) { throw 'Desktop process does not identify this project.' }
        Stop-Process -Id $oldPid -Force
        Wait-Process -Id $oldPid -Timeout 10 -ErrorAction SilentlyContinue
        Start-Process -FilePath $pythonPath -ArgumentList @('-X','utf8','-m','oa_knowledge.desktop_collection',('"' + $configPath + '"')) -WorkingDirectory $projectRoot -WindowStyle Hidden -RedirectStandardOutput (Join-Path $runtimePath 'desktop-reloaded.stdout.log') -RedirectStandardError (Join-Path $runtimePath 'desktop-reloaded.stderr.log')
        for ($attempt = 0; $attempt -lt 30; $attempt++) {
            Start-Sleep -Milliseconds 500
            $current = Get-Content -LiteralPath $statePath -Raw | ConvertFrom-Json
            if ([int]$current.pid -ne $oldPid -and (Get-Process -Id ([int]$current.pid) -ErrorAction SilentlyContinue)) {
                @{status='completed';old_pid=$oldPid;new_pid=[int]$current.pid} | ConvertTo-Json | Set-Content -LiteralPath $resultPath -Encoding utf8
                return
            }
        }
        throw 'A new desktop heartbeat was not observed.'
    } catch {
        @{status='failed';reason=$_.Exception.Message} | ConvertTo-Json | Set-Content -LiteralPath $resultPath -Encoding utf8
        throw
    }
} finally { Pop-Location }
