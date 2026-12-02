#!/usr/bin/env bash
# teardown-test.sh -- delete the TEST environment. TEST ONLY; there is no
# PROD equivalent, by design.
#
# Usage:
#   export LZ_NAMESPACE=<landing-zone namespace>
#   ./scripts/provision/teardown-test.sh
#
# Deletes, after showing the list and asking you to type the resource group's
# name:
#   1. the di-processor's AcrPull role assignment on the shared tools registry
#   2. resource group rg-rsbc-dmer-test (everything in it; Azure then removes
#      the Container Apps managed resource group)
#   3. our 5 subnets and their NSGs in the landing-zone VNet (the VNet itself
#      belongs to the platform and is not touched)
#   4. the local state file .provision/test.state
#
# Not deleted, and why:
#   - Key Vault kv-rsbc-dmer-test-001 goes to soft-delete with purge
#     protection: its name stays reserved for 90 days. provision.sh offers to
#     recover it (with its secrets) on the next run.
#   - Document Intelligence goes to soft-delete for 48 hours; provision.sh
#     prints the recover/purge commands if you re-provision within that time.
# Refuses to run if any resource lock exists in the resource group.

set -Eeuo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib/common.sh
source "$SCRIPT_DIR/lib/common.sh"

[[ $# -eq 0 ]] || { sed -n '2,25p' "$0" | sed 's/^# \{0,1\}//'; exit 1; }

load_env test
[[ "$ENV" == test && "$RG" == rg-rsbc-dmer-test ]] || die "This script only deletes TEST."
start_log teardown-test
acquire_lock
signed_in_user

if ! exists az group show --subscription "$SUBSCRIPTION_ID" -n "$RG"; then
    warn "$RG does not exist; continuing with the subnets and role assignment only."
else
    locks="$(az lock list --subscription "$SUBSCRIPTION_ID" -g "$RG" --query 'length(@)' -o tsv | tr -d '\r')"
    [[ "$locks" == 0 ]] || die "$RG has $locks resource lock(s). TEST should have none; this looks wrong, so nothing was deleted."
fi

info "Subscription: $(az account show --subscription "$SUBSCRIPTION_ID" --query name -o tsv | tr -d '\r')"
info "Signed in as: $SIGNED_IN_UPN"
warn "This permanently deletes the TEST environment:"
az resource list --subscription "$SUBSCRIPTION_ID" -g "$RG" --query '[].[type, name]' -o tsv 2>/dev/null | sed 's/^/    /' || true
warn "plus subnets $SUBNET_BASTION, $SUBNET_PE, $SUBNET_INTAKE, $SUBNET_CAE, $SUBNET_ORCH (and their NSGs) in $VNET_NAME,"
warn "and the di-processor AcrPull assignment on $REGISTRY_NAME. All TEST data (database, documents, queues) is lost."
ask_typed "Delete TEST" "$RG" || die "Nothing deleted."

# 1. AcrPull on the shared registry (before the identity disappears)
principal="$(az identity show --subscription "$SUBSCRIPTION_ID" -g "$RG" -n "$DI_IDENTITY" --query principalId -o tsv 2>/dev/null | tr -d '\r' || true)"
if [[ -n "$principal" ]]; then
    registry="/subscriptions/$REGISTRY_SUBSCRIPTION_ID/resourceGroups/$REGISTRY_RG/providers/Microsoft.ContainerRegistry/registries/$REGISTRY_NAME"
    ids="$(role_assignment_ids "$principal" AcrPull "$registry")"
    if [[ -n "$ids" ]]; then
        # shellcheck disable=SC2086 # one id per word
        run az role assignment delete --ids $ids || warn "AcrPull assignment not removed; remove it by hand."
    fi
fi

# 2. The resource group
if exists az group show --subscription "$SUBSCRIPTION_ID" -n "$RG"; then
    info "Deleting $RG (typically 15-30 minutes)."
    run az group delete --subscription "$SUBSCRIPTION_ID" -n "$RG" --yes
fi

# 3. Subnets, then their NSGs (delegations can take a few minutes to release)
for subnet in "$SUBNET_ORCH" "$SUBNET_CAE" "$SUBNET_INTAKE" "$SUBNET_PE" "$SUBNET_BASTION"; do
    exists az network vnet subnet show --subscription "$SUBSCRIPTION_ID" -g "$VNET_RG" --vnet-name "$VNET_NAME" -n "$subnet" || continue
    wait_until 1800 60 "subnet $subnet deleted" \
        az network vnet subnet delete --subscription "$SUBSCRIPTION_ID" -g "$VNET_RG" --vnet-name "$VNET_NAME" -n "$subnet" \
        || warn "Subnet $subnet not deleted (still in use?); delete it by hand later."
done
for nsg in "nsg-rsbc-dmer-bastion-$ENV" "nsg-rsbc-dmer-pe-$ENV-$INSTANCE" "nsg-rsbc-dmer-intake-processor-$ENV" \
           "nsg-rsbc-dmer-cae-$ENV" "nsg-rsbc-dmer-orchestrator-$ENV"; do
    exists az network nsg show --subscription "$SUBSCRIPTION_ID" -g "$VNET_RG" -n "$nsg" || continue
    run az network nsg delete --subscription "$SUBSCRIPTION_ID" -g "$VNET_RG" -n "$nsg" || warn "NSG $nsg not deleted."
done

# 4. Local state
rm -f "$STATE_FILE" "$STATE_DIR/di-copy-authorization-test.json"
ok "TEST deleted. Key Vault $KEY_VAULT is soft-deleted (recoverable for 90 days); see the header of this script."
