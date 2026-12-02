# shellcheck shell=bash
# common.sh -- shared helpers for scripts/provision/*.sh
#
# Logging, environment loading, the state file and lock, prompts, and the
# deployment wrappers. Sourced, never run. Nothing here prints a secret:
# secrets are read with `read -s` and passed to az on stdin or through
# environment variables that Bicep receives as @secure() parameters.

set -Eeuo pipefail

# Git Bash on Windows rewrites arguments that look like paths, which mangles
# /subscriptions/... resource IDs given to az. Turn that off for az only
# (other native programs, e.g. Windows Python, need their paths converted).
az() { MSYS_NO_PATHCONV=1 command az "$@"; }
export AZURE_CORE_ONLY_SHOW_ERRORS=1

PROVISION_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
REPO_ROOT="$(cd "$PROVISION_DIR/../.." && pwd)"
STATE_DIR="$REPO_ROOT/.provision"
LOG_DIR="$STATE_DIR/logs"
mkdir -p "$LOG_DIR"
chmod 700 "$STATE_DIR" 2>/dev/null || true

if command -v python3 >/dev/null 2>&1 && python3 -c 'import sys' >/dev/null 2>&1; then
    PY=python3
else
    PY=python
fi

# --------------------------------------------------------------------------
# Logging
# --------------------------------------------------------------------------
LOG_FILE="${LOG_FILE:-}"
if [[ -t 2 ]]; then
    C_RED=$'\e[31m' C_YEL=$'\e[33m' C_GRN=$'\e[32m' C_BLU=$'\e[36m' C_OFF=$'\e[0m'
else
    C_RED='' C_YEL='' C_GRN='' C_BLU='' C_OFF=''
fi

_log() {
    local level="$1" colour="$2"; shift 2
    printf '%s%s [%s] %s%s\n' "$colour" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$level" "$*" "$C_OFF" >&2
}
info() { _log INFO "" "$@"; }
step_banner() { _log STEP "$C_BLU" "$@"; }
ok() { _log OK "$C_GRN" "$@"; }
warn() { _log WARN "$C_YEL" "$@"; }
err() { _log ERROR "$C_RED" "$@"; }
die() { err "$@"; exit 1; }

# start_log <name>: copy everything this run prints (not what is typed at a
# hidden prompt) to .provision/logs/<name>-<utc>.log.
start_log() {
    local name="$1"
    LOG_FILE="$LOG_DIR/${name}-$(date -u +%Y%m%dT%H%M%SZ).log"
    : >"$LOG_FILE"
    chmod 600 "$LOG_FILE" 2>/dev/null || true
    exec > >(tee -a "$LOG_FILE") 2>&1
    info "Log file: $LOG_FILE"
}

# Run a command, showing it first. Never pass a secret as an argument.
run() {
    info "\$ $*"
    "$@"
}

# --------------------------------------------------------------------------
# Prompts (always from the terminal, never from a pipe)
# --------------------------------------------------------------------------
ask_yes() {
    local prompt="$1" answer
    [[ "${ASSUME_YES:-false}" == true && "${ENV:-}" != prod ]] && return 0
    read -r -p "$prompt [y/N] " answer </dev/tty
    [[ "$answer" == y || "$answer" == Y || "$answer" == yes ]]
}

ask_typed() {
    local prompt="$1" expected="$2" answer
    read -r -p "$prompt (type '$expected' to continue): " answer </dev/tty
    [[ "$answer" == "$expected" ]]
}

# read_secret VAR "Prompt": reads twice without echo, refuses empty input.
read_secret() {
    local __var="$1" prompt="$2" first second
    while true; do
        read -r -s -p "$prompt: " first </dev/tty; echo >&2
        [[ -n "$first" ]] || { warn "Empty value, try again."; continue; }
        read -r -s -p "Again, to confirm: " second </dev/tty; echo >&2
        [[ "$first" == "$second" ]] && break
        warn "The two entries differ, try again."
    done
    printf -v "$__var" '%s' "$first"
}

# --------------------------------------------------------------------------
# Environment
# --------------------------------------------------------------------------
# load_env <test|prod>: sets ENV_FILE, PARAMS_DIR and every name from
# lib/envinfo.py (RG, KEY_VAULT, FUNC_INTAKE, ...).
load_env() {
    ENV="$1"
    [[ "$ENV" == test || "$ENV" == prod ]] || die "--env must be test or prod (got '$ENV')."
    [[ -n "${LZ_NAMESPACE:-}" ]] || die "Set LZ_NAMESPACE to the landing-zone namespace first (export LZ_NAMESPACE=...)."
    [[ "$LZ_NAMESPACE" =~ ^[a-z0-9]{6}$ ]] || die "LZ_NAMESPACE should be the 6-character landing-zone namespace."
    ENV_FILE="$REPO_ROOT/deployment/$ENV/environment.json"
    PARAMS_DIR="$REPO_ROOT/deployment/$ENV/params"
    [[ -f "$ENV_FILE" ]] || die "Missing $ENV_FILE."
    local assignments
    assignments="$("$PY" "$PROVISION_DIR/lib/envinfo.py" "$ENV_FILE" "$LZ_NAMESPACE")" \
        || die "deployment/$ENV/environment.json is not complete (see above)."
    eval "$assignments"
    STATE_FILE="$STATE_DIR/$ENV.state"
    LOCK_DIR="$STATE_DIR/$ENV.lock"
    VALUES_FILE="$STATE_DIR/$ENV.values"
    SUBSCRIPTION_ID="$(subscription_id_for "$ENV")"
    REGISTRY_SUBSCRIPTION_ID="$(subscription_id_for tools)"
    export LZ_NAMESPACE AZURE_SUBSCRIPTION_ID="$SUBSCRIPTION_ID"
    load_private_values
}

# private_value VAR "prompt": a value kept out of the public repo. Taken from
# the environment, else from .provision/<env>.values (git-ignored, this machine
# only), else asked for once and saved there.
private_value() {
    local var="$1" prompt="$2" current
    [[ -n "${!var+set}" ]] && return 0
    if [[ -f "$VALUES_FILE" ]] && grep -q "^$var=" "$VALUES_FILE"; then
        printf -v "$var" '%s' "$(sed -n "s/^$var=//p" "$VALUES_FILE" | tail -1)"
        return 0
    fi
    read -r -p "$prompt: " current </dev/tty
    printf -v "$var" '%s' "$current"
    ( umask 077; printf '%s=%s\n' "$var" "$current" >>"$VALUES_FILE" )
}

# load_private_values (part of load_env): the environment's VNet range, which
# every script needs (in_vnet), and the five subnet ranges derived from it.
#   VNET_ADDRESS_SPACE  the landing-zone spoke's /24, e.g. 10.x.y.0/24
# The subnets always use the same layout within that /24: bastion .0/26,
# private endpoints .64/27, intake .96/27, Container Apps .128/26,
# orchestrators .192/26. Pre-flight checks the range against the VNet itself.
# Also reads JUMPBOX_ADMIN_USERNAME if it is already known (without asking).
load_private_values() {
    private_value VNET_ADDRESS_SPACE "VNet address range for $ENV (the landing-zone spoke's /24)"
    local subnets
    subnets="$("$PY" - "$VNET_ADDRESS_SPACE" <<'EOF'
import ipaddress, sys
try:
    net = ipaddress.ip_network(sys.argv[1].strip(), strict=True)
except ValueError as exc:
    sys.exit(str(exc))
if net.version != 4 or net.prefixlen != 24 or not net.is_private:
    sys.exit("not a private IPv4 /24")
base = net.network_address
print(*(f"{base + offset}/{length}" for offset, length in ((0, 26), (64, 27), (96, 27), (128, 26), (192, 26))))
EOF
)" || die "VNET_ADDRESS_SPACE '$VNET_ADDRESS_SPACE' must be a private IPv4 /24 (fix it: export the variable, or edit/delete $VALUES_FILE)."
    read -r SUBNET_BASTION_PREFIX SUBNET_PE_PREFIX SUBNET_INTAKE_PREFIX SUBNET_CAE_PREFIX SUBNET_ORCH_PREFIX <<<"$subnets"
    export VNET_ADDRESS_SPACE SUBNET_BASTION_PREFIX SUBNET_PE_PREFIX SUBNET_INTAKE_PREFIX SUBNET_CAE_PREFIX SUBNET_ORCH_PREFIX
    local known=''
    [[ -f "$VALUES_FILE" ]] && known="$(sed -n 's/^JUMPBOX_ADMIN_USERNAME=//p' "$VALUES_FILE" | tail -1)"
    JUMPBOX_ADMIN="${JUMPBOX_ADMIN_USERNAME:-$known}"
}

# Subscription IDs are not in the (public) repo: find the one named
# "<namespace>-<env> - ...". Exactly one must match.
subscription_id_for() {
    local which="$1" ids count
    ids="$(az account list --all --query "[?starts_with(name, '$LZ_NAMESPACE-$which ')].id" -o tsv 2>/dev/null | tr -d '\r')"
    count="$(grep -c . <<<"$ids" || true)"
    [[ "$count" == 1 ]] || die "Expected one subscription named '$LZ_NAMESPACE-$which - ...' in 'az account list', found $count. Run 'az login' (and activate PIM) first."
    echo "$ids"
}

# load_runtime_values: the values kept out of the public repo.
#   MERCURY_BASE_URL       Mercury adapter root, e.g. https://<adapter-host>
#   AI_HUB_ENDPOINT        AI Services Hub gateway endpoint
#   ALERT_EMAIL_ADDRESSES  alert recipients, comma-separated (may be empty)
#   JUMPBOX_ADMIN_USERNAME the jump box's local admin account (RDP)
#   ISOLATED_ADDRESS_PREFIXES  the other environments' ranges the NSGs deny,
#                          comma-separated (TEST: DEV's and PROD's; PROD: DEV's and TEST's)
# Each via private_value (environment, else .provision/<env>.values, else asked
# once). Checked, so a TEST value cannot be used for PROD by mistake.
load_runtime_values() {
    private_value MERCURY_BASE_URL "Mercury adapter root URL for $ENV (https://host, no path)"
    private_value AI_HUB_ENDPOINT "AI Services Hub endpoint for $ENV"
    private_value ALERT_EMAIL_ADDRESSES "Alert email addresses for $ENV (comma-separated; blank for none)"
    private_value JUMPBOX_ADMIN_USERNAME "Jump box local admin account name for $ENV"
    private_value ISOLATED_ADDRESS_PREFIXES "Address ranges $ENV must be isolated from (the other environments' /24s, comma-separated)"
    MERCURY_BASE_URL="${MERCURY_BASE_URL%/}" AI_HUB_ENDPOINT="${AI_HUB_ENDPOINT%/}"
    ISOLATED_ADDRESS_PREFIXES="$(tr -d '[:space:]' <<<"$ISOLATED_ADDRESS_PREFIXES")"
    JUMPBOX_ADMIN="$JUMPBOX_ADMIN_USERNAME"

    local problems=()
    [[ "$MERCURY_BASE_URL" =~ ^https://[^/]+$ ]] || problems+=("MERCURY_BASE_URL must be https://<host> with no path")
    [[ "$AI_HUB_ENDPOINT" =~ ^https://[^[:space:]]+$ ]] || problems+=("AI_HUB_ENDPOINT must be an https URL")
    # Azure's Linux admin name rules, and its reserved names.
    [[ "$JUMPBOX_ADMIN_USERNAME" =~ ^[a-z_][a-z0-9_-]{0,31}$ ]] \
        || problems+=("JUMPBOX_ADMIN_USERNAME must be lower case letters, digits, '-' or '_' (at most 32)")
    case "$JUMPBOX_ADMIN_USERNAME" in
        admin|administrator|root|user|guest|test|azureuser|sys|daemon)
            problems+=("JUMPBOX_ADMIN_USERNAME '$JUMPBOX_ADMIN_USERNAME' is reserved by Azure") ;;
    esac
    "$PY" - "$VNET_ADDRESS_SPACE" "$ISOLATED_ADDRESS_PREFIXES" <<'EOF' || problems+=("ISOLATED_ADDRESS_PREFIXES must be one or more private IPv4 ranges, comma-separated, not overlapping VNET_ADDRESS_SPACE")
import ipaddress, sys
try:
    own = ipaddress.ip_network(sys.argv[1])
    others = [ipaddress.ip_network(p, strict=True) for p in sys.argv[2].split(",")]
except ValueError:
    sys.exit(1)
sys.exit(0 if all(o.version == 4 and o.is_private and not o.overlaps(own) for o in others) else 1)
EOF
    case "$ENV" in
        test)
            [[ "$MERCURY_BASE_URL" == *-test.* ]] || problems+=("MERCURY_BASE_URL does not look like Mercury TEST (expected '-test.' in the host)")
            ;;
        prod)
            [[ "$MERCURY_BASE_URL" == *-prod.* ]] || problems+=("MERCURY_BASE_URL does not look like Mercury PROD (expected '-prod.' in the host)")
            [[ "$AI_HUB_ENDPOINT" != https://test.* && "$AI_HUB_ENDPOINT" != https://dev.* ]] \
                || problems+=("AI_HUB_ENDPOINT is a test/dev gateway; PROD must use the PROD gateway")
            ;;
    esac
    if ((${#problems[@]})); then
        printf '  - %s\n' "${problems[@]}" >&2
        [[ "${FORCE:-false}" == true ]] || die "Fix these (export the variable, or edit/delete $VALUES_FILE), or use --force."
        warn "Continuing because of --force."
    fi
    MERCURY_TOKEN_URL="$MERCURY_BASE_URL/Authentication/token"
    OPENAI_ENDPOINT="$AI_HUB_ENDPOINT"
    export MERCURY_BASE_URL AI_HUB_ENDPOINT ALERT_EMAIL_ADDRESSES JUMPBOX_ADMIN_USERNAME ISOLATED_ADDRESS_PREFIXES
}

git_commit() {
    local sha dirty=''
    sha="$(git -C "$REPO_ROOT" rev-parse --short=12 HEAD 2>/dev/null || echo unknown)"
    # Only changes to tracked files count: untracked notes or drafts in the
    # checkout don't change what is deployed.
    [[ -n "$(git -C "$REPO_ROOT" status --porcelain --untracked-files=no 2>/dev/null)" ]] && dirty='-dirty'
    echo "$sha$dirty"
}

# --------------------------------------------------------------------------
# State file: one line per step, "step|status|utc|commit". Status is done,
# failed, skipped or waiting. Written atomically.
# --------------------------------------------------------------------------
state_get() {
    [[ -f "$STATE_FILE" ]] || { echo ''; return; }
    awk -F'|' -v s="$1" '$1 == s { st = $2 } END { print st }' "$STATE_FILE"
}

state_line() {
    [[ -f "$STATE_FILE" ]] || return 0
    awk -F'|' -v s="$1" '$1 == s { line = $0 } END { print line }' "$STATE_FILE"
}

state_set() {
    local step="$1" status="$2" tmp
    tmp="$(mktemp "$STATE_DIR/.state.XXXXXX")"
    { [[ -f "$STATE_FILE" ]] && awk -F'|' -v s="$step" '$1 != s' "$STATE_FILE"
      printf '%s|%s|%s|%s\n' "$step" "$status" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "${DEPLOYED_FROM:-$(git_commit)}"
    } >"$tmp"
    mv "$tmp" "$STATE_FILE"
}

# --------------------------------------------------------------------------
# Lock: one run per environment per machine.
# --------------------------------------------------------------------------
acquire_lock() {
    if mkdir "$LOCK_DIR" 2>/dev/null; then
        printf '%s %s %s\n' "$$" "$(hostname)" "$(date -u +%FT%TZ)" >"$LOCK_DIR/owner"
        trap release_lock EXIT
        return
    fi
    local pid host since
    read -r pid host since <"$LOCK_DIR/owner" 2>/dev/null || true
    if [[ "$host" == "$(hostname)" ]] && ! kill -0 "$pid" 2>/dev/null; then
        warn "A previous run (pid $pid, started $since) left its lock behind and is no longer running."
        ask_yes "Remove the stale lock and continue?" || die "Stopped."
        rm -rf "$LOCK_DIR"
        acquire_lock
        return
    fi
    die "Another provisioning run for $ENV holds the lock (pid $pid on $host since $since). Wait for it, or remove $LOCK_DIR if you are sure it is gone."
}

release_lock() { rm -rf "$LOCK_DIR" 2>/dev/null || true; }

# --------------------------------------------------------------------------
# Azure helpers
# --------------------------------------------------------------------------
az_env() { az "$@" --subscription "$SUBSCRIPTION_ID"; }

exists() { "$@" >/dev/null 2>&1; }

signed_in_user() {
    # Sets SIGNED_IN_OID and SIGNED_IN_UPN from the claims of the Azure
    # Resource Manager token az already holds -- no Microsoft Graph call,
    # which the environments' networks (the jump boxes) may not reach.
    local out
    [[ "$(az account show --query user.type -o tsv 2>/dev/null | tr -d '\r')" == user ]] \
        || die "Run 'az login' as yourself (a user, not a service principal or the VM identity)."
    out="$(az account get-access-token --query accessToken -o tsv 2>/dev/null | tr -d '\r' | "$PY" -c '
import base64, json, sys
payload = sys.stdin.read().strip().split(".")[1]
claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
print(claims.get("oid", ""))
print(claims.get("upn") or claims.get("unique_name") or claims.get("preferred_username") or "")
')" || die "Could not read your sign-in token; run 'az login' again."
    SIGNED_IN_OID="$(sed -n 1p <<<"$out")"
    SIGNED_IN_UPN="$(sed -n 2p <<<"$out")"
    [[ -n "$SIGNED_IN_OID" && -n "$SIGNED_IN_UPN" ]] \
        || die "Your sign-in token has no user id; run 'az login' as yourself."
}

# role_assignment_ids <principal-object-id> <role> <scope>: the ids of that
# role assignment at exactly <scope>. Filters by object id rather than using
# --assignee, and skips filling in principal names: both would call Microsoft
# Graph, which the environments' networks may not reach.
role_assignment_ids() {
    az role assignment list --scope "$3" --role "$2" --fill-principal-name false \
        --query "[?principalId=='$1'].id" -o tsv 2>/dev/null | tr -d '\r'
}

# True when this host's own address is in the environment's VNet range,
# i.e. it is the environment's jump box (or another host in that VNet).
in_vnet() {
    "$PY" "$PROVISION_DIR/lib/netcheck.py" local-in "$VNET_ADDRESS_SPACE" >/dev/null 2>&1
}

# wait_until <timeout-seconds> <interval> <description> <command...>
wait_until() {
    local timeout="$1" interval="$2" what="$3"; shift 3
    local deadline=$((SECONDS + timeout))
    until "$@" >/dev/null 2>&1; do
        ((SECONDS < deadline)) || { err "Timed out after ${timeout}s waiting for: $what"; return 1; }
        info "Waiting for: $what (retry in ${interval}s)"
        sleep "$interval"
    done
    ok "$what"
}

# --------------------------------------------------------------------------
# Deployments
# --------------------------------------------------------------------------
# deploy <scope> <name> <bicepparam> [extra az args...]
#   scope: "sub" (subscription scope, location from environment.json) or
#          "group:<resource-group>[@<subscription-id>]".
# Honours WHAT_IF (what-if only) and, in PROD, shows a what-if and asks
# before applying.
deploy() {
    local scope="$1" name="$2" params="$3"; shift 3
    local kind
    local -a target
    local sub="$SUBSCRIPTION_ID"
    case "$scope" in
        sub) kind=sub; target=(--location "$LOCATION") ;;
        group:*)
            local rg="${scope#group:}"
            if [[ "$rg" == *@* ]]; then sub="${rg#*@}"; rg="${rg%@*}"; fi
            kind=group; target=(--resource-group "$rg")
            ;;
        *) die "deploy: unknown scope $scope" ;;
    esac
    [[ -f "$params" ]] || die "Missing parameter file $params"
    params="$(native_path "$params")"
    export DEPLOYED_FROM

    if [[ "${WHAT_IF:-false}" == true && "$kind" == group ]] \
            && [[ "$(az group exists --subscription "$sub" -n "${target[1]}" | tr -d '\r')" != true ]]; then
        warn "What-if skipped for $name: resource group ${target[1]} does not exist yet (created by an earlier step)."
        return 0
    fi
    if [[ "${WHAT_IF:-false}" == true || "$ENV" == prod ]]; then
        info "What-if for deployment $name ($(basename "$params"))"
        if ! run az deployment "$kind" what-if "${target[@]}" --subscription "$sub" --name "$name" \
                --parameters "$params" --exclude-change-types NoChange Ignore "$@"; then
            if [[ "${WHAT_IF:-false}" == true ]]; then
                warn "What-if failed for $name (often because an earlier step has not run yet)."
                return 0
            fi
            die "What-if failed for $name."
        fi
        [[ "${WHAT_IF:-false}" == true ]] && return 0
        ask_typed "Apply these PROD changes for $name?" apply || die "Not applied. Nothing was changed by this step."
    fi

    run az deployment "$kind" create "${target[@]}" --subscription "$sub" --name "$name" \
        --parameters "$params" --output none "$@"
}

# A file path as the az binary expects it (Windows form under Git Bash).
native_path() {
    if command -v cygpath >/dev/null 2>&1; then cygpath -w "$1"; else printf '%s\n' "$1"; fi
}

deployment_succeeded() {
    # deployment_succeeded <resource-group> <name> [subscription]
    local state
    state="$(az deployment group show --subscription "${3:-$SUBSCRIPTION_ID}" -g "$1" -n "$2" \
        --query properties.provisioningState -o tsv 2>/dev/null | tr -d '\r')"
    [[ "$state" == Succeeded ]]
}

provisioning_state_is() {
    # provisioning_state_is <expected> <az show command...>
    # az returns provisioningState at the top level for some types (Log
    # Analytics, storage, Bastion, VMs) and under properties for others.
    local expected="$1"; shift
    local state
    state="$("$@" --query 'provisioningState || properties.provisioningState' -o tsv 2>/dev/null | tr -d '\r')"
    [[ "$state" == "$expected" ]]
}
