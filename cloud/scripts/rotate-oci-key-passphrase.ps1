<#
.SYNOPSIS
    Re-encrypt the OCI API private key with a new passphrase.

.DESCRIPTION
    Rotating the PEM passphrase does NOT create a new key pair: the key material
    is unchanged, so the fingerprint stays the same and the key already uploaded
    in the OCI Console keeps working. Only the wrapper around the key changes.

    Flow:
      1. Decrypt the current PEM with the existing passphrase.
      2. Re-encrypt it (PBES2/AES-256) with the new passphrase.
      3. Verify the new PEM with a real OCI call.
      4. Only then replace the file and update the DPAPI store.

    Any failure before step 4 leaves the original key untouched.

.PARAMETER CurrentPassphrase
    Existing passphrase. Omit to use the DPAPI store, else prompted.

.PARAMETER NewPassphrase
    New passphrase. Omit to be prompted (recommended - stays out of history).

.EXAMPLE
    .\rotate-oci-key-passphrase.ps1

.EXAMPLE
    .\rotate-oci-key-passphrase.ps1 -WhatIf
#>
[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [string]$KeyPath = (Join-Path $env:USERPROFILE ".oci\oci_api_key.pem"),
    [string]$CurrentPassphrase,
    [string]$NewPassphrase,
    [switch]$SkipVerify
)

$ErrorActionPreference = "Stop"

$pyHelper = @'
import os, sys
from cryptography.hazmat.primitives import serialization

src, dst = sys.argv[1], sys.argv[2]
old_pw = os.environ.get("OCI_ROT_OLD") or None
new_pw = os.environ.get("OCI_ROT_NEW") or None

with open(src, "rb") as f:
    data = f.read()

try:
    key = serialization.load_pem_private_key(data, password=old_pw.encode() if old_pw else None)
except (ValueError, TypeError) as exc:
    print("DECRYPT_FAILED: %s" % exc, file=sys.stderr)
    sys.exit(2)

if not new_pw:
    print("REFUSING: blank passphrase would leave the key unprotected", file=sys.stderr)
    sys.exit(3)

out = key.private_bytes(
    serialization.Encoding.PEM,
    serialization.PrivateFormat.PKCS8,
    serialization.BestAvailableEncryption(new_pw.encode()),
)

# Oracle recommends marking the key with an OCI_API_KEY trailer line; without it
# every CLI invocation prints a warning to stderr.
if not out.rstrip().endswith(b"OCI_API_KEY"):
    out = out.rstrip() + b"\nOCI_API_KEY\n"

with open(dst, "wb") as f:
    f.write(out)
print("OK")
'@

function Find-CryptoPython {
    $candidates = @(
        (Join-Path $env:USERPROFILE "lib\oracle-cli\Scripts\python.exe"),
        (Join-Path $env:USERPROFILE "Oracle\bin\python.exe")
    )
    $pyCmd = Get-Command python -ErrorAction SilentlyContinue
    if ($pyCmd) { $candidates += $pyCmd.Source }

    foreach ($py in $candidates) {
        if ($py -and (Test-Path $py)) {
            & $py -c "import cryptography" 2>&1 | Out-Null
            if ($LASTEXITCODE -eq 0) { return $py }
        }
    }
    throw "No Python with the 'cryptography' package found (pip install cryptography)."
}

function Read-Secret {
    param([string]$Prompt)
    $secure = Read-Host -AsSecureString -Prompt $Prompt
    $bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
    try { return [Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr) }
    finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr) }
}

if (-not (Test-Path $KeyPath)) { throw "Key file not found: $KeyPath" }

Write-Host "Key    : $KeyPath"
Write-Host "Format : $((Get-Content $KeyPath -TotalCount 1).Trim())"

if (-not $CurrentPassphrase) {
    $authModule = Join-Path $PSScriptRoot "oci-auth.ps1"
    if (Test-Path $authModule) {
        . $authModule
        $CurrentPassphrase = Get-OciPassphrase
        if ($CurrentPassphrase) { Write-Host "Current: loaded from DPAPI store" }
    }
}
if (-not $CurrentPassphrase) { $CurrentPassphrase = Read-Secret "Current passphrase" }
if (-not $CurrentPassphrase) { throw "No current passphrase supplied." }

if (-not $NewPassphrase) {
    $NewPassphrase = Read-Secret "New passphrase"
    $confirm = Read-Secret "Confirm new passphrase"
    if ($NewPassphrase -ne $confirm) { throw "Passphrases do not match." }
}
if (-not $NewPassphrase) { throw "A blank passphrase is not accepted." }
if ($NewPassphrase -eq $CurrentPassphrase) { throw "New passphrase is identical to the current one." }

$python = Find-CryptoPython
Write-Verbose "Using $python"

$tmpScript = Join-Path $env:TEMP "oci_rot_$([guid]::NewGuid().ToString('N')).py"
$tmpPem = Join-Path $env:TEMP "oci_key_$([guid]::NewGuid().ToString('N')).pem"
Set-Content -Path $tmpScript -Value $pyHelper -Encoding UTF8

$oldEnv = $env:OCI_ROT_OLD
$newEnv = $env:OCI_ROT_NEW
try {
    if (-not $PSCmdlet.ShouldProcess($KeyPath, "Re-encrypt with new passphrase")) { return }

    $env:OCI_ROT_OLD = $CurrentPassphrase
    $env:OCI_ROT_NEW = $NewPassphrase

    $result = & $python $tmpScript $KeyPath $tmpPem 2>&1
    if ($LASTEXITCODE -ne 0) { throw "Re-encryption failed: $result" }
}
finally {
    $env:OCI_ROT_OLD = $oldEnv
    $env:OCI_ROT_NEW = $newEnv
    Remove-Item $tmpScript -Force -ErrorAction SilentlyContinue
}

if (-not (Test-Path $tmpPem)) { throw "Re-encryption produced no output." }
Write-Host "Re-encrypted OK" -ForegroundColor Green

if (-not $SkipVerify) {
    $oci = (Get-Command oci -ErrorAction SilentlyContinue).Source
    if (-not $oci) {
        $fallback = Join-Path $env:USERPROFILE "bin\oci.exe"
        if (Test-Path $fallback) { $oci = $fallback }
    }
    if ($oci) {
        Write-Host "Verifying against OCI..." -NoNewline
        $tmpConfig = Join-Path $env:TEMP "oci_verify_$([guid]::NewGuid().ToString('N'))"
        $realConfig = Join-Path $env:USERPROFILE ".oci\config"
        Get-Content $realConfig |
            Where-Object { $_ -notmatch '^\s*pass_phrase\s*=' -and $_.Trim() -ne '' } |
            ForEach-Object { $_ -replace '^key_file=.*', "key_file=$tmpPem" } |
            Set-Content $tmpConfig -Encoding ASCII

        $savePass = $env:OCI_CLI_PASSPHRASE
        try {
            $env:OCI_CLI_PASSPHRASE = $NewPassphrase
            # Native commands write warnings to stderr; with ErrorActionPreference
            # = 'Stop', PowerShell 5.1 turns that into a terminating error. Only
            # the exit code decides success here.
            $prevEap = $ErrorActionPreference
            $ErrorActionPreference = 'Continue'
            try {
                $verify = & $oci --config-file $tmpConfig iam region-subscription list --output json 2>&1
                $code = $LASTEXITCODE
            }
            finally {
                $ErrorActionPreference = $prevEap
            }
            if ($code -ne 0) {
                throw "New passphrase did not authenticate. Original key left unchanged.`n$verify"
            }
        }
        finally {
            $env:OCI_CLI_PASSPHRASE = $savePass
            Remove-Item $tmpConfig -Force -ErrorAction SilentlyContinue
        }
        Write-Host " OK" -ForegroundColor Green
    }
    else {
        Write-Warning "oci CLI not found; skipping verification."
    }
}

Copy-Item $KeyPath "$KeyPath.bak" -Force
Move-Item $tmpPem $KeyPath -Force

$authModule = Join-Path $PSScriptRoot "oci-auth.ps1"
if (Test-Path $authModule) {
    $store = Join-Path $env:USERPROFILE ".oci\passphrase.dpapi"
    ConvertFrom-SecureString -SecureString (ConvertTo-SecureString -String $NewPassphrase -AsPlainText -Force) |
        Set-Content -Path $store -NoNewline -Encoding ASCII
    & icacls.exe $store /inheritance:r /grant:r "$($env:USERNAME):(R,W)" | Out-Null
    Write-Host "DPAPI store updated" -ForegroundColor Green
}

Remove-Item "$KeyPath.bak" -Force -ErrorAction SilentlyContinue

Write-Host ""
Write-Host "Passphrase rotated. Fingerprint unchanged - no Console upload needed." -ForegroundColor Green
Write-Host "Test:  . .\oci-auth.ps1; Initialize-OciAuth; oci iam region list"
