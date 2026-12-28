<#
.SYNOPSIS
    Stop the Prefect server and the A1 poller serve process.

.DESCRIPTION
    Stops the process running a1_poller.py, and (unless -KeepServer) the Prefect
    server listening on port 4200.
#>
[CmdletBinding()]
param(
    [switch]$KeepServer
)

$ErrorActionPreference = 'Continue'

$serve = Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
    Where-Object { $_.CommandLine -like '*a1_poller.py*' }
foreach ($p in $serve) {
    Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue
    Write-Host "Stopped poller serve (PID $($p.ProcessId))."
}

if (-not $KeepServer) {
    $owners = @()
    try {
        $owners = Get-NetTCPConnection -LocalPort 4200 -State Listen -ErrorAction SilentlyContinue |
            Select-Object -ExpandProperty OwningProcess -Unique
    } catch {
    }
    foreach ($pidValue in $owners) {
        if ($pidValue -and $pidValue -gt 0) {
            Stop-Process -Id $pidValue -Force -ErrorAction SilentlyContinue
            Write-Host "Stopped Prefect server (PID $pidValue)."
        }
    }
}
