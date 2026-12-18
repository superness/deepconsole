<#
.SYNOPSIS
  Smoke-tests a frozen abuddi backend (PyInstaller onedir build).

.DESCRIPTION
  Runs the exe twice:
    1. On a free port with an isolated ABUDDI_DATA_DIR and an unrelated cwd.
    2. Same again, but with port 8000 already occupied by a dummy listener
       (regression guard: the v1.2.0 bundled backend died when 8000 was taken).
  Each run must answer /health with service == "localllm-abuddi", list at least
  one agent on GET /agents, and accept POST /sessions {"backend":"abuddi-deepseek"}.
  Works on Windows PowerShell 5.1 and PowerShell 7.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts\smoke-backend.ps1 -ExePath build\abuddi-backend\abuddi-backend.exe
#>
param(
    [Parameter(Mandatory = $true)][string]$ExePath,
    [int]$TimeoutSeconds = 60
)

$ErrorActionPreference = 'Stop'

if (-not (Test-Path -LiteralPath $ExePath -PathType Leaf)) {
    throw "Backend exe not found: $ExePath"
}
$ExePath = (Resolve-Path -LiteralPath $ExePath).Path

function Get-FreePort {
    $l = New-Object System.Net.Sockets.TcpListener([System.Net.IPAddress]::Loopback, 0)
    $l.Start()
    $p = $l.LocalEndpoint.Port
    $l.Stop()
    return $p
}

function Invoke-BackendSmoke {
    param([string]$Label)

    $port = Get-FreePort
    $root = Join-Path ([System.IO.Path]::GetTempPath()) ("abuddi-smoke-" + [guid]::NewGuid().ToString('N'))
    $dataDir = Join-Path $root 'data'
    $cwd = Join-Path $root 'cwd'
    New-Item -ItemType Directory -Force -Path $dataDir, $cwd | Out-Null
    $outLog = Join-Path $root 'stdout.log'
    $errLog = Join-Path $root 'stderr.log'

    Write-Host "[$Label] starting $ExePath on 127.0.0.1:$port (data=$dataDir, cwd=$cwd)"
    $prevData = $env:ABUDDI_DATA_DIR
    $prevToken = $env:ABUDDI_AUTH_TOKEN
    $env:ABUDDI_DATA_DIR = $dataDir
    # Same as DeepConsole: a random bearer token for this backend lifetime.
    $token = [guid]::NewGuid().ToString('N') + [guid]::NewGuid().ToString('N')
    $env:ABUDDI_AUTH_TOKEN = $token
    $auth = @{ Authorization = "Bearer $token" }
    try {
        $proc = Start-Process -FilePath $ExePath `
            -ArgumentList @('--host', '127.0.0.1', '--port', "$port") `
            -WorkingDirectory $cwd -NoNewWindow -PassThru `
            -RedirectStandardOutput $outLog -RedirectStandardError $errLog
    } finally {
        $env:ABUDDI_DATA_DIR = $prevData
        $env:ABUDDI_AUTH_TOKEN = $prevToken
    }

    $base = "http://127.0.0.1:$port"
    $ok = $false
    try {
        $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
        $health = $null
        while ((Get-Date) -lt $deadline) {
            if ($proc.HasExited) { throw "backend exited early with code $($proc.ExitCode)" }
            try {
                $health = Invoke-RestMethod -Uri "$base/health" -TimeoutSec 5
                break
            } catch {
                Start-Sleep -Milliseconds 500
            }
        }
        if ($null -eq $health) { throw "/health did not respond within $TimeoutSeconds s" }
        Write-Host "[$Label] /health: $($health | ConvertTo-Json -Compress -Depth 5)"
        if ($health.service -ne 'localllm-abuddi') {
            throw "unexpected /health service '$($health.service)' (expected 'localllm-abuddi')"
        }

        if ($health.auth -ne $true) { throw "/health reports auth=$($health.auth); expected the token to be enforced" }
        $unauth = $null
        try { Invoke-RestMethod -Uri "$base/agents" -TimeoutSec 15 | Out-Null; $unauth = 200 }
        catch { if ($_.Exception.Response) { $unauth = [int]$_.Exception.Response.StatusCode } }
        if ($unauth -ne 401) { throw "GET /agents without a token returned $unauth (expected 401)" }
        Write-Host "[$Label] GET /agents without token -> 401"

        $agents = @(Invoke-RestMethod -Uri "$base/agents" -Headers $auth -TimeoutSec 15)
        if ($agents.Count -lt 1) { throw "GET /agents returned no agents (bundled agents/ missing?)" }
        Write-Host "[$Label] /agents: $($agents.Count) agent(s)"

        $sess = Invoke-RestMethod -Method Post -Uri "$base/sessions" -ContentType 'application/json' `
            -Headers $auth -Body '{"backend":"abuddi-deepseek"}' -TimeoutSec 15
        if (-not $sess.id) { throw "POST /sessions returned no id: $($sess | ConvertTo-Json -Compress -Depth 5)" }
        Write-Host "[$Label] POST /sessions -> id $($sess.id)"

        $ok = $true
    } finally {
        if (-not $proc.HasExited) {
            # /T: also stop any child processes this exe spawned.
            & taskkill.exe /PID $proc.Id /T /F 2>&1 | Out-Null
            $proc.WaitForExit(10000) | Out-Null
        }
        if (-not $ok) {
            Write-Host "----- [$Label] backend stdout -----"
            if (Test-Path $outLog) { Get-Content $outLog -Tail 200 | Write-Host }
            Write-Host "----- [$Label] backend stderr -----"
            if (Test-Path $errLog) { Get-Content $errLog -Tail 200 | Write-Host }
        }
        Remove-Item -Recurse -Force -LiteralPath $root -ErrorAction SilentlyContinue
    }
    Write-Host "[$Label] PASS"
}

# Run 1: plain start.
Invoke-BackendSmoke -Label 'plain'

# Run 2: port 8000 occupied (the real-world failure that shipped in v1.2.0).
$blocker = $null
try {
    try {
        $blocker = New-Object System.Net.Sockets.TcpListener([System.Net.IPAddress]::Loopback, 8000)
        $blocker.Start()
        Write-Host "[port8000-busy] holding 127.0.0.1:8000 with a dummy listener"
    } catch {
        $blocker = $null
        Write-Host "[port8000-busy] 127.0.0.1:8000 is already in use by something else - good enough for this check"
    }
    Invoke-BackendSmoke -Label 'port8000-busy'
} finally {
    if ($blocker) { $blocker.Stop() }
}

Write-Host "Backend smoke test passed: $ExePath"
