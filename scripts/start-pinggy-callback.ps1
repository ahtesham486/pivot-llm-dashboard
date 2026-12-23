$ErrorActionPreference = 'Stop'
$pivotRoot = Split-Path $PSScriptRoot -Parent
Set-Location -LiteralPath $pivotRoot
$pivotPython = Join-Path $pivotRoot '.venv\Scripts\python.exe'
New-Item -ItemType Directory -Path '.local' -Force | Out-Null
$pivotExisting = $null
if (Test-Path -LiteralPath '.local/pinggy.pid') {
    $pivotExisting = Get-CimInstance Win32_Process -Filter "ProcessId=$([int](Get-Content -LiteralPath '.local/pinggy.pid' -Raw))"
    if ($pivotExisting -and ($pivotExisting.Name -ne 'ssh.exe' -or $pivotExisting.CommandLine -notmatch '0:127\.0\.0\.1:8001.*qr@free\.pinggy\.io')) { throw 'Tunnel PID belongs to another process; left untouched' }
}
if (-not $pivotExisting) {
    # Dedicated identity, never an existing user SSH key. Anonymous Pinggy accepts a key.
    & $pivotPython -c "from pathlib import Path; import subprocess; p=Path('.local/pinggy_ed25519'); subprocess.run(['ssh-keygen','-q','-t','ed25519','-N','','-f',str(p.resolve())],check=True,capture_output=True) if not p.exists() else None"
    if ($LASTEXITCODE -ne 0) { throw 'Could not prepare the local tunnel identity' }
    $pivotStarted = Start-Process -FilePath (Get-Command ssh.exe).Source -ArgumentList @('-T','-p','443','-i','.local/pinggy_ed25519','-o','IdentitiesOnly=yes','-o','BatchMode=yes','-o','ConnectTimeout=15','-o','ExitOnForwardFailure=yes','-o','ServerAliveInterval=30','-o','StrictHostKeyChecking=accept-new','-o','UserKnownHostsFile=.local/tunnel_known_hosts','-R','0:127.0.0.1:8001','qr@free.pinggy.io') -WorkingDirectory $pivotRoot -WindowStyle Hidden -RedirectStandardOutput "$pivotRoot\.local\pinggy.stdout.log" -RedirectStandardError "$pivotRoot\.local\pinggy.stderr.log" -PassThru
    $pivotStarted.Id | Set-Content -LiteralPath '.local/pinggy.pid'
}
$pivotReady = $false
for ($pivotAttempt=0; $pivotAttempt -lt 25; $pivotAttempt++) {
    if ((Test-Path '.local/pinggy.stdout.log') -and (Select-String -Path '.local/pinggy.stdout.log' -Pattern 'https://[a-z0-9.-]+\.pinggy-free\.link' -Quiet)) { $pivotReady=$true; break }
    Start-Sleep -Seconds 1
}
if (-not $pivotReady) { throw 'No callback tunnel URL was issued. See .local/pinggy.stderr.log.' }
& $pivotPython -m scripts.set_callback --provider pinggy
if ($LASTEXITCODE -ne 0) { throw 'Could not configure the issued callback URL' }
Write-Output 'Free development tunnel: expires after 60 minutes; reconnecting changes the URL and requires a Meta allowlist update.'
