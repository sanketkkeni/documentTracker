<#
.SYNOPSIS
    Poll for an Always Free A1 instance and launch one when capacity appears.

.DESCRIPTION
    Always Free A1 compute is only free in the home region (us-chicago-1).
    This script searches every availability domain in the home region and
    attempts one launch per AD per round. It is idempotent: if an instance with
    the target name already exists, it logs and exits 0.

    The target name defaults to paperless-a1 so it does not collide with the
    existing paid paperless (VM.Standard.E5.Flex) instance.

    Run once per round from a schedule (see register-a1-poller.ps1), or use
    -Loop to keep retrying in a single process.

.PARAMETER InstanceName
    Display name for the A1 instance to launch. Default: paperless-a1.

.PARAMETER Shape
    Shape to launch. Must be an Always Free shape (default VM.Standard.A1.Flex).

.PARAMETER Ocpus
    OCPUs for the flex shape (default 1; Always Free limit is 2 total).

.PARAMETER MemoryGB
    Memory in GB (default 6; Always Free limit is 12 total).

.PARAMETER NotifyUrl
    Optional ntfy URL (e.g. https://ntfy.sh/mytopic). A POST is sent on success.

.PARAMETER Loop
    Keep retrying in this process every IntervalMinutes.

.PARAMETER MaxRuntimeMinutes
    With -Loop, stop after this many minutes (0 = unlimited).

.EXAMPLE
    . .\oci-auth.ps1; Initialize-OciAuth
    .\poll-a1-capacity.ps1

.EXAMPLE
    .\poll-a1-capacity.ps1 -Loop -IntervalMinutes 5 -MaxRuntimeMinutes 120
#>
[CmdletBinding()]
param(
    [string]$ConfigPath,
    [string]$InstanceName = 'paperless-a1',
    [string]$Shape = 'VM.Standard.A1.Flex',
    [int]$Ocpus = 1,
    [int]$MemoryGB = 6,
    [string]$NotifyUrl,
    [string]$LogPath,
    [switch]$Loop,
    [int]$IntervalMinutes = 10,
    [int]$MaxRuntimeMinutes = 0
)

$ErrorActionPreference = 'Stop'

# $PSScriptRoot is empty in param() defaults under Windows PowerShell 5.1 when
# launched with -File (e.g. from a Scheduled Task), so resolve paths here.
if (-not $ConfigPath) { $ConfigPath = Join-Path $PSScriptRoot '00-config.ps1' }
if (-not $LogPath) { $LogPath = Join-Path $PSScriptRoot 'a1-poller.log' }

function Write-Log {
    param([string]$Message)
    $line = '{0} {1}' -f (Get-Date).ToString('yyyy-MM-dd HH:mm:ss'), $Message
    Write-Host $line
    try {
        Add-Content -LiteralPath $LogPath -Value $line -Encoding ASCII
    } catch {
    }
}

function Send-Notify {
    param([string]$Title, [string]$Body)
    if (-not $NotifyUrl) { return }
    try {
        Invoke-WebRequest -UseBasicParsing -Uri $NotifyUrl -Method Post -Body $Body -Headers @{ Title = $Title; Tags = 'rocket' } -TimeoutSec 20 | Out-Null
    } catch {
        Write-Log "notify failed: $($_.Exception.Message)"
    }
}

function Get-Data {
    param([Parameter(Mandatory)][string[]]$Arguments)
    $raw = Invoke-Oci -Arguments ($Arguments + @('--output', 'json'))
    $json = ($raw -join "`n").Trim()
    if (-not $json) { return $null }
    return ($json | ConvertFrom-Json).data
}

function Write-TempJson {
    param([Parameter(Mandatory)][string]$Json)
    $path = Join-Path $env:TEMP "oci_a1_$([guid]::NewGuid().ToString('N')).json"
    # [IO.File] rather than Set-Content: this is plumbing and must always happen.
    [System.IO.File]::WriteAllText($path, $Json, (New-Object System.Text.UTF8Encoding $false))
    return $path
}

if (-not (Test-Path -LiteralPath $ConfigPath)) {
    throw "Config not found: $ConfigPath"
}
if (-not (Get-Command Invoke-Oci -ErrorAction SilentlyContinue)) {
    $authModule = Join-Path $PSScriptRoot 'oci-auth.ps1'
    if (-not (Test-Path -LiteralPath $authModule)) { throw "oci-auth.ps1 not found beside this script." }
    . $authModule
}
if (-not $env:OCI_CLI_PASSPHRASE -and (Get-Command Initialize-OciAuth -ErrorAction SilentlyContinue)) {
    $null = Initialize-OciAuth
}

Import-Module (Join-Path $PSScriptRoot 'OciCommon.psm1') -Force

$targetInstanceName = $InstanceName
. $ConfigPath
# 00-config.ps1 defines $InstanceName ('paperless'); restore the poller's target.
$InstanceName = $targetInstanceName

if (-not (Test-AlwaysFreeShapeName -Shape $Shape)) {
    throw "Refusing '$Shape': not an Always Free shape. Use VM.Standard.A1.Flex."
}
$null = Assert-AlwaysFreeShape -Ocpus $Ocpus -MemoryGB $MemoryGB

if (-not $SshPublicKeyPath -or -not (Test-Path -LiteralPath $SshPublicKeyPath)) {
    throw "SSH public key not found at '$SshPublicKeyPath'."
}

function Resolve-Context {
    $compartmentId = Resolve-ResourceId -Items (Get-Data -Arguments @('iam', 'compartment', 'list', '-c', $TenancyOcid, '--all')) -Name $CompartmentName
    if (-not $compartmentId) { throw "Compartment '$CompartmentName' not found. Run 1-create-network.ps1 first." }

    $vcnId = Resolve-ResourceId -Items (Get-Data -Arguments @('network', 'vcn', 'list', '-c', $compartmentId, '--all')) -Name $VcnName
    if (-not $vcnId) { throw "VCN '$VcnName' not found." }

    $subnetId = Resolve-ResourceId -Items (Get-Data -Arguments @('network', 'subnet', 'list', '-c', $compartmentId, '--vcn-id', $vcnId, '--all')) -Name $SubnetName
    if (-not $subnetId) { throw "Subnet '$SubnetName' not found." }

    return [pscustomobject]@{
        CompartmentId = $compartmentId
        VcnId         = $vcnId
        SubnetId      = $subnetId
    }
}

function Find-Image {
    $arch = Get-ImageArchitecture -Shape $Shape
    $images = Get-Data -Arguments @(
        'compute', 'image', 'list', '-c', $TenancyOcid,
        '--operating-system', 'Canonical Ubuntu',
        '--shape', $Shape,
        '--sort-by', 'TIMECREATED', '--sort-order', 'DESC'
    )
    $image = $images |
        Where-Object { $_.'display-name' -like "*Ubuntu-$UbuntuVersion*$arch*" -and $_.'display-name' -notlike '*Minimal*' } |
        Select-Object -First 1
    if (-not $image) {
        $image = $images | Where-Object { $_.'display-name' -like "*Ubuntu-$UbuntuVersion*" } | Select-Object -First 1
    }
    if (-not $image) { throw "No Ubuntu $UbuntuVersion image found for $Shape." }
    return $image
}

function Get-ExistingInstance {
    param([string]$CompartmentId)
    $instances = Get-Data -Arguments @('compute', 'instance', 'list', '-c', $CompartmentId, '--all')
    return ($instances |
        Where-Object { $_.'display-name' -eq $InstanceName -and $_.'lifecycle-state' -ne 'TERMINATED' } |
        Select-Object -First 1)
}

function Invoke-Round {
    param([pscustomobject]$Context)

    $existing = Get-ExistingInstance -CompartmentId $Context.CompartmentId
    if ($existing) {
        Write-Log "[poll] '$InstanceName' already exists: $($existing.id) [$($existing.'lifecycle-state')]"
        return [pscustomobject]@{ Status = 'exists'; InstanceId = $existing.id }
    }

    $ads = (Get-Data -Arguments @('iam', 'availability-domain', 'list', '-c', $TenancyOcid)) | Select-Object -ExpandProperty name
    if (-not $ads) { throw 'No availability domains returned.' }

    $image = Find-Image
    $shapeConfigFile = Write-TempJson -Json (ConvertTo-Json -InputObject @{ ocpus = $Ocpus; memoryInGBs = $MemoryGB } -Compress)

    try {
        $lastError = $null
        $rateLimited = $false

        foreach ($ad in $ads) {
            Write-Log "[poll] trying $ad ($Shape $Ocpus OCPU / $MemoryGB GB)"

            $launchArgs = @(
                'compute', 'instance', 'launch',
                '-c', $Context.CompartmentId,
                '--availability-domain', $ad,
                '--shape', $Shape,
                '--shape-config', "file://$shapeConfigFile",
                '--image-id', $image.id,
                '--subnet-id', $Context.SubnetId,
                '--display-name', $InstanceName,
                '--assign-public-ip', 'true',
                '--boot-volume-size-in-gbs', $BootVolumeGB,
                '--ssh-authorized-keys-file', $SshPublicKeyPath,
                '--no-retry'
            )

            try {
                $launched = Get-Data -Arguments $launchArgs
                $id = $launched.id
                Write-Log "[poll] LAUNCHED $id in $ad"

                $details = Get-Data -Arguments @('compute', 'instance', 'get', '--instance-id', $id)
                $vnics = Get-Data -Arguments @('compute', 'instance', 'list-vnics', '--instance-id', $id)
                $publicIp = ($vnics | Select-Object -First 1).'public-ip'
                Write-Log "[poll] state=$($details.'lifecycle-state') publicIP=$publicIp"

                Send-Notify -Title 'Always Free A1 acquired' -Body "Instance $InstanceName is up at $publicIp ($id). Migrate, then terminate the E5 instance."
                return [pscustomobject]@{ Status = 'launched'; InstanceId = $id; PublicIp = $publicIp }
            }
            catch {
                $message = $_.Exception.Message
                if (Test-TooManyRequestsMessage -Message $message) {
                    $lastError = $message
                    $rateLimited = $true
                    Write-Log "[poll] rate limited (429); stopping this round"
                    break
                }
                if (Test-OutOfHostCapacityMessage -Message $message) {
                    $lastError = $message
                    Write-Log "[poll] out of host capacity in $ad"
                    continue
                }
                if (Test-AlreadyExistsMessage -Message $message) {
                    $found = Get-ExistingInstance -CompartmentId $Context.CompartmentId
                    if ($found) {
                        Write-Log "[poll] already exists: $($found.id) [$($found.'lifecycle-state')]"
                        return [pscustomobject]@{ Status = 'exists'; InstanceId = $found.id }
                    }
                }
                $lastError = $message
                Write-Log "[poll] launch error in $ad`: $message"
            }
        }

        if ($rateLimited) { return [pscustomobject]@{ Status = 'rate-limited'; Message = $lastError } }
        Write-Log "[poll] no capacity in any AD of $Region"
        return [pscustomobject]@{ Status = 'no-capacity'; Message = $lastError }
    }
    finally {
        [System.IO.File]::Delete($shapeConfigFile)
    }
}

$ctx = Resolve-Context
Write-Log "--- poll-a1-capacity start region=$Region shape=$Shape ${Ocpus}cpu/${MemoryGB}GB name=$InstanceName ---"

$start = Get-Date
$success = $false

while ($true) {
    try {
        $result = Invoke-Round -Context $ctx
    }
    catch {
        Write-Log "[poll] error: $($_.Exception.Message)"
        $result = [pscustomobject]@{ Status = 'error'; Message = $_.Exception.Message }
    }

    if ($result.Status -eq 'launched' -or $result.Status -eq 'exists') {
        $success = $true
        break
    }

    if (-not $Loop) { break }

    if ($MaxRuntimeMinutes -gt 0) {
        $elapsed = (Get-Date) - $start
        if ($elapsed.TotalMinutes -ge $MaxRuntimeMinutes) { break }
    }

    Write-Log "[poll] retry in $IntervalMinutes min (status=$($result.Status))"
    Start-Sleep -Seconds ([Math]::Max(60, $IntervalMinutes * 60))
}

if ($success) { exit 0 } else { exit 1 }
