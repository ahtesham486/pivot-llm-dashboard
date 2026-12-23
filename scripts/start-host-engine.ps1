param([switch]$Restart, [switch]$Stop)
$ErrorActionPreference = 'Stop'
$pivotRoot = Split-Path $PSScriptRoot -Parent
Set-Location -LiteralPath $pivotRoot
$pivotPython = Join-Path $pivotRoot '.venv\Scripts\python.exe'
New-Item -ItemType Directory -Path '.local' -Force | Out-Null
foreach ($pivotService in @('api', 'worker')) {
    $pivotPidFile = Join-Path $pivotRoot ".local\engine-$pivotService.pid"
    $pivotExisting = $null
    if (Test-Path -LiteralPath $pivotPidFile) {
        $pivotProcessId = [int](Get-Content -LiteralPath $pivotPidFile -Raw)
        $pivotExisting = Get-CimInstance Win32_Process -Filter "ProcessId=$pivotProcessId"
        if ($pivotExisting) {
            $pivotInvocation = '^\s*"?' + [regex]::Escape($pivotPython) + '"?\s+-m\s+(uvicorn\s+app\.main:app|arq\s+app\.workers\.jobs\.WorkerSettings)(\s|$)'
            if ($pivotExisting.CommandLine -notmatch $pivotInvocation) {
                throw "PID file for $pivotService points to a different process; left untouched"
            }
            if (-not $Restart -and -not $Stop) { Write-Output "$pivotService already running"; continue }
            # Windows' venv redirector can retain a parent Python process.
            foreach ($pivotChild in @(Get-CimInstance Win32_Process -Filter "ParentProcessId=$pivotProcessId")) {
                if ($pivotChild.CommandLine -match $pivotInvocation) {
                    Stop-Process -Id $pivotChild.ProcessId -ErrorAction SilentlyContinue
                }
            }
            Stop-Process -Id $pivotProcessId -ErrorAction SilentlyContinue
        }
    }
    if ($Stop) { Write-Output "$pivotService host fallback stopped"; continue }
    if ($pivotService -eq 'api') {
        $pivotArguments = @('-m', 'uvicorn', 'app.main:app', '--host', '127.0.0.1', '--port', '8000', '--no-access-log')
    } else {
        $pivotArguments = @('-m', 'arq', 'app.workers.jobs.WorkerSettings')
    }
    $pivotStamp = Get-Date -Format 'yyyyMMdd-HHmmss'
    $pivotStarted = Start-Process -FilePath $pivotPython -ArgumentList $pivotArguments -WorkingDirectory $pivotRoot -WindowStyle Hidden -RedirectStandardOutput "$pivotRoot\.local\engine-$pivotService-$pivotStamp.stdout.log" -RedirectStandardError "$pivotRoot\.local\engine-$pivotService-$pivotStamp.stderr.log" -PassThru
    $pivotStarted.Id | Set-Content -LiteralPath $pivotPidFile
    Write-Output "$pivotService started locally; PostgreSQL and Redis stay in Docker"
}
