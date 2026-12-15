# PowerShell gotchas

## A `.ps1` with a multi-byte character fails to parse

**Symptom:** `The string is missing the terminator: "` — reported many lines away
from the real problem.

PowerShell 5.1 reads a UTF-8 file **without a BOM** as the ANSI code page. An
em-dash (`—`, U+2014) becomes `â€"`, and `0x94` is a literal `"` which closes the
enclosing string early.

**Fix:** keep `.ps1` files **ASCII-only**. Check with:

```powershell
Get-ChildItem *.ps1 | ForEach-Object {
  $n = ([regex]::Matches([IO.File]::ReadAllText($_.FullName), '[^\x00-\x7F]')).Count
  "$($_.Name): $n non-ASCII"
}
```

An ASCII-only file, or one saved with a BOM, is safe.

## A native command's stderr kills the script

**Symptom:** the script aborts with `NativeCommandError` over a harmless warning
(e.g. the OCI CLI's `OCI_API_KEY` label warning).

`$ErrorActionPreference = 'Stop'` promotes native stderr to a terminating error.

**Fix:** `Invoke-Oci` in `cloud/scripts/oci-auth.ps1` scopes the preference to
`Continue` around the call and judges success by `$LASTEXITCODE` only. Never call
`& oci` directly in a script.

## `2>&1` corrupts JSON output

**Symptom:** `ConvertFrom-Json : Invalid JSON primitive`.

Merging stderr into the success stream mixes CLI warnings into a `--output json`
payload.

**Fix:** `Invoke-Oci` redirects stderr to a temp file and surfaces it only on a
non-zero exit.

## Inline JSON arguments lose their quotes

**Symptom:** `Parameter 'security_list_ids' must be in JSON format` even though
the argument is valid JSON.

PowerShell strips inner double quotes when handing an argument to a native exe, so
`--security-list-ids '["ocid1..."]'` arrives as `[ocid1...]`.

**Fix:** write the payload to a temp file and pass `file://<path>`. Done for
`--security-list-ids`, `--route-rules`, `--ingress-security-rules`,
`--egress-security-rules`.

## `--query` with a hyphenated key fails on Windows

**Symptom:** `Bad jmespath expression: Unknown token '-'`.

Escaping differs between bash and PowerShell, and a hyphenated field like
`lifecycle-state` needs `."..."` with a backtick-escaped quote inside a
double-quoted string.

**Fix:** avoid JMESPath for hyphenated fields. Request `--output json` and filter
in PowerShell with `ConvertFrom-Json`.

## Piping text to ssh corrupts line endings

**Symptom:** a shell script runs, then fails on its last line with
`bash: line 43: $'\r': command not found`.

The `.sh` file is LF-clean on disk. Windows PowerShell converts the string to
CRLF **while writing it to a native process's stdin**, so bash receives `\r` in
every line.

**Fix:** do not pipe scripts into `ssh ... 'bash -s'`. Copy the file and run it:

```powershell
scp -i $key .\script.sh "ubuntu@$ip:/tmp/script.sh"
ssh -i $key "ubuntu@$ip" "bash /tmp/script.sh"
```

`scp` transfers bytes unchanged. This also gives you a script on the box that can
be re-run.

## Shell scripts must be LF, and `.ps1` must be ASCII

Two opposite encoding rules in one repo:

- `*.sh` — **LF** line endings. CRLF breaks bash as above.
- `*.ps1` — **ASCII-only** content. Multi-byte characters break the parser (see
  the first section).

Editing either on Windows is how these get broken.

## `cmd` is the Windows shell, not Command Code

`cmd skills list` opens `cmd.exe`. Use **`cmdc`** for Command Code CLI commands.

## `Set-StrictMode` makes optional properties throw

**Symptom:** `PropertyNotFoundException: The property 'display-name' cannot be
found on this object.`

Under strict mode, reading a property that does not exist throws. OCI objects
have different shapes, so a naive `$_.'display-name'` crashes on any object
without it.

**Fix:** check first:

```powershell
if ($_.PSObject.Properties['display-name']) { $_.'display-name' }
```

See `Resolve-ResourceId` in `OciCommon.psm1`. The unit tests caught this one.

## A parse error aborts the whole block before anything runs

**Symptom:** you are sure you ran `scp`, but the remote file has not changed
(older size, older timestamp).

PowerShell parses the **entire** statement/pipeline before executing any of it.
A quoting error in a later part — typically nested double quotes inside a
`python -c "..."` passed to `ssh` — rejects the whole block, so the earlier
`scp`/`ssh` calls never executed. It looks like a silently failed upload.

**Fix:** one side-effecting step per invocation, and avoid nested quotes by
writing the remote command to a file and running `bash /tmp/x.sh`. Confirm an
upload actually landed (`ls -l` + check the new size) before relying on it.

## "The command line is too long"

**Symptom:** `The command line is too long.`

Windows caps a command line near 8191 characters. A multi-line here-string piped
through `ssh` blows past it.

**Fix:** write the script to a file (the scratchpad is fine), `scp` it, then
`ssh ... "bash /path/script.sh"`. This is the same conclusion as the CRLF
section — copy files, do not pipe them.

