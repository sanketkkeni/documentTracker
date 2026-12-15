# OCI networking gotchas

## `route-table update --route-rules` REPLACES the whole list

**Symptom:** unrelated routes silently vanish from a route table after adding a
default route.

The flag is not a merge. Sending only the new rule deletes every existing one.

**Fix:** `Merge-RouteRules` in `OciCommon.psm1` keeps existing rules and appends
the default route only if it is not already present. It is unit-tested for
exactly this.

## A VCN creates defaults you should reuse

Creating a VCN also creates:

- a **default route table**
- a **default security list**
- **default DHCP options**

Find them by name (`Default Route Table for <vcn>`) rather than creating new ones.
Reusing the default route table is what `1-create-network.ps1` does.

## Security list ingress needs one rule per port

There is no port-range shortcut in the console that maps to a single rule; build
one rule per port. `New-IngressRuleSet` does this from `$IngressPorts`.

Ports 80 and 443 must **both** be open for Caddy/Let's Encrypt: the ACME
HTTP-01 challenge arrives on 80, and 443 serves the site.

## Security-list rules come back kebab-case from the CLI

**Symptom:** a reconcile meant to rewrite the SSH rule *appended* a second one
instead, leaving port 22 open to `0.0.0.0/0` (4 rules instead of 3).

`--output json` returns `tcp-options` / `destination-port-range`, while the create
payloads we build use `tcpOptions` / `destinationPortRange`. A lookup for the
camelCase name finds nothing, so the rule "does not exist" and gets appended.

**Fix:** read both shapes (`Get-OciProperty` in `OciCommon.psm1`), and collapse
duplicates for the same port — `Update-SshIngressSource` does both and is
unit-tested. Note `PSObject.Properties[...]` does not see hashtable keys, which
is why the helper handles `IDictionary` too.

## SSH should not be open to the world

`1-create-network.ps1` uses `$SshSourceCidr` (in `00-config.ps1`) for port 22
only; 80/443 stay `0.0.0.0/0`. On an existing security list it reconciles the
source in place (preserving the other rules).

A home/carrier IP changes. If SSH starts timing out, take the new public IP from
`(Invoke-WebRequest -UseBasicParsing https://api.ipify.org).Content`, update
`$SshSourceCidr` to `<ip>/32`, and re-run `1-create-network.ps1`. The OCI console
always works as a fallback.

## The OS firewall is a second gate (hit for real with Caddy)

**Symptom:** the security list allows 80/443, the ports are open from outside
(`Test-NetConnection` succeeds *after* the fix), Caddy is listening, yet
Let's Encrypt fails with:

```
Error getting validation data
<vm-public-ip>: Fetching http://<domain>/.well-known/acme-challenge/...
```

The OCI Ubuntu image ships an `iptables` INPUT chain that accepts **only 22** and
then `REJECT`s everything else:

```
4  ACCEPT 6 -- 0.0.0.0/0 0.0.0.0/0 state NEW tcp dpt:22
5  REJECT 0 -- 0.0.0.0/0 0.0.0.0/0 reject-with icmp-host-prohibited
```

The security list is only the first gate.

**Fix** (insert before the REJECT, then persist so it survives reboot):

```bash
sudo iptables -I INPUT 4 -p tcp --dport 80  -j ACCEPT
sudo iptables -I INPUT 4 -p tcp --dport 443 -j ACCEPT
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y iptables-persistent
sudo netfilter-persistent save
```

Without `netfilter-persistent save` the rules vanish on the next reboot and HTTPS
breaks again days later, which is a confusing failure.

Check the guest firewall **before** suspecting OCI or DNS.

## A subnet without an availability domain is regional

Omitting `--availability-domain` creates a **regional** subnet, which is preferred:
the instance can then move between availability domains without a rebuild.

## Public IP lives on the VNIC, not the instance

**Symptom:** launch succeeded but no IP is visible.

```
oci compute instance list-vnics --instance-id <id> --query 'data[0]."public-ip"'
```

An empty value usually means `--assign-public-ip` was omitted, or the subnet has
`prohibit-public-ip-on-vnic` set.

## Route rule order: gateway before rule

A route rule references the internet gateway OCID, so the gateway must exist
first. `1-create-network.ps1` creates in this order: VCN → gateway → route rule →
security list → subnet.
