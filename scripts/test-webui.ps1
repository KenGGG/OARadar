param([string]$BrowserPath = '')
$ErrorActionPreference = 'Stop'
$projectRoot = [IO.Path]::GetFullPath((Split-Path $PSScriptRoot -Parent))
$pythonPath = Join-Path $projectRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $pythonPath)) { throw 'Run uv sync --extra dev first.' }
if (-not $BrowserPath) {
    foreach ($candidate in @('C:\Program Files\Google\Chrome\Application\chrome.exe', 'C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe')) {
        if (Test-Path -LiteralPath $candidate) { $BrowserPath = $candidate; break }
    }
}
if ($BrowserPath -and -not (Test-Path -LiteralPath $BrowserPath)) { throw 'BrowserPath does not exist.' }
$savedEnvironment = @{}
foreach ($name in @('TEMP', 'TMP', 'OARADAR_BROWSER_TESTS', 'OARADAR_TEST_CHROME')) {
    $savedEnvironment[$name] = [Environment]::GetEnvironmentVariable($name, 'Process')
}
Push-Location $projectRoot
$testExitCode = 1
try {
    $temporaryRoot = Join-Path $projectRoot '.test-tmp-runtime'
    New-Item -ItemType Directory -Force -Path $temporaryRoot | Out-Null
    $env:TEMP = $temporaryRoot
    $env:TMP = $temporaryRoot
    $env:OARADAR_BROWSER_TESTS = '1'
    if ($BrowserPath) { $env:OARADAR_TEST_CHROME = $BrowserPath }
    else { Remove-Item Env:OARADAR_TEST_CHROME -ErrorAction SilentlyContinue }
    & $pythonPath -X utf8 -m pytest tests/test_webui_workflows.py tests/test_workflow_console.py --no-cov -o 'addopts=' -q --basetemp=.test-tmp-webui-run -p no:cacheprovider
    $testExitCode = $LASTEXITCODE
} finally {
    foreach ($name in $savedEnvironment.Keys) { [Environment]::SetEnvironmentVariable($name, $savedEnvironment[$name], 'Process') }
    Pop-Location
}
exit $testExitCode
