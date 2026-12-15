# OCI CLI passphrase handling - keeps the API key passphrase encrypted at rest.
#
# Oracle deprecates `pass_phrase` in ~/.oci/config and says explicitly:
#   "Avoid saving confidential information in the configuration file.
#    For additional security, pass the passphrase to the SDK/CLI at run time."
#
# The CLI honors OCI_CLI_PASSPHRASE, and environment variables take precedence
# over the config file - so the passphrase can be injected for a single process
# and never written to disk in plaintext.
#
# Storage is DPAPI (ConvertFrom-SecureString without -Key), which encrypts with a
# key derived from the current Windows user. The blob is useless on another
# account or another machine.
#
# Threat model: this protects the passphrase at rest (file copies, backups,
# another user on the box). It does NOT stop code already running as you, which
# can decrypt the blob exactly like this script does.

$script:OciPassphrasePath = Join-Path $env:USERPROFILE ".oci\passphrase.dpapi"

# Storage note: DPAPI blobs are NOT portable. Re-run Set-OciPassphrase on any new
# machine or Windows user profile - the encrypted file cannot be copied across.

function Set-OciPassphrase {
    <#
    .SYNOPSIS
        Prompt for the OCI API key passphrase and store it DPAPI-encrypted.
    .DESCRIPTION
        Run this once. Prompts with a masked Read-Host so the passphrase never
        appears in shell history, transcripts or logs.
    #>
    [CmdletBinding()]
    param(
        [string]$Path = $script:OciPassphrasePath
    )

    $secure = Read-Host -AsSecureString -Prompt "OCI API key passphrase"
    if (-not $secure -or $secure.Length -eq 0) {
        Write-Error "No passphrase entered; nothing stored."
        return
    }

    $dir = Split-Path -Parent $Path
    if (-not (Test-Path $dir)) {
        New-Item -ItemType Directory -Path $dir -Force | Out-Null
    }

    # ConvertFrom-SecureString (no -Key) => DPAPI, current user + machine bound.
    ConvertFrom-SecureString -SecureString $secure |
        Set-Content -Path $Path -NoNewline -Encoding ASCII

    # Restrict to the current user; drop inherited ACEs.
    & icacls.exe $Path /inheritance:r /grant:r "$($env:USERNAME):(R,W)" | Out-Null

    Write-Host "Stored encrypted passphrase at $Path" -ForegroundColor Green
    Write-Host "Next: remove 'pass_phrase' from ~\.oci\config so it is not read." -ForegroundColor Yellow
}

function Get-OciPassphrase {
    <#
    .SYNOPSIS
        Decrypt the stored passphrase. Returns $null when none is stored.
    #>
    [CmdletBinding()]
    param(
        [string]$Path = $script:OciPassphrasePath
    )

    if (-not (Test-Path $Path)) { return $null }

    $encrypted = (Get-Content -Path $Path -Raw).Trim()
    if (-not $encrypted) { return $null }

    try {
        $secure = ConvertTo-SecureString -String $encrypted -ErrorAction Stop
    }
    catch {
        Write-Warning "Stored passphrase could not be decrypted (different user/machine?). Run Set-OciPassphrase again."
        return $null
    }

    $bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
    try {
        return [Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr)
    }
    finally {
        [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr)
    }
}

function Initialize-OciAuth {
    <#
    .SYNOPSIS
        Load the encrypted passphrase into OCI_CLI_PASSPHRASE for this process.
    .DESCRIPTION
        Dot-source this file, then call Initialize-OciAuth before running `oci`.
        Only affects the current process; nothing is persisted to the environment
        beyond it.
    #>
    [CmdletBinding()]
    param()

    $passphrase = Get-OciPassphrase
    if (-not $passphrase) {
        Write-Verbose "No stored passphrase; relying on the config file (if any)."
        return $false
    }

    $env:OCI_CLI_PASSPHRASE = $passphrase
    Write-Verbose "OciAuth: passphrase loaded from DPAPI store."
    return $true
}

function Remove-OciPassphrase {
    <#
    .SYNOPSIS
        Delete the stored encrypted passphrase.
    #>
    [CmdletBinding()]
    param(
        [string]$Path = $script:OciPassphrasePath
    )

    if (Test-Path $Path) {
        Remove-Item -Path $Path -Force
        Write-Host "Removed $Path" -ForegroundColor Green
    }
    else {
        Write-Host "Nothing stored at $Path" -ForegroundColor Yellow
    }
}

function Invoke-Oci {
    <#
    .SYNOPSIS
        Run the oci CLI and return its output, treating only the exit code as failure.
    .DESCRIPTION
        The OCI CLI writes informational warnings to stderr (e.g. the missing
        OCI_API_KEY label warning). With $ErrorActionPreference = 'Stop',
        PowerShell 5.1 promotes native stderr to a terminating error, which would
        abort a script over a harmless message. This wrapper scopes that away and
        surfaces stderr only when the command actually fails.
    .OUTPUTS
        The command's stdout as a string array. Stderr is never merged into it.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)]
        [string[]]$Arguments
    )

    $oci = (Get-Command oci -ErrorAction SilentlyContinue).Source
    if (-not $oci) {
        $fallback = Join-Path $env:USERPROFILE "bin\oci.exe"
        if (Test-Path $fallback) { $oci = $fallback }
        else { throw "The oci CLI was not found on PATH or at $fallback." }
    }

    # Capture streams separately. `2>&1` would mix the CLI's warnings into stdout
    # and corrupt any --output json payload, so stderr goes to its own file.
    #
    # WhatIf must not leak into this plumbing: the redirect below would report
    # "What if: Output to File" for a temp file that must really be written. The
    # script's own ShouldProcess guards decide what is skipped; this wrapper must
    # always do its job.
    $errFile = Join-Path $env:TEMP "oci_stderr_$([guid]::NewGuid().ToString('N')).txt"
    $prevEap = $ErrorActionPreference
    $prevWhatIf = $WhatIfPreference
    $ErrorActionPreference = 'Continue'
    $WhatIfPreference = $false
    try {
        $out = & $oci @Arguments 2>$errFile
        $code = $LASTEXITCODE
        $err = if (Test-Path $errFile) { (Get-Content -Path $errFile -Raw) } else { '' }
    }
    finally {
        # Delete before restoring the preference, so the cleanup really happens.
        Remove-Item $errFile -Force -ErrorAction SilentlyContinue
        $ErrorActionPreference = $prevEap
        $WhatIfPreference = $prevWhatIf
    }

    if ($code -ne 0) {
        $detail = (@($out) + @($err) | Where-Object { $_ }) -join "`n"
        throw "oci $($Arguments -join ' ') failed (exit $code):`n$detail"
    }
    return $out
}
