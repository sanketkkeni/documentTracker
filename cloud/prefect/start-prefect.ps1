<#
.SYNOPSIS
    Start the local Prefect server (UI http://127.0.0.1:4200) and the A1 poller deployment.

.DESCRIPTION
    Starts `prefect server start` in the background if port 4200 is not listening,
    waits for the API to answer, then starts the a1_poller.py process that serves
    the deployment (cron: every 10 minutes). Logs go to *.log beside this file.

    Uses `uv run ...` from this folder, so dependencies must already be installed
    (`uv sync`).
#>
[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'

$here = $PSScriptRoot
$apiUrl = 'http://127.0.0.1:4200/api'
$env:PREFECT_API_URL = $apiUrl

$uv = (Get-Command uv -ErrorAction SilentlyContinue).Source
if (-not $uv) { throw 'uv not found on PATH.' }

function Test-PrefectPort {
    try {
        $client = New-Object System.Net.Sockets.TcpClient
        $client.Connect('127.0.0.1', 4200)
        $client.Close()
        return $true
    } catch {
        return $false
    }
}

function Test-PrefectApi {
    try {
        $r = Invoke-WebRequest -UseBasicParsing -Uri "$apiUrl/health" -TimeoutSec 3
        return $r.StatusCode -eq 200
    } catch {
        return $false
    }
}

if (-not (Test-PrefectPort)) {
    Write-Host 'Starting Prefect server...'
    Start-Process -FilePath $uv -ArgumentList @('run', 'prefect', 'server', 'start') -WorkingDirectory $here -WindowStyle Hidden `
        -RedirectStandardOutput (Join-Path $here 'prefect-server.out.log') `
        -RedirectStandardError (Join-Path $here 'prefect-server.err.log')
    $deadline = (Get-Date).AddMinutes(2)
    while ((Get-Date) -lt $deadline -and -not (Test-PrefectApi)) {
        Start-Sleep -Seconds 2
    }
}
if (-not (Test-PrefectApi)) {
    throw "Prefect server did not become ready at $apiUrl (see prefect-server.err.log)."
}
Write-Host "Prefect server ready: http://127.0.0.1:4200"

$serve = Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
    Where-Object { $_.CommandLine -like '*a1_poller.py*' }
if ($serve) {
    Write-Host "A1 poller serve already running (PID $($serve.ProcessId))."
}
else {
    Write-Host 'Starting A1 poller deployment (cron every 10 minutes)...'
    Start-Process -FilePath $uv -ArgumentList @('run', 'python', 'a1_poller.py') -WorkingDirectory $here -WindowStyle Hidden `
        -RedirectStandardOutput (Join-Path $here 'prefect-serve.out.log') `
        -RedirectStandardError (Join-Path $here 'prefect-serve.err.log')
}

Start-Sleep -Seconds 5
Write-Host 'Open the UI at http://127.0.0.1:4200'
