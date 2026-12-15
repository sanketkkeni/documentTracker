# Pure, side-effect-free helpers shared by the OCI deployment scripts.
#
# Everything here operates on plain data: no OCI calls, no file IO, no
# environment reads. That makes it unit-testable with Pester and keeps the
# scripts themselves thin. Add new reusable logic here rather than inlining it
# in a numbered script.

Set-StrictMode -Version Latest

function Get-OciProperty {
    <#
    .SYNOPSIS
        Read a named property from a hashtable or a PSCustomObject.
    .DESCRIPTION
        CLI JSON becomes PSCustomObject, but hand-built rules (and tests) use
        hashtables; `.PSObject.Properties[...]` does not see hashtable keys.
    #>
    param(
        [AllowNull()]$Object,
        [Parameter(Mandatory)][string]$Name
    )
    if ($null -eq $Object) { return $null }
    if ($Object -is [System.Collections.IDictionary]) {
        if ($Object.Contains($Name)) { return $Object[$Name] }
        return $null
    }
    $prop = $Object.PSObject.Properties[$Name]
    if ($prop) { return $prop.Value }
    return $null
}

function Resolve-ResourceId {
    <#
    .SYNOPSIS
        Find the OCID of a resource by name, or return $null.

    .DESCRIPTION
        Idempotency depends on looking up by name rather than creating blindly.
        Compartments expose their name as `name`; network resources expose it as
        `display-name`. Both are checked so one helper serves every lookup.

    .PARAMETER Items
        The `data` array from a `--output json` list call.

    .PARAMETER Name
        Display name to match (exact, case-sensitive).
    #>
    [CmdletBinding()]
    param(
        [AllowNull()][object[]]$Items,
        [Parameter(Mandatory)][string]$Name
    )

    if (-not $Items) { return $null }

    $hit = $Items |
        Where-Object {
            # Under Set-StrictMode, accessing a property that does not exist
            # throws. Compartments expose only `name`, network resources only
            # `display-name`, so presence must be checked before reading.
            $displayName = if ($_.PSObject.Properties['display-name']) { $_.'display-name' } else { $null }
            $plainName = if ($_.PSObject.Properties['name']) { $_.name } else { $null }
            $displayName -eq $Name -or $plainName -eq $Name
        } |
        Select-Object -First 1

    if ($hit) { return $hit.id }
    return $null
}

function Test-AlreadyExistsMessage {
    <#
    .SYNOPSIS
        True when an OCI error message indicates the resource already exists.

    .DESCRIPTION
        OCI is eventually consistent: a resource created moments ago may be
        missing from a list call, so the get-or-create lookup misses it and the
        create returns HTTP 409. Callers treat that as success and re-resolve.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][AllowEmptyString()][string]$Message
    )

    return [bool]($Message -match 'AlreadyExists|already exists|Conflict')
}

function New-IngressRuleSet {
    <#
    .SYNOPSIS
        Build security-list ingress rules opening TCP ports from a CIDR.

    .PARAMETER Ports
        TCP ports to open (each becomes its own rule).

    .PARAMETER Source
        Source CIDR. Defaults to 0.0.0.0/0.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][int[]]$Ports,
        [string]$Source = '0.0.0.0/0'
    )

    foreach ($port in $Ports) {
        [pscustomobject]@{
            source      = $Source
            protocol    = '6'
            isStateless = $false
            tcpOptions  = @{ destinationPortRange = @{ min = $port; max = $port } }
        }
    }
}

function New-EgressRuleSet {
    <#
    .SYNOPSIS
        Build the default allow-all egress rule for a security list.
    #>
    [CmdletBinding()]
    param([string]$Destination = '0.0.0.0/0')

    [pscustomobject]@{
        destination = $Destination
        protocol    = 'all'
        isStateless = $false
    }
}

function Merge-RouteRules {
    <#
    .SYNOPSIS
        Return existing route rules plus a 0.0.0.0/0 rule to the gateway.

    .DESCRIPTION
        `route-table update --route-rules` REPLACES the whole rule list. Blindly
        sending only the new rule would silently delete any existing ones, so the
        existing set is preserved and the default route is appended only if it is
        not already present.
    #>
    [CmdletBinding()]
    param(
        [AllowNull()][object[]]$Existing,
        [Parameter(Mandatory)][string]$GatewayId
    )

    $rules = @()
    if ($Existing) { $rules += $Existing }

    $alreadyThere = $rules | Where-Object {
        $_.'destination' -eq '0.0.0.0/0' -and $_.'network-entity-id' -eq $GatewayId
    }

    if (-not $alreadyThere) {
        $rules += [pscustomobject]@{
            cidrBlock       = '0.0.0.0/0'
            networkEntityId = $GatewayId
        }
    }

    return , $rules
}

function Assert-AlwaysFreeShape {
    <#
    .SYNOPSIS
        Throw unless the requested A1 shape fits the Always Free allowance.

    .DESCRIPTION
        Always Free is 2 OCPU / 12 GB total across all VM.Standard.A1.Flex
        instances. Exceeding it starts billing once the trial ends, so the
        instance script calls this BEFORE launching anything.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][int]$Ocpus,
        [Parameter(Mandatory)][int]$MemoryGB
    )

    if ($Ocpus -lt 1) {
        throw "Ocpus must be at least 1 (got $Ocpus)."
    }
    if ($MemoryGB -lt 1) {
        throw "MemoryGB must be at least 1 (got $MemoryGB)."
    }
    if ($Ocpus -gt 2) {
        throw "Cost guard: $Ocpus OCPUs exceeds the Always Free limit of 2. This would be billed."
    }
    if ($MemoryGB -gt 12) {
        throw "Cost guard: $MemoryGB GB exceeds the Always Free limit of 12 GB. This would be billed."
    }
    return $true
}

function Assert-BlockVolumeBudget {
    <#
    .SYNOPSIS
        Throw unless existing + new block storage fits the Always Free 200 GB.

    .DESCRIPTION
        Boot volumes count against the same 200 GB as block volumes. Creating a
        volume that pushes the total over starts billing, so the volume script
        checks the sum first.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][int]$ExistingGB,
        [Parameter(Mandatory)][int]$NewGB,
        [int]$LimitGB = 200
    )

    if ($ExistingGB -lt 0 -or $NewGB -lt 0) {
        throw "Storage sizes must be non-negative (existing=$ExistingGB, new=$NewGB)."
    }
    if (($ExistingGB + $NewGB) -gt $LimitGB) {
        throw "Cost guard: $ExistingGB GB existing + $NewGB GB new exceeds the Always Free limit of $LimitGB GB. This would be billed."
    }
    return $true
}

function Test-OutOfHostCapacityMessage {
    <#
    .SYNOPSIS
        True when an OCI error means "no free A1 capacity right now".

    .DESCRIPTION
        Free-tier ARM capacity per region is scarce. The launch fails with
        "Out of host capacity." (HTTP 500). It is transient and not a
        configuration error, so the launch is retried, usually in another
        availability domain.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][AllowEmptyString()][string]$Message
    )

    return [bool]($Message -match 'Out of host capacity|OutOfHostCapacity|host capacity')
}

function Test-TooManyRequestsMessage {
    <#
    .SYNOPSIS
        True when OCI is rate-limiting the tenancy (HTTP 429).

    .DESCRIPTION
        Instance launches are rate-limited per tenancy. Retrying quickly after a
        burst of attempts earns "TooManyRequests" / "Too many requests for the
        tenant", which is self-inflicted and needs a much longer pause than a
        capacity retry.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][AllowEmptyString()][string]$Message
    )

    return [bool]($Message -match 'TooManyRequests|Too many requests')
}

function Test-AlwaysFreeShapeName {
    <#
    .SYNOPSIS
        True when the shape is Always Free eligible.

    .DESCRIPTION
        Only VM.Standard.A1.Flex (ARM) and VM.Standard.E2.1.Micro (AMD) are
        Always Free. Anything else bills once the trial credits run out, so the
        launch script requires an explicit override before using one.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$Shape
    )

    $alwaysFree = @('VM.Standard.A1.Flex', 'VM.Standard.E2.1.Micro')
    return ($alwaysFree -contains $Shape)
}

function Get-ImageArchitecture {
    <#
    .SYNOPSIS
        The image architecture needed for a shape.

    .DESCRIPTION
        A1 is ARM; every other shape used here is x86_64. Getting this wrong
        selects an image the shape cannot boot.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$Shape
    )

    if ($Shape -eq 'VM.Standard.A1.Flex') { return 'aarch64' }
    return 'x86_64'
}

function Get-TotalBlockStorageGB {
    <#
    .SYNOPSIS
        Sum boot-volume and block-volume sizes in GB.

    .DESCRIPTION
        Always Free gives 200 GB for boot AND block volumes combined. OCI reports
        sizes in MB, and terminated volumes must not count toward the budget.
        Anything without a usable size is ignored rather than treated as zero.
    #>
    [CmdletBinding()]
    param(
        [AllowNull()][object[]]$BootVolumes,
        [AllowNull()][object[]]$Volumes
    )

    $totalMb = 0
    foreach ($collection in @($BootVolumes, $Volumes)) {
        if (-not $collection) { continue }
        foreach ($vol in $collection) {
            if ($vol.PSObject.Properties['lifecycle-state'] -and $vol.'lifecycle-state' -eq 'TERMINATED') {
                continue
            }
            $mbs = if ($vol.PSObject.Properties['size-in-mbs']) { $vol.'size-in-mbs' } else { 0 }
            if ($mbs -and $mbs -gt 0) { $totalMb += $mbs }
        }
    }

    return [math]::Round($totalMb / 1024, 0)
}

function Get-FreeTierSummary {
    <#
    .SYNOPSIS
        The Always Free limits the deployment scripts must not exceed.
    #>
    return [pscustomobject]@{
        A1Ocpus        = 2
        A1MemoryGB     = 12
        BlockVolumeGB  = 200
        VcnCount       = 2
        ObjectStorageGB = 20
        OutboundTB     = 10
        HomeRegionOnly = $true
    }
}

function Update-SshIngressSource {
    <#
    .SYNOPSIS
        Return security-list ingress rules with the SSH port rule pointed at a new source.

    .DESCRIPTION
        `security-list update --ingress-security-rules` REPLACES the whole list, so
        existing rules are preserved and only the TCP rule for $Port has its source
        rewritten. If no such rule exists it is appended; duplicates for the same
        port collapse to one.

        OCI CLI JSON output uses kebab-case keys (`tcp-options`,
        `destination-port-range`) while our create payloads are camelCase, so both
        shapes are read. Getting this wrong silently appends a second rule instead
        of rewriting the existing one.
    #>
    [CmdletBinding()]
    param(
        [AllowNull()][object[]]$Existing,
        [Parameter(Mandatory)][string]$Source,
        [int]$Port = 22
    )

    $rules = @()
    if ($Existing) { $rules += $Existing }

    $kept = @()
    $ssh = @()

    foreach ($rule in $rules) {
        $proto = Get-OciProperty -Object $rule -Name 'protocol'

        $tcp = Get-OciProperty -Object $rule -Name 'tcp-options'
        if (-not $tcp) { $tcp = Get-OciProperty -Object $rule -Name 'tcpOptions' }

        $range = $null
        if ($tcp) {
            $range = Get-OciProperty -Object $tcp -Name 'destination-port-range'
            if (-not $range) {
                $range = Get-OciProperty -Object $tcp -Name 'destinationPortRange'
            }
        }

        $min = if ($range) { Get-OciProperty -Object $range -Name 'min' } else { $null }
        $max = if ($range) { Get-OciProperty -Object $range -Name 'max' } else { $null }

        if ($proto -eq '6' -and $min -eq $Port -and $max -eq $Port) {
            $ssh += $rule
        }
        else {
            $kept += $rule
        }
    }

    if ($ssh.Count -eq 0) {
        $kept += [pscustomobject]@{
            source      = $Source
            protocol    = '6'
            isStateless = $false
            tcpOptions  = @{ destinationPortRange = @{ min = $Port; max = $Port } }
        }
    }
    else {
        $first = $ssh[0]
        if ($first -is [System.Collections.IDictionary]) {
            $first['source'] = $Source
        }
        elseif ($first.PSObject.Properties['source']) {
            $first.source = $Source
        }
        else {
            $first | Add-Member -NotePropertyName source -NotePropertyValue $Source
        }
        $kept += $first
    }

    return , $kept
}

Export-ModuleMember -Function Resolve-ResourceId, Test-AlreadyExistsMessage,
    New-IngressRuleSet, New-EgressRuleSet, Merge-RouteRules,
    Assert-AlwaysFreeShape, Assert-BlockVolumeBudget,
    Test-OutOfHostCapacityMessage, Test-TooManyRequestsMessage,
    Test-AlwaysFreeShapeName, Get-ImageArchitecture,
    Get-TotalBlockStorageGB, Get-FreeTierSummary,
    Update-SshIngressSource
