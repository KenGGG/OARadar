#Requires -RunAsAdministrator
param([Parameter(Mandatory=$true)][string]$UserSid)
$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path $PSScriptRoot -Parent
$pythonPath = Join-Path $projectRoot '.venv\Scripts\python.exe'
$configPath = Join-Path $projectRoot 'config.yaml'
$null = [Security.Principal.SecurityIdentifier]::new($UserSid)
if ($UserSid -ne [Security.Principal.WindowsIdentity]::GetCurrent().User.Value) {
    throw 'Only the current signed-in user may receive profile access.'
}
Push-Location $projectRoot
try {
    $profilePath = & $pythonPath -X utf8 -c 'from pathlib import Path; from oa_knowledge.config import load_settings; import sys; print(load_settings(Path(sys.argv[1])).browser_profile_path)' $configPath
    if ($LASTEXITCODE -ne 0) { throw 'Could not resolve browser profile.' }
    $profilePath = [IO.Path]::GetFullPath($profilePath.Trim())
    $allowedRoot = [IO.Path]::GetFullPath((Join-Path $projectRoot 'runtime\cache')) + [IO.Path]::DirectorySeparatorChar
    if (-not $profilePath.StartsWith($allowedRoot,[StringComparison]::OrdinalIgnoreCase)) {
        throw 'Browser profile must be inside this project runtime cache.'
    }
    $root = Get-Item -LiteralPath $profilePath -Force
    if (-not $root.PSIsContainer -or ($root.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw 'Profile is not a real directory.'
    }
    $statePath = Join-Path $profilePath 'Local State'
    $stateFile = Get-Item -LiteralPath $statePath -Force
    if ($stateFile.PSIsContainer -or ($stateFile.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw 'Local State is not a regular file.'
    }
    # Grant this user explicitly: elevated Chrome-created files may otherwise
    # grant OWNER RIGHTS to Administrators and deny the ordinary worker.
    # Change exactly one file; do not recurse or alter directory inheritance.
    & icacls.exe $statePath /grant ('*' + $UserSid + ':M') /Q | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'Local State ACL repair was incomplete.' }
    @{status='profile_access_repaired';scope='configured_profile_Local_State_only';user_only=$true} | ConvertTo-Json |
        Set-Content -Encoding UTF8 (Join-Path $projectRoot 'runtime\browser-profile-access-result.json')
} finally { Pop-Location }
