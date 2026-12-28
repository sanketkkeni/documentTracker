<#
.SYNOPSIS
    Register (or remove) the Windows Scheduled Task that runs poll-a1-capacity.ps1.

.DESCRIPTION
    Creates a task named `paperless-a1-poller` that runs the poller every
    IntervalMinutes, hidden, as the current user (so the DPAPI-encrypted OCI
    passphrase decrypts correctly).

    By default the task runs when the user is logged on. To run whether or not
    the user is logged on, recreate it with schtasks /ru <user> /rp <password>
    (that requires storing the Windows password, which this script does not).

.PARAMETER IntervalMinutes
    Minutes between poll rounds (1..1439). Default 10.

.PARAMETER TaskName
    Scheduled task name. Default paperless-a1-poller.

.PARAMETER NotifyUrl
    Optional ntfy URL passed through to the poller for the success notification.

.PARAMETER Unregister
    Delete the task instead of creating it.

.EXAMPLE
    .\register-a1-poller.ps1

.EXAMPLE
    .\register-a1-poller.ps1 -IntervalMinutes 5 -NotifyUrl https://ntfy.sh/mytopic

.EXAMPLE
    .\register-a1-poller.ps1 -Unregister
#>
[CmdletBinding()]
param(
    [int]$IntervalMinutes = 10,
    [string]$TaskName = 'paperless-a1-poller',
    [string]$NotifyUrl,
    [string]$PollScript,
    [switch]$Unregister
)

$ErrorActionPreference = 'Stop'

# $PSScriptRoot is empty in param() defaults under Windows PowerShell 5.1 when
# launched with -File, so resolve the default script path here.
if (-not $PollScript) { $PollScript = Join-Path $PSScriptRoot 'poll-a1-capacity.ps1' }

if ($Unregister) {
    $null = & schtasks.exe /query /tn $TaskName 2>$null
    if ($LASTEXITCODE -eq 0) {
        $null = & schtasks.exe /delete /tn $TaskName /f 2>$null
        Write-Host "Removed scheduled task '$TaskName'."
    }
    else {
        Write-Host "No scheduled task named '$TaskName'."
    }
    return
}

if (-not (Test-Path -LiteralPath $PollScript)) {
    throw "Poller script not found: $PollScript"
}
if ($IntervalMinutes -lt 1 -or $IntervalMinutes -gt 1439) {
    throw "IntervalMinutes must be between 1 and 1439."
}

$tr = 'powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -WindowStyle Hidden -File "' + $PollScript + '"'
if ($NotifyUrl) {
    $tr = $tr + ' -NotifyUrl "' + $NotifyUrl + '"'
}

$taskArgs = @(
    '/create',
    '/tn', $TaskName,
    '/sc', 'minute',
    '/mo', $IntervalMinutes.ToString(),
    '/tr', $tr,
    '/f'
)

& schtasks.exe @taskArgs
if ($LASTEXITCODE -ne 0) {
    throw "schtasks.exe failed with exit code $LASTEXITCODE"
}

Write-Host "Scheduled task '$TaskName' created: every $IntervalMinutes minute(s)"
Write-Host "  action: $tr"
Write-Host "  remove: .\register-a1-poller.ps1 -Unregister"
