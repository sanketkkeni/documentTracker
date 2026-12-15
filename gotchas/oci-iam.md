# OCI IAM gotchas

## Compartments expose `name`; network resources expose `display-name`

**Symptom:** a get-or-create lookup never finds a compartment that plainly exists,
then the create fails with HTTP 409.

Every network/service resource uses `display-name`. Compartments use `name`.
Looking a compartment up by `display-name` silently returns `$null`.

**Fix:** match **both** properties. `Resolve-ResourceId` in `OciCommon.psm1` does,
and everything uses it.

## Eventual consistency: a just-created resource is missing from `list`

**Symptom:** `CompartmentAlreadyExists` — or a 409 — immediately after creating
it successfully.

OCI lists are eventually consistent. Create a compartment, list right away, and it
may not be there yet, so the lookup misses and the create runs again.

**Fix:** `New-Resource` in `1-create-network.ps1` treats
`AlreadyExists|already exists|Conflict` as success and the caller re-resolves the
id. Never treat 409 as a hard failure in create paths.

## The API key is full tenancy admin

The tenancy policy is:

```
ALLOW GROUP Administrators to manage all-resources IN TENANCY
```

A leaked key **cannot delete the tenancy** (that is Console/support only) but
**can delete every resource and create billable ones**, with no undo and no
scope limit.

Consequences:

- MFA on the Console login matters more than the key itself — if the account
  login is compromised, key encryption buys nothing.
- A scoped deployer user was considered and deliberately deferred. See the
  discussion in `plan/` if least privilege is revisited.

## Identity domains change the user/API-key commands

**Symptom:** `oci iam user create` behaves unexpectedly, or API-key subcommands do
not find the user.

Tenancies created recently use **identity domains**. User creation goes through:

```
oci identity-domains user create --endpoint https://idcs-....identity.oraclecloud.com
```

not `oci iam user create`. Detect with `oci iam domain list -c <tenancy>` and take
the domain URL from the Console (*Domain Information* → *Domain URL*).

Registering an API key from the Console **user profile** page works regardless of
this, and is the more reliable path.

## Policies reference groups by name or OCID

```
Allow group paperless-deployers to manage instances in compartment paperless
```

Group names must be unique within the domain. Prefer naming resource families
individually (`manage instances`, `manage vcns`, ...) rather than `manage
all-resources`, which also permits policy manipulation and compartment delete.

## The Console shows "No items to display" for resources that exist

**Symptom:** *Networking → Virtual Cloud Networks* (and other list pages) show
"No items to display", but the CLI returns the resource.

Two causes, both scope selectors:

1. **Compartment.** Every Console list page is scoped to one compartment, shown
   in the **List Scope** dropdown. It defaults to the tenancy **root**, which
   never shows child-compartment resources. Select `paperless`.
2. **Region.** The top-right region selector must be `us-chicago-1`. A different
   region genuinely has nothing.

There is no "all compartments" toggle, so a dedicated compartment always has to
be selected explicitly. Check the CLI before believing a resource is gone:

```
oci network vcn list -c <paperless-compartment-ocid> --output table
```

## There is no create-without-delete verb

OCI's verbs are `read`, `use`, `manage`. `manage` bundles create **and** delete.
If the scripts must launch instances, they must be allowed to terminate them.
Scoping is per compartment and per resource family; that is as fine as it gets.
