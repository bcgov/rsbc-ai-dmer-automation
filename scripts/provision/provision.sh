#!/usr/bin/env bash
# provision.sh -- provision the TEST or PROD environment, step by step.
#
# Usage:
#   export LZ_NAMESPACE=<landing-zone namespace>
#   ./scripts/provision/provision.sh --env test|prod [options]
#
# Options:
#   --list-steps              Show the steps, where each runs, and their recorded state
#   --from-step <step>        Run <step> and every step after it (even ones already done)
#   --only-step <step>        Run just <step> (even if already done)
#   --verify-only             Check every step against Azure, record what is in place; change nothing
#   --what-if                 Show what the deployments would change; change nothing
#   --rotate-secrets          With the secrets step: set new values even if the current ones are valid
#   --revoke-operator-access  Remove the data-plane roles the operator_access step gave you
#   --force                   PROD: skip the clean-checkout and TEST-complete checks;
#                             jumpbox_vm: re-apply the template to an existing VM
#
# With no step option it resumes: it runs, in order, every step not yet
# recorded as done in .provision/<env>.state. Steps marked "vnet" must run on
# the environment's jump box; the run stops at the first one when started
# elsewhere and says how to continue. Exit codes: 0 done (or stopped at that
# boundary), 1 failed, 3 waiting for a manual action (the DI model hand-off).
#
# See scripts/provision/RUNBOOK.md.

set -Eeuo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib/common.sh
source "$SCRIPT_DIR/lib/common.sh"
# shellcheck source=lib/steps.sh
source "$SCRIPT_DIR/lib/steps.sh"

usage() { sed -n '2,26p' "$0" | sed 's/^# \{0,1\}//'; exit "${1:-0}"; }

ENV_ARG='' FROM_STEP='' ONLY_STEP='' LIST=false VERIFY_ONLY=false WHAT_IF=false FORCE=false
ROTATE_SECRETS=false REVOKE=false
while (($#)); do
    case "$1" in
        --env) ENV_ARG="${2:-}"; shift 2 ;;
        --from-step) FROM_STEP="${2:-}"; shift 2 ;;
        --only-step) ONLY_STEP="${2:-}"; shift 2 ;;
        --list-steps) LIST=true; shift ;;
        --verify-only) VERIFY_ONLY=true; shift ;;
        --what-if) WHAT_IF=true; shift ;;
        --rotate-secrets) ROTATE_SECRETS=true; shift ;;
        --revoke-operator-access) REVOKE=true; shift ;;
        --force) FORCE=true; shift ;;
        -h|--help) usage 0 ;;
        *) err "Unknown option: $1"; usage 1 ;;
    esac
done
[[ -n "$ENV_ARG" ]] || { err "--env is required."; usage 1; }
[[ -n "$FROM_STEP" && -n "$ONLY_STEP" ]] && die "Use --from-step or --only-step, not both."
export WHAT_IF VERIFY_ONLY FORCE ROTATE_SECRETS

valid_step() {
    local s
    for s in "${STEPS[@]}"; do [[ "$s" == "$1" ]] && return 0; done
    return 1
}
for s in "$FROM_STEP" "$ONLY_STEP"; do
    [[ -z "$s" ]] || valid_step "$s" || die "Unknown step '$s' (see --list-steps)."
done

load_env "$ENV_ARG"

# --------------------------------------------------------------------------
list_steps() {
    local i=1 name line
    printf '%-3s %-20s %-5s %-9s %s\n' '#' STEP WHERE STATE DESCRIPTION
    for name in "${STEPS[@]}"; do
        line="$(state_line "$name")"
        printf '%-3s %-20s %-5s %-9s %s\n' "$i" "$name" "$(step_where "$name")" \
            "${line:+$(cut -d'|' -f2 <<<"$line")}" "${STEP_DESC[$name]}"
        i=$((i + 1))
    done
    [[ -f "$STATE_FILE" ]] && info "State file: $STATE_FILE"
    return 0
}

if [[ "$LIST" == true ]]; then list_steps; exit 0; fi

start_log "provision-$ENV"
acquire_lock

if [[ "$REVOKE" == true ]]; then
    revoke_operator_access
    state_set operator_access revoked
    ok "Operator data-plane roles removed."
    exit 0
fi

load_runtime_values
preflight

# One confirmation per run (none for read-only modes).
if [[ "$VERIFY_ONLY" != true && "$WHAT_IF" != true ]]; then
    if [[ "$ENV" == prod ]]; then
        warn "You are about to change PROD. Every deployment will show its what-if and ask before applying."
        ask_typed "Provision PROD" prod || die "Stopped."
    else
        ask_yes "Provision $ENV in subscription $SUBSCRIPTION_ID as $SIGNED_IN_UPN?" || die "Stopped."
    fi
fi

# --------------------------------------------------------------------------
verify_all() {
    local name here
    here="$(in_vnet && echo vnet || echo any)"
    for name in "${STEPS[@]}"; do
        if [[ "$(step_where "$name")" == vnet && "$here" != vnet ]]; then
            info "not checked here (needs the jump box): $name"
            continue
        fi
        if ( set -e; "verify_$name" ) >/dev/null; then
            state_set "$name" done
            ok "in place: $name"
        else
            [[ "$(state_get "$name")" == done ]] && warn "$name was recorded done but its check now fails."
            state_set "$name" failed
            err "missing or failing: $name"
        fi
    done
}

run_step() {
    local name="$1" rc
    if [[ "$(step_where "$name")" == vnet ]] && ! in_vnet; then
        if [[ "$WHAT_IF" == true ]]; then
            info "[what-if] $name (jump box): ${STEP_DESC[$name]}"
            return 0
        fi
        warn "Step '$name' must run inside the $ENV network."
        info "Continue on the jump box ($JUMPBOX_VM): see RUNBOOK.md, then run:"
        info "  ./scripts/provision/provision.sh --env $ENV --from-step $name"
        exit 0
    fi

    step_banner "Step $name: ${STEP_DESC[$name]}"
    set +e
    ( set -Eeuo pipefail; "step_$name" )
    rc=$?
    set -e
    if ((rc == 3)); then
        state_set "$name" waiting
        warn "Step $name is waiting for a manual action (above). Re-run when it is done."
        exit 3
    fi
    if ((rc != 0)); then
        state_set "$name" failed
        die "Step $name failed (exit $rc). Fix the cause above, then: ./scripts/provision/provision.sh --env $ENV --from-step $name"
    fi
    [[ "$WHAT_IF" == true ]] && return 0

    if ( set -Eeuo pipefail; "verify_$name" ); then
        state_set "$name" done
        ok "Step $name done and verified."
    else
        state_set "$name" failed
        die "Step $name ran but its check failed (above). Re-run with --from-step $name once fixed."
    fi
}

if [[ "$VERIFY_ONLY" == true ]]; then
    verify_all
    list_steps
    exit 0
fi

started=false
for name in "${STEPS[@]}"; do
    if [[ -n "$ONLY_STEP" ]]; then
        [[ "$name" == "$ONLY_STEP" ]] && run_step "$name"
        continue
    fi
    if [[ -n "$FROM_STEP" ]]; then
        [[ "$name" == "$FROM_STEP" ]] && started=true
        [[ "$started" == true ]] && run_step "$name"
        continue
    fi
    if [[ "$WHAT_IF" != true && "$(state_get "$name")" == done ]]; then
        info "Already done: $name"
        continue
    fi
    run_step "$name"
done

if [[ "$WHAT_IF" == true ]]; then
    ok "What-if finished. Nothing was changed."
elif [[ -z "$ONLY_STEP" ]]; then
    ok "All steps done for $ENV."
fi
