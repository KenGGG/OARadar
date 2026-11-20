#Requires -RunAsAdministrator
param([Parameter(Mandatory=$true)][int]$ExpectedProcessId)
$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path $PSScriptRoot -Parent
$pythonPath = Join-Path $projectRoot '.venv\Scripts\python.exe'
$configPath = Join-Path $projectRoot 'config.yaml'
Push-Location $projectRoot
$stage = 'verify_database'
try {
    # Only an OA capture may be interrupted. Conversion tasks are excluded.
    $probe = @'
import json,sys
from pathlib import Path
from sqlalchemy import select
from sqlalchemy.orm import Session
from oa_knowledge.config import load_settings
from oa_knowledge.db.engine import create_db_engine
from oa_knowledge.db.models import PipelineTask,OperationJob
s=load_settings(Path(sys.argv[1])); pid=int(sys.argv[2]); owner=f'worker-{pid}'
r=json.loads((s.runtime_root/'operation-worker.json').read_text(encoding='utf8'))
if r.get('pid')!=pid:raise SystemExit('Worker registration changed')
with Session(create_db_engine(s.database_path)) as db:
 tasks=list(db.scalars(select(PipelineTask).where(PipelineTask.status=='running',PipelineTask.lease_owner==owner)))
 if any(t.queue_name!='realtime_done' or t.stage!='done_capture_and_archive' for t in tasks):raise SystemExit('Worker has a non-capture task; abort')
 if db.scalar(select(OperationJob.id).where(OperationJob.status=='running',OperationJob.lease_owner==owner)):raise SystemExit('Worker has an active operation; abort')
print('OA-only worker state verified')
'@
    $probe | & $pythonPath -X utf8 - $configPath $ExpectedProcessId
    if ($LASTEXITCODE -ne 0) { throw 'Worker state verification failed.' }
    $processes = @(Get-CimInstance Win32_Process)
    $root = $processes | Where-Object ProcessId -eq $ExpectedProcessId
    $parent = $processes | Where-Object ProcessId -eq $root.ParentProcessId
    $stage = 'verify_process'
    $projectBound = $root.CommandLine -like ('*' + $projectRoot + '*') -or
        $parent.CommandLine -like ('*' + $projectRoot + '*') -or
        $parent.ExecutablePath -ieq $pythonPath -or $root.ExecutablePath -ieq $pythonPath
    $workerCommand = $root.CommandLine -match '-m\s+oa_knowledge.cli\s+worker(?:\s|$)'
    $legacyStdin = $root.CommandLine -match '(?:^|\s)-\s*$'
    $diagnostics = @{project_bound=$projectBound;worker_command=$workerCommand;legacy_stdin=$legacyStdin;name=$root.Name}
    if (-not $root -or $root.Name -ne 'python.exe' -or
        -not $projectBound -or
        (-not $workerCommand -and -not $legacyStdin)) {
        throw 'Process is not this project OA operation worker.'
    }
    $tree = [System.Collections.Generic.List[int]]::new()
    $stage = 'verify_children'
    $tree.Add($ExpectedProcessId)
    for ($index=0; $index -lt $tree.Count; $index++) {
        foreach ($child in $processes | Where-Object ParentProcessId -eq $tree[$index]) {
            if ($child.Name -notin @('python.exe','node.exe','chrome.exe','msedge.exe','crashpad_handler.exe') -or
                $child.CommandLine -match 'local_delivery_worker|mineru|markdown-worker') {
                throw 'Unexpected child process; refusing to stop this tree.'
            }
            if (-not $tree.Contains([int]$child.ProcessId)) { $tree.Add([int]$child.ProcessId) }
        }
    }
    $stage = 'stop_verified_tree'
    for ($index=$tree.Count-1; $index -ge 0; $index--) {
        $original = $processes | Where-Object ProcessId -eq $tree[$index]
        $current = Get-CimInstance Win32_Process -Filter ('ProcessId = ' + $tree[$index])
        if ($current -and $current.CreationDate -ne $original.CreationDate) { throw 'Process identity changed.' }
        if ($current) { Stop-Process -Id $current.ProcessId -ErrorAction Stop }
    }
    @{status='stopped';pid=$ExpectedProcessId} | ConvertTo-Json | Set-Content -Encoding UTF8 (Join-Path $projectRoot 'runtime\oa-worker-stop-result.json')
    Write-Output 'Verified OA worker and its browser children stopped; local conversion untouched.'
} catch {
    @{status='refused';stage=$stage;error_type=$_.Exception.GetType().Name;process_checks=$diagnostics} | ConvertTo-Json | Set-Content -Encoding UTF8 (Join-Path $projectRoot 'runtime\oa-worker-stop-result.json')
    throw
} finally { Pop-Location }
