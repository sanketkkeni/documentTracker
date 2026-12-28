<#
.SYNOPSIS
    Launch the Always Free A1 instance for the document pipeline. Idempotent.

.DESCRIPTION
    Creates a VM.Standard.A1.Flex instance (Ubuntu 24.04, aarch64) in the
    paperless compartment and subnet, with an ephemeral public IP.

    Cost guards run BEFORE anything is launched:
      * Assert-AlwaysFreeShape   - refuses more than 2 OCPU / 12 GB
      * Assert-BlockVolumeBudget - refuses to exceed 200 GB boot + block

    Free-tier ARM capacity is usually scarce, so the launch retries with backoff
    and rotates through the availability domains until a slot frees up.

    Idempotent: if an instance with the configured name already exists in a
    non-terminated state, it is reused and nothing is created.

.PARAMETER ConfigPath
    Path to 00-config.ps1.

.PARAMETER MaxAttempts
    Give up after this many launch attempts. Defaults to config's
    LaunchMaxAttempts.

.PARAMETER RetrySeconds
    Seconds to wait between attempts. Defaults to config's LaunchRetrySeconds.

.PARAMETER AllowPaidShape
    Required to launch a shape that is NOT Always Free. Without it the script
    refuses, so a billable instance can never be created by accident.

.EXAMPLE
    . .\oci-auth.ps1; Initialize-OciAuth
    .\2-create-instance.ps1 -WhatIf

.EXAMPLE
    .\2-create-instance.ps1

.EXAMPLE
    # Deliberately launch a paid shape (burns trial credits, bills after)
    .\2-create-instance.ps1 -AllowPaidShape
#>
[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [string]$ConfigPath,
    [int]$MaxAttempts,
    [int]$RetrySeconds,
    [switch]$AllowPaidShape
)

$ErrorActionPreference = 'Stop'

if (-not $ConfigPath) { $ConfigPath = Join-Path $PSScriptRoot '00-config.ps1' }

if (-not (Test-Path $ConfigPath)) {
    throw "Config not found: $ConfigPath. Copy 00-config.example.ps1 to 00-config.ps1 and fill it in."
}
if (-not (Get-Command Invoke-Oci -ErrorAction SilentlyContinue)) {
    . (Join-Path $PSScriptRoot 'oci-auth.ps1')
}
if (-not $env:OCI_CLI_PASSPHRASE -and (Get-Command Initialize-OciAuth -ErrorAction SilentlyContinue)) {
    $null = Initialize-OciAuth
}
Import-Module (Join-Path $PSScriptRoot 'OciCommon.psm1') -Force
. $ConfigPath

if (-not $MaxAttempts) { $MaxAttempts = if ($LaunchMaxAttempts) { $LaunchMaxAttempts } else { 60 } }
if (-not $RetrySeconds) { $RetrySeconds = if ($LaunchRetrySeconds) { $LaunchRetrySeconds } else { 60 } }

function Write-Step { param([string]$Message) Write-Host "==> $Message" -ForegroundColor Cyan }

function Get-Data {
    param([Parameter(Mandatory)][string[]]$Arguments)
    $raw = Invoke-Oci -Arguments ($Arguments + @('--output', 'json'))
    $json = ($raw -join "`n").Trim()
    if (-not $json) { return $null }
    return ($json | ConvertFrom-Json).data
}

function Write-TempJson {
    param([Parameter(Mandatory)][string]$Json)
    $path = Join-Path $env:TEMP "oci_json_$([guid]::NewGuid().ToString('N')).json"
    # [IO.File] rather than Set-Content: this is plumbing and must happen even
    # under -WhatIf, where Set-Content would be skipped.
    [System.IO.File]::WriteAllText($path, $Json, (New-Object System.Text.UTF8Encoding $false))
    return $path
}

# --- Preconditions ------------------------------------------------------------

if ($InstanceOcpus -lt 1 -or $InstanceMemoryGB -lt 1) {
    throw "InstanceOcpus and InstanceMemoryGB must be set in $ConfigPath."
}
if (-not $SshPublicKeyPath -or -not (Test-Path $SshPublicKeyPath)) {
    throw "SSH public key not found at '$SshPublicKeyPath'. Create it: ssh-keygen -t ed25519 -f `$HOME\.ssh\oci_paperless -N '""'"
}

$compartmentId = Resolve-ResourceId `
    -Items (Get-Data -Arguments @('iam', 'compartment', 'list', '-c', $TenancyOcid, '--all')) `
    -Name $CompartmentName
if (-not $compartmentId) { throw "Compartment '$CompartmentName' not found. Run 1-create-network.ps1 first." }

$vcnId = Resolve-ResourceId `
    -Items (Get-Data -Arguments @('network', 'vcn', 'list', '-c', $compartmentId, '--all')) `
    -Name $VcnName
if (-not $vcnId) { throw "VCN '$VcnName' not found. Run 1-create-network.ps1 first." }

$subnetId = Resolve-ResourceId `
    -Items (Get-Data -Arguments @('network', 'subnet', 'list', '-c', $compartmentId, '--vcn-id', $vcnId, '--all')) `
    -Name $SubnetName
if (-not $subnetId) { throw "Subnet '$SubnetName' not found. Run 1-create-network.ps1 first." }

# --- Cost guards (before anything is created) --------------------------------

Write-Step 'Cost guards'

if (-not $InstanceShape) { throw "InstanceShape must be set in $ConfigPath." }

$isAlwaysFree = Test-AlwaysFreeShapeName -Shape $InstanceShape

if ($isAlwaysFree) {
    $null = Assert-AlwaysFreeShape -Ocpus $InstanceOcpus -MemoryGB $InstanceMemoryGB
    Write-Host "    shape OK: $InstanceShape $InstanceOcpus OCPU / $InstanceMemoryGB GB (Always Free)"
}
else {
    if (-not $AllowPaidShape) {
        throw @"
Refusing to launch '$InstanceShape': it is NOT Always Free eligible and will bill.

Billing: this shape draws on trial credits while the trial lasts, then charges
real money. A 1 OCPU / 6 GB E5 instance is roughly `$0.024/hour (~`$17/month),
plus ~`$1.3/month for a 50 GB boot volume.

If that is really what you want, re-run with:  -AllowPaidShape
To stay free, set InstanceShape = 'VM.Standard.A1.Flex' in 00-config.ps1.
"@
    }
    Write-Host "    !!! BILLABLE SHAPE: $InstanceShape $InstanceOcpus OCPU / $InstanceMemoryGB GB" -ForegroundColor Red
    Write-Host "    !!! uses trial credits now, then bills. Delete before the trial ends." -ForegroundColor Red
}

$bootVolumes = Get-Data -Arguments @('bv', 'boot-volume', 'list', '-c', $compartmentId, '--all')
$blockVolumes = Get-Data -Arguments @('bv', 'volume', 'list', '-c', $compartmentId, '--all')
$existingGB = Get-TotalBlockStorageGB -BootVolumes $bootVolumes -Volumes $blockVolumes
$null = Assert-BlockVolumeBudget -ExistingGB $existingGB -NewGB $BootVolumeGB
Write-Host "    storage OK: $existingGB GB used + $BootVolumeGB GB boot = $($existingGB + $BootVolumeGB) GB of 200"

# --- Reuse an existing instance ----------------------------------------------

Write-Step "Instance '$InstanceName'"
$instances = Get-Data -Arguments @('compute', 'instance', 'list', '-c', $compartmentId, '--all')
$existing = $instances |
    Where-Object { $_.'display-name' -eq $InstanceName -and $_.'lifecycle-state' -ne 'TERMINATED' } |
    Select-Object -First 1

if ($existing) {
    Write-Host "    exists  $($existing.id)  [$($existing.'lifecycle-state')]"
    $instanceId = $existing.id
}
else {
    # --- Resolve the image (region-specific, never hardcoded) ----------------
    $arch = Get-ImageArchitecture -Shape $InstanceShape
    Write-Step "Ubuntu $UbuntuVersion image ($arch)"
    $images = Get-Data -Arguments @(
        'compute', 'image', 'list', '-c', $TenancyOcid,
        '--operating-system', 'Canonical Ubuntu',
        '--shape', $InstanceShape,
        '--sort-by', 'TIMECREATED', '--sort-order', 'DESC'
    )
    $image = $images |
        Where-Object { $_.'display-name' -like "*Ubuntu-$UbuntuVersion*$arch*" -and $_.'display-name' -notlike '*Minimal*' } |
        Select-Object -First 1
    if (-not $image) { $image = $images | Where-Object { $_.'display-name' -like "*Ubuntu-$UbuntuVersion*" } | Select-Object -First 1 }
    if (-not $image) { throw "No Ubuntu $UbuntuVersion image for $InstanceShape in $Region." }
    Write-Host "    $($image.'display-name')"

    $availabilityDomains = (Get-Data -Arguments @('iam', 'availability-domain', 'list', '-c', $TenancyOcid)) |
        Select-Object -ExpandProperty name
    if (-not $availabilityDomains) { throw 'No availability domains returned.' }

    $shapeConfigFile = Write-TempJson -Json (ConvertTo-Json -InputObject @{
        ocpus         = $InstanceOcpus
        memoryInGBs   = $InstanceMemoryGB
    } -Compress)

    if (-not $PSCmdlet.ShouldProcess($InstanceName, "Launch $InstanceShape $InstanceOcpus OCPU / $InstanceMemoryGB GB instance")) {
        [System.IO.File]::Delete($shapeConfigFile)
        Write-Host "    [whatif] would launch $InstanceShape $InstanceOcpus OCPU / $InstanceMemoryGB GB from $($image.'display-name')"
        return
    }

    $instanceId = $null
    $lastError = $null
    try {
        $attempt = 0
        $adIndex = 0
        while ($attempt -lt $MaxAttempts -and -not $instanceId) {
            $attempt++
            $ad = $availabilityDomains[$adIndex % $availabilityDomains.Count]
            $adIndex++
            Write-Host "    attempt $attempt/$MaxAttempts in $ad" -NoNewline

            $launchArgs = @(
                'compute', 'instance', 'launch',
                '-c', $compartmentId,
                '--availability-domain', $ad,
                '--shape', $InstanceShape,
                '--shape-config', "file://$shapeConfigFile",
                '--image-id', $image.id,
                '--subnet-id', $subnetId,
                '--display-name', $InstanceName,
                '--assign-public-ip', 'true',
                '--boot-volume-size-in-gbs', $BootVolumeGB,
                '--ssh-authorized-keys-file', $SshPublicKeyPath,
                # The CLI retries 5xx internally, which would multiply our own
                # backoff. One attempt per call, so our retry loop controls pacing.
                '--no-retry'
            )

            try {
                $launched = Get-Data -Arguments $launchArgs
                $instanceId = $launched.id
                Write-Host " <- launched" -ForegroundColor Green
            }
            catch {
                $message = $_.Exception.Message
                if (Test-TooManyRequestsMessage -Message $message) {
                    # Self-inflicted: launches are rate-limited per tenancy. Back
                    # off much harder than for a capacity miss, or the next
                    # attempt just earns another 429.
                    $lastError = $message
                    $pause = [Math]::Max($RetrySeconds, 300)
                    Write-Host " <- rate limited (429), backing off $pause s" -ForegroundColor Yellow
                    if ($attempt -lt $MaxAttempts) { Start-Sleep -Seconds $pause }
                    continue
                }
                if (Test-OutOfHostCapacityMessage -Message $message) {
                    $lastError = $message
                    Write-Host ' <- out of host capacity, waiting' -ForegroundColor Yellow
                    if ($attempt -lt $MaxAttempts) { Start-Sleep -Seconds $RetrySeconds }
                    continue
                }
                if (Test-AlreadyExistsMessage -Message $message) {
                    $found = (Get-Data -Arguments @('compute', 'instance', 'list', '-c', $compartmentId, '--all')) |
                        Where-Object { $_.'display-name' -eq $InstanceName -and $_.'lifecycle-state' -ne 'TERMINATED' } |
                        Select-Object -First 1
                    if ($found) { $instanceId = $found.id; Write-Host ' <- already exists' -ForegroundColor Yellow }
                    continue
                }
                throw
            }
        }
    }
    finally {
        [System.IO.File]::Delete($shapeConfigFile)
    }

    if (-not $instanceId) {
        $detail = if ($lastError) { "`nLast error: $lastError" } else { '' }
        throw "Gave up after $MaxAttempts attempts: no A1 capacity in $Region for $InstanceOcpus OCPU / $InstanceMemoryGB GB. Retry later, or try a smaller shape (1 OCPU / 6 GB).$detail"
    }
}

# --- Report -------------------------------------------------------------------

$details = Get-Data -Arguments @('compute', 'instance', 'get', '--instance-id', $instanceId)
$vnic = (Get-Data -Arguments @('compute', 'instance', 'list-vnics', '--instance-id', $instanceId)) | Select-Object -First 1

Write-Host ''
Write-Host "Instance ready." -ForegroundColor Green
Write-Host "  name      : $InstanceName"
Write-Host "  ocid      : $instanceId"
Write-Host "  state     : $($details.'lifecycle-state')"
Write-Host "  shape     : $($details.shape)"
Write-Host "  public IP : $($vnic.'public-ip')"
Write-Host "  private IP: $($vnic.'private-ip')"
Write-Host ''
if ($vnic.'public-ip') {
    Write-Host "Connect:  ssh -i `$HOME\.ssh\oci_paperless ubuntu@$($vnic.'public-ip')"
}
Write-Host ''
Write-Host 'Next: 3-create-volume.ps1 (optional data disk), then deploy the stack on the VM.'
