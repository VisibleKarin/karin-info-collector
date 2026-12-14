param([Parameter(ValueFromRemainingArguments = $true)][string[]]$CollectorArgs)
$ErrorActionPreference = 'Stop'
$env:PYTHONIOENCODING = 'utf-8'
if (-not $CollectorArgs -or $CollectorArgs.Count -eq 0) { $CollectorArgs = @('run') }
# An app update can remove an old bundled runtime. Discover installed runtimes
# locally; do not depend on the chat or the Microsoft Store python alias.
$taskCandidates = [System.Collections.Generic.List[string]]::new()
$taskConfigPath = Join-Path $PSScriptRoot '配置/运行环境.json'
if (Test-Path -LiteralPath $taskConfigPath) {
    $taskConfig = Get-Content -LiteralPath $taskConfigPath -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($taskConfig.python) { $taskCandidates.Add($taskConfig.python) }
}
foreach ($taskName in @('python', 'python3')) {
    foreach ($taskCommand in @(Get-Command $taskName -CommandType Application -ErrorAction SilentlyContinue)) {
        if ($taskCommand.Source -notlike '*\Microsoft\WindowsApps\*') { $taskCandidates.Add($taskCommand.Source) }
    }
}
$taskApps = Join-Path $env:ProgramFiles 'WindowsApps'
Get-ChildItem -LiteralPath $taskApps -Directory -Filter 'OpenAI.CodexPrimaryRuntime.*' -ErrorAction SilentlyContinue |
    Sort-Object LastWriteTime -Descending | ForEach-Object {
        $taskCandidates.Add((Join-Path $_.FullName 'dependencies/python/python.exe'))
    }
$taskPython = $null
$taskProbeErrors = [System.Collections.Generic.List[string]]::new()
foreach ($taskCandidate in ($taskCandidates | Select-Object -Unique)) {
    if (-not (Test-Path -LiteralPath $taskCandidate -PathType Leaf)) { $taskProbeErrors.Add('文件不存在：' + $taskCandidate); continue }
    try {
        & $taskCandidate -c 'import sys; sys.exit(sys.version_info<(3,11,5))' 2>$null
        if ($LASTEXITCODE -eq 0) { $taskPython = $taskCandidate; break }
    } catch { $taskProbeErrors.Add($taskCandidate + '：' + $_.Exception.Message); continue }
}
if (-not $taskPython) { throw ('找不到可用的 Python 3.11.5+。请安装 Python，或在运行环境.json 中设置 python 路径。' + [Environment]::NewLine + ($taskProbeErrors -join [Environment]::NewLine)) }
& $taskPython (Join-Path $PSScriptRoot 'launcher.py') @CollectorArgs
exit $LASTEXITCODE
