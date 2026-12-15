<#
.SYNOPSIS
    Run the PowerShell unit tests for the OCI deployment scripts.

.DESCRIPTION
    Runs every *.Tests.ps1 in this directory with Pester. No OCI credentials,
    network access or real resources are needed: the tests cover pure logic.

    Requires Pester 5 or later:
        Install-Module Pester -Scope CurrentUser -Force -SkipPublisherCheck

.EXAMPLE
    .\run-tests.ps1

.EXAMPLE
    .\run-tests.ps1 -Detailed
#>
[CmdletBinding()]
param(
    [switch]$Detailed
)

$ErrorActionPreference = 'Stop'

$pester = Get-Module -ListAvailable Pester | Sort-Object Version -Descending | Select-Object -First 1
if (-not $pester) {
    throw "Pester not found. Install it: Install-Module Pester -Scope CurrentUser -Force -SkipPublisherCheck"
}
if ($pester.Version.Major -lt 5) {
    throw "Pester 5+ required (found $($pester.Version)). Install it: Install-Module Pester -Scope CurrentUser -Force -SkipPublisherCheck"
}

Import-Module Pester -MinimumVersion 5.0

$output = if ($Detailed) { 'Detailed' } else { 'Normal' }

$config = New-PesterConfiguration
$config.Run.Path = $PSScriptRoot
$config.Run.PassThru = $true
$config.Output.Verbosity = $output

$result = Invoke-Pester -Configuration $config

Write-Host ""
if ($result.FailedCount -gt 0) {
    Write-Host "$($result.FailedCount) test(s) FAILED" -ForegroundColor Red
    exit 1
}
Write-Host "All $($result.PassedCount) test(s) passed" -ForegroundColor Green
exit 0
