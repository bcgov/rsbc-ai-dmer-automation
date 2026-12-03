#!/usr/bin/env bash
# smoke-test.sh -- read-only checks that a provisioned environment is healthy.
#
# Usage (on the environment's jump box):
#   export LZ_NAMESPACE=<landing-zone namespace>
#   ./scripts/provision/smoke-test.sh --env test|prod
#
# Runs every step's check (as provision.sh --verify-only would, without
# touching the state file), then:
#   - each Function App resolves to its private endpoint and its Key Vault
#     references are all Resolved; reports how many functions are deployed
#   - the four Service Bus queues exist
#   - Mercury and the AI Hub are reachable on 443
#   - reports which triggers are switched on, and dead-letter counts
# Changes nothing. Exit 0 when everything passes.

set -Eeuo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib/common.sh
source "$SCRIPT_DIR/lib/common.sh"
# shellcheck source=lib/steps.sh
source "$SCRIPT_DIR/lib/steps.sh"

[[ "${1:-}" == --env && -n "${2:-}" ]] || die "Usage: $0 --env test|prod"
load_env "$2"
load_runtime_values
start_log "smoke-$ENV"
in_vnet || die "Run this on the $ENV jump box (it checks private endpoints and the database)."
signed_in_user

failed=0
for name in "${STEPS[@]}"; do
    [[ "$name" == verify ]] && continue
    if ( set -e; "verify_$name" ) >/dev/null; then ok "in place: $name"; else err "failing: $name"; failed=$((failed + 1)); fi
done
( set -e; smoke_checks ) || failed=$((failed + 1))

info "Trigger switches (true = disabled):"
for app in $FUNC_APPS; do
    az functionapp config appsettings list --subscription "$SUBSCRIPTION_ID" -g "$RG" -n "$app" \
        --query "[?starts_with(name,'AzureWebJobs.') && ends_with(name,'.Disabled')].[name, value]" -o tsv 2>/dev/null \
        | tr -d '\r' | sed "s/^/    $app  /"
done
info "Dead-letter counts:"
az servicebus queue list --subscription "$SUBSCRIPTION_ID" -g "$RG" --namespace-name "$SERVICE_BUS" \
    --query '[].[name, countDetails.deadLetterMessageCount, countDetails.activeMessageCount]' -o tsv 2>/dev/null \
    | tr -d '\r' | awk '{ printf "    %-18s dead-lettered %s, active %s\n", $1, $2, $3 }'

((failed == 0)) || die "$failed check(s) failed."
ok "Smoke checks passed for $ENV."
