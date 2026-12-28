# Cost gotchas

Traps hit (or nearly hit) around the Always Free allowance. The limits themselves
are reference data and live in [docs/always-free.md](../docs/always-free.md); this
file is only the things that surprised us.

## The tenant A1 limit is not the Always Free allowance

**Symptom:** `oci limits resource-availability get` reports `available: 41` and it
looks like there is plenty of room.

That number is the **tenancy** service limit. The Always Free allowance is still
**2 OCPU / 12 GB total**. Launching more than that accrues charges once the trial
ends, despite the limit saying 41 are free to allocate.

**Fix:** never infer the budget from `available`. Use `Assert-AlwaysFreeShape`.

## 4 OCPU / 24 GB is the trial, and it silently converts to billing

**Symptom:** an instance at 4/24 works fine, then starts charging after the
30-day trial.

The trial allowance is four times the Always Free allowance. Nothing warns you;
the billing simply begins.

**Fix:** size at 2 / 12 from day one unless a deliberate, temporary trial-size
instance is wanted. `Assert-AlwaysFreeShape` refuses 4/24.

## Boot volumes consume the same 200 GB as block volumes

**Symptom:** adding a 150 GB data volume after a default 50 GB boot volume is
fine, but a 160 GB one bills.

It is one **200 GB pool** for boot **and** block combined, not 200 GB each. A
default boot volume already consumes ~50 GB of it.

**Fix:** `Assert-BlockVolumeBudget` checks existing + new before creating.

## A third VCN is not a cost problem, it just fails

**Symptom:** creating a third VCN errors unexpectedly.

Free Tier tenancies are limited to **2 VCNs**. No charge, it simply refuses.

## Resources created outside the home region bill normally

**Symptom:** an Always Free resource charges despite being the right shape.

Always Free applies only in the **home region** (`us-chicago-1`). Something
created in another region is a paid resource.

**Fix:** `00-config.ps1` pins the region; do not override it per-command.

## "Out of host capacity" looks like a misconfiguration

**Symptom:** instance launch fails with `Out of host capacity.` even though
everything in the config is valid.

It means "no free ARM slot in this region right now". It is not a bug in the
scripts and costs nothing to retry.

**Fix:** retry with backoff, and try another availability domain. See step 4 of the
`oracle-cloud-cli` skill.

## Nothing created by `1-create-network.ps1` has a charge

Compartments, VCNs, subnets, internet gateways, security lists and route rules are
free. Cost begins at compute, block volume and object storage — which is exactly
where the guards sit.

## Budget alerts are evaluated every 24 hours (and never stop spending)

**Symptom:** the budget alert email arrives a day after spend crosses the
threshold — or later.

OCI evaluates budget alert rules periodically **every 24 hours** (the budget's
`time-spend-computed` field shows the last evaluation; cost data itself lags an
hour or two). A budget is only an alerting feature: it does not cap or stop
anything, and there is no native hard dollar cap. Enforcing one needs custom
automation (e.g. a wake helper that refuses to start, or an OCI Events rule on
the budget alert that stops the instance / creates a compute quota — Oracle's
"Enforced budgets on OCI using functions and quotas" blog).

**Fix:** treat the budget as a late warning and rely on the idle auto-stop for
the actual guard. Set the alert threshold tight (e.g. 50% of a $1 budget).

## A budget created mid-month includes spend already accrued that month

**Symptom:** a brand-new $5 budget immediately shows `actual-spend` far above $5
(and may trigger its 50% alert at once).

**Cause:** the budget period is the current calendar month, including usage from
before the budget (and before the PAYG upgrade) existed.

**Fix:** none needed — the counter resets on the 1st. Do not "fix" it by raising
the budget amount.
