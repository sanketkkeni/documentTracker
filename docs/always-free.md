# Always Free limits (reference)

What this tenancy may use at zero cost. The account is **Always Free only**, so
anything above these numbers bills once the 30-day trial ends.

Authoritative source:
`docs.oracle.com/en-us/iaas/Content/FreeTier/freetier_topic-Always_Free_Resources.htm`

## Compute

| Limit | Value |
|---|---|
| A1 (`VM.Standard.A1.Flex`) OCPUs | **2 total** |
| A1 memory | **12 GB total** |
| A1 instances | 1 or 2 (flexible split of the 2 OCPU) |
| AMD micro (`VM.Standard.E2.1.Micro`) | 2 instances, 1/8 OCPU + 1 GB each |

The **4 OCPU / 24 GB** figure is the 30-day *trial*, not Always Free. Before the
trial ends the tenancy must be down to 2 / 12 or it starts billing.

## Storage

| Limit | Value |
|---|---|
| Block storage (boot **+** block combined) | **200 GB** |
| Volume backups (boot + block combined) | 5 |
| Object Storage | 20 GB combined tiers, 50k requests/month |

Default boot volume is ~50 GB. 200 GB is one pool for both kinds of volume, not
200 GB each.

## Networking

| Limit | Value |
|---|---|
| VCNs | **2** per tenancy |
| Flexible load balancer | 1, 10 Mbps |
| Network load balancer | 1 |
| Outbound data transfer | **10 TB / month** |

## Other

| Limit | Value |
|---|---|
| Autonomous AI Databases | 2 |
| Monitoring ingestion | 500M data points |
| Notifications | 1M HTTPS, 1000 email / month |
| Vault secrets | 150 |
| Certificates | 150 |

## Enforcement

`cloud/scripts/OciCommon.psm1`:

- `Assert-AlwaysFreeShape -Ocpus -MemoryGB` — called before launching an instance
- `Assert-BlockVolumeBudget -ExistingGB -NewGB` — called before creating a volume
- `Get-FreeTierSummary` — the numbers above, in code

Both throw rather than warn, so a run cannot accidentally exceed the allowance.

## Home region

Always Free resources must be created in the **home region** — `us-chicago-1`
here. A VCN, instance or volume in any other region bills normally.

## Idle reclamation

Oracle may reclaim an Always Free instance when, over a **7-day** window, **all**
of these hold:

- CPU 95th percentile < 20%
- network utilization < 20%
- memory utilization < 20% (A1 shapes only)

Not a billing risk, but the instance can disappear. Keep it doing real work and
keep an off-box backup (`document_exporter`).

## Checking actual usage

```powershell
oci limits resource-availability get --service-name compute `
  --limit-name standard-a1-core-count --compartment-id <tenancy> `
  --availability-domain <ad>
```

`available` there is the **tenancy** limit (41 at the time of writing), not the
Always Free 2. See [gotchas/cost.md](../gotchas/cost.md) for why that matters.

## See also

- [gotchas/cost.md](../gotchas/cost.md) — the traps around these limits
- [plan/oracle-cloud-setup.md](../plan/oracle-cloud-setup.md) — deployment plan
