# shellcheck shell=bash
# steps.sh -- the provisioning steps, in dependency order.
#
# Each step <name> has:
#   step_<name>    does the work; idempotent (safe to re-run)
#   verify_<name>  read-only check that the step's result is in place
# and an entry in STEPS, STEP_WHERE ("any" = laptop or jump box; "vnet" =
# needs the environment's private network, i.e. its jump box) and STEP_DESC.
# A step may exit 3 to mean "waiting for a manual action" (not a failure).

STEPS=(
    resource_group network log_analytics core runtime_storage key_vault
    bastion jumpbox_vm operator_access
    reachability secrets container_apps_env acr_pull di_processor
    func_intake func_workflow func_driver func_reliability monitoring
    database rules di_model locks verify
)

declare -A STEP_WHERE=(
    [reachability]=vnet [secrets]=vnet [database]=vnet [rules]=vnet
    [di_model]=vnet [verify]=vnet
)

declare -A STEP_DESC=(
    [resource_group]="Resource group rg-rsbc-dmer-<env> (resource-group.bicep)"
    [network]="5 subnets + NSGs in the landing-zone VNet (network.bicep)"
    [log_analytics]="Log Analytics workspace (log-analytics.bicep)"
    [core]="Shared core: storage, Service Bus, Postgres (Entra admin = you), Document Intelligence, di-processor identity (main.bicep, without di-processor)"
    [runtime_storage]="Functions runtime storage account + containers (runtime-storage.bicep)"
    [key_vault]="Key Vault + private endpoint + di-processor read access (key-vault.bicep)"
    [bastion]="Azure Bastion, kept permanently (jumpbox.bicep, Bastion only)"
    [jumpbox_vm]="Jump box VM; prompts for its admin password (jumpbox.bicep, VM only)"
    [operator_access]="Your own data-plane roles: Key Vault Secrets Officer, Storage Blob Data Contributor (data account), Cognitive Services User (DI), Virtual Machine Administrator Login (jump box SSH)"
    [reachability]="Private DNS has the private endpoints; registry, Entra, Mercury, AI Hub and package sites are reachable"
    [secrets]="Key Vault secrets mercury-api-key and azure-openai-api-key (prompted; expiry 89 days; content type)"  # pragma: allowlist secret
    [container_apps_env]="Container Apps environment (container-apps-env.bicep)"
    [acr_pull]="AcrPull for the di-processor identity on the shared tools registry (acr-pull.bicep)"
    [di_processor]="di-processor Container App (main.bicep with di-processor)"
    [func_intake]="Intake Function App, triggers off (intake-processor.bicep)"
    [func_workflow]="Workflow orchestrator Function App, triggers off (workflow-orchestrator.bicep)"
    [func_driver]="Driver orchestrator Function App, triggers off (driver-orchestrator.bicep)"
    [func_reliability]="Reliability Function App, triggers off (reliability.bicep)"
    [monitoring]="Alerts and action group (monitoring.bicep)"
    [database]="Postgres: migrations V0001+, database logins and grants for the 4 Function Apps and di-processor (as DEV)"
    [rules]="Upload rules.json to the data account and register it in rules_version"
    [di_model]="Document Intelligence custom model (copied from the source environment; hand-off)"
    [locks]="CanNotDelete locks on the stateful resources (PROD only: locks.enabled)"
    [verify]="Check everything, run the smoke checks, mark the environment provisioned"
)

step_where() { echo "${STEP_WHERE[$1]:-any}"; }

# --------------------------------------------------------------------------
# Pre-flight (runs at the start of every invocation; read-only unless you
# agree to register a provider/feature or recover a deleted Key Vault)
# --------------------------------------------------------------------------
preflight() {
    step_banner "Pre-flight checks for $ENV"
    local problems=0

    for tool in az git "$PY"; do
        command -v "$tool" >/dev/null || die "Missing tool: $tool"
    done
    az bicep version >/dev/null 2>&1 || run az bicep install
    signed_in_user
    exists az account show --subscription "$SUBSCRIPTION_ID" \
        || die "Your account cannot see subscription $SUBSCRIPTION_ID ($ENV). Check 'az login' and PIM activation."
    local sub_name
    sub_name="$(az account show --subscription "$SUBSCRIPTION_ID" --query name -o tsv | tr -d '\r')"
    DEPLOYED_FROM="$(git_commit)"
    export DEPLOYED_FROM

    info "Environment:    $ENV  (subscription: $sub_name)"
    info "Resource group: $RG   VNet: $VNET_NAME in $VNET_RG"
    info "Signed in as:   $SIGNED_IN_UPN"
    info "Git commit:     $DEPLOYED_FROM"
    info "Host:           $(hostname) ($(in_vnet && echo 'inside the environment network' || echo 'outside the environment network'))"

    # PROD guards (not for the read-only modes)
    if [[ "$ENV" == prod && "${VERIFY_ONLY:-false}" != true && "${WHAT_IF:-false}" != true ]]; then
        [[ "$SKUS_CONFIRMED" == true ]] || die "deployment/prod/environment.json: skusConfirmed is not true."
        if [[ "$DEPLOYED_FROM" == *-dirty && "${FORCE:-false}" != true ]]; then
            die "PROD must be provisioned from a clean checkout (uncommitted changes found). Commit or stash them, or use --force."
        fi
        check_test_provisioned || [[ "${FORCE:-false}" == true ]] \
            || die "TEST is not marked fully provisioned (rg-rsbc-dmer-test tag provisioningStatus=complete). Finish TEST first, or use --force."
    fi

    # Landing-zone VNet and the address ranges we will use
    local space
    space="$(az network vnet show --subscription "$SUBSCRIPTION_ID" -g "$VNET_RG" -n "$VNET_NAME" \
        --query 'addressSpace.addressPrefixes' -o tsv 2>/dev/null | tr -d '\r')" \
        || die "Cannot read VNet $VNET_NAME in $VNET_RG. Is LZ_NAMESPACE right?"
    grep -qx "$VNET_ADDRESS_SPACE" <<<"$space" || die "VNet address space is '$space', VNET_ADDRESS_SPACE is $VNET_ADDRESS_SPACE (fix: export it, or edit/delete $VALUES_FILE)."
    check_subnet_ranges || problems=$((problems + 1))

    check_providers
    check_encryption_at_host
    check_deleted_key_vault
    check_deleted_cognitive_account
    check_storage_names || problems=$((problems + 1))
    check_roles

    ((problems == 0)) || die "Pre-flight found $problems problem(s); see above."
    ok "Pre-flight passed."
}

check_test_provisioned() {
    local test_sub status
    test_sub="$(subscription_id_for test)"
    status="$(az group show --subscription "$test_sub" -n rg-rsbc-dmer-test \
        --query 'tags.provisioningStatus' -o tsv 2>/dev/null | tr -d '\r')"
    [[ "$status" == complete ]]
}

check_subnet_ranges() {
    local existing
    existing="$(az network vnet subnet list --subscription "$SUBSCRIPTION_ID" -g "$VNET_RG" --vnet-name "$VNET_NAME" \
        --query '[].[name, addressPrefix || addressPrefixes[0]]' -o tsv | tr -d '\r')"
    "$PY" - "$existing" <<EOF
import ipaddress, sys
wanted = {
    "$SUBNET_BASTION": "$SUBNET_BASTION_PREFIX", "$SUBNET_PE": "$SUBNET_PE_PREFIX",
    "$SUBNET_INTAKE": "$SUBNET_INTAKE_PREFIX", "$SUBNET_CAE": "$SUBNET_CAE_PREFIX",
    "$SUBNET_ORCH": "$SUBNET_ORCH_PREFIX",
}
existing = dict(line.split("\t") for line in sys.argv[1].splitlines() if line.strip())
bad = 0
for name, prefix in wanted.items():
    if name in existing:
        if existing[name] != prefix:
            print(f"[subnet] {name} exists with {existing[name]}, environment.json says {prefix}"); bad += 1
        continue
    net = ipaddress.ip_network(prefix)
    for other, other_prefix in existing.items():
        if other not in wanted and net.overlaps(ipaddress.ip_network(other_prefix)):
            print(f"[subnet] {name} {prefix} overlaps existing subnet {other} {other_prefix}"); bad += 1
sys.exit(1 if bad else 0)
EOF
}

check_providers() {
    local ns state missing=()
    for ns in Microsoft.App Microsoft.Web Microsoft.DBforPostgreSQL Microsoft.ServiceBus \
              Microsoft.CognitiveServices Microsoft.KeyVault Microsoft.Storage Microsoft.Network \
              Microsoft.Compute Microsoft.OperationalInsights Microsoft.Insights \
              Microsoft.ManagedIdentity Microsoft.AlertsManagement; do
        state="$(az provider show --subscription "$SUBSCRIPTION_ID" -n "$ns" --query registrationState -o tsv 2>/dev/null | tr -d '\r')"
        [[ "$state" == Registered ]] || missing+=("$ns")
    done
    ((${#missing[@]} == 0)) && return 0
    warn "Resource providers not registered: ${missing[*]}"
    [[ "${WHAT_IF:-false}" == true || "${VERIFY_ONLY:-false}" == true ]] && return 0
    ask_yes "Register them now?" || die "The deployments need these providers."
    for ns in "${missing[@]}"; do run az provider register --subscription "$SUBSCRIPTION_ID" -n "$ns" --wait; done
}

check_encryption_at_host() {
    local state
    state="$(az feature show --subscription "$SUBSCRIPTION_ID" --namespace Microsoft.Compute \
        --name EncryptionAtHost --query properties.state -o tsv 2>/dev/null | tr -d '\r')"
    [[ "$state" == Registered ]] && return 0
    warn "Subscription feature Microsoft.Compute/EncryptionAtHost is '$state' (the jump box VM needs it)."
    [[ "${WHAT_IF:-false}" == true || "${VERIFY_ONLY:-false}" == true ]] && return 0
    ask_yes "Register it now? (takes ~10-20 minutes)" || { warn "Not registered; the jumpbox_vm step will fail until it is."; return 0; }
    run az feature register --subscription "$SUBSCRIPTION_ID" --namespace Microsoft.Compute --name EncryptionAtHost -o none
    wait_until 2400 60 "EncryptionAtHost registered" \
        bash -c "[[ \$(az feature show --subscription '$SUBSCRIPTION_ID' --namespace Microsoft.Compute --name EncryptionAtHost --query properties.state -o tsv | tr -d '\r') == Registered ]]"
    run az provider register --subscription "$SUBSCRIPTION_ID" -n Microsoft.Compute --wait
}

check_deleted_key_vault() {
    local deleted
    deleted="$(az keyvault list-deleted --subscription "$SUBSCRIPTION_ID" --resource-type vault \
        --query "[?name=='$KEY_VAULT'].name" -o tsv 2>/dev/null | tr -d '\r')"
    [[ -z "$deleted" ]] && return 0
    warn "Key Vault $KEY_VAULT is soft-deleted (purge protection keeps its name reserved for 90 days)."
    [[ "${WHAT_IF:-false}" == true || "${VERIFY_ONLY:-false}" == true ]] && return 0
    ask_yes "Recover it (restores the vault and its secrets; nothing is deleted)?" \
        || die "The key_vault step cannot create $KEY_VAULT while it is soft-deleted."
    run az keyvault recover --subscription "$SUBSCRIPTION_ID" -n "$KEY_VAULT" -o none
}

check_deleted_cognitive_account() {
    local deleted
    deleted="$(az cognitiveservices account list-deleted --subscription "$SUBSCRIPTION_ID" \
        --query "[?name=='$DOC_INTEL'].name" -o tsv 2>/dev/null | tr -d '\r')"
    [[ -z "$deleted" ]] && return 0
    warn "Document Intelligence account $DOC_INTEL is soft-deleted; the core step cannot recreate it until it is recovered or purged."
    warn "Recover: az cognitiveservices account recover --subscription $SUBSCRIPTION_ID -g $RG -n $DOC_INTEL -l $LOCATION"
    warn "Purge (permanent, deletes its custom models): az cognitiveservices account purge --subscription $SUBSCRIPTION_ID -g $RG -n $DOC_INTEL -l $LOCATION"
    [[ "${WHAT_IF:-false}" == true || "${VERIFY_ONLY:-false}" == true ]] && return 0
    die "Run one of the commands above (your decision), then re-run."
}

check_storage_names() {
    local name ours available bad=0
    for name in "$DATA_STORAGE" "$RUNTIME_STORAGE"; do
        ours="$(az storage account list --subscription "$SUBSCRIPTION_ID" -g "$RG" --query "[?name=='$name'].name" -o tsv 2>/dev/null | tr -d '\r')"
        [[ -n "$ours" ]] && continue
        available="$(az storage account check-name --subscription "$SUBSCRIPTION_ID" -n "$name" --query nameAvailable -o tsv | tr -d '\r')"
        [[ "${available,,}" == true ]] || { err "Storage account name $name is taken elsewhere."; bad=1; }
    done
    return "$bad"
}

check_roles() {
    local roles
    # --include-groups needs Microsoft Graph; where it can't be reached (the
    # jump boxes) the check is skipped rather than reported as missing Owner.
    if ! roles="$(az role assignment list --subscription "$SUBSCRIPTION_ID" --assignee "$SIGNED_IN_OID" --all \
            --include-inherited --include-groups --query '[].roleDefinitionName' -o tsv 2>/dev/null)"; then
        info "Could not check your role assignments from here (Microsoft Graph unreachable); skipping that check."
    elif ! grep -qx 'Owner' <<<"$(tr -d '\r' <<<"$roles" | sort -u)"; then
        warn "You do not appear to hold Owner on the $ENV subscription (roles seen: $(tr '\n' ',' <<<"$roles")). Steps that create role assignments may fail; activate your PIM role if you have one."
    fi
    exists az acr show --subscription "$REGISTRY_SUBSCRIPTION_ID" -g "$REGISTRY_RG" -n "$REGISTRY_NAME" \
        || warn "Cannot read registry $REGISTRY_NAME in the tools subscription; the acr_pull step needs Owner there."
}

# --------------------------------------------------------------------------
# Control-plane steps
# --------------------------------------------------------------------------
step_resource_group() { deploy sub "prov-rg-$ENV" "$PARAMS_DIR/resource-group.bicepparam"; }
verify_resource_group() { exists az group show --subscription "$SUBSCRIPTION_ID" -n "$RG"; }

step_network() { deploy "group:$VNET_RG" "prov-network-$ENV" "$PARAMS_DIR/network.bicepparam"; }
verify_network() {
    local name prefix row
    for pair in "$SUBNET_BASTION=$SUBNET_BASTION_PREFIX" "$SUBNET_PE=$SUBNET_PE_PREFIX" \
                "$SUBNET_INTAKE=$SUBNET_INTAKE_PREFIX" "$SUBNET_CAE=$SUBNET_CAE_PREFIX" "$SUBNET_ORCH=$SUBNET_ORCH_PREFIX"; do
        name="${pair%%=*}" prefix="${pair#*=}"
        row="$(az network vnet subnet show --subscription "$SUBSCRIPTION_ID" -g "$VNET_RG" --vnet-name "$VNET_NAME" -n "$name" \
            --query '[addressPrefix, networkSecurityGroup.id]' -o tsv 2>/dev/null | tr -d '\r' | tr '\n' ' ')"
        [[ "$row" == "$prefix /"* ]] || { err "Subnet $name: expected $prefix with an NSG, found '$row'"; return 1; }
    done
}

step_log_analytics() { deploy "group:$RG" prov-log-analytics "$PARAMS_DIR/log-analytics.bicepparam"; }
verify_log_analytics() {
    provisioning_state_is Succeeded az monitor log-analytics workspace show --subscription "$SUBSCRIPTION_ID" -g "$RG" -n "$LOG_ANALYTICS"
}

# main.bicep: the Postgres Entra admin is the signed-in engineer. Once the
# di_processor step has run, keep deploying with di-processor so a re-run of
# core matches the full template.
main_env() {
    signed_in_user
    export PG_ENTRA_ADMIN_OBJECT_ID="$SIGNED_IN_OID" PG_ENTRA_ADMIN_NAME="$SIGNED_IN_UPN" PG_ENTRA_ADMIN_TYPE=User
    export DEPLOY_DI_PROCESSOR="${1:-false}"
}

step_core() {
    local with_di=false
    [[ "$(state_get di_processor)" == done ]] && with_di=true
    main_env "$with_di"
    info "Postgres, Service Bus Premium and Document Intelligence: this step takes 15-25 minutes."
    deploy "group:$RG" prov-core "$PARAMS_DIR/main.bicepparam"
}
verify_core() {
    local state
    state="$(az postgres flexible-server show --subscription "$SUBSCRIPTION_ID" -g "$RG" -n "$POSTGRES" --query state -o tsv 2>/dev/null | tr -d '\r')"
    [[ "$state" == Ready ]] || { err "Postgres $POSTGRES state '$state'"; return 1; }
    state="$(az servicebus namespace show --subscription "$SUBSCRIPTION_ID" -g "$RG" -n "$SERVICE_BUS" --query status -o tsv 2>/dev/null | tr -d '\r')"
    [[ "$state" == Active ]] || { err "Service Bus $SERVICE_BUS status '$state'"; return 1; }
    local account
    for account in "$DOC_INTEL" ${DOC_INTEL_SHARDS:-}; do
        provisioning_state_is Succeeded az cognitiveservices account show --subscription "$SUBSCRIPTION_ID" -g "$RG" -n "$account" \
            || { err "Document Intelligence $account not Succeeded"; return 1; }
    done
    provisioning_state_is Succeeded az storage account show --subscription "$SUBSCRIPTION_ID" -g "$RG" -n "$DATA_STORAGE" \
        || { err "Storage $DATA_STORAGE not Succeeded"; return 1; }
    exists az identity show --subscription "$SUBSCRIPTION_ID" -g "$RG" -n "$DI_IDENTITY" || { err "Identity $DI_IDENTITY missing"; return 1; }
    exists az postgres flexible-server db show --subscription "$SUBSCRIPTION_ID" -g "$RG" -s "$POSTGRES" -n "$POSTGRES_DB" \
        || { err "Database $POSTGRES_DB missing"; return 1; }
}

step_runtime_storage() { deploy "group:$RG" prov-runtime-storage "$PARAMS_DIR/runtime-storage.bicepparam"; }
verify_runtime_storage() {
    provisioning_state_is Succeeded az storage account show --subscription "$SUBSCRIPTION_ID" -g "$RG" -n "$RUNTIME_STORAGE" || return 1
    local containers c
    containers="$(az storage container-rm list --subscription "$SUBSCRIPTION_ID" -g "$RG" --storage-account "$RUNTIME_STORAGE" --query '[].name' -o tsv | tr -d '\r')"
    for c in raw-dmer reconciliation-reports app-package-intake-processor app-package-workflow-orchestrator \
             app-package-driver-orchestrator app-package-reliability; do
        grep -qx "$c" <<<"$containers" || { err "Container $c missing in $RUNTIME_STORAGE"; return 1; }
    done
}

step_key_vault() { deploy "group:$RG" prov-key-vault "$PARAMS_DIR/key-vault.bicepparam"; }
verify_key_vault() {
    local row
    row="$(az keyvault show --subscription "$SUBSCRIPTION_ID" -g "$RG" -n "$KEY_VAULT" \
        --query '[properties.enableRbacAuthorization, properties.publicNetworkAccess]' -o tsv 2>/dev/null | tr -d '\r' | tr '\n' ' ')"
    [[ "${row,,}" == "true disabled " ]] || { err "Key Vault $KEY_VAULT: RBAC/public access are '$row'"; return 1; }
}

step_bastion() { deploy "group:$RG" prov-bastion "$PARAMS_DIR/bastion.bicepparam"; }
verify_bastion() {
    provisioning_state_is Succeeded az resource show --subscription "$SUBSCRIPTION_ID" -g "$RG" -n "$BASTION" --resource-type Microsoft.Network/bastionHosts
}

jumpbox_setup_state() {
    az vm extension show --subscription "$SUBSCRIPTION_ID" -g "$RG" --vm-name "$JUMPBOX_VM" -n jumpbox-setup \
        --query provisioningState -o tsv 2>/dev/null | tr -d '\r'
}

# Re-run the VM's setup script (the jumpbox-setup CustomScript extension) with
# the same settings jumpbox-vm.bicep gives it, forcing a new run. Settings go
# through files, so no quoting problems; nothing in them is secret.
rerun_jumpbox_setup() {
    local base="https://raw.githubusercontent.com/bcgov/rsbc-ai-dmer-automation/main/scripts"
    local settings protected
    settings="$(mktemp)"; protected="$(mktemp)"
    printf '{"fileUris": ["%s/deployment/jumpbox-setup.sh"]}' "$base" >"$settings"
    printf '{"commandToExecute": "bash jumpbox-setup.sh '"'"'%s'"'"' '"'"'%s/debug/sb_queue_viewer.py'"'"'"}' \
        "$JUMPBOX_ADMIN" "$base" >"$protected"
    run az vm extension set --subscription "$SUBSCRIPTION_ID" -g "$RG" --vm-name "$JUMPBOX_VM" \
        --name CustomScript --publisher Microsoft.Azure.Extensions --version 2.1 \
        --extension-instance-name jumpbox-setup \
        --settings "@$(native_path "$settings")" --protected-settings "@$(native_path "$protected")" \
        --force-update -o none
    local rc=$?
    rm -f "$settings" "$protected"
    return "$rc"
}

step_jumpbox_vm() {
    if exists az vm show --subscription "$SUBSCRIPTION_ID" -g "$RG" -n "$JUMPBOX_VM" && [[ "${FORCE:-false}" != true ]]; then
        if [[ "$(jumpbox_setup_state)" == Failed ]]; then
            warn "Jump box $JUMPBOX_VM exists but its setup script failed; running the setup again (a few minutes)."
            [[ "${WHAT_IF:-false}" == true ]] && return 0
            rerun_jumpbox_setup
            return
        fi
        info "Jump box $JUMPBOX_VM already exists; not redeploying (its admin password cannot be changed by a deployment). Use --force to re-apply the template with the same password."
        return 0
    fi
    [[ "${WHAT_IF:-false}" == true ]] && { export JUMPBOX_ADMIN_PASSWORD='WhatIf-Placeholder-1'; deploy "group:$RG" prov-jumpbox-vm "$PARAMS_DIR/jumpbox-vm.bicepparam"; return; }  # pragma: allowlist secret
    info "Choose the jump box's local admin password ($JUMPBOX_ADMIN). It is not stored anywhere: keep it in your password manager."
    local password
    while true; do
        read_secret password "Jump box admin password (12+ chars, 3 of: upper, lower, digit, symbol)"
        if "$PY" -c '
import re, sys
p = sys.stdin.read()
classes = sum(bool(re.search(r, p)) for r in (r"[a-z]", r"[A-Z]", r"[0-9]", r"[^A-Za-z0-9]"))
sys.exit(0 if len(p) >= 12 and classes >= 3 else 1)' < <(printf '%s' "$password"); then
            break
        fi
        warn "That password does not meet Azure's rules; try again."
    done
    export JUMPBOX_ADMIN_PASSWORD="$password"
    unset password
    deploy "group:$RG" prov-jumpbox-vm "$PARAMS_DIR/jumpbox-vm.bicepparam"
    unset JUMPBOX_ADMIN_PASSWORD
}
verify_jumpbox_vm() {
    provisioning_state_is Succeeded az vm show --subscription "$SUBSCRIPTION_ID" -g "$RG" -n "$JUMPBOX_VM" || return 1
    local bad
    bad="$(az vm extension list --subscription "$SUBSCRIPTION_ID" -g "$RG" --vm-name "$JUMPBOX_VM" \
        --query "[?provisioningState!='Succeeded'].name" -o tsv | tr -d '\r')"
    [[ -z "$bad" ]] || { err "Jump box extensions not Succeeded: $bad"; return 1; }
}

# The engineer's own data-plane access (Owner has none): set secrets, upload
# rules, authorize the model copy. Remove later with --revoke-operator-access.
OPERATOR_ROLES=(
    "Key Vault Secrets Officer|Microsoft.KeyVault/vaults|KEY_VAULT"
    "Storage Blob Data Contributor|Microsoft.Storage/storageAccounts|DATA_STORAGE"
    "Cognitive Services User|Microsoft.CognitiveServices/accounts|DOC_INTEL"
    "Virtual Machine Administrator Login|Microsoft.Compute/virtualMachines|JUMPBOX_VM"
)
operator_scope() { echo "/subscriptions/$SUBSCRIPTION_ID/resourceGroups/$RG/providers/$1/${!2}"; }

step_operator_access() {
    signed_in_user
    local entry role type var scope
    for entry in "${OPERATOR_ROLES[@]}"; do
        IFS='|' read -r role type var <<<"$entry"
        scope="$(operator_scope "$type" "$var")"
        if [[ -n "$(role_assignment_ids "$SIGNED_IN_OID" "$role" "$scope")" ]]; then
            info "Already have '$role' on ${!var}"
            continue
        fi
        [[ "${WHAT_IF:-false}" == true ]] && { info "Would grant you '$role' on ${!var}"; continue; }
        run az role assignment create --assignee-object-id "$SIGNED_IN_OID" --assignee-principal-type User \
            --role "$role" --scope "$scope" -o none
    done
    info "Role assignments can take a few minutes to apply."
}
verify_operator_access() {
    signed_in_user
    local entry role type var
    for entry in "${OPERATOR_ROLES[@]}"; do
        IFS='|' read -r role type var <<<"$entry"
        [[ -n "$(role_assignment_ids "$SIGNED_IN_OID" "$role" "$(operator_scope "$type" "$var")")" ]] \
            || { err "You do not have '$role' on ${!var}"; return 1; }
    done
}

revoke_operator_access() {
    signed_in_user
    local entry role type var ids
    for entry in "${OPERATOR_ROLES[@]}"; do
        IFS='|' read -r role type var <<<"$entry"
        ids="$(role_assignment_ids "$SIGNED_IN_OID" "$role" "$(operator_scope "$type" "$var")")"
        [[ -n "$ids" ]] || { info "No '$role' on ${!var} to remove"; continue; }
        # shellcheck disable=SC2086 # one id per word
        run az role assignment delete --ids $ids || true
    done
}

# --------------------------------------------------------------------------
# Inside the network: reachability and secrets
# --------------------------------------------------------------------------
netcheck() { "$PY" "$PROVISION_DIR/lib/netcheck.py" "$@"; }

private_hosts() {
    echo "$KEY_VAULT.vault.azure.net"
    echo "$DATA_STORAGE.blob.core.windows.net"
    echo "$RUNTIME_STORAGE.blob.core.windows.net"
    echo "$RUNTIME_STORAGE.queue.core.windows.net"
    echo "$RUNTIME_STORAGE.table.core.windows.net"
    echo "$SERVICE_BUS.servicebus.windows.net"
    echo "$POSTGRES_HOST"
    echo "$DOC_INTEL.cognitiveservices.azure.com"
    # The extra di-processor shards' OCR accounts (diProcessorShards).
    local shard
    for shard in ${DOC_INTEL_SHARDS:-}; do
        echo "$shard.cognitiveservices.azure.com"
    done
}

outbound_hosts() {
    local host
    for url in "$MERCURY_TOKEN_URL" "$OPENAI_ENDPOINT"; do
        host="${url#*://}"; echo "${host%%/*}"
    done
    printf '%s\n' login.microsoftonline.com management.azure.com mcr.microsoft.com \
        packages.microsoft.com pypi.org files.pythonhosted.org raw.githubusercontent.com github.com
}

step_reachability() {
    local host failures=()
    info "Waiting for the platform's private DNS records (can take up to 30 minutes after a private endpoint is created)."
    while read -r host; do
        wait_until 1800 30 "$host resolves inside $VNET_ADDRESS_SPACE" netcheck in-range "$host" "$VNET_ADDRESS_SPACE" \
            || failures+=("private DNS: $host")
    done < <(private_hosts)
    netcheck tcp "$POSTGRES_HOST" 5432 || failures+=("tcp 5432: $POSTGRES_HOST")
    netcheck tcp "$KEY_VAULT.vault.azure.net" 443 || failures+=("tcp 443: $KEY_VAULT.vault.azure.net")

    # The shared registry lives in the tools VNet: it must resolve privately and be reachable.
    for host in "$REGISTRY_SERVER" "$REGISTRY_NAME.$LOCATION.data.azurecr.io"; do
        netcheck is-private "$host" || failures+=("registry DNS (should be private): $host")
        netcheck tls "$host" || failures+=("registry 443 (platform firewall): $host")
    done
    while read -r host; do
        netcheck tls "$host" || failures+=("outbound 443 (platform firewall): $host")
    done < <(outbound_hosts)

    if ((${#failures[@]})); then
        err "Not reachable from this environment yet:"
        printf '  - %s\n' "${failures[@]}" >&2
        err "Ask the platform team to allow these from $VNET_ADDRESS_SPACE (firewall) or to add the private DNS records, then re-run --from-step reachability."
        return 1
    fi
}
verify_reachability() {
    local host
    while read -r host; do netcheck in-range "$host" "$VNET_ADDRESS_SPACE" >/dev/null || return 1; done < <(private_hosts)
    netcheck tls "$REGISTRY_SERVER" >/dev/null
}

SECRETS=(
    "mercury-api-key|Mercury API key for this environment"
    "azure-openai-api-key|AI Services Hub API key for this environment"
)
SECRET_MIN_DAYS_LEFT=14

secret_days_left() {
    # Prints days until expiry, "none" if no expiry, or nothing if missing/disabled.
    local enabled expires
    enabled="$(az keyvault secret show --vault-name "$KEY_VAULT" -n "$1" --query attributes.enabled -o tsv 2>/dev/null | tr -d '\r')" || return 0
    [[ "${enabled,,}" == true ]] || return 0
    expires="$(az keyvault secret show --vault-name "$KEY_VAULT" -n "$1" --query attributes.expires -o tsv 2>/dev/null | tr -d '\r')"
    [[ -z "$expires" || "$expires" == None ]] && { echo none; return; }
    echo $(( ($(date -u -d "$expires" +%s) - $(date -u +%s)) / 86400 ))
}

step_secrets() {
    local entry name label days value expires
    for entry in "${SECRETS[@]}"; do
        IFS='|' read -r name label <<<"$entry"
        days="$(secret_days_left "$name")"
        if [[ -n "$days" && "${ROTATE_SECRETS:-false}" != true ]]; then
            if [[ "$days" == none || "$days" -ge "$SECRET_MIN_DAYS_LEFT" ]]; then
                info "Secret $name already set (expires in $days days); keeping it. Use --rotate-secrets to set a new value."
                continue
            fi
            warn "Secret $name expires in $days days."
            ask_yes "Set a new value for $name now?" || continue
        fi
        [[ "${WHAT_IF:-false}" == true ]] && { info "Would prompt for and set $name"; continue; }
        read_secret value "$label"
        expires="$(date -u -d '+89 days' +%Y-%m-%dT%H:%M:%SZ)"
        printf '%s' "$value" | az keyvault secret set --vault-name "$KEY_VAULT" -n "$name" \
            --file /dev/stdin --encoding utf-8 --content-type text/plain --expires "$expires" --output none
        unset value
        ok "Set $name (expires $expires)."
    done
}
verify_secrets() {
    local entry name days
    for entry in "${SECRETS[@]}"; do
        name="${entry%%|*}"
        days="$(secret_days_left "$name")"
        [[ -n "$days" ]] || { err "Secret $name missing or disabled"; return 1; }
        [[ "$days" == none || "$days" -ge 1 ]] || { err "Secret $name has expired"; return 1; }
        [[ "$days" == none || "$days" -ge "$SECRET_MIN_DAYS_LEFT" ]] || warn "Secret $name expires in $days days: rotate it (--only-step secrets --rotate-secrets)."
    done
}

# --------------------------------------------------------------------------
# Container Apps, registry access, di-processor
# --------------------------------------------------------------------------
step_container_apps_env() { deploy "group:$RG" prov-container-apps-env "$PARAMS_DIR/container-apps-env.bicepparam"; }
verify_container_apps_env() {
    provisioning_state_is Succeeded az resource show --subscription "$SUBSCRIPTION_ID" -g "$RG" -n "$CAE" --resource-type Microsoft.App/managedEnvironments
}

di_principal_id() {
    az identity show --subscription "$SUBSCRIPTION_ID" -g "$RG" -n "$DI_IDENTITY" --query principalId -o tsv | tr -d '\r'
}
registry_id() {
    echo "/subscriptions/$REGISTRY_SUBSCRIPTION_ID/resourceGroups/$REGISTRY_RG/providers/Microsoft.ContainerRegistry/registries/$REGISTRY_NAME"
}

step_acr_pull() {
    DI_PROCESSOR_PRINCIPAL_ID="$(di_principal_id 2>/dev/null || true)"
    if [[ -z "$DI_PROCESSOR_PRINCIPAL_ID" ]]; then
        [[ "${WHAT_IF:-false}" == true ]] && { warn "What-if skipped: $DI_IDENTITY does not exist yet (core step)."; return 0; }
        die "Identity $DI_IDENTITY not found (run the core step first)."
    fi
    export DI_PROCESSOR_PRINCIPAL_ID
    deploy "group:$REGISTRY_RG@$REGISTRY_SUBSCRIPTION_ID" "prov-acr-pull-$ENV" "$PARAMS_DIR/acr-pull.bicepparam"
}
verify_acr_pull() {
    [[ -n "$(role_assignment_ids "$(di_principal_id)" AcrPull "$(registry_id)")" ]]
}

step_di_processor() {
    main_env true
    deploy "group:$RG" prov-di-processor "$PARAMS_DIR/main.bicepparam"
}
verify_di_processor() {
    # Every di-processor app: the first plus one per extra shard
    # (containerApps.diProcessorShards), each with a ready revision.
    local app revision
    for app in ${DI_CONTAINER_APPS:-$DI_CONTAINER_APP}; do
        provisioning_state_is Succeeded az resource show --subscription "$SUBSCRIPTION_ID" -g "$RG" -n "$app" --resource-type Microsoft.App/containerApps || return 1
        revision="$(az resource show --subscription "$SUBSCRIPTION_ID" -g "$RG" -n "$app" --resource-type Microsoft.App/containerApps --query properties.latestReadyRevisionName -o tsv | tr -d '\r')"
        [[ -n "$revision" ]] || { err "$app has no ready revision (image pull or Key Vault secret reference failing?)"; return 1; }
    done
}

# --------------------------------------------------------------------------
# Function Apps (deployed with triggers off unless TRIGGERS_ENABLED=true)
# --------------------------------------------------------------------------
# The Function App templates name their inner deployments after this one with
# up to 43 more characters, and Azure allows 64: keep these names <= 21.
deploy_function_app() {
    local template="$1" app="$2" name="$3"
    [[ -n "${TRIGGERS_ENABLED:-}" ]] && export TRIGGERS_ENABLED && info "TRIGGERS_ENABLED=$TRIGGERS_ENABLED for $app"
    deploy "group:$RG" "$name" "$PARAMS_DIR/$template.bicepparam"
}
verify_function_app() {
    local state
    state="$(az functionapp show --subscription "$SUBSCRIPTION_ID" -g "$RG" -n "$1" --query 'state || properties.state' -o tsv 2>/dev/null | tr -d '\r')"
    [[ "$state" == Running ]] || { err "Function App $1 state '$state'"; return 1; }
}
step_func_intake() { deploy_function_app intake-processor "$FUNC_INTAKE" prov-func-intake; }
step_func_workflow() { deploy_function_app workflow-orchestrator "$FUNC_WORKFLOW" prov-func-workflow; }
step_func_driver() { deploy_function_app driver-orchestrator "$FUNC_DRIVER" prov-func-driver; }
step_func_reliability() { deploy_function_app reliability "$FUNC_RELIABILITY" prov-func-reliability; }
verify_func_intake() { verify_function_app "$FUNC_INTAKE"; }
verify_func_workflow() { verify_function_app "$FUNC_WORKFLOW"; }
verify_func_driver() { verify_function_app "$FUNC_DRIVER"; }
verify_func_reliability() { verify_function_app "$FUNC_RELIABILITY"; }

# Alert recipients are kept out of the (public) repo: ALERT_EMAIL_ADDRESSES
# (load_runtime_values), comma-separated.
step_monitoring() {
    local address
    IFS=',' read -ra addresses <<<"$ALERT_EMAIL_ADDRESSES"
    for address in "${addresses[@]}"; do
        address="${address// /}"
        [[ "$address" =~ ^[^@[:space:]]+@[^@[:space:]]+\.[^@[:space:]]+$ ]] || die "Not an email address: '$address'"
    done
    info "Alert recipients: ${#addresses[@]} address(es)."
    export ALERT_EMAIL_ADDRESSES
    deploy "group:$RG" prov-monitoring "$PARAMS_DIR/monitoring.bicepparam"
}
verify_monitoring() { deployment_succeeded "$RG" prov-monitoring; }

# --------------------------------------------------------------------------
# Database: migrations, logins, grants (as DEV)
# --------------------------------------------------------------------------
pg_session() {
    command -v psql >/dev/null || die "psql not found: run scripts/provision/jumpbox-tools.sh on this jump box."
    signed_in_user
    local admins
    admins="$(az postgres flexible-server microsoft-entra-admin list --subscription "$SUBSCRIPTION_ID" -g "$RG" -s "$POSTGRES" \
        --query '[].objectId' -o tsv 2>/dev/null | tr -d '\r')"
    grep -qx "$SIGNED_IN_OID" <<<"$admins" \
        || die "You are not a Microsoft Entra admin of $POSTGRES. Re-run the core step as yourself (it adds the signed-in engineer)."
    PGPASSWORD="$(az account get-access-token --resource-type oss-rdbms --query accessToken -o tsv | tr -d '\r')"
    export PGHOST="$POSTGRES_HOST" PGUSER="$SIGNED_IN_UPN" PGSSLMODE=require PGPASSWORD PGCONNECT_TIMEOUT=15
}
psql_db() { local db="$1"; shift; psql -X -q -v ON_ERROR_STOP=1 -d "$db" "$@"; }
psql_value() { psql -X -q -t -A -v ON_ERROR_STOP=1 -d "$1" -c "$2"; }

MIGRATIONS_DIR_REL=database/migrations
APP_ROLES_SQL=services/intake-processor/roles.sql
APP_PRINCIPAL_SQL=services/intake-processor/create-principal.sql
DI_ROLES_SQL=services/di-processor/roles.sql
DI_PRINCIPAL_SQL=services/di-processor/create-principal.sql

step_database() {
    pg_session
    # As in DEV, no record of applied migrations is kept: every migration is
    # written to be re-runnable (IF NOT EXISTS / IF EXISTS / guarded DO
    # blocks), so all of them are applied in order on every run, each in its
    # own transaction. A new migration must keep that property.
    local file
    for file in "$REPO_ROOT/$MIGRATIONS_DIR_REL"/V*.sql; do
        info "Applying $(basename "$file")"
        psql_db "$POSTGRES_DB" -1 -f "$file"
    done

    # Logins (in the server's default database) and grants (in dmer), exactly as DEV.
    local app
    for app in $FUNC_APPS; do
        if [[ -z "$(psql_value postgres "SELECT 1 FROM pg_roles WHERE rolname = '$app'")" ]]; then
            psql_db postgres -v function_app_name="$app" -f "$REPO_ROOT/$APP_PRINCIPAL_SQL"
        fi
        psql_db "$POSTGRES_DB" -v function_app_name="$app" -f "$REPO_ROOT/$APP_ROLES_SQL"
    done
    if [[ -z "$(psql_value postgres "SELECT 1 FROM pg_roles WHERE rolname = '$DI_IDENTITY'")" ]]; then
        psql_db postgres -v identity_name="$DI_IDENTITY" -f "$REPO_ROOT/$DI_PRINCIPAL_SQL"
    fi
    psql_db "$POSTGRES_DB" -v identity_name="$DI_IDENTITY" -f "$REPO_ROOT/$DI_ROLES_SQL"
}
verify_database() {
    pg_session
    local tables role
    # V0001-V0013 leave 13 tables (as DEV) and V0013's index.
    tables="$(psql_value "$POSTGRES_DB" "SELECT count(*) FROM pg_tables WHERE schemaname = 'public'")" || return 1
    [[ "$tables" == 13 ]] || { err "Expected 13 tables in $POSTGRES_DB (as DEV), found $tables"; return 1; }
    [[ "$(psql_value "$POSTGRES_DB" "SELECT 1 FROM pg_indexes WHERE indexname = 'ix_dmer_document_first_seen_at'")" == 1 ]] \
        || { err "Latest migration (V0013) not applied"; return 1; }
    for role in $FUNC_APPS "$DI_IDENTITY"; do
        [[ "$(psql_value "$POSTGRES_DB" "SELECT has_table_privilege('$role', 'dmer_document', 'INSERT')")" == t ]] \
            || { err "Role $role cannot insert into dmer_document"; return 1; }
    done
}

# --------------------------------------------------------------------------
# Rules: the file as committed (not the working tree), then its version row
# --------------------------------------------------------------------------
rules_blob_url() { echo "https://$DATA_STORAGE.blob.core.windows.net/rules/active/rules.json"; }

step_rules() {
    pg_session
    local tmp checksum row
    tmp="$(mktemp)"; trap 'rm -f "$tmp"' RETURN
    git -C "$REPO_ROOT" show "HEAD:$RULES_FILE" >"$tmp"
    checksum="$(sha256sum "$tmp" | cut -c1-64)"
    info "rules.json at $DEPLOYED_FROM: sha256 $checksum, version $RULES_VERSION"

    row="$(psql_value "$POSTGRES_DB" "SELECT checksum FROM rules_version WHERE version = '$RULES_VERSION'")"
    if [[ -z "$row" ]]; then
        psql_db "$POSTGRES_DB" -c "INSERT INTO rules_version (version, blob_url, checksum, activated_at, activated_by)
            VALUES ('$RULES_VERSION', '$(rules_blob_url)', '$checksum', now(), 'provision.sh $DEPLOYED_FROM')"
    elif [[ "$row" != "$checksum" ]]; then
        die "rules_version $RULES_VERSION is registered with a different file (checksum $row). A changed rules.json needs a new version: set rules.version in environment.json (e.g. ${RULES_VERSION%.*}.N)."
    fi

    run az storage blob upload --auth-mode login --account-name "$DATA_STORAGE" --container-name rules \
        --name active/rules.json --file "$tmp" --overwrite --content-type application/json -o none
}
verify_rules() {
    pg_session
    local tmp checksum row
    tmp="$(mktemp)"; trap 'rm -f "$tmp"' RETURN
    az storage blob download --auth-mode login --account-name "$DATA_STORAGE" --container-name rules \
        --name active/rules.json --file "$tmp" -o none 2>/dev/null || { err "rules/active/rules.json missing"; return 1; }
    checksum="$(sha256sum "$tmp" | cut -c1-64)"
    row="$(psql_value "$POSTGRES_DB" "SELECT version FROM rules_version WHERE checksum = '$checksum'")"
    [[ -n "$row" ]] || { err "The uploaded rules.json (sha256 $checksum) has no rules_version row: the Rule Engine would refuse to evaluate."; return 1; }
    info "Active rules: version $row"
}

# --------------------------------------------------------------------------
# Document Intelligence custom model: copy hand-off between isolated envs
# --------------------------------------------------------------------------
DI_TOOL=scripts/ci/document_intelligence_model.py

di_source_env() { [[ "$ENV" == test ]] && echo dev || echo test; }
di_source_endpoint() { echo "https://di-rsbc-dmer-shared-$(di_source_env)-$INSTANCE.cognitiveservices.azure.com/"; }

# The authorization file's expiry (UTC), if it exists and has 15+ minutes left;
# empty otherwise.
auth_expiry() {
    [[ -f "$1" ]] || return 0
    "$PY" - "$1" <<'EOF' 2>/dev/null || true
import json, sys
from datetime import datetime, timedelta, timezone
expiry = json.load(open(sys.argv[1], encoding="utf-8")).get("expirationDateTime", "")
when = datetime.fromisoformat(expiry.replace("Z", "+00:00"))
if when - datetime.now(timezone.utc) > timedelta(minutes=15):
    print(when.strftime("%Y-%m-%d %H:%M"))
EOF
}

di_status() { timeout 180 "$PY" "$REPO_ROOT/$DI_TOOL" status --endpoint "$DOC_INTEL_ENDPOINT" --model-id "$DI_MODEL_ID"; }

step_di_model() {
    "$PY" -c 'import azure.ai.documentintelligence, azure.identity, azure.storage.blob' 2>/dev/null \
        || die "Python packages missing: run scripts/provision/jumpbox-tools.sh, then 'source ~/.venv-provision/bin/activate'."
    local authfile="$STATE_DIR/di-copy-authorization-$ENV.json"
    if di_status; then
        rm -f "$authfile"
        return 0
    fi
    # An authorization is short-lived (about an hour): reuse it only while it
    # has at least 15 minutes left, otherwise ask for a new one.
    local expires
    expires="$(auth_expiry "$authfile")"
    if [[ -z "$expires" ]]; then
        "$PY" "$REPO_ROOT/$DI_TOOL" authorize-copy --target-endpoint "$DOC_INTEL_ENDPOINT" \
            --model-id "$DI_MODEL_ID" --output "$authfile"
        expires="$(auth_expiry "$authfile")"
    fi
    warn "Model $DI_MODEL_ID is not in $DOC_INTEL yet. Hand-off needed (the file is a one-off credential; do not paste it in chat or tickets):"
    cat >&2 <<EOF

  1. Copy $authfile
     to the $(di_source_env | tr '[:lower:]' '[:upper:]') jump box (see RUNBOOK.md, "Model copy hand-off").
  2. On that jump box, from the repo root (with the provisioning venv active):
       python3 $DI_TOOL copy-authorized \\
           --endpoint $(di_source_endpoint) \\
           --model-id $DI_MODEL_ID --authorization <path-to-the-file>
     then delete the file there.
  3. Back here:  ./scripts/provision/provision.sh --env $ENV --from-step di_model

  The authorization expires at ${expires:-an unknown time} (UTC); finish steps 1-2 before then.
  If it expires first, just re-run step 3: a new one is created.
EOF
    exit 3
}
verify_di_model() { di_status; }

# --------------------------------------------------------------------------
# Locks (PROD) and final verification
# --------------------------------------------------------------------------
step_locks() {
    if [[ "$LOCKS_ENABLED" != true ]]; then
        info "locks.enabled is false for $ENV; no locks."
        return 0
    fi
    deploy "group:$RG" prov-locks "$PARAMS_DIR/locks.bicepparam"
}
verify_locks() {
    [[ "$LOCKS_ENABLED" != true ]] && return 0
    local count
    count="$(az lock list --subscription "$SUBSCRIPTION_ID" -g "$RG" --query "[?name=='lock-cannotdelete'] | length(@)" -o tsv | tr -d '\r')"
    [[ "$count" -ge 5 ]] || { err "Expected 5 CanNotDelete locks, found $count"; return 1; }
}

# Read-only smoke checks of the deployed environment (also smoke-test.sh).
smoke_checks() {
    local failures=0 app unresolved functions host
    for app in $FUNC_APPS; do
        netcheck in-range "$app.azurewebsites.net" "$VNET_ADDRESS_SPACE" >/dev/null \
            || { err "$app.azurewebsites.net does not resolve to its private endpoint"; failures=$((failures + 1)); }
        unresolved="$(az rest --method get \
            --url "https://management.azure.com/subscriptions/$SUBSCRIPTION_ID/resourceGroups/$RG/providers/Microsoft.Web/sites/$app/config/configreferences/appsettings?api-version=2023-12-01" \
            --query "value[?properties.status!='Resolved'].name" -o tsv 2>/dev/null | tr -d '\r')"
        [[ -z "$unresolved" ]] || { err "$app: Key Vault references not resolved: $unresolved"; failures=$((failures + 1)); }
        local token_url
        token_url="$(az functionapp config appsettings list --subscription "$SUBSCRIPTION_ID" -g "$RG" -n "$app" \
            --query "[?name=='MERCURY_AUTH_TOKEN_URL'].value | [0]" -o tsv 2>/dev/null | tr -d '\r')"
        [[ "$token_url" == "$MERCURY_TOKEN_URL" ]] \
            || { err "$app: MERCURY_AUTH_TOKEN_URL does not match MERCURY_BASE_URL given to this run"; failures=$((failures + 1)); }
        functions="$(az functionapp function list --subscription "$SUBSCRIPTION_ID" -g "$RG" -n "$app" --query 'length(@)' -o tsv 2>/dev/null | tr -d '\r')"
        [[ "${functions:-0}" -gt 0 ]] && info "$app: $functions functions deployed" || info "$app: no code deployed yet (expected before the code deploy)"
    done
    local queue
    for queue in dmer-ingest dmer-raw dmer-extracted driver-decision; do
        exists az servicebus queue show --subscription "$SUBSCRIPTION_ID" -g "$RG" --namespace-name "$SERVICE_BUS" -n "$queue" \
            || { err "Service Bus queue $queue missing"; failures=$((failures + 1)); }
    done
    host="${MERCURY_TOKEN_URL#*://}"; host="${host%%/*}"
    netcheck tls "$host" >/dev/null || { err "Mercury ($host) not reachable"; failures=$((failures + 1)); }
    host="${OPENAI_ENDPOINT#*://}"; host="${host%%/*}"
    netcheck tls "$host" >/dev/null || { err "AI Hub ($host) not reachable"; failures=$((failures + 1)); }
    return "$failures"
}

step_verify() {
    local name failed=0
    for name in "${STEPS[@]}"; do
        [[ "$name" == verify ]] && continue
        if ( set -e; "verify_$name" ) >/dev/null; then ok "verified: $name"; else err "check failed: $name"; failed=$((failed + 1)); fi
    done
    ( set -e; smoke_checks ) || failed=$((failed + 1))
    ((failed == 0)) || die "$failed check(s) failed; the environment is not marked provisioned."
    if verify_verify; then
        ok "$RG is already marked provisioningStatus=complete."
        return 0
    fi
    # Tagging is an Azure Resource Manager write, which needs an MFA sign-in;
    # where that isn't allowed (the jump boxes), print it for the laptop.
    if ! az tag update --resource-id "/subscriptions/$SUBSCRIPTION_ID/resourceGroups/$RG" --operation merge \
            --tags "provisioningStatus=complete" "provisionedCommit=$DEPLOYED_FROM" \
            "provisionedAt=$(date -u +%Y-%m-%dT%H:%M:%SZ)" -o none; then
        err "Every check passed, but $RG could not be tagged from here (an Azure change needs an MFA sign-in)."
        err "From your laptop, run:"
        err "  MSYS_NO_PATHCONV=1 az tag update --resource-id /subscriptions/$SUBSCRIPTION_ID/resourceGroups/$RG --operation merge --tags provisioningStatus=complete provisionedCommit=$DEPLOYED_FROM provisionedAt=$(date -u +%Y-%m-%dT%H:%M:%SZ)"
        err "then, here: ./scripts/provision/provision.sh --env $ENV --only-step verify"
        return 1
    fi
}
verify_verify() {
    [[ "$(az group show --subscription "$SUBSCRIPTION_ID" -n "$RG" --query tags.provisioningStatus -o tsv 2>/dev/null | tr -d '\r')" == complete ]]
}
