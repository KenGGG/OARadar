param([Parameter(Mandatory=$true)][int]$ExpectedProcessId)
$ErrorActionPreference = 'Stop'
$projectRoot = [IO.Path]::GetFullPath((Split-Path $PSScriptRoot -Parent))
$pythonPath = Join-Path $projectRoot '.venv\Scripts\python.exe'
Push-Location $projectRoot
try {
    # Legacy services may have been launched with `python -`. Verify their
    # content and storage identity instead of trusting an uninformative command.
    $verification = @'
from pathlib import Path
import json,re,httpx
from sqlalchemy.orm import Session
from oa_knowledge.config import load_settings
from oa_knowledge.db.engine import create_db_engine
from oa_knowledge.db.models import OAItem
s=load_settings(Path('config.yaml'));e=create_db_engine(s.database_path)
asset=re.search(r'src="([^"]+\.js)"',Path('src/oa_knowledge/web/static/index.html').read_text(encoding='utf8')).group(1)
with httpx.Client(base_url=f'http://127.0.0.1:{s.web.port}',trust_env=False,timeout=20)as client:
    page=client.get('/');current=client.get('/api/settings').json()
    rows=client.get('/api/markdown-outputs?page=1&page_size=10').json().get('items',[])
    with Session(e)as db:
        matches=all((item:=db.get(OAItem,row['id']))is not None and item.title==row['title']and item.source_channel=='done'for row in rows)
    paths_match=Path(current['llm_wiki']['source_dir']).resolve()==s.markdown_root.resolve() and Path(current['done_archive']['archive_dir']).resolve()==s.archive_root.resolve()
    verified=asset in page.text and paths_match and len(rows)>=3 and matches
print(json.dumps({'verified':verified,'port':s.web.port}));e.dispose()
'@ | & $pythonPath -X utf8 -
    if ($LASTEXITCODE -ne 0) { throw 'Application identity check failed.' }
    $identity = $verification | ConvertFrom-Json
    if (-not $identity.verified) { throw 'The listener does not match this project.' }
    $listeners = @(Get-NetTCPConnection -LocalPort $identity.port -State Listen |
        Where-Object { $_.LocalAddress -in @('127.0.0.1','::1') } |
        Select-Object -ExpandProperty OwningProcess -Unique)
    if ($listeners.Count -ne 1 -or $listeners[0] -ne $ExpectedProcessId) {
        throw 'The verified listener changed; refusing to stop a different process.'
    }
    $target = Get-CimInstance Win32_Process -Filter "ProcessId=$ExpectedProcessId"
    if ($target.Name -ne 'python.exe') { throw 'Unexpected listener image.' }
    Stop-Process -Id $ExpectedProcessId -Force
    Write-Output 'Verified legacy Web listener stopped. Start the replacement without elevation.'
} finally { Pop-Location }
