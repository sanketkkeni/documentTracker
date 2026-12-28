<#
.SYNOPSIS
    Stop the archive instance.

.DESCRIPTION
    Sends STOP to the instance named in 00-config.ps1 (PC-side backend for the
    same action the serverless wake helper performs).
#>
[CmdletBinding()]
param(
    [string]$ConfigPath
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

$state = $instance.'lifecycle-state'
if ($state -eq 'STOPPED' -or $state -eq 'STOPPING') {
    Write-Host "Instance '$InstanceName' is already $state."
    exit 0
}

$null = Invoke-Oci -Arguments @('compute', 'instance', 'action', '--instance-id', $instance.id, '--action', 'STOP')
Write-Host "STOP requested for '$InstanceName' (was $state)."
