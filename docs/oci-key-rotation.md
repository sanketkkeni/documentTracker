# Rotating the OCI API key

Two different things are called "rotating a key". They solve different problems and
are not interchangeable.

| | What it changes | Fingerprint | Use when |
|---|---|---|---|
| **Passphrase rotation** | The password protecting the existing private key | unchanged | The passphrase leaked, the key did not |
| **API key rotation** | The key pair itself | **changes** | The key file may have leaked, or you want to retire a full-admin credential |

Passphrase rotation is the cheaper, safer operation. Prefer it unless the private
key itself is suspect.

---

## Part A — Passphrase rotation (same key)

Re-encrypts `oci_api_key.pem` with a new passphrase. The key material is untouched,
so the fingerprint stays the same and nothing changes in the OCI Console.

```powershell
cd cloud\scripts
.\rotate-oci-key-passphrase.ps1
```

The script:

1. Reads the current passphrase from the DPAPI store (`Initialize-OciAuth`).
2. Prompts (masked) for the new one.
3. Decrypts and re-encrypts the PEM in a temp file.
4. **Verifies the new passphrase against live OCI** before touching the real key.
5. Replaces the key and updates `~/.oci/passphrase.dpapi`.

Dry run:

```powershell
.\rotate-oci-key-passphrase.ps1 -WhatIf
```

Verify afterwards:

```powershell
. .\oci-auth.ps1
Initialize-OciAuth
oci iam region list
```

---

## Part B — API key rotation (new key pair)

Generates a brand-new key pair and retires the old one. **The fingerprint changes**,
so the config file must be updated.

OCI allows **up to 3 API keys per user**, which is what makes this safe: add the new
key first, verify it, then delete the old one. There is no downtime and the old key
keeps working until you remove it.

### 1. Record the current key

```powershell
oci iam user api-key list --user-id <your-user-ocid> --output table
```

Note the current fingerprint so you can identify it later for deletion.

Your user OCID is in `~/.oci/config` on the `user=` line.

### 2. Generate the new key pair

```powershell
oci setup keys --key-name oci_api_key_$(Get-Date -Format yyyyMMdd) --output-dir $HOME\.oci
```

This writes two files into `~/.oci`:

- `oci_api_key_<date>.pem` — the private key (keep secret)
- `oci_api_key_<date>_public.pem` — the public key (register this)

It prompts for a passphrase. Use a long one; it will be stored DPAPI-encrypted in
step 4. If you prefer to generate the pair another way, any RSA-2048+ PEM pair works.

> The OCI CLI warns on every call unless the private key ends with a line containing
> `OCI_API_KEY`. `oci setup keys` adds it automatically; a hand-generated key may not.

### 3. Register the public key in the Console

Console → profile menu → **My profile** → **API Keys** → **Add API key** →
**Paste a public key** → paste the entire contents of
`oci_api_key_<date>_public.pem`, including the `-----BEGIN PUBLIC KEY-----` and
`-----END PUBLIC KEY-----` lines.

The Console displays the new **fingerprint**. Copy it.

> **Identity domains:** this tenancy uses identity domains. Registering keys from
> the *user profile* page works as described. If the CLI reports that a user cannot
> be found, manage keys under **Identity & Security → Domains → Default → Users →
> <user> → API keys** instead of the `oci iam user api-key` commands.

### 4. Update `~/.oci/config`

Change two lines — `key_file` and `fingerprint`:

```ini
[DEFAULT]
user=ocid1.user.oc1..aaaaaaaa...
fingerprint=<NEW FINGERPRINT>
key_file=C:\Users\<user>\.oci\oci_api_key_<date>.pem
tenancy=ocid1.tenancy.oc1..aaaaaaaa...
region=us-chicago-1
```

Do **not** add `pass_phrase` here — it is deprecated and belongs in the DPAPI store.
Do not add inline comments; OCI rejects them.

### 5. Update the DPAPI store

```powershell
cd cloud\scripts
. .\oci-auth.ps1
Set-OciPassphrase
```

Prompts masked for the new key's passphrase and stores it encrypted.

### 6. Verify before deleting anything

```powershell
Initialize-OciAuth
oci iam region-subscription list --output table
```

Expect `READY` for your home region. If this fails, stop — the old key is still
valid, so you can back out by restoring the old `key_file`/`fingerprint`.

### 7. Delete the old key

Only after step 6 passes. Console → My profile → API Keys → the **old** fingerprint
→ **Delete**.

Or, if the CLI path works in your tenancy:

```powershell
oci iam user api-key delete --user-id <your-user-ocid> --fingerprint <old-fingerprint> --force
```

### 8. Confirm one key remains

```powershell
oci iam user api-key list --user-id <your-user-ocid> --output table
```

Exactly one row should remain — the new fingerprint.

### 9. Tidy up

Delete any stale private key files left in `~/.oci`:

```powershell
Get-ChildItem $HOME\.oci\*.pem | Select-Object Name, LastWriteTime
```

Remove the retired key's `.pem` once you are certain step 6 passed.

---

## Rollback

If verification fails at any point **before** deleting the old key, nothing is lost:

1. Restore `key_file` and `fingerprint` in `~/.oci/config` to the old values.
2. Run `Set-OciPassphrase` with the old key's passphrase.
3. Delete the newly registered key in the Console.

After the old key has been deleted there is no rollback — that is why deletion is
step 7, not step 3.

---

## Checklist

```
[ ] Current fingerprint recorded
[ ] New key pair generated
[ ] Public key registered in Console; new fingerprint copied
[ ] ~/.oci/config: key_file + fingerprint updated
[ ] DPAPI store updated (Set-OciPassphrase)
[ ] Verified: oci iam region-subscription list -> READY
[ ] Old key deleted in Console
[ ] api-key list shows exactly one key
[ ] Old .pem removed from ~/.oci
```

---

## Notes

- **Which key should you rotate?** The current key is full-tenancy admin
  (`manage all-resources IN TENANCY`). Rotating it replaces the credential but does
  **not** reduce its privileges — a new admin key is still admin. For least
  privilege, see the scoped-user approach in `plan/`; that is a separate task.
- **Rotation is not a substitute for account security.** The API key only matters
  if the Console login is safe. Keep MFA enabled.
- **Never commit** `.pem` files or `~/.oci/config`. `.gitignore` already excludes
  `cloud/**/*.pem` and `cloud/**/*.key`; the `~/.oci` directory is outside the repo
  and must stay there.
