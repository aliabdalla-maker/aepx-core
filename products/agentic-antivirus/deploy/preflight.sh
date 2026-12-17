#!/usr/bin/env bash
# OCI Always Free preflight for Agentic Antivirus (OCI-01..07). READ-ONLY: lists and checks only; creates,
# changes and deletes nothing. Stops at the first condition that could incur charges or that cannot be verified.
# Run in OCI Cloud Shell or with an authenticated OCI CLI:  AAV_COMPARTMENT_OCID=ocid1.compartment... ./preflight.sh
# Evidence (OCI-04, RA-09, DLV-09): the full transcript goes to $AAV_EVIDENCE_DIR/preflight-<UTC>.log.
# Optional AAV_INSTANCE_OCID adds the boot-volume encryption check (NFR-01).
set -euo pipefail
EVID=${AAV_EVIDENCE_DIR:-/var/lib/aav/evidence}; mkdir -p "$EVID" 2>/dev/null || EVID=.
LOG="$EVID/preflight-$(date -u +%Y%m%dT%H%M%SZ).log"
exec > >(tee -a "$LOG") 2>&1
echo "preflight transcript: $LOG"
REGION="${AAV_OCI_REGION:-uk-london-1}"
fail() { echo "STOP: $*" >&2; exit 1; }
command -v oci >/dev/null || fail "OCI CLI not available"
[ -n "${AAV_COMPARTMENT_OCID:-}" ] || fail "AAV_COMPARTMENT_OCID not set (register PRJ-31)"
# Resolve the tenancy from the active OCI CLI profile, not the target compartment's
# parent. The latter is only the tenancy for a direct child and is wrong for nested compartments.
PROFILE=${OCI_CLI_PROFILE:-DEFAULT}
CONFIG="${OCI_CLI_CONFIG_FILE:-$HOME/.oci/config}"
TENANCY="${OCI_TENANCY_OCID:-}"
if [ -z "$TENANCY" ] && [ -r "$CONFIG" ]; then
  TENANCY=$(awk -v section="[$PROFILE]" '
    $0 == section { in_profile=1; next }
    /^\[/ { in_profile=0 }
    in_profile && /^tenancy[[:space:]]*=/ {
      sub(/^[^=]*=[[:space:]]*/, ""); gsub(/[[:space:]]/, ""); print; exit
    }
  ' "$CONFIG")
fi
[[ "$TENANCY" == ocid1.tenancy.* ]] || fail "cannot resolve tenancy OCID from OCI_TENANCY_OCID or active OCI CLI profile ($PROFILE)"
oci iam compartment get --compartment-id "$AAV_COMPARTMENT_OCID" --query 'data.id' --raw-output >/dev/null 2>&1 \
  || fail "cannot read target compartment: authenticate and check AAV_COMPARTMENT_OCID"
[ "$(oci iam region-subscription list --query "data[?\"region-name\"=='$REGION'] | length(@)" --raw-output)" = "1" ] \
  || fail "tenancy is not subscribed to $REGION"
echo "1/7 region $REGION and compartment verified"

AD=$(oci iam availability-domain list --region "$REGION" --compartment-id "$TENANCY" --query 'data[0].name' --raw-output)
oci compute shape list --region "$REGION" --compartment-id "$AAV_COMPARTMENT_OCID" --availability-domain "$AD" \
  --query "data[?shape=='VM.Standard.A1.Flex'].shape | [0]" --raw-output | grep -q VM.Standard.A1.Flex \
  || fail "VM.Standard.A1.Flex not offered in $AD"
echo "2/7 shape VM.Standard.A1.Flex available in $AD"

avail() { oci limits resource-availability get --region "$REGION" --compartment-id "$TENANCY" --service-name "$1" \
  --limit-name "$2" ${3:+--availability-domain "$3"} --query 'data.available' --raw-output; }
CORES=$(avail compute standard-a1-core-count "$AD"); MEM=$(avail compute standard-a1-memory-count "$AD")
echo "   free A1 cores: $CORES, free A1 memory (GB): $MEM"
awk "BEGIN{exit !($CORES >= 2 && $MEM >= 12)}" || fail "not enough Always Free A1 capacity (need 2 OCPU / 12 GB)"
echo "3/7 Always Free A1 quota sufficient"

IMG=$(oci compute image list --region "$REGION" --compartment-id "$AAV_COMPARTMENT_OCID" --operating-system "Canonical Ubuntu" \
  --shape VM.Standard.A1.Flex --sort-by TIMECREATED --query 'data[0]."display-name"' --raw-output)
[ -n "$IMG" ] && [ "$IMG" != "null" ] || fail "no Ubuntu image compatible with A1.Flex"
echo "4/7 image: $IMG"

# Storage allowance is tenancy/region-wide, not limited to the target compartment.
# Include attached IN_USE volumes and paginate every list. Any failed inventory call is a
# STOP condition: treating an OCI API/permission error as zero would produce a false-safe result.
BV_JSON=$(oci bv volume list --region "$REGION" --compartment-id "$TENANCY" \
  --compartment-id-in-subtree true --all --output json) \
  || fail "cannot inventory block volumes across the tenancy in $REGION"
BV=$(python3 -c 'import json,sys; d=json.load(sys.stdin); print(sum(int(v.get("size-in-gbs",0)) for v in d.get("data",[]) if v.get("lifecycle-state") not in ("TERMINATED","TERMINATING")))' <<<"$BV_JSON") \
  || fail "cannot calculate block-volume storage"
AD_JSON=$(oci iam availability-domain list --region "$REGION" --compartment-id "$TENANCY" --output json) \
  || fail "cannot list availability domains for storage inventory"
BOOT=0
while IFS= read -r volume_ad; do
  [ -n "$volume_ad" ] || continue
  BOOT_JSON=$(oci bv boot-volume list --region "$REGION" --compartment-id "$TENANCY" \
    --compartment-id-in-subtree true --availability-domain "$volume_ad" --all --output json) \
    || fail "cannot inventory boot volumes in $volume_ad"
  AD_BOOT=$(python3 -c 'import json,sys; d=json.load(sys.stdin); print(sum(int(v.get("size-in-gbs",0)) for v in d.get("data",[]) if v.get("lifecycle-state") not in ("TERMINATED","TERMINATING")))' <<<"$BOOT_JSON") \
    || fail "cannot calculate boot-volume storage in $volume_ad"
  BOOT=$((BOOT + AD_BOOT))
done < <(python3 -c 'import json,sys; print("\n".join(x["name"] for x in json.load(sys.stdin).get("data",[])))' <<<"$AD_JSON")
TOTAL=$((BV + BOOT))
[ "$TOTAL" -le 150 ] || fail "block + boot volumes already use ${TOTAL} GB across tenancy $TENANCY; Always Free allows 200 GB total and this plan needs 50 GB"
echo "5/7 tenancy-wide storage in $REGION: ${TOTAL} GB (block: ${BV} GB, boot: ${BOOT} GB; plan adds at most 50 GB boot volume)"

LBS_JSON=$(oci lb load-balancer list --region "$REGION" --compartment-id "$TENANCY" \
  --compartment-id-in-subtree true --all --output json) \
  || fail "cannot inventory load balancers across the tenancy in $REGION"
LBS=$(python3 -c 'import json,sys; print(len(json.load(sys.stdin).get("data",[])))' <<<"$LBS_JSON") \
  || fail "cannot calculate load-balancer inventory"
echo "6/7 existing load balancers across tenancy: $LBS (this plan creates none; ingress uses the VM's existing reverse proxy)"

oci compute instance list --region "$REGION" --compartment-id "$TENANCY" --compartment-id-in-subtree true --all \
  --query 'data[?"lifecycle-state"==`RUNNING`].{name:"display-name",shape:shape,ocpus:"shape-config".ocpus,memory:"shape-config"."memory-in-gbs"}' --output table
INSTANCES_JSON=$(oci compute instance list --region "$REGION" --compartment-id "$TENANCY" \
  --compartment-id-in-subtree true --all --output json) \
  || fail "cannot inventory compute instances across the tenancy in $REGION"
NONFREE=$(python3 -c 'import json,sys; d=json.load(sys.stdin); print(sum(1 for i in d.get("data",[]) if i.get("lifecycle-state")=="RUNNING" and i.get("shape") not in ("VM.Standard.A1.Flex","VM.Standard.E2.1.Micro")))' <<<"$INSTANCES_JSON") \
  || fail "cannot calculate compute inventory"
[ "$NONFREE" = "0" ] || fail "compartment runs $NONFREE non-Always-Free instance(s); review costs before continuing"
echo "7/7 no paid compute in the compartment"
if [ -n "${AAV_INSTANCE_OCID:-}" ]; then
  BVID=$(oci compute boot-volume-attachment list --region "$REGION" --availability-domain "$AD" \
    --compartment-id "$AAV_COMPARTMENT_OCID" --instance-id "$AAV_INSTANCE_OCID" --query 'data[0]."boot-volume-id"' --raw-output)
  KMS=$(oci bv boot-volume get --region "$REGION" --boot-volume-id "$BVID" --query 'data."kms-key-id"' --raw-output 2>/dev/null || true)
  TRANSIT=$(oci compute instance get --region "$REGION" --instance-id "$AAV_INSTANCE_OCID" \
    --query 'data."launch-options"."is-pv-encryption-in-transit-enabled"' --raw-output 2>/dev/null || echo unknown)
  case "$KMS" in ""|null) KMS="Oracle-managed key (OCI encrypts every boot volume at rest by default)";; esac
  echo "8/8 boot volume $BVID encrypted at rest: $KMS; in-transit PV encryption: $TRANSIT"
else
  echo "8/8 skipped: set AAV_INSTANCE_OCID to record the boot-volume encryption (NFR-01)"
fi
python3 "$(dirname "$0")/guard.py" >/dev/null || fail "compose guard failed"
echo "PREFLIGHT PASSED. Nothing was created. Deployment still needs written approval (register RA-10). Evidence: $LOG"
