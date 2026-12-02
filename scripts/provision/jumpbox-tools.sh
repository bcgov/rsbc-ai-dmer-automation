#!/usr/bin/env bash
# jumpbox-tools.sh -- install what provision.sh needs on a new jump box
# (Ubuntu 24.04): Azure CLI, psql, git, and a Python venv with the
# Document Intelligence / identity / blob packages.
#
# Usage, once per jump box, as the admin user (uses sudo):
#   ./scripts/provision/jumpbox-tools.sh
#   source ~/.venv-provision/bin/activate
#
# Needs outbound HTTPS to the Ubuntu archive, packages.microsoft.com
# (Azure CLI), pypi.org / files.pythonhosted.org. Safe to re-run.

set -Eeuo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

sudo apt-get update
sudo apt-get install -y ca-certificates curl gnupg lsb-release git postgresql-client python3-venv jq

if ! command -v az >/dev/null; then
    curl -sL https://aka.ms/InstallAzureCLIDeb | sudo bash
fi
# Extensions the scripts and the runbook commands use; anything else installs
# itself without prompting.
az config set extension.use_dynamic_install=yes_without_prompt --only-show-errors
for extension in ssh bastion containerapp; do
    az extension add --name "$extension" --upgrade --only-show-errors || true
done
az bicep install --only-show-errors || true

python3 -m venv "$HOME/.venv-provision"
"$HOME/.venv-provision/bin/pip" install --upgrade pip
"$HOME/.venv-provision/bin/pip" install -r "$SCRIPT_DIR/requirements.txt"

cat <<'EOF'

Done. Next:
  source ~/.venv-provision/bin/activate
  az login --use-device-code          # as yourself, not the VM identity
  export LZ_NAMESPACE=<landing-zone namespace>
  ./scripts/provision/provision.sh --env <test|prod> --verify-only
EOF
