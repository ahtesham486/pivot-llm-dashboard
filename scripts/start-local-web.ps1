param([switch]$SkipBuild, [switch]$NoTunnel, [ValidateSet("pinggy", "localhost-run")][string]$TunnelProvider = "pinggy")
$ErrorActionPreference = 'Stop'
$pivotRoot = Split-Path $PSScriptRoot -Parent
Set-Location -LiteralPath $pivotRoot
$pivotPython = Join-Path $pivotRoot '.venv\Scripts\python.exe'
$pivotFlutter = Join-Path $env:USERPROFILE 'development\flutter\bin\flutter.bat'
if (-not (Test-Path -LiteralPath $pivotFlutter)) { $pivotFlutter = (Get-Command flutter -ErrorAction Stop).Source }
New-Item -ItemType Directory -Path '.local' -Force | Out-Null

function Test-PivotDocker {
    $pivotProbe = New-Object System.Diagnostics.Process
    try {
        $pivotProbe.StartInfo.FileName = (Get-Command docker.exe).Source
        $pivotProbe.StartInfo.Arguments = 'info --format "{{.ServerVersion}}"'
        $pivotProbe.StartInfo.UseShellExecute = $false
        $pivotProbe.StartInfo.CreateNoWindow = $true
        $pivotProbe.StartInfo.WindowStyle = [System.Diagnostics.ProcessWindowStyle]::Hidden
        $pivotProbe.StartInfo.RedirectStandardOutput = $true
        $pivotProbe.StartInfo.RedirectStandardError = $true
        [void]$pivotProbe.Start()
        if (-not $pivotProbe.WaitForExit(5000)) { $pivotProbe.Kill(); return $false }
        return ($pivotProbe.ExitCode -eq 0)
    }
    catch { return $false }
    finally { $pivotProbe.Dispose() }
}
if (-not (Test-PivotDocker)) {
    $pivotDockerDesktop = Join-Path $env:ProgramFiles 'Docker\Docker\Docker Desktop.exe'
    if (-not (Test-Path -LiteralPath $pivotDockerDesktop)) { throw 'Docker Desktop is required for PostgreSQL/Redis.' }
    Write-Output 'Starting Docker Desktop for PostgreSQL and Redis...'
    Start-Process -FilePath $pivotDockerDesktop -WindowStyle Hidden
    for ($pivotAttempt=0; $pivotAttempt -lt 60; $pivotAttempt++) {
        if (Test-PivotDocker) { break }
        Start-Sleep -Seconds 2
    }
    if (-not (Test-PivotDocker)) { throw 'Docker Desktop did not become ready; check Docker Desktop and rerun.' }
}
& docker compose up -d --wait postgres redis
if ($LASTEXITCODE -ne 0) { throw 'PostgreSQL/Redis startup failed; existing volumes were preserved.' }
& $pivotPython -m alembic upgrade head
if ($LASTEXITCODE -ne 0) { throw 'Database migration failed; API/worker were not started.' }

function Start-PivotLocalModule($pivotName, $pivotModule, $pivotArguments) {
    $pivotPidFile = Join-Path $pivotRoot ".local\$pivotName.pid"
    if (Test-Path -LiteralPath $pivotPidFile) {
        $pivotProcessId = [int](Get-Content -LiteralPath $pivotPidFile -Raw)
        $pivotProcess = Get-CimInstance Win32_Process -Filter "ProcessId=$pivotProcessId"
        if ($pivotProcess) {
            if ($pivotProcess.CommandLine -notmatch [regex]::Escape($pivotPython) -or $pivotProcess.CommandLine -notmatch [regex]::Escape($pivotModule)) { throw "PID for $pivotName belongs to another process; left untouched" }
            Write-Output "$pivotName already running"
            return
        }
    }
    $pivotStarted = Start-Process -FilePath $pivotPython -ArgumentList $pivotArguments -WorkingDirectory $pivotRoot -WindowStyle Hidden -RedirectStandardOutput "$pivotRoot\.local\$pivotName.stdout.log" -RedirectStandardError "$pivotRoot\.local\$pivotName.stderr.log" -PassThru
    $pivotStarted.Id | Set-Content -LiteralPath $pivotPidFile
}

& $pivotPython -m scripts.configure_local_frontend
if ($LASTEXITCODE -ne 0) { throw 'Local configuration failed' }
Start-PivotLocalModule 'callback-gateway' 'app.callback_gateway:app' @('-m','uvicorn','app.callback_gateway:app','--host','127.0.0.1','--port','8001','--no-access-log')
if (-not $NoTunnel -and $TunnelProvider -eq 'pinggy') {
    & (Join-Path $PSScriptRoot 'start-pinggy-callback.ps1')
    if ($LASTEXITCODE -ne 0) { throw 'Callback tunnel failed' }
} elseif (-not $NoTunnel) {
    $pivotSshPidFile = Join-Path $pivotRoot '.local\ssh-tunnel.pid'
    $pivotSsh = $null
    if (Test-Path -LiteralPath $pivotSshPidFile) {
        $pivotSshId = [int](Get-Content -LiteralPath $pivotSshPidFile -Raw)
        $pivotSsh = Get-CimInstance Win32_Process -Filter "ProcessId=$pivotSshId"
        if ($pivotSsh -and ($pivotSsh.Name -ne 'ssh.exe' -or $pivotSsh.CommandLine -notmatch '80:127\.0\.0\.1:8001.*nokey@localhost\.run')) { throw 'Tunnel PID belongs to another process; left untouched' }
    }
    if (-not $pivotSsh) {
        $pivotSsh = Start-Process -FilePath (Get-Command ssh.exe).Source -ArgumentList @('-T','-o','BatchMode=yes','-o','ConnectTimeout=15','-o','ExitOnForwardFailure=yes','-o','ServerAliveInterval=30','-o','StrictHostKeyChecking=accept-new','-o','UserKnownHostsFile=.local/tunnel_known_hosts','-R','80:127.0.0.1:8001','nokey@localhost.run') -WorkingDirectory $pivotRoot -WindowStyle Hidden -RedirectStandardOutput "$pivotRoot\.local\ssh-tunnel.stdout.log" -RedirectStandardError "$pivotRoot\.local\ssh-tunnel.stderr.log" -PassThru
        $pivotSsh.Id | Set-Content -LiteralPath $pivotSshPidFile
    }
    $pivotReady = $false
    for ($pivotAttempt=0; $pivotAttempt -lt 30; $pivotAttempt++) {
        if ((Test-Path '.local\ssh-tunnel.stdout.log') -and (Select-String -Path '.local\ssh-tunnel.stdout.log' -Pattern 'https://[a-z0-9-]+\.lhr\.life' -Quiet)) { $pivotReady=$true; break }
        Start-Sleep -Seconds 1
    }
    if (-not $pivotReady) { throw 'Callback tunnel unavailable. See .local/ssh-tunnel.stderr.log; local API/web can run with -NoTunnel.' }
    & $pivotPython -m scripts.set_callback --provider localhost-run
    if ($LASTEXITCODE -ne 0) { throw 'Callback configuration failed' }
}

# Apply current callback/CORS settings. Start only when no work is running.
& $pivotPython -m scripts.ensure_local_idle
if ($LASTEXITCODE -ne 0) { throw 'Running jobs were preserved. Retry after they finish.' }
& (Join-Path $PSScriptRoot 'start-host-engine.ps1') -Restart
if (-not $SkipBuild) {
    Push-Location (Join-Path $pivotRoot 'frontend')
    try {
        & $pivotFlutter pub get
        if ($LASTEXITCODE -ne 0) { throw 'Flutter dependencies failed' }
        & $pivotFlutter build web --no-pub --no-wasm-dry-run --no-web-resources-cdn --dart-define=API_BASE_URL=http://127.0.0.1:8000
        if ($LASTEXITCODE -ne 0) { throw 'Flutter build failed' }
    } finally { Pop-Location }
}
Start-PivotLocalModule 'frontend-server' 'scripts.serve_frontend' @('-m','scripts.serve_frontend')
Write-Output 'Web: http://127.0.0.1:3000'
Write-Output 'API: http://127.0.0.1:8000/docs'
if (-not $NoTunnel) {
    Write-Output 'Add the exact URL in .local/callback-url.txt to the Meta app OAuth redirect allowlist.'
}
