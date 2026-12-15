# OCI credential gotchas

Full detail: [docs/oci-key-rotation.md](../docs/oci-key-rotation.md).

## `pass_phrase` in `~/.oci/config` is deprecated

Oracle's docs say explicitly:

> Avoid saving confidential information in the configuration file. For additional
> security, pass the passphrase to the SDK/CLI at run time.

A passphrase sitting in plaintext beside the encrypted key cancels the encryption.
The CLI honours **`OCI_CLI_PASSPHRASE`**, and environment variables take
precedence over the config file.

**Our setup:** the passphrase is DPAPI-encrypted at `~/.oci/passphrase.dpapi` and
injected per process by `Initialize-OciAuth`. `pass_phrase` is removed from the
config.

## A blank passphrase is NOT more secure

Tempting but wrong: an unencrypted private key is a working credential if the file
leaks. Keep the passphrase long; let DPAPI be the second layer. The two fail
independently.

## DPAPI blobs are not portable

`ConvertFrom-SecureString` without `-Key` binds the ciphertext to the current
Windows user **and** machine. Copying `passphrase.dpapi` to another box or user
will not decrypt.

**Fix:** re-run `Set-OciPassphrase` on each machine. Do not copy the blob.

## The CLI warns until the key has an `OCI_API_KEY` trailer

**Symptom:** every invocation prints a security warning to stderr.

Oracle recommends the private key file end with a line containing `OCI_API_KEY`.
`rotate-oci-key-passphrase.ps1` appends it.

## Installing the CLI does not update an open shell

The installer appends `%USERPROFILE%\bin` to the **user** PATH. An existing
terminal keeps the old PATH.

**Fix:** open a new terminal, or call `$env:USERPROFILE\bin\oci.exe` directly.

## The public key is not a secret

Publishing `oci_api_key_public.pem` is safe by design — it is the private half
that matters. Do not chase "leaked public key" scares.

## Rotation changes the passphrase, not the identity

Re-encrypting the PEM keeps the same key material, so the **fingerprint does not
change** and nothing needs re-uploading to the Console. Creating a *new key pair*
does change it. See [docs/oci-key-rotation.md](../docs/oci-key-rotation.md).
