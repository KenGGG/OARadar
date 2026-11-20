param(
    [ValidateSet('standard', 'basic', 'flash')]
    [string]$Tier = 'standard',
    [int]$Port = 0
)
$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path $PSScriptRoot -Parent
if ($Port -eq 0) {
    Push-Location $projectRoot
    try {
        $configuredPort = & (Join-Path $projectRoot '.venv\Scripts\python.exe') -X utf8 -c 'import sys; from pathlib import Path; from urllib.parse import urlsplit; from oa_knowledge.config import load_settings; print(urlsplit(load_settings(Path(sys.argv[1])).mineru.api_url).port or 58000)' (Join-Path $projectRoot 'config.yaml')
        if ($LASTEXITCODE -ne 0) { throw 'Could not read configured MinerU port.' }
        $Port = [int]$configuredPort
    } finally { Pop-Location }
}
$kit = Join-Path $projectRoot '.mineru\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $kit)) { throw 'Install MinerU 4.0.11 in .mineru first.' }
$env:MINERU_HOME = Join-Path $projectRoot 'data\mineru'
$env:MINERU_MODEL_SOURCE = 'local'
$parent = [IO.Path]::GetFullPath($env:MINERU_HOME)
$uploads = Join-Path $parent ('session-uploads-' + [guid]::NewGuid().ToString('N'))
$null = New-Item -ItemType Directory -Path $uploads -ErrorAction Stop
try {
    & $kit (Join-Path $PSScriptRoot 'mineru-local.py') api-server --host 127.0.0.1 --port $Port --tier $Tier --concurrency 1 --disable-image-analysis --upload-dir $uploads
    $serviceExit = $LASTEXITCODE
} finally {
    $dir = Get-Item -LiteralPath $uploads -ErrorAction Stop
    if ($dir.FullName -ne $uploads -or $dir.Parent.FullName -ne $parent -or
        ($dir.Attributes -band [IO.FileAttributes]::ReparsePoint)) { throw 'Unexpected MinerU upload directory.' }
    Remove-Item -LiteralPath $dir.FullName -Recurse -Force -ErrorAction Stop
}
exit $serviceExit
