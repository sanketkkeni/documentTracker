# Pester / test gotchas

## Pester 5 or later is required

**Symptom:** `New-PesterConfiguration` is not recognised, or `Should -Be` behaves
oddly.

Windows ships Pester **3.4**, which lacks the modern configuration object and
assertions. Install 5+:

```powershell
Install-PackageProvider -Name NuGet -MinimumVersion 2.8.5.201 -Force -Scope CurrentUser
Install-Module Pester -Scope CurrentUser -Force -SkipPublisherCheck
```

## `Install-Module` prompts, which throws in a non-interactive shell

**Symptom:** `Windows PowerShell is in NonInteractive mode. Read and Prompt
functionality is not available.`

`Install-Module` asks about the NuGet provider and repository trust. In an
automated shell that prompt is fatal.

**Fix:** install the NuGet provider and trust PSGallery **first**, then install:

```powershell
Install-PackageProvider -Name NuGet -MinimumVersion 2.8.5.201 -Force -Scope CurrentUser
Set-PSRepository -Name PSGallery -InstallationPolicy Trusted
Install-Module Pester -Scope CurrentUser -Force -SkipPublisherCheck
```

## Functions inside a script cannot be tested

Functions defined inline in `1-create-network.ps1` are not importable, so Pester
cannot reach them.

**Fix:** reusable logic lives in `cloud/scripts/OciCommon.psm1` and the scripts
`Import-Module` it. Put new shared logic there, not inline.

## `Import-Module` needs a path relative to the test file

Tests live in `cloud/scripts/tests/`, so the module is one level up:

```powershell
Import-Module (Join-Path $PSScriptRoot '..\OciCommon.psm1') -Force
```

`OciCommon.psm1` on its own resolves relative to the *test* directory and fails.

## Run the tests

```powershell
cd cloud\scripts\tests
.\run-tests.ps1            # summary
.\run-tests.ps1 -Detailed  # per-test
```

Exit code is non-zero on failure, so it works in CI.

## Python services use pytest

This file covers the PowerShell **cloud deployment** scripts. The Python services
(`semantic-search`, `keypool`, `scripts`) use **pytest** with `uv run pytest`
inside their own service directories. Do not mix the two.
