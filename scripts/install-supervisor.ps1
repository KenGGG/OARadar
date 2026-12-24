param(
    [Parameter(Mandatory)][string]$Config,
    [switch]$Preview,
    [switch]$Stage
)
$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path $PSScriptRoot -Parent
$python = (Get-Item -LiteralPath (Join-Path $projectRoot '.venv\Scripts\pythonw.exe')).FullName
$configFile = Get-Item -LiteralPath $Config
if ($configFile.PSIsContainer) { throw 'Config must be a file.' }
$actionParams = @{
    Execute = $python
    WorkingDirectory = $projectRoot
    Argument = '-X utf8 -m oa_knowledge.cli supervisor --config "' + $configFile.FullName + '"'
}
if ($Preview) {
    [pscustomobject]$actionParams
    return
}
$userId = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$legacy = Get-ScheduledTask -TaskPath '\' | Where-Object {
    $_.TaskName -in @('OARadar-DailyDone', 'OARadar-ProcessWatchdog') -and $_.State -ne 'Disabled'
}
if ($legacy -and -not $Stage) { throw 'Disable the legacy OARadar scheduled tasks before registering the supervisor, or use -Stage to register it disabled.' }
$action = New-ScheduledTaskAction @actionParams
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $userId
$principal = New-ScheduledTaskPrincipal -UserId $userId -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -Disable:$Stage -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
if ($Stage -and (Get-ScheduledTask -TaskPath '\' | Where-Object TaskName -eq 'OARadar-Supervisor')) {
    throw 'A supervisor task already exists. Inspect it before staging a replacement.'
}
Register-ScheduledTask -TaskName 'OARadar-Supervisor' -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force:(-not $Stage)
