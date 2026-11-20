$ErrorActionPreference = 'Stop'
$projectRoot = [IO.Path]::GetFullPath((Split-Path $PSScriptRoot -Parent))
$pythonPath = Join-Path $projectRoot '.venv\Scripts\python.exe'
Push-Location $projectRoot
try {
    # Never interrupt a parser, attachment download or a live browser batch.
    @'
from pathlib import Path
from sqlalchemy import select, func
from sqlalchemy.orm import Session
from oa_knowledge.config import load_settings
from oa_knowledge.db.engine import create_db_engine
from oa_knowledge.db.models import PipelineTask, ParseJob, ResourceLease, OperationJob
settings=load_settings(Path('config.yaml'))
engine=create_db_engine(settings.database_path)
with Session(engine) as db:
    busy = any(db.scalar(select(func.count()).select_from(model).where(model.status=='running')) for model in (PipelineTask, ParseJob))
    busy = busy or db.scalar(select(func.count()).select_from(ResourceLease).where(ResourceLease.resource_key=='oa_browser'))
    busy = busy or db.scalar(select(func.count()).select_from(OperationJob).where(OperationJob.job_type=='done_download',OperationJob.status=='running'))
engine.dispose()
raise SystemExit(1 if busy else 0)
'@ | & $pythonPath -X utf8 -
    if ($LASTEXITCODE -ne 0) { throw 'A browser batch or file conversion is active; retry after it finishes.' }
    Disable-ScheduledTask -TaskName 'OARadar-ProcessWatchdog' | Out-Null
    Stop-ScheduledTask -TaskName 'OARadar-ProcessWatchdog' -ErrorAction SilentlyContinue
    Stop-ScheduledTask -TaskName 'OARadar-DailyDone' -ErrorAction SilentlyContinue
    try {
        foreach ($pattern in @('-m\s+oa_knowledge\.cli\s+daily-done\s', '-m\s+oa_knowledge\.desktop_collection\s', '-m\s+oa_knowledge\.cli\s+worker\s')) {
            $processes = @(Get-CimInstance Win32_Process -Filter "name = 'python.exe'" | Where-Object {
                $_.CommandLine -match $pattern -and $_.CommandLine.Replace('/', '\').IndexOf($projectRoot, [StringComparison]::OrdinalIgnoreCase) -ge 0
            })
            foreach ($process in $processes) {
                Stop-Process -Id $process.ProcessId -Force -ErrorAction SilentlyContinue
            }
        }
        Start-ScheduledTask -TaskName 'OARadar-DailyDone'
    } finally {
        Enable-ScheduledTask -TaskName 'OARadar-ProcessWatchdog' | Out-Null
        Start-ScheduledTask -TaskName 'OARadar-ProcessWatchdog'
    }
} finally { Pop-Location }
