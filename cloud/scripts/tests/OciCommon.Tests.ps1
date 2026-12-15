# Unit tests for OciCommon.psm1
#
# Run from this directory:
#     Invoke-Pester -Path .\OciCommon.Tests.ps1 -Output Detailed
#
# Or run everything (including any future test files):
#     .\run-tests.ps1
#
# These tests touch no network and no OCI account. They cover the pure logic the
# numbered scripts depend on, so a refactor that breaks naming, rule building,
# route merging or the cost guards fails here before it can touch real resources.

BeforeAll {
    # Module lives one level up, alongside the numbered deployment scripts.
    Import-Module (Join-Path $PSScriptRoot '..\OciCommon.psm1') -Force
}

Describe 'Resolve-ResourceId' {

    It 'matches a network resource by display-name' {
        $items = @(
            [pscustomobject]@{ id = 'ocid1.vcn..aaa'; 'display-name' = 'paperless-vcn' }
            [pscustomobject]@{ id = 'ocid1.vcn..bbb'; 'display-name' = 'other-vcn' }
        )
        Resolve-ResourceId -Items $items -Name 'paperless-vcn' | Should -Be 'ocid1.vcn..aaa'
    }

    It 'matches a compartment by name (compartments expose name, not display-name)' {
        $items = @(
            [pscustomobject]@{ id = 'ocid1.compartment..ccc'; name = 'paperless' }
        )
        Resolve-ResourceId -Items $items -Name 'paperless' | Should -Be 'ocid1.compartment..ccc'
    }

    It 'returns null when nothing matches' {
        $items = @([pscustomobject]@{ id = 'x'; 'display-name' = 'nope' })
        Resolve-ResourceId -Items $items -Name 'paperless-vcn' | Should -BeNullOrEmpty
    }

    It 'returns null for empty or null input' {
        Resolve-ResourceId -Items @() -Name 'anything' | Should -BeNullOrEmpty
        Resolve-ResourceId -Items $null -Name 'anything' | Should -BeNullOrEmpty
    }
}

Describe 'Test-AlreadyExistsMessage' {

    It 'recognises the OCI 409 code' {
        Test-AlreadyExistsMessage -Message 'CompartmentAlreadyExists' | Should -BeTrue
    }

    It 'recognises the human-readable wording' {
        Test-AlreadyExistsMessage -Message "Compartment 'paperless' already exists" | Should -BeTrue
    }

    It 'recognises a Conflict response' {
        Test-AlreadyExistsMessage -Message 'ServiceError: Conflict' | Should -BeTrue
    }

    It 'does not treat a real failure as already-existing' {
        Test-AlreadyExistsMessage -Message 'NotAuthenticated' | Should -BeFalse
        Test-AlreadyExistsMessage -Message 'Out of host capacity.' | Should -BeFalse
    }

    It 'handles an empty message' {
        Test-AlreadyExistsMessage -Message '' | Should -BeFalse
    }
}

Describe 'New-IngressRuleSet' {

    It 'creates one TCP rule per port' {
        $rules = @(New-IngressRuleSet -Ports @(22, 80, 443))
        $rules.Count | Should -Be 3
        $rules[0].tcpOptions.destinationPortRange.min | Should -Be 22
        $rules[0].tcpOptions.destinationPortRange.max | Should -Be 22
        $rules[1].tcpOptions.destinationPortRange.min | Should -Be 80
        $rules[2].tcpOptions.destinationPortRange.min | Should -Be 443
    }

    It 'uses protocol 6 (TCP) and is not stateless' {
        $rule = @(New-IngressRuleSet -Ports @(443))[0]
        $rule.protocol | Should -Be '6'
        $rule.isStateless | Should -BeFalse
    }

    It 'defaults the source to the world' {
        $rule = @(New-IngressRuleSet -Ports @(22))[0]
        $rule.source | Should -Be '0.0.0.0/0'
    }

    It 'honours a custom source CIDR' {
        $rule = @(New-IngressRuleSet -Ports @(22) -Source '10.0.0.0/8')[0]
        $rule.source | Should -Be '10.0.0.0/8'
    }
}

Describe 'New-EgressRuleSet' {

    It 'allows all protocols outbound' {
        $rule = New-EgressRuleSet
        $rule.protocol | Should -Be 'all'
        $rule.destination | Should -Be '0.0.0.0/0'
        $rule.isStateless | Should -BeFalse
    }
}

Describe 'Merge-RouteRules' {

    It 'adds the default route when none exists' {
        $rules = Merge-RouteRules -Existing @() -GatewayId 'ocid1.igw..1'
        @($rules).Count | Should -Be 1
        $rules[0].cidrBlock | Should -Be '0.0.0.0/0'
        $rules[0].networkEntityId | Should -Be 'ocid1.igw..1'
    }

    It 'preserves existing rules instead of replacing them' {
        $existing = @(
            [pscustomobject]@{ destination = '192.168.0.0/16'; 'network-entity-id' = 'ocid1.drg..1' }
        )
        $rules = Merge-RouteRules -Existing $existing -GatewayId 'ocid1.igw..1'
        @($rules).Count | Should -Be 2
    }

    It 'does not duplicate an already-correct default route' {
        $existing = @(
            [pscustomobject]@{ destination = '0.0.0.0/0'; 'network-entity-id' = 'ocid1.igw..1' }
        )
        $rules = Merge-RouteRules -Existing $existing -GatewayId 'ocid1.igw..1'
        @($rules).Count | Should -Be 1
    }

    It 'adds a gateway rule even when other rules exist' {
        $existing = @(
            [pscustomobject]@{ destination = '10.0.0.0/8'; 'network-entity-id' = 'ocid1.drg..9' }
        )
        $rules = Merge-RouteRules -Existing $existing -GatewayId 'ocid1.igw..2'
        @($rules).Count | Should -Be 2
        ($rules | Where-Object { $_.cidrBlock -eq '0.0.0.0/0' }) | Should -Not -BeNullOrEmpty
    }
}

Describe 'Assert-AlwaysFreeShape (cost guard)' {

    It 'accepts the Always Free 2 OCPU / 12 GB' {
        Assert-AlwaysFreeShape -Ocpus 2 -MemoryGB 12 | Should -BeTrue
    }

    It 'accepts a smaller instance' {
        Assert-AlwaysFreeShape -Ocpus 1 -MemoryGB 6 | Should -BeTrue
    }

    It 'rejects more than 2 OCPUs' {
        { Assert-AlwaysFreeShape -Ocpus 4 -MemoryGB 12 } |
            Should -Throw -ExpectedMessage '*exceeds the Always Free limit of 2*'
    }

    It 'rejects more than 12 GB' {
        { Assert-AlwaysFreeShape -Ocpus 2 -MemoryGB 24 } |
            Should -Throw -ExpectedMessage '*exceeds the Always Free limit of 12*'
    }

    It 'rejects the old trial figure of 24 GB' {
        { Assert-AlwaysFreeShape -Ocpus 4 -MemoryGB 24 } | Should -Throw
    }

    It 'rejects zero or negative values' {
        { Assert-AlwaysFreeShape -Ocpus 0 -MemoryGB 6 } | Should -Throw
        { Assert-AlwaysFreeShape -Ocpus 1 -MemoryGB 0 } | Should -Throw
    }
}

Describe 'Assert-BlockVolumeBudget (cost guard)' {

    It 'accepts storage within 200 GB' {
        Assert-BlockVolumeBudget -ExistingGB 50 -NewGB 100 | Should -BeTrue
    }

    It 'accepts exactly 200 GB' {
        Assert-BlockVolumeBudget -ExistingGB 50 -NewGB 150 | Should -BeTrue
    }

    It 'rejects going over 200 GB' {
        { Assert-BlockVolumeBudget -ExistingGB 50 -NewGB 151 } |
            Should -Throw -ExpectedMessage '*exceeds the Always Free limit of 200 GB*'
    }

    It 'rejects negative sizes' {
        { Assert-BlockVolumeBudget -ExistingGB -1 -NewGB 10 } | Should -Throw
    }
}

Describe 'Get-FreeTierSummary' {

    It 'reports the Always Free limits' {
        $s = Get-FreeTierSummary
        $s.A1Ocpus | Should -Be 2
        $s.A1MemoryGB | Should -Be 12
        $s.BlockVolumeGB | Should -Be 200
        $s.VcnCount | Should -Be 2
    }
}

Describe 'Test-OutOfHostCapacityMessage' {

    It 'recognises the exact OCI wording' {
        Test-OutOfHostCapacityMessage -Message 'Out of host capacity.' | Should -BeTrue
    }

    It 'recognises the CamelCase code' {
        Test-OutOfHostCapacityMessage -Message 'OutOfHostCapacity' | Should -BeTrue
    }

    It 'does not treat other failures as capacity' {
        Test-OutOfHostCapacityMessage -Message 'NotAuthenticated' | Should -BeFalse
        Test-OutOfHostCapacityMessage -Message 'LimitExceeded' | Should -BeFalse
        Test-OutOfHostCapacityMessage -Message '' | Should -BeFalse
    }
}

Describe 'Test-TooManyRequestsMessage' {

    It 'recognises the OCI 429 code' {
        Test-TooManyRequestsMessage -Message 'TooManyRequests' | Should -BeTrue
    }

    It 'recognises the message text' {
        Test-TooManyRequestsMessage -Message 'Too many requests for the tenant' | Should -BeTrue
    }

    It 'does not confuse capacity with rate limiting' {
        Test-TooManyRequestsMessage -Message 'Out of host capacity.' | Should -BeFalse
        Test-TooManyRequestsMessage -Message 'NotAuthenticated' | Should -BeFalse
        Test-TooManyRequestsMessage -Message '' | Should -BeFalse
    }

    It 'and capacity detection does not confuse rate limiting with capacity' {
        Test-OutOfHostCapacityMessage -Message 'Too many requests for the tenant' | Should -BeFalse
    }
}

Describe 'Test-AlwaysFreeShapeName (cost guard)' {

    It 'accepts the ARM A1 shape' {
        Test-AlwaysFreeShapeName -Shape 'VM.Standard.A1.Flex' | Should -BeTrue
    }

    It 'accepts the AMD micro shape' {
        Test-AlwaysFreeShapeName -Shape 'VM.Standard.E2.1.Micro' | Should -BeTrue
    }

    It 'rejects a paid shape' {
        Test-AlwaysFreeShapeName -Shape 'VM.Standard.E5.Flex' | Should -BeFalse
        Test-AlwaysFreeShapeName -Shape 'VM.Standard3.Flex' | Should -BeFalse
    }
}

Describe 'Get-ImageArchitecture' {

    It 'returns aarch64 for A1' {
        Get-ImageArchitecture -Shape 'VM.Standard.A1.Flex' | Should -Be 'aarch64'
    }

    It 'returns x86_64 for AMD and Intel shapes' {
        Get-ImageArchitecture -Shape 'VM.Standard.E5.Flex' | Should -Be 'x86_64'
        Get-ImageArchitecture -Shape 'VM.Standard.E2.1.Micro' | Should -Be 'x86_64'
    }
}

Describe 'Get-TotalBlockStorageGB' {

    It 'sums boot and block volumes' {
        $boots = @([pscustomobject]@{ 'size-in-mbs' = 51200 })
        $vols = @([pscustomobject]@{ 'size-in-mbs' = 102400 })
        Get-TotalBlockStorageGB -BootVolumes $boots -Volumes $vols | Should -Be 150
    }

    It 'ignores terminated volumes' {
        $boots = @([pscustomobject]@{ 'size-in-mbs' = 51200; 'lifecycle-state' = 'AVAILABLE' })
        $vols = @([pscustomobject]@{ 'size-in-mbs' = 102400; 'lifecycle-state' = 'TERMINATED' })
        Get-TotalBlockStorageGB -BootVolumes $boots -Volumes $vols | Should -Be 50
    }

    It 'returns 0 for empty or null input' {
        Get-TotalBlockStorageGB -BootVolumes @() -Volumes @() | Should -Be 0
        Get-TotalBlockStorageGB -BootVolumes $null -Volumes $null | Should -Be 0
    }

    It 'handles objects with no size property' {
        Get-TotalBlockStorageGB -BootVolumes @([pscustomobject]@{ id = 'x' }) -Volumes $null | Should -Be 0
    }

    It 'leaves room for a 50 GB boot volume on a fresh tenancy' {
        $existing = Get-TotalBlockStorageGB -BootVolumes @() -Volumes @()
        { Assert-BlockVolumeBudget -ExistingGB $existing -NewGB 50 } | Should -Not -Throw
    }
}

Describe 'Update-SshIngressSource' {

    BeforeAll {
        function New-TestRules {
            return @(
                [pscustomobject]@{
                    source      = '0.0.0.0/0'
                    protocol    = '6'
                    isStateless = $false
                    tcpOptions  = @{ destinationPortRange = @{ min = 22; max = 22 } }
                },
                [pscustomobject]@{
                    source      = '0.0.0.0/0'
                    protocol    = '6'
                    isStateless = $false
                    tcpOptions  = @{ destinationPortRange = @{ min = 443; max = 443 } }
                }
            )
        }
    }

    It 'rewrites only the SSH rule source' {
        $rules = Update-SshIngressSource -Existing (New-TestRules) -Source '203.0.113.7/32'
        $ssh = $rules | Where-Object { $_.tcpOptions.destinationPortRange.min -eq 22 }
        $https = $rules | Where-Object { $_.tcpOptions.destinationPortRange.min -eq 443 }
        $ssh.source | Should -Be '203.0.113.7/32'
        $https.source | Should -Be '0.0.0.0/0'
    }

    It 'preserves the number of rules' {
        (Update-SshIngressSource -Existing (New-TestRules) -Source 'x/32').Count | Should -Be 2
    }

    It 'appends an SSH rule when none exists' {
        $existing = @(
            [pscustomobject]@{
                source      = '0.0.0.0/0'
                protocol    = '6'
                isStateless = $false
                tcpOptions  = @{ destinationPortRange = @{ min = 443; max = 443 } }
            }
        )
        $rules = Update-SshIngressSource -Existing $existing -Source '203.0.113.7/32'
        $rules.Count | Should -Be 2
        ($rules | Where-Object { $_.tcpOptions.destinationPortRange.min -eq 22 }).source | Should -Be '203.0.113.7/32'
    }

    It 'handles null existing' {
        $rules = Update-SshIngressSource -Existing $null -Source '1.2.3.4/32'
        $rules.Count | Should -Be 1
        $rules[0].source | Should -Be '1.2.3.4/32'
    }

    It 'leaves non-TCP rules alone' {
        $existing = @(
            [pscustomobject]@{ source = '0.0.0.0/0'; protocol = '17'; isStateless = $false },
            [pscustomobject]@{
                source      = '0.0.0.0/0'
                protocol    = '6'
                isStateless = $false
                tcpOptions  = @{ destinationPortRange = @{ min = 22; max = 22 } }
            }
        )
        $rules = Update-SshIngressSource -Existing $existing -Source '9.9.9.9/32'
        $rules.Count | Should -Be 2
        $rules[0].source | Should -Be '0.0.0.0/0'
    }

    It 'reads the kebab-case shape returned by the OCI CLI' {
        $existing = @(
            [pscustomobject]@{
                source        = '0.0.0.0/0'
                protocol      = '6'
                'is-stateless' = $false
                'tcp-options' = @{ 'destination-port-range' = @{ min = 22; max = 22 } }
            },
            [pscustomobject]@{
                source        = '0.0.0.0/0'
                protocol      = '6'
                'is-stateless' = $false
                'tcp-options' = @{ 'destination-port-range' = @{ min = 443; max = 443 } }
            }
        )
        $rules = Update-SshIngressSource -Existing $existing -Source '203.0.113.7/32'
        $rules.Count | Should -Be 2
        @($rules | Where-Object { $_.source -eq '203.0.113.7/32' }).Count | Should -Be 1
    }

    It 'collapses duplicate rules for the same port' {
        $existing = @(
            [pscustomobject]@{ source = '0.0.0.0/0'; protocol = '6'; isStateless = $false; tcpOptions = @{ destinationPortRange = @{ min = 22; max = 22 } } },
            [pscustomobject]@{ source = '1.1.1.1/32'; protocol = '6'; isStateless = $false; tcpOptions = @{ destinationPortRange = @{ min = 22; max = 22 } } },
            [pscustomobject]@{ source = '0.0.0.0/0'; protocol = '6'; isStateless = $false; tcpOptions = @{ destinationPortRange = @{ min = 443; max = 443 } } }
        )
        $rules = Update-SshIngressSource -Existing $existing -Source '2.2.2.2/32'
        $rules.Count | Should -Be 2
        @($rules | Where-Object { $_.source -eq '2.2.2.2/32' }).Count | Should -Be 1
    }
}
