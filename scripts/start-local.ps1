$ErrorActionPreference = 'Stop'
$workspacePath = Split-Path $PSScriptRoot -Parent
Set-Location -LiteralPath $workspacePath
$pythonPath = Join-Path $workspacePath '.venv\Scripts\python.exe'
$sshPath = Join-Path $env:WINDIR 'System32\OpenSSH\ssh.exe'
$cloudflaredPath = Join-Path $workspacePath '.local\cloudflared.exe'
New-Item -ItemType Directory -Force -Path '.local' | Out-Null

docker info --format '{{.ServerVersion}}'
if ($LASTEXITCODE -ne 0) { throw 'Open Docker Desktop and wait for its engine, then run this script again.' }
docker compose up -d
if ($LASTEXITCODE -ne 0) { throw 'Docker startup failed.' }

$gatewayListener = Get-NetTCPConnection -LocalPort 8001 -State Listen -ErrorAction SilentlyContinue
if (-not $gatewayListener) {
    $gateway = Start-Process -FilePath $pythonPath -WorkingDirectory $workspacePath -WindowStyle Hidden -ArgumentList @('-m','uvicorn','app.callback_gateway:app','--host','127.0.0.1','--port','8001','--no-access-log') -RedirectStandardOutput "$workspacePath\.local\gateway.stdout.log" -RedirectStandardError "$workspacePath\.local\gateway.stderr.log" -PassThru
    $gateway.Id | Set-Content '.local/gateway.pid'
}

function Test-PublicCallback([string]$CallbackUrl) {
    try {
        $response = Invoke-WebRequest -Uri $CallbackUrl -UseBasicParsing -TimeoutSec 20
        return $response.StatusCode -eq 400
    } catch {
        if ($_.Exception.Response) {
            return ([int]$_.Exception.Response.StatusCode) -eq 400
        }
        return $false
    }
}

# Drop dead tunnels so we never keep advertising a dead hostname.
foreach ($pidFile in @('.local/cloudflared.pid', '.local/ssh-tunnel.pid')) {
    if (Test-Path $pidFile) {
        $oldId = [int](Get-Content $pidFile -Raw)
        Stop-Process -Id $oldId -Force -ErrorAction SilentlyContinue
        Remove-Item $pidFile -Force -ErrorAction SilentlyContinue
    }
}
Get-Process cloudflared -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
Get-Process ssh -ErrorAction SilentlyContinue | Where-Object {
    try { $_.Path -like '*OpenSSH*' } catch { $false }
} | Stop-Process -Force -ErrorAction SilentlyContinue

$callbackUrl = $null
$cloudflaredOk = $false
# Cloudflare only (http2 first — QUIC/UDP often fails on Windows). No Pinggy.
if (Test-Path $cloudflaredPath) {
    foreach ($proto in @('http2', 'quic')) {
        for ($round = 1; $round -le 3 -and -not $cloudflaredOk; $round++) {
            Remove-Item '.local/cloudflared.stdout.log', '.local/cloudflared.stderr.log' -Force -ErrorAction SilentlyContinue
            Get-Process cloudflared -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
            $cf = Start-Process -FilePath $cloudflaredPath -WorkingDirectory $workspacePath -WindowStyle Hidden -ArgumentList @('tunnel','--url','http://127.0.0.1:8001','--no-autoupdate',"--protocol=$proto") -RedirectStandardOutput "$workspacePath\.local\cloudflared.stdout.log" -RedirectStandardError "$workspacePath\.local\cloudflared.stderr.log" -PassThru
            $cf.Id | Set-Content '.local/cloudflared.pid'
            for ($attempt = 0; $attempt -lt 45; $attempt++) {
                Start-Sleep -Seconds 1
                if (Select-String -Path '.local/cloudflared.stderr.log', '.local/cloudflared.stdout.log' -Pattern 'https://(?!api\.)[a-z0-9-]+\.trycloudflare\.com' -Quiet -ErrorAction SilentlyContinue) {
                    & $pythonPath -m scripts.set_callback
                    if ($LASTEXITCODE -eq 0) {
                        $callbackUrl = (Get-Content '.local/callback-url.txt' -Raw).Trim()
                        # DNS for new trycloudflare hostnames can lag a few seconds.
                        Start-Sleep -Seconds 3
                        if ($callbackUrl -and (Test-PublicCallback $callbackUrl)) {
                            $cloudflaredOk = $true
                            break
                        }
                    }
                }
                if ($cf.HasExited) { break }
            }
            if (-not $cloudflaredOk) {
                Stop-Process -Id $cf.Id -Force -ErrorAction SilentlyContinue
                Remove-Item '.local/cloudflared.pid' -Force -ErrorAction SilentlyContinue
                Remove-Item '.local/cloudflared.stdout.log', '.local/cloudflared.stderr.log' -Force -ErrorAction SilentlyContinue
            }
        }
        if ($cloudflaredOk) { break }
    }
}

if (-not $cloudflaredOk) {
    # Fallback: localhost.run SSH tunnel
    Remove-Item '.local/ssh-tunnel.stdout.log', '.local/ssh-tunnel.stderr.log' -Force -ErrorAction SilentlyContinue
    $tunnel = Start-Process -FilePath $sshPath -WorkingDirectory $workspacePath -WindowStyle Hidden -ArgumentList @('-T','-o','StrictHostKeyChecking=accept-new','-o','UserKnownHostsFile=.local/tunnel_known_hosts','-o','BatchMode=yes','-o','ConnectTimeout=15','-o','ServerAliveInterval=15','-o','ServerAliveCountMax=3','-R','80:127.0.0.1:8001','nokey@localhost.run') -RedirectStandardOutput "$workspacePath\.local\ssh-tunnel.stdout.log" -RedirectStandardError "$workspacePath\.local\ssh-tunnel.stderr.log" -PassThru
    $tunnel.Id | Set-Content '.local/ssh-tunnel.pid'
    for ($attempt = 0; $attempt -lt 25; $attempt++) {
        Start-Sleep -Seconds 1
        if (Select-String -Path '.local/ssh-tunnel.stdout.log' -Pattern 'https://[a-z0-9-]+\.lhr\.life' -Quiet -ErrorAction SilentlyContinue) { break }
        if ($tunnel.HasExited) { throw 'Callback tunnel stopped. Check .local/ssh-tunnel.stderr.log.' }
    }
    & $pythonPath -m scripts.set_callback
    if ($LASTEXITCODE -ne 0) { throw 'Could not configure callback hostname.' }
    $callbackUrl = (Get-Content '.local/callback-url.txt' -Raw).Trim()
    if (-not (Test-PublicCallback $callbackUrl)) {
        throw "Public tunnel is not reachable at $callbackUrl. Re-run this script; free tunnels drop often."
    }
}


docker compose up -d --no-deps api worker
if ($LASTEXITCODE -ne 0) { throw 'Could not reload backend environment.' }
Write-Output 'API docs: http://localhost:8000/docs'
Write-Output "Meta OAuth redirect URI (save exactly): $callbackUrl"
Write-Output 'Tunnel points only at Instagram callback gateway (port 8001), not the full API.'
