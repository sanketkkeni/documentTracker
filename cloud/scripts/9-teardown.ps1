<#
.SYNOPSIS
    Delete everything this deployment created. Idempotent.

.DESCRIPTION
    Removes, in dependency order, whatever exists in the paperless compartment:
    instances (and their boot volumes), block volumes, subnet, security list,
    internet gateway, VCN, then the compartment itself.

    Missing resources are skipped, so it is safe to run repeatedly or on a
    partially-built environment. This is the script to run when the trial ends
    and a paid instance must stop billing.

    Deletion is permanent. Without -Force it asks for confirmation first.

.PARAMETER Force
    Skip the confirmation prompt.

.PARAMETER KeepCompartment
    Delete resources but leave the compartment itself.

.EXAMPLE
    . .\oci-auth.ps1; Initialize-OciAuth
    .\9-teardown.ps1

.EXAMPLE
    .\9-teardown.ps1 -Force
#>
[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [string]$ConfigPath,
    [switch]$Force,
    [switch]$KeepCompartment
)

$ErrorActionPreference = 'Stop'

if (-not $ConfigPath) { $ConfigPath = Join-Path $PSScriptRoot '00-config.ps1' }


if (-not (Test-Path $ConfigPath)) { throw "Config not found: $ConfigPath" }
if (-not (Get-Command Invoke-Oci -ErrorAction SilentlyContinue)) {
    . (Join-Path $PSScriptRoot 'oci-auth.ps1')
}
if (-not $env:OCI_CLI_PASSPHRASE -and (Get-Command Initialize-OciAuth -ErrorAction SilentlyContinue)) {
    $null = Initialize-OciAuth
}
Import-Module (Join-Path $PSScriptRoot 'OciCommon.psm1') -Force
. $ConfigPath

function Write-Step { param([string]$Message) Write-Host "==> $Message" -ForegroundColor Cyan }

function Get-Data {
    param([Parameter(Mandatory)][string[]]$Arguments)
    $raw = Invoke-Oci -Arguments ($Arguments + @('--output', 'json'))
    $json = ($raw -join "`n").Trim()
    if (-not $json) { return $null }
    return ($json | ConvertFrom-Json).data
}

function Invoke-Delete {
    param([Parameter(Mandatory)][string[]]$Arguments, [string]$What)
    if ($PSCmdlet.ShouldProcess($What, 'Delete')) {
        $null = Invoke-Oci -Arguments ($Arguments + @('--force'))
        Write-Host "    deleted $What" -ForegroundColor Yellow
    }
}

$compartmentId = Resolve-ResourceId `
    -Items (Get-Data -Arguments @('iam', 'compartment', 'list', '-c', $TenancyOcid, '--all')) `
    -Name $CompartmentName

if (-not $compartmentId) {
    Write-Host "Compartment '$CompartmentName' does not exist - nothing to do." -ForegroundColor Green
    return
}

Write-Host "This will permanently delete resources in compartment '$CompartmentName'." -ForegroundColor Yellow
Write-Host "Billing stops once the instance is gone." -ForegroundColor Yellow
if (-not $Force) {
    $answer = Read-Host "Type the compartment name to confirm"
    if ($answer -ne $CompartmentName) {
        Write-Host 'Aborted - nothing was deleted.' -ForegroundColor Green
        return
    }
}

# --- Instances (boot volumes go with them unless preserved) -------------------

Write-Step 'Instances'
$instances = Get-Data -Arguments @('compute', 'instance', 'list', '-c', $compartmentId, '--all')
foreach ($inst in ($instances | Where-Object { $_.'lifecycle-state' -ne 'TERMINATED' })) {
    Invoke-Delete -What "$($inst.'display-name') ($($inst.id))" -Arguments @(
        'compute', 'instance', 'terminate', '--instance-id', $inst.id, '--wait-for-state', 'TERMINATED'
    )
}
if (-not $instances) { Write-Host '    none' }

# --- Block volumes (boot volumes are handled by terminate) --------------------

Write-Step 'Block volumes'
$volumes = Get-Data -Arguments @('bv', 'volume', 'list', '-c', $compartmentId, '--all')
$live = $volumes | Where-Object { $_.'lifecycle-state' -ne 'TERMINATED' }
foreach ($vol in $live) {
    Invoke-Delete -What "volume $($vol.'display-name')" -Arguments @('bv', 'volume', 'delete', '--volume-id', $vol.id)
}
if (-not $live) { Write-Host '    none' }

# Leftover boot volumes (when an instance was terminated with preserve)
$boots = Get-Data -Arguments @('bv', 'boot-volume', 'list', '-c', $compartmentId, '--all') |
    Where-Object { $_.'lifecycle-state' -ne 'TERMINATED' }
foreach ($boot in $boots) {
    Invoke-Delete -What "boot volume $($boot.'display-name')" -Arguments @('bv', 'boot-volume', 'delete', '--boot-volume-id', $boot.id)
}

# --- Network (reverse creation order) ----------------------------------------

$vcnId = Resolve-ResourceId `
    -Items (Get-Data -Arguments @('network', 'vcn', 'list', '-c', $compartmentId, '--all')) `
    -Name $VcnName

if ($vcnId) {
    Write-Step 'Subnets'
    $subnets = Get-Data -Arguments @('network', 'subnet', 'list', '-c', $compartmentId, '--vcn-id', $vcnId, '--all')
    foreach ($s in ($subnets | Where-Object { $_.'lifecycle-state' -ne 'TERMINATED' })) {
        Invoke-Delete -What "subnet $($s.'display-name')" -Arguments @('network', 'subnet', 'delete', '--subnet-id', $s.id)
    }
    if (-not $subnets) { Write-Host '    none' }

    Write-Step 'Security lists'
    $lists = Get-Data -Arguments @('network', 'security-list', 'list', '-c', $compartmentId, '--vcn-id', $vcnId, '--all') |
        Where-Object { $_.'display-name' -notlike 'Default Security List*' }
    foreach ($sl in $lists) {
        Invoke-Delete -What "security list $($sl.'display-name')" -Arguments @('network', 'security-list', 'delete', '--security-list-id', $sl.id)
    }

    Write-Step 'Internet gateways'
    $igws = Get-Data -Arguments @('network', 'internet-gateway', 'list', '-c', $compartmentId, '--vcn-id', $vcnId, '--all') |
        Where-Object { $_.'lifecycle-state' -ne 'TERMINATED' }
    foreach ($igw in $igws) {
        Invoke-Delete -What "gateway $($igw.'display-name')" -Arguments @('network', 'internet-gateway', 'delete', '--ig-id', $igw.id)
    }

    Write-Step "VCN '$VcnName'"
    Invoke-Delete -What "vcn $VcnName" -Arguments @('network', 'vcn', 'delete', '--vcn-id', $vcnId)
}
else {
    Write-Step 'Network'
    Write-Host '    none'
}

# --- Compartment (must be empty) ---------------------------------------------

if (-not $KeepCompartment) {
    Write-Step "Compartment '$CompartmentName'"
    # Resources can take a moment to disappear; retry briefly.
    $attempt = 0
    while ($attempt -lt 10) {
        $attempt++
        try {
            Invoke-Delete -What "compartment $CompartmentName" -Arguments @(
                'iam', 'compartment', 'delete', '--compartment-id', $compartmentId
            )
            break
        }
        catch {
            if ($attempt -ge 10) {
                Write-Warning "Could not delete compartment (it may still hold resources): $($_.Exception.Message)"
                break
            }
            Write-Host '    compartment still busy, retrying in 10s' -ForegroundColor Yellow
            Start-Sleep -Seconds 10
        }
    }
}

Write-Host ''
Write-Host 'Teardown complete.' -ForegroundColor Green
