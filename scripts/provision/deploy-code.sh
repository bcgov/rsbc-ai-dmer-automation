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

# pip for building the wheel. The jump box's system Python has none (no
# python3-pip), so fall back to a venv of our own under .provision/.
if "$PY" -m pip --version >/dev/null 2>&1; then
    PIP=("$PY" -m pip)
else
    DEPLOY_VENV="$STATE_DIR/deploy-venv"
    if [[ ! -x "$DEPLOY_VENV/bin/pip" ]]; then
        info "No pip for $PY; creating $DEPLOY_VENV to build the wheel."
        "$PY" -m venv "$DEPLOY_VENV" || die "Could not create $DEPLOY_VENV (sudo apt-get install -y python3-venv)."
        "$DEPLOY_VENV/bin/pip" install -q --upgrade pip wheel || die "Could not install pip/wheel into $DEPLOY_VENV."
    fi
    PIP=("$DEPLOY_VENV/bin/pip")
fi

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
    # Each command ends in `|| exit 1`: set -e does not apply inside the
    # `if ! ( ... )` this runs in, so a failed wheel build would otherwise
    # still publish -- and the remote build then fails on the missing wheel.
    if ! (
        cd "$REPO_ROOT/services/$service" || exit 1
        rm -f dmer_common-*.whl
        run "${PIP[@]}" wheel ../../libs/dmer_common --no-deps -w . -q || exit 1
        wheel="$(grep -oE 'dmer_common-[^ ]+\.whl' requirements.txt | head -1)"
        [[ -f "$wheel" ]] || { err "$wheel was not built; requirements.txt needs it."; exit 1; }
        run func azure functionapp publish "$app" --python || exit 1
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
