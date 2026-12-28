<#
.SYNOPSIS
    Start the archive instance and wait until the site answers.

.DESCRIPTION
    Starts the instance named in 00-config.ps1 and waits for RUNNING plus an
    HTTP 200 from HealthUrl. PC-side backend; the serverless wake helper
    (cloud/functions/wake-helper) performs the same OCI action.
#>
[CmdletBinding()]
param(
    [string]$ConfigPath,
    [string]$HealthUrl = 'https://kenidocs.duckdns.org/'
)

$ErrorActionPreference = 'Stop'

if (-not $ConfigPath) { $ConfigPath = Join-Path $PSScriptRoot '00-config.ps1' }
if (-not (Test-Path -LiteralPath $ConfigPath)) { throw "Config not found: $ConfigPath" }
if (-not (Get-Command Invoke-Oci -ErrorAction SilentlyContinue)) {
    . (Join-Path $PSScriptRoot 'oci-auth.ps1')
}
if (-not $env:OCI_CLI_PASSPHRASE -and (Get-Command Initialize-OciAuth -ErrorAction SilentlyContinue)) {
    $null = Initialize-OciAuth
}
Import-Module (Join-Path $PSScriptRoot 'OciCommon.psm1') -Force
. $ConfigPath

function Get-Data {
    param([Parameter(Mandatory)][string[]]$Arguments)
    $raw = Invoke-Oci -Arguments ($Arguments + @('--output', 'json'))
    $json = ($raw -join "`n").Trim()
    if (-not $json) { return $null }
    return ($json | ConvertFrom-Json).data
}

$compartmentId = Resolve-ResourceId -Items (Get-Data -Arguments @('iam', 'compartment', 'list', '-c', $TenancyOcid, '--all')) -Name $CompartmentName
if (-not $compartmentId) { throw "Compartment '$CompartmentName' not found." }

$instance = (Get-Data -Arguments @('compute', 'instance', 'list', '-c', $compartmentId, '--all')) |
    Where-Object { $_.'display-name' -eq $InstanceName -and $_.'lifecycle-state' -ne 'TERMINATED' } |
    Select-Object -First 1
if (-not $instance) { throw "Instance '$InstanceName' not found." }
$instanceId = $instance.id

Write-Host "Instance '$InstanceName' is $($instance.'lifecycle-state')."

if ($instance.'lifecycle-state' -ne 'RUNNING') {
    Write-Host 'Starting...'
    $null = Invoke-Oci -Arguments @('compute', 'instance', 'action', '--instance-id', $instanceId, '--action', 'START')

    $running = $false
    for ($i = 0; $i -lt 120; $i++) {
        Start-Sleep -Seconds 5
        $state = (Get-Data -Arguments @('compute', 'instance', 'get', '--instance-id', $instanceId)).'lifecycle-state'
        if ($state -eq 'RUNNING') { $running = $true; break }
        if ($state -eq 'STOPPED' -or $state -eq 'TERMINATED') { throw "Instance entered state $state while starting." }
    }
    if (-not $running) { throw 'Timed out waiting for RUNNING.' }
}

Write-Host "Waiting for $HealthUrl ..."
for ($i = 0; $i -lt 60; $i++) {
    try {
        $r = Invoke-WebRequest -UseBasicParsing -Uri $HealthUrl -TimeoutSec 5
        if ($r.StatusCode -eq 200) { Write-Host "Archive is up: $HealthUrl"; exit 0 }
    } catch {
    }
    Start-Sleep -Seconds 5
}
throw "Instance is RUNNING but $HealthUrl did not answer."
