#!/usr/bin/env bash
# jumpbox-vm.sh -- start, stop or show the environment's jump box VM.
#
# Usage:
#   export LZ_NAMESPACE=<landing-zone namespace>
#   ./scripts/provision/jumpbox-vm.sh --env test|prod start|stop|status
#
# stop deallocates the VM (no compute charge; its disk remains). Bastion is
# kept permanently and is not touched. status also prints the commands to
# connect through Bastion and to forward a local port to Postgres.

set -Eeuo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib/common.sh
source "$SCRIPT_DIR/lib/common.sh"

ENV_ARG='' ACTION=''
while (($#)); do
    case "$1" in
        --env) ENV_ARG="${2:-}"; shift 2 ;;
        start|stop|status) ACTION="$1"; shift ;;
        -h|--help) sed -n '2,10p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) die "Unknown argument: $1" ;;
    esac
done
[[ -n "$ENV_ARG" && -n "$ACTION" ]] || die "Usage: $0 --env test|prod start|stop|status"
load_env "$ENV_ARG"

vm_id="/subscriptions/$SUBSCRIPTION_ID/resourceGroups/$RG/providers/Microsoft.Compute/virtualMachines/$JUMPBOX_VM"
power_state() {
    az vm get-instance-view --subscription "$SUBSCRIPTION_ID" -g "$RG" -n "$JUMPBOX_VM" \
        --query "instanceView.statuses[?starts_with(code,'PowerState/')].displayStatus | [0]" -o tsv | tr -d '\r'
}

case "$ACTION" in
    start)
        run az vm start --subscription "$SUBSCRIPTION_ID" -g "$RG" -n "$JUMPBOX_VM"
        ok "$JUMPBOX_VM: $(power_state)"
        ;;
    stop)
        [[ "$ENV" == prod ]] && { ask_yes "Stop (deallocate) the PROD jump box?" || die "Stopped."; }
        run az vm deallocate --subscription "$SUBSCRIPTION_ID" -g "$RG" -n "$JUMPBOX_VM"
        ok "$JUMPBOX_VM: $(power_state)"
        ;;
    status)
        info "$JUMPBOX_VM: $(power_state)"
        cat <<EOF

Connect (Bastion $BASTION; start the VM first if it is deallocated):
  SSH as yourself (Entra; needs Virtual Machine Administrator Login on the VM,
  which provision.sh's operator_access step gives you; password SSH is off):
    MSYS_NO_PATHCONV=1 az network bastion ssh --subscription $SUBSCRIPTION_ID -g $RG -n $BASTION --target-resource-id $vm_id --auth-type AAD
  RDP desktop (Windows), local account ${JUMPBOX_ADMIN:-<admin>} and its password:
    MSYS_NO_PATHCONV=1 az network bastion rdp --subscription $SUBSCRIPTION_ID -g $RG -n $BASTION --target-resource-id $vm_id
  Forward local port 5433 to Postgres (then connect to 127.0.0.1:5433, sslmode=require):
    MSYS_NO_PATHCONV=1 az network bastion ssh --subscription $SUBSCRIPTION_ID -g $RG -n $BASTION --target-resource-id $vm_id \\
        --auth-type AAD -- -N -L 127.0.0.1:5433:$POSTGRES_HOST:5432
EOF
        ;;
esac
