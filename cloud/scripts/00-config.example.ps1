# Cloud deployment configuration - COPY THIS FILE
#
#   Copy-Item 00-config.example.ps1 00-config.ps1
#
# 00-config.ps1 is gitignored. Never commit real OCIDs or secrets.
# All scripts dot-source 00-config.ps1.

# --- Identity ---------------------------------------------------------------
# From the OCI Console: profile menu -> Tenancy: <name> -> OCID
$TenancyOcid = 'ocid1.tenancy.oc1..aaaaaaaareplaceme'

# Home region identifier (not the display name).
$Region = 'us-chicago-1'

# Public IP of the deployed VM (filled in after 2-create-instance.ps1 reports
# it). Kept in gitignored 00-config.ps1 / cloud/resources.md, never in the repo.
$VmPublicIp = 'REPLACE_WITH_VM_PUBLIC_IP'

# Profile in ~/.oci/config to authenticate with. DEFAULT uses the active key.
$OciProfileName = 'DEFAULT'

# --- Compartment ------------------------------------------------------------
# Created if missing; all pipeline resources live here so blast radius is bounded.
$CompartmentName        = 'paperless'
$CompartmentDescription = 'Document pipeline resources'

# --- Network ----------------------------------------------------------------
$VcnName     = 'paperless-vcn'
$VcnCidr     = '10.0.0.0/16'
$VcnDnsLabel = 'paperlessvcn'

$SubnetName     = 'paperless-subnet'
$SubnetCidr     = '10.0.1.0/24'
$SubnetDnsLabel = 'paperless'

$IgwName          = 'paperless-igw'
$SecurityListName = 'paperless-sl'

# Inbound TCP ports opened to 0.0.0.0/0.
#   22  ssh
#   80  Let's Encrypt HTTP-01 challenge + redirect to HTTPS
#   443 HTTPS
$IngressPorts = @(22, 80, 443)

# Source CIDR for SSH (port 22) only; 80/443 always stay open to 0.0.0.0/0.
# Set to your admin IP as a /32 to close SSH to the rest of the internet:
#   (Invoke-WebRequest -UseBasicParsing https://api.ipify.org).Content
# A home/carrier IP changes, so re-run 1-create-network.ps1 after it changes
# (or revert to '0.0.0.0/0' if you roam often).
$SshSourceCidr = '0.0.0.0/0'

# --- Compute ----------------------------------------------------------------
$InstanceName = 'paperless'

# Shape to launch.
#   VM.Standard.A1.Flex     Always Free (ARM). Capacity in this region is scarce.
#   VM.Standard.E2.1.Micro  Always Free (AMD), 1 GB RAM - too small for the stack.
#   VM.Standard.E5.Flex     PAID (AMD). Boots immediately, draws on trial credits,
#                           and starts billing once the trial ends. Requires
#                           -AllowPaidShape on the command line.
$InstanceShape = 'VM.Standard.A1.Flex'

# Always Free is 2 OCPU / 12 GB total. The scripts refuse to exceed it for A1.
# If launches keep failing with "Out of host capacity", drop to 1 / 6: smaller
# requests are much easier to place, and the stack only needs ~3-4 GB.
$InstanceOcpus    = 2
$InstanceMemoryGB = 12

# Boot volume counts toward the 200 GB Always Free block storage budget.
$BootVolumeGB = 50

# Ubuntu release to launch (aarch64 images only).
$UbuntuVersion = '24.04'

# Free A1 capacity is scarce: how hard to retry before giving up.
$LaunchMaxAttempts  = 60
$LaunchRetrySeconds = 60

# Public half of the SSH key pair used to log into the VM.
$SshPublicKeyPath = "$HOME\.ssh\oci_paperless.pub"

# --- Wake helper (OCI Function + API Gateway) --------------------------------
# The wake URL and function OCID are kept only in your real 00-config.ps1
# (gitignored). Every wake request needs $WakeToken (also set as the function's
# WAKE_TOKEN env var); the family bookmark is "$WakeUrl?token=$WakeToken" and
# the manage page adds "&manage=1".
$WakeUrl   = 'https://REPLACE_WITH_GATEWAY_HOST/wake/'
$WakeToken = 'REPLACE_WITH_40_CHAR_RANDOM_TOKEN'
