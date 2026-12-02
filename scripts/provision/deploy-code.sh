#!/usr/bin/env bash
# deploy-code.sh -- publish the four Function Apps' code to an environment.
#
# Usage, on the environment's jump box (the apps have no public access, so
# their deployment endpoints are reachable only from inside its network):
#   export LZ_NAMESPACE=<landing-zone namespace>
#   ./scripts/provision/deploy-code.sh --env test|prod [--app intake|workflow|driver|reliability]
#
# Does what CI's build job and DEV's hand deploys do, for each app: build the
# dmer_common wheel its requirements.txt points at (pip wheel, as build.yml),
# then `func azure functionapp publish <app> --python` (remote build). The
# code is the checkout's: run it from the commit you mean to deploy. Triggers
# are not touched -- they stay as provision.sh set them.
#
# Needs Azure Functions Core Tools (installs them on first use) and a plain
# `az login --use-device-code`.

set -Eeuo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib/common.sh
source "$SCRIPT_DIR/lib/common.sh"

ENV_ARG='' ONLY=''
while (($#)); do
    case "$1" in
        --env) ENV_ARG="${2:-}"; shift 2 ;;
        --app) ONLY="${2:-}"; shift 2 ;;
        -h|--help) sed -n '2,16p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) die "Unknown argument: $1" ;;
    esac
done
[[ -n "$ENV_ARG" ]] || die "Usage: $0 --env test|prod [--app intake|workflow|driver|reliability]"
load_env "$ENV_ARG"
start_log "deploy-code-$ENV"
in_vnet || die "Run this on the $ENV jump box: the apps' deployment endpoints are private."

if ! command -v func >/dev/null; then
    info "Installing Azure Functions Core Tools."
    curl -sSL "https://packages.microsoft.com/config/ubuntu/$(lsb_release -rs)/packages-microsoft-prod.deb" -o /tmp/packages-microsoft-prod.deb
    sudo dpkg -i /tmp/packages-microsoft-prod.deb
    sudo apt-get update -q
    sudo apt-get install -y azure-functions-core-tools-4
fi
info "Functions Core Tools $(func --version)"

DEPLOYED_FROM="$(git_commit)"
info "Deploying the code at $DEPLOYED_FROM to $ENV."
[[ "$ENV" == prod ]] && { ask_typed "Deploy this code to PROD" prod || die "Stopped."; }

declare -A SERVICE=(
    [intake]=intake-processor [workflow]=workflow-orchestrator
    [driver]=driver-orchestrator [reliability]=reliability
)
declare -A APP=(
    [intake]="$FUNC_INTAKE" [workflow]="$FUNC_WORKFLOW"
    [driver]="$FUNC_DRIVER" [reliability]="$FUNC_RELIABILITY"
)

failed=()
for key in intake workflow driver reliability; do
    [[ -n "$ONLY" && "$ONLY" != "$key" ]] && continue
    service="${SERVICE[$key]}" app="${APP[$key]}"
    step_banner "$app (services/$service)"
    if ! (
        set -Eeuo pipefail
        cd "$REPO_ROOT/services/$service"
        rm -f dmer_common-*.whl
        run "$PY" -m pip wheel ../../libs/dmer_common --no-deps -w . -q
        run func azure functionapp publish "$app" --python
    ); then
        err "$app: publish failed (see above)."
        failed+=("$key")
        continue
    fi
    count="$(az functionapp function list --subscription "$SUBSCRIPTION_ID" -g "$RG" -n "$app" --query 'length(@)' -o tsv 2>/dev/null | tr -d '\r')"
    ok "$app: published; ${count:-?} functions listed."
done

if ((${#failed[@]})); then
    die "Not deployed: ${failed[*]}. Re-run with --app <name> for each once fixed."
fi
ok "Code deployed to $ENV. Triggers are unchanged; switch them on with provision.sh (see RUNBOOK.md, After provisioning)."
