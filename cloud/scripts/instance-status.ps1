<#
.SYNOPSIS
    Show whether the archive instance is RUNNING and the site answers.

.DESCRIPTION
    Prints the OCI lifecycle state (STOPPED / STARTING / RUNNING / STOPPING) and
    the HTTP status of the site. With -Watch it polls every IntervalSeconds.
    Read-only: never starts or stops the instance.

.EXAMPLE
    .\instance-status.ps1
    .\instance-status.ps1 -Watch -IntervalSeconds 5
#>
[CmdletBinding()]
param(
    [string]$ConfigPath,
    [string]$HealthUrl = 'https://kenidocs.duckdns.org/accounts/login/',
    [int]$IntervalSeconds = 5,
    [switch]$Watch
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

function Get-InstanceState {
    $instance = (Get-Data -Arguments @('compute', 'instance', 'list', '-c', $compartmentId, '--all')) |
        Where-Object { $_.'display-name' -eq $InstanceName -and $_.'lifecycle-state' -ne 'TERMINATED' } |
        Select-Object -First 1
    if (-not $instance) { throw "Instance '$InstanceName' not found." }
    return $instance.'lifecycle-state'
}

function Get-SiteStatus {
    try {
        $r = Invoke-WebRequest -UseBasicParsing -Uri $HealthUrl -TimeoutSec 5 -MaximumRedirection 0 -ErrorAction Stop
        return [int]$r.StatusCode
    } catch {
        if ($_.Exception.Response) { return [int]$_.Exception.Response.StatusCode.value__ }
        return 0
    }
}

function Show-Status {
    $state = Get-InstanceState
    $code = Get-SiteStatus
    $site = switch ($code) {
        200 { 'UP (HTTP 200)' }
        301 { 'UP (HTTP 301)' }
        302 { 'UP (HTTP 302)' }
        0 { 'DOWN (no response)' }
        default { "HTTP $code" }
    }
    Write-Host ("Instance '{0}' is {1}; site: {2}" -f $InstanceName, $state, $site)
}

while ($true) {
    Show-Status
    if (-not $Watch) { break }
    Start-Sleep -Seconds $IntervalSeconds
}
