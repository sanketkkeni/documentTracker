# Gotchas

Problems that cost more than a few minutes to diagnose. Read the relevant file
before debugging something that "should just work".

Split into one file per domain on purpose: load only the part you need instead of
the whole history.

> A gotcha is a **problem that bit us**, with a symptom and a fix. Reference data
> (limits, ports, service descriptions) belongs in `docs/`, not here.

| File | Covers |
|---|---|
| [powershell.md](./powershell.md) | PowerShell 5.1 quirks: encoding, stderr, quoting |
| [oci-iam.md](./oci-iam.md) | Compartments, identity domains, eventual consistency, admin scope |
| [oci-networking.md](./oci-networking.md) | Route tables, security lists, JSON payloads for the CLI |
| [oci-compute.md](./oci-compute.md) | Launch retries, capacity, images, public IPs |
| [cloud-stack.md](./cloud-stack.md) | The containers on the VM: allowed hosts, startup noise, keypool; wake-helper admin token + Stop redirect |
| [paperless-auth.md](./paperless-auth.md) | Login failures, lockout app, Django admin URL traps, allauth rate limits |
| [postgres.md](./postgres.md) | `POSTGRES_PASSWORD` only applies on first init; rotating it |
| [oci-credentials.md](./oci-credentials.md) | `pass_phrase`, DPAPI, API-key trailer, rotation |
| [cost.md](./cost.md) | Traps around the Always Free allowance |
| [testing-pester.md](./testing-pester.md) | Pester version, module imports, what is testable |

Related reference docs outside this folder:

- [docs/always-free.md](../docs/always-free.md) — the Always Free limits themselves
- [docs/oci-key-rotation.md](../docs/oci-key-rotation.md) — full rotation procedure

## Adding a gotcha

- **Existing domain?** Append a `###` section to that file.
- **New domain?** Add a file with a kebab-case name, then add one row to the table
  above. Keep it under ~120 lines; split further if it grows past that.
- One problem per section. Lead with the symptom people will search for, then the
  cause, then the fix.

## Standing checks

Run before committing script changes:

```powershell
# 1. ASCII-only + parses
Get-ChildItem cloud\scripts\*.ps1 | ForEach-Object {
  $errs = $null; $tokens = $null
  [System.Management.Automation.Language.Parser]::ParseFile($_.FullName, [ref]$tokens, [ref]$errs) | Out-Null
  "{0}: errors={1}" -f $_.Name, $errs.Count
}

# 2. Unit tests
cd cloud\scripts\tests; .\run-tests.ps1
```
