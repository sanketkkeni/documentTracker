# OCI compute gotchas

## The CLI silently retries 5xx, multiplying your own retry loop

**Symptom:** `oci compute instance launch` hangs for 60–90 s per attempt, so a
script with its own retry loop appears frozen.

The CLI retries certain 5xx responses internally. During an A1 capacity shortage
every attempt gets that treatment, so one call takes far longer than a round trip
and your backoff stacks on top of the CLI's.

**Fix:** pass **`--no-retry`** on the launch. One call = one attempt, and the
script's own loop (with availability-domain rotation) controls the pacing.
`2-create-instance.ps1` does this.

## Aggressive launch retries get the whole tenancy rate-limited (429)

**Symptom:** after a burst of failed launches, every attempt returns
`TooManyRequests` / `"Too many requests for the tenant"` (HTTP 429) — including
attempts that would otherwise have reported a capacity error.

Instance launches are rate-limited **per tenancy**. Retrying every 15–45 s during
a capacity shortage earns the 429, which then masks the real problem and cannot be
fixed by retrying faster.

**Fix:** back off far harder on 429 than on a capacity miss — minutes, not
seconds. `2-create-instance.ps1` sleeps
`max(RetrySeconds, 300)` on `TooManyRequests`, and
`Test-TooManyRequestsMessage` classifies it separately from capacity.

Practical guidance: poll every **5+ minutes**, and expect to leave it running for
hours. Do not loop tightly.

## A failed-looking launch can still have created the instance

**Symptom:** the script throws, but the instance exists.

The request can reach OCI and be accepted while the local side fails afterwards,
including a failure parsing the response. Treat "the script errored" as "something
may have happened" and re-check before retrying blindly.

`2-create-instance.ps1` is idempotent: it lists by display name first and reuses a
non-`TERMINATED` instance, so a re-run after a partial failure is safe.

## Image OCIDs are region-specific — never hardcode them

An image OCID from one region does not work in another. Resolve it each run:

```
oci compute image list -c <tenancy> --shape VM.Standard.A1.Flex \
  --operating-system "Canonical Ubuntu" --sort-by TIMECREATED --sort-order DESC
```

Filter for `aarch64` on A1 shapes, and exclude `Minimal` unless you actually want
the minimal image (it lacks much of the default tooling).

## An "out of host capacity" is not a config error

Covered in [cost.md](./cost.md); repeated here because it is the single most
common reason a first launch fails. It is transient, costs nothing, and deserves
retries across availability domains rather than config changes.

`Test-OutOfHostCapacityMessage` in `OciCommon.psm1` classifies it — and is
unit-tested to make sure it does *not* swallow other failures such as
`NotAuthenticated` or `LimitExceeded`.

## The public IP is on the VNIC, not the instance

`oci compute instance launch` output contains no address. Read it from the VNIC:

```
oci compute instance list-vnics --instance-id <id> --query 'data[0]."public-ip"'
```

An empty value usually means `--assign-public-ip` was omitted or the subnet has
`prohibit-public-ip-on-vnic` set.

## A subnet with no availability domain is regional

Omitting `--availability-domain` when creating the subnet produces a regional
subnet, so the instance can be placed in any AD without a rebuild. Do that, then
pick the AD at launch time — which is what makes capacity retry across ADs
possible at all.
