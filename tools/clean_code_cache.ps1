param([switch]$Apply)
$ErrorActionPreference = 'Stop'
$project = [IO.Path]::GetFullPath((Split-Path $PSScriptRoot -Parent))
Push-Location $project
try {
    $infoText = @'
from pathlib import Path
import json
from oa_knowledge.config import load_settings
from oa_knowledge.code_revision import package_fingerprint
s = load_settings(Path("config.yaml"))
print(json.dumps(dict(runtime=str(s.runtime_root), port=s.web.port, package=package_fingerprint())))
'@ | & (Join-Path $project '.venv\Scripts\python.exe') -
    if ($LASTEXITCODE -ne 0) { throw 'Cannot identify the current package.' }
    $info = $infoText | ConvertFrom-Json
    $cache = [IO.DirectoryInfo]::new((Join-Path $info.runtime 'code-cache'))
    if (-not $cache.Exists) { return }
    if (-not $cache.FullName.StartsWith($project + '\', [StringComparison]::OrdinalIgnoreCase)) { throw 'Cache outside project.' }
    for ($ancestor = $cache; $ancestor; $ancestor = $ancestor.Parent) {
        if ($ancestor.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'Linked cache path.' }
    }
    $worker = Get-Content -LiteralPath (Join-Path $info.runtime 'local-delivery-worker.json') -Raw | ConvertFrom-Json
    if (([DateTimeOffset]::UtcNow - [DateTimeOffset]::Parse($worker.heartbeat_at)).TotalSeconds -gt 60) { throw 'Stale worker heartbeat.' }
    $health = Invoke-RestMethod -Uri ("http://127.0.0.1:" + $info.port + "/api/service-health") -TimeoutSec 10
    $versions = @($info.package, $worker.loaded_code_sha256, $health.server_code.loaded_code_sha256)
    $dirs = @($cache.GetDirectories() | Where-Object { $_.Name -cmatch '^[0-9a-f]{16}$' } | Sort-Object CreationTimeUtc -Descending)
    $keep = @{}
    foreach ($version in $versions) {
        if ($version -cnotmatch '^[0-9a-f]{64}$') { throw 'Unknown service version.' }
        $key = $version.Substring(0,16)
        $keep[$key] = $true
        $current = $dirs | Where-Object Name -eq $key | Select-Object -First 1
        if (-not $current) { throw 'Active version has no identifiable cache generation.' }
        foreach ($previous in @($dirs | Where-Object { $_.CreationTimeUtc -lt $current.CreationTimeUtc } | Select-Object -First 2)) {
            $keep[$previous.Name] = $true
        }
    }
    $free = [IO.DriveInfo]::new($cache.Root.FullName).AvailableFreeSpace
    $count = 0
    $bytes = 0L
    foreach ($dir in $dirs) {
        if ($keep.ContainsKey($dir.Name) -or $dir.CreationTimeUtc -gt [DateTime]::UtcNow.AddDays(-1)) { continue }
        if ($dir.Parent.FullName -ne $cache.FullName) { throw 'Unexpected cache path.' }
        $pending = [Collections.Generic.Stack[IO.DirectoryInfo]]::new()
        $pending.Push($dir)
        $size = 0L
        $safe = $true
        while ($safe -and $pending.Count) {
            $sub = $pending.Pop()
            if ($sub.Attributes -band [IO.FileAttributes]::ReparsePoint) { $safe = $false; break }
            foreach ($entry in $sub.EnumerateFileSystemInfos()) {
                if ($entry.Attributes -band [IO.FileAttributes]::ReparsePoint) { $safe = $false; break }
                if ($entry -is [IO.DirectoryInfo]) { $pending.Push($entry) }
                elseif ($entry.Extension -eq '.pyc') { $size += $entry.Length }
                else { $safe = $false; break }
            }
        }
        if (-not $safe) { continue }
        if ($Apply) { $dir.Delete($true) }
        $count++
        $bytes += $size
    }
    [pscustomobject]@{Applied=[bool]$Apply; Versions=$count; Bytes=$bytes; Protected=@($keep.Keys)
        FreeSpaceChange=([IO.DriveInfo]::new($cache.Root.FullName).AvailableFreeSpace - $free)}
} finally { Pop-Location }
