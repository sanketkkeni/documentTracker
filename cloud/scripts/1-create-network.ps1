<#
.SYNOPSIS
    Create the OCI network for the document pipeline. Idempotent.

.DESCRIPTION
    Creates, in order, whatever is missing:
      * compartment      (paperless)
      * security list    (ingress 22/80/443, egress all)
      * VCN              (10.0.0.0/16)
      * internet gateway
      * route rule       0.0.0.0/0 -> the internet gateway
      * regional subnet  (10.0.1.0/24)

    Every resource is looked up by display name first. Re-running on a fully
    provisioned tenancy makes no changes and prints the existing OCIDs.

    Requires: . .\oci-auth.ps1 ; Initialize-OciAuth ; and a filled 00-config.ps1

.PARAMETER ConfigPath
    Path to the config file. Defaults to 00-config.ps1 beside this script.

.PARAMETER WhatIf
    Show what would be created without calling the OCI API.

.EXAMPLE
    . .\oci-auth.ps1
    Initialize-OciAuth
    .\1-create-network.ps1 -WhatIf

.EXAMPLE
    .\1-create-network.ps1
#>
[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [string]$ConfigPath
)

$ErrorActionPreference = 'Stop'

if (-not $ConfigPath) { $ConfigPath = Join-Path $PSScriptRoot '00-config.ps1' }

if (-not (Test-Path $ConfigPath)) {
    throw "Config not found: $ConfigPath. Copy 00-config.example.ps1 to 00-config.ps1 and fill it in."
}

# Pull in Invoke-Oci / Initialize-OciAuth if the caller has not already.
if (-not (Get-Command Invoke-Oci -ErrorAction SilentlyContinue)) {
    $authModule = Join-Path $PSScriptRoot 'oci-auth.ps1'
    if (-not (Test-Path $authModule)) { throw "oci-auth.ps1 not found beside this script." }
    . $authModule
}

if (-not $env:OCI_CLI_PASSPHRASE -and (Get-Command Initialize-OciAuth -ErrorAction SilentlyContinue)) {
    $null = Initialize-OciAuth
}

. $ConfigPath

# SSH is the one port that should not be open to the world when a source CIDR is
# configured; 80/443 must stay public for the ACME challenge and HTTPS.
$sshCidr = if ($SshSourceCidr) { $SshSourceCidr } else { '0.0.0.0/0' }

# Pure helpers (name matching, rule building, route merging, cost guards).
Import-Module (Join-Path $PSScriptRoot 'OciCommon.psm1') -Force

function Write-Step { param([string]$Message) Write-Host "==> $Message" -ForegroundColor Cyan }

function Get-Data {
    <# Run an oci command, parse the JSON envelope, return .data. #>
    param([Parameter(Mandatory)][string[]]$Arguments)
    $raw = Invoke-Oci -Arguments ($Arguments + @('--output', 'json'))
    $json = ($raw -join "`n").Trim()
    if (-not $json) { return $null }
    return ($json | ConvertFrom-Json).data
}

function Find-IdByName {
    <#
        List a resource type, then resolve by name via the shared helper.
        Matching by name is the idempotency key: re-runs reuse what exists.
    #>
    param(
        [Parameter(Mandatory)][string[]]$ListArguments,
        [Parameter(Mandatory)][string]$Name
    )
    $items = Get-Data -Arguments $ListArguments
    return Resolve-ResourceId -Items $items -Name $Name
}

function New-Resource {
    <#
        Run a create command, but treat "already exists" as success.

        OCI is eventually consistent: a just-created resource can take a moment
        to appear in a list call, so the get-or-create lookup may miss it and the
        create then returns 409. Swallow exactly that case and let the caller
        re-resolve the id.
    #>
    param([Parameter(Mandatory)][string[]]$Arguments)
    try {
        return Get-Data -Arguments $Arguments
    }
    catch {
        if (Test-AlreadyExistsMessage -Message $_.Exception.Message) {
            Write-Host "    already present (eventual consistency) - re-resolving" -ForegroundColor Yellow
            return $null
        }
        throw
    }
}

Write-Step "Compartment '$CompartmentName'"
$compartmentId = Find-IdByName `
    -ListArguments @('iam', 'compartment', 'list', '-c', $TenancyOcid, '--all') `
    -Name $CompartmentName

if ($compartmentId) {
    Write-Host "    exists  $compartmentId"
}
elseif ($PSCmdlet.ShouldProcess($CompartmentName, 'Create compartment')) {
    $created = New-Resource -Arguments @(
        'iam', 'compartment', 'create',
        '-c', $TenancyOcid,
        '--name', $CompartmentName,
        '--description', $CompartmentDescription,
        '--wait-for-state', 'ACTIVE'
    )
    if ($created) {
        $compartmentId = $created.id
        Write-Host "    created $compartmentId" -ForegroundColor Green
    }
    else {
        $compartmentId = Find-IdByName `
            -ListArguments @('iam', 'compartment', 'list', '-c', $TenancyOcid, '--all') `
            -Name $CompartmentName
        Write-Host "    exists  $compartmentId" -ForegroundColor Yellow
    }
}
else {
    Write-Host "    [whatif] would create compartment"
    return
}

# Compartment creation can lag; make sure we have an id before continuing.
if (-not $compartmentId) {
    $compartmentId = Find-IdByName `
        -ListArguments @('iam', 'compartment', 'list', '-c', $TenancyOcid, '--all') `
        -Name $CompartmentName
}
if (-not $compartmentId) { throw "Could not resolve compartment '$CompartmentName'." }

Write-Step "VCN '$VcnName'"
$vcnId = Find-IdByName `
    -ListArguments @('network', 'vcn', 'list', '-c', $compartmentId, '--all') `
    -Name $VcnName

if ($vcnId) {
    Write-Host "    exists  $vcnId"
}
elseif ($PSCmdlet.ShouldProcess($VcnName, 'Create VCN')) {
    $vcn = New-Resource -Arguments @(
        'network', 'vcn', 'create',
        '-c', $compartmentId,
        '--display-name', $VcnName,
        '--dns-label', $VcnDnsLabel,
        '--cidr-block', $VcnCidr,
        '--wait-for-state', 'AVAILABLE'
    )
    if ($vcn) {
        $vcnId = $vcn.id
        Write-Host "    created $vcnId" -ForegroundColor Green
    }
    else {
        $vcnId = Find-IdByName -ListArguments @('network', 'vcn', 'list', '-c', $compartmentId, '--all') -Name $VcnName
        Write-Host "    exists  $vcnId" -ForegroundColor Yellow
    }
}
else {
    Write-Host "    [whatif] would create VCN"
    return
}

Write-Step "Internet gateway '$IgwName'"
$igwId = Find-IdByName `
    -ListArguments @('network', 'internet-gateway', 'list', '-c', $compartmentId, '--vcn-id', $vcnId, '--all') `
    -Name $IgwName

if ($igwId) {
    Write-Host "    exists  $igwId"
}
elseif ($PSCmdlet.ShouldProcess($IgwName, 'Create internet gateway')) {
    $igw = New-Resource -Arguments @(
        'network', 'internet-gateway', 'create',
        '-c', $compartmentId,
        '--vcn-id', $vcnId,
        '--is-enabled', 'true',
        '--display-name', $IgwName,
        '--wait-for-state', 'AVAILABLE'
    )
    if ($igw) {
        $igwId = $igw.id
        Write-Host "    created $igwId" -ForegroundColor Green
    }
    else {
        $igwId = Find-IdByName -ListArguments @('network', 'internet-gateway', 'list', '-c', $compartmentId, '--vcn-id', $vcnId, '--all') -Name $IgwName
        Write-Host "    exists  $igwId" -ForegroundColor Yellow
    }
}
else {
    Write-Host "    [whatif] would create internet gateway"
    return
}

Write-Step "Route rule 0.0.0.0/0 -> internet gateway"
# The VCN came with a default route table; reuse it.
$routeTable = Get-Data -Arguments @('network', 'route-table', 'list', '-c', $compartmentId, '--vcn-id', $vcnId, '--all')
$rtId = ($routeTable | Where-Object { $_.'display-name' -like 'Default Route Table*' } | Select-Object -First 1).id
if (-not $rtId) { $rtId = ($routeTable | Select-Object -First 1).id }
if (-not $rtId) { throw "No route table found in VCN $vcnId." }

$currentRules = (Get-Data -Arguments @('network', 'route-table', 'get', '--rt-id', $rtId)).'route-rules'
$hasDefaultRoute = $currentRules | Where-Object {
    $_.'destination' -eq '0.0.0.0/0' -and $_.'network-entity-id' -eq $igwId
}

if ($hasDefaultRoute) {
    Write-Host "    exists  default route already points at the gateway"
}
elseif ($PSCmdlet.ShouldProcess($rtId, 'Add default route')) {
    # Route-rules is replace-not-merge: Merge-RouteRules keeps existing rules
    # and appends ours only if the default route is missing.
    $rules = Merge-RouteRules -Existing $currentRules -GatewayId $igwId

    $rulesJson = ConvertTo-Json -InputObject @($rules) -Depth 5 -Compress
    $tmp = Join-Path $env:TEMP "oci_rt_$([guid]::NewGuid().ToString('N')).json"
    Set-Content -Path $tmp -Value $rulesJson -Encoding ASCII
    try {
        $null = Invoke-Oci -Arguments @(
            'network', 'route-table', 'update',
            '--rt-id', $rtId,
            '--route-rules', "file://$tmp",
            '--force'
        )
    }
    finally {
        Remove-Item $tmp -Force -ErrorAction SilentlyContinue
    }
    Write-Host "    updated route table" -ForegroundColor Green
}
else {
    Write-Host "    [whatif] would add default route"
    return
}

Write-Step "Security list '$SecurityListName'"
$slId = Find-IdByName `
    -ListArguments @('network', 'security-list', 'list', '-c', $compartmentId, '--vcn-id', $vcnId, '--all') `
    -Name $SecurityListName

if ($slId) {
    Write-Host "    exists  $slId"
    # Reconcile the SSH source in case the configured CIDR changed (e.g. a new
    # home IP). Updating ingress-security-rules replaces the whole list, so the
    # helper rewrites only the port-22 rule and preserves the rest.
    $sl = Get-Data -Arguments @('network', 'security-list', 'get', '--security-list-id', $slId)
    $current = $sl.'ingress-security-rules'
    $sshRules = @($current | Where-Object {
        if (-not $_.PSObject.Properties['protocol']) { return $false }
        if ($_.protocol -ne '6') { return $false }
        $tcp = $null
        if ($_.PSObject.Properties['tcp-options'] -and $_.'tcp-options') { $tcp = $_.'tcp-options' }
        elseif ($_.PSObject.Properties['tcpOptions'] -and $_.tcpOptions) { $tcp = $_.tcpOptions }
        if (-not $tcp) { return $false }
        $range = $null
        if ($tcp.PSObject.Properties['destination-port-range']) { $range = $tcp.'destination-port-range' }
        elseif ($tcp.PSObject.Properties['destinationPortRange']) { $range = $tcp.destinationPortRange }
        if (-not $range) { return $false }
        return ($range.min -eq 22 -and $range.max -eq 22)
    })

    if ($sshRules.Count -eq 1 -and $sshRules[0].'source' -eq $sshCidr) {
        Write-Host "    SSH source already $sshCidr"
    }
    elseif ($PSCmdlet.ShouldProcess($slId, "Restrict SSH ingress to $sshCidr")) {
        $desired = Update-SshIngressSource -Existing $current -Source $sshCidr -Port 22
        $slJson = ConvertTo-Json -InputObject @($desired) -Depth 8 -Compress
        $tmpSl = Join-Path $env:TEMP "oci_sl_$([guid]::NewGuid().ToString('N')).json"
        Set-Content -Path $tmpSl -Value $slJson -Encoding ASCII
        try {
            $null = Invoke-Oci -Arguments @(
                'network', 'security-list', 'update',
                '--security-list-id', $slId,
                '--ingress-security-rules', "file://$tmpSl",
                '--force'
            )
        }
        finally {
            Remove-Item $tmpSl -Force -ErrorAction SilentlyContinue
        }
        Write-Host "    SSH source set to $sshCidr" -ForegroundColor Green
    }
}
elseif ($PSCmdlet.ShouldProcess($SecurityListName, 'Create security list')) {
    $ingress = @()
    foreach ($port in $IngressPorts) {
        $source = if ($port -eq 22) { $sshCidr } else { '0.0.0.0/0' }
        $ingress += [pscustomobject]@{
            source      = $source
            protocol    = '6'
            isStateless = $false
            tcpOptions  = @{ destinationPortRange = @{ min = $port; max = $port } }
        }
    }
    $egress = @([pscustomobject]@{
        destination = '0.0.0.0/0'
        protocol    = 'all'
        isStateless = $false
    })

    $dir = Join-Path $env:TEMP "oci_sl_$([guid]::NewGuid().ToString('N'))"
    New-Item -ItemType Directory -Path $dir -Force | Out-Null
    $inFile = Join-Path $dir 'ingress.json'
    $egFile = Join-Path $dir 'egress.json'
    Set-Content -Path $inFile -Value (ConvertTo-Json -InputObject @($ingress) -Depth 6 -Compress) -Encoding ASCII
    Set-Content -Path $egFile -Value (ConvertTo-Json -InputObject @($egress) -Depth 6 -Compress) -Encoding ASCII
    try {
        $sl = New-Resource -Arguments @(
            'network', 'security-list', 'create',
            '-c', $compartmentId,
            '--vcn-id', $vcnId,
            '--display-name', $SecurityListName,
            '--ingress-security-rules', "file://$inFile",
            '--egress-security-rules', "file://$egFile",
            '--wait-for-state', 'AVAILABLE'
        )
    }
    finally {
        Remove-Item $dir -Recurse -Force -ErrorAction SilentlyContinue
    }
    if ($sl) {
        $slId = $sl.id
        Write-Host "    created $slId" -ForegroundColor Green
    }
    else {
        $slId = Find-IdByName -ListArguments @('network', 'security-list', 'list', '-c', $compartmentId, '--vcn-id', $vcnId, '--all') -Name $SecurityListName
        Write-Host "    exists  $slId" -ForegroundColor Yellow
    }
}
else {
    Write-Host "    [whatif] would create security list"
    return
}

Write-Step "Subnet '$SubnetName'"
$subnetId = Find-IdByName `
    -ListArguments @('network', 'subnet', 'list', '-c', $compartmentId, '--vcn-id', $vcnId, '--all') `
    -Name $SubnetName

if ($subnetId) {
    Write-Host "    exists  $subnetId"
}
elseif ($PSCmdlet.ShouldProcess($SubnetName, 'Create subnet')) {
    # PowerShell strips the inner double quotes from an inline JSON array when
    # handing it to a native exe, so the CLI sees a non-JSON string. Write the
    # payload to a file and pass file:// instead.
    $slFile = Join-Path $env:TEMP "oci_slids_$([guid]::NewGuid().ToString('N')).json"
    Set-Content -Path $slFile -Value (ConvertTo-Json -InputObject @($slId) -Compress) -Encoding ASCII
    try {
        $subnet = New-Resource -Arguments @(
            'network', 'subnet', 'create',
            '-c', $compartmentId,
            '--vcn-id', $vcnId,
            '--display-name', $SubnetName,
            '--dns-label', $SubnetDnsLabel,
            '--cidr-block', $SubnetCidr,
            '--security-list-ids', "file://$slFile",
            '--wait-for-state', 'AVAILABLE'
        )
    }
    finally {
        Remove-Item $slFile -Force -ErrorAction SilentlyContinue
    }
    if ($subnet) {
        $subnetId = $subnet.id
        Write-Host "    created $subnetId" -ForegroundColor Green
    }
    else {
        $subnetId = Find-IdByName -ListArguments @('network', 'subnet', 'list', '-c', $compartmentId, '--vcn-id', $vcnId, '--all') -Name $SubnetName
        Write-Host "    exists  $subnetId" -ForegroundColor Yellow
    }
}
else {
    Write-Host "    [whatif] would create subnet"
    return
}

Write-Host ""
Write-Host "Network ready." -ForegroundColor Green
Write-Host "  compartment : $compartmentId"
Write-Host "  vcn         : $vcnId"
Write-Host "  gateway     : $igwId"
Write-Host "  security list: $slId"
Write-Host "  subnet      : $subnetId"
Write-Host ""
Write-Host "Next: 2-create-instance.ps1 (needs the subnet id above)."
