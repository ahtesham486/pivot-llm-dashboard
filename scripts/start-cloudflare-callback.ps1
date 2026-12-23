param(
    [switch]$Watch,
    # Keep current Cloudflare hostname; only restart if process/probe dies.
    [switch]$WatchOnly
)

$ErrorActionPreference = 'Stop'
$pivotRoot = Split-Path $PSScriptRoot -Parent
Set-Location -LiteralPath $pivotRoot
New-Item -ItemType Directory -Path '.local' -Force | Out-Null

# Cloudflare only — never Pinggy / localhost.run from this script.
Get-CimInstance Win32_Process -ErrorAction SilentlyContinue |
    Where-Object { $_.Name -eq 'ssh.exe' -and $_.CommandLine -match 'pinggy|localhost\.run' } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }

$cf = Join-Path $pivotRoot '.local\cloudflared.exe'
if (-not (Test-Path -LiteralPath $cf)) {
    Write-Output 'Downloading cloudflared...'
    Invoke-WebRequest -Uri 'https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-windows-amd64.exe' -OutFile $cf -TimeoutSec 180
}

function Test-PivotCallbackReachable {
    param([Parameter(Mandatory)][string]$CallbackUrl)
    try {
        $response = Invoke-WebRequest -Uri $CallbackUrl -MaximumRedirection 0 -UseBasicParsing -TimeoutSec 20 -ErrorAction Stop
        return $response.StatusCode -ge 200 -and $response.StatusCode -lt 500
    } catch {
        $status = $null
        try { $status = [int]$_.Exception.Response.StatusCode } catch { }
        # Gateway/API often returns 303/400/404 without code — that still means tunnel works.
        if ($status -and $status -ge 200 -and $status -lt 500) { return $true }
        return $false
    }
}

function Write-PivotCallbackFiles {
    param(
        [Parameter(Mandatory)][string]$PublicUrl,
        [Parameter(Mandatory)][string]$Callback
    )
    Set-Content -LiteralPath (Join-Path $pivotRoot '.local\callback-url.txt') -Value $Callback -NoNewline

    $envPath = Join-Path $pivotRoot '.env'
    $raw = Get-Content -LiteralPath $envPath -Raw
    $raw = [regex]::Replace($raw, '(?m)^META_REDIRECT_URI=.*$', ('META_REDIRECT_URI=' + $Callback))
    $raw = [regex]::Replace($raw, '(?m)^PUBLIC_API_URL=.*$', ('PUBLIC_API_URL=' + $PublicUrl))
    $raw = [regex]::Replace($raw, "(?m)^([A-Z0-9_]+)=['`"]([^'`"]*)['`"]\s*$", '$1=$2')
    Set-Content -LiteralPath $envPath -Value $raw -NoNewline

    $help = @(
        'Meta OAuth redirect URI (Cloudflare only — remove Pinggy + old CF hosts):'
        ''
        $Callback
        ''
        '1) Meta -> Instagram -> OAuth redirect URIs'
        '2) Remove ALL old URLs, paste this EXACTLY, Save'
        '3) Open http://127.0.0.1:3000 and Connect Instagram again'
        '4) Keep PC awake. Free CF hostname changes only if this process restarts.'
    ) -join "`r`n"
    Set-Content -LiteralPath (Join-Path $pivotRoot '.local\META-REDIRECT-URI.txt') -Value $help -Encoding utf8
}

function Start-PivotCloudflareTunnel {
    # http2 first: QUIC/UDP often fails on Windows ("unreachable network").
    $stdout = Join-Path $pivotRoot '.local\cloudflared.stdout.log'
    $stderr = Join-Path $pivotRoot '.local\cloudflared.stderr.log'
    $url = $null
    $started = $null

    foreach ($proto in @('http2', 'quic')) {
        Get-Process cloudflared -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
        Start-Sleep -Seconds 1
        Remove-Item -LiteralPath $stdout, $stderr -Force -ErrorAction SilentlyContinue

        $started = Start-Process -FilePath $cf -ArgumentList @(
            'tunnel', '--url', 'http://127.0.0.1:8001', '--no-autoupdate', "--protocol=$proto"
        ) -WorkingDirectory $pivotRoot -WindowStyle Hidden `
            -RedirectStandardOutput $stdout `
            -RedirectStandardError $stderr -PassThru
        $started.Id | Set-Content -LiteralPath (Join-Path $pivotRoot '.local\cloudflared.pid')

        for ($i = 0; $i -lt 55; $i++) {
            Start-Sleep -Seconds 1
            $logs = ''
            foreach ($f in @($stderr, $stdout)) {
                if (Test-Path -LiteralPath $f) {
                    $logs += Get-Content -LiteralPath $f -Raw -ErrorAction SilentlyContinue
                }
            }
            foreach ($hit in [regex]::Matches($logs, 'https://[a-z0-9-]+\.trycloudflare\.com')) {
                if ($hit.Value -notmatch 'api\.trycloudflare\.com') {
                    $url = $hit.Value
                    break
                }
            }
            if ($url) { break }
            if ($started.HasExited) { break }
        }
        if ($url) { break }
    }

    if (-not $url) {
        throw 'Cloudflare tunnel URL was not issued. See .local/cloudflared.stderr.log'
    }

    $callback = $url + '/api/v1/instagram/callback'
    Write-PivotCallbackFiles -PublicUrl $url -Callback $callback

    if (-not (Test-PivotCallbackReachable -CallbackUrl $callback)) {
        Write-Output 'Warning: tunnel URL issued but public probe failed; watch mode will retry.'
    }

    Write-Output $callback
    return $callback
}

if (-not $WatchOnly) {
    $callback = Start-PivotCloudflareTunnel
} else {
    $callbackFile = Join-Path $pivotRoot '.local\callback-url.txt'
    if (-not (Test-Path -LiteralPath $callbackFile)) {
        throw 'WatchOnly requires an existing .local/callback-url.txt (start tunnel first).'
    }
    $callback = (Get-Content -LiteralPath $callbackFile -Raw).Trim()
    Write-Output ('Watching existing callback: ' + $callback)
}

if ($Watch -or $WatchOnly) {
    Write-Output 'Watching Cloudflare tunnel (process + public probe)...'
    while ($true) {
        Start-Sleep -Seconds 25
        $alive = $false
        $pidFile = Join-Path $pivotRoot '.local\cloudflared.pid'
        if (Test-Path -LiteralPath $pidFile) {
            $pidValue = [int]((Get-Content -LiteralPath $pidFile -Raw).Trim())
            $proc = Get-Process -Id $pidValue -ErrorAction SilentlyContinue
            if ($proc -and $proc.ProcessName -match 'cloudflared') {
                $alive = $true
            }
        }
        $callbackFile = Join-Path $pivotRoot '.local\callback-url.txt'
        $currentCallback = if (Test-Path -LiteralPath $callbackFile) {
            (Get-Content -LiteralPath $callbackFile -Raw).Trim()
        } else { '' }
        $reachable = $false
        if ($alive -and $currentCallback) {
            $reachable = Test-PivotCallbackReachable -CallbackUrl $currentCallback
        }
        if (-not $alive -or -not $reachable) {
            Write-Output ((Get-Date -Format o) + ' Cloudflare tunnel unhealthy - restarting')
            try {
                $callback = Start-PivotCloudflareTunnel
                Write-Output ('New callback URL (update Meta allowlist): ' + $callback)
            } catch {
                Write-Output ('Restart failed: ' + $_.Exception.Message)
            }
        }
    }
}
