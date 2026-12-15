#!/usr/bin/env python3
"""Print an environment's settings and derived resource names as shell assignments.

Usage: envinfo.py <deployment/<env>/environment.json> <landing-zone namespace>

Reads the environment's single source of truth and derives every resource name
the same way infrastructure/bicep/modules/shared/environment.bicep and
naming.bicep do, so the provisioning scripts check and act on exactly the
names the templates create. Output is `NAME='value'` lines for `eval`.

Also checks the file is complete: exits 2 (with the offending keys on stderr)
when any value still starts with __SET_ME__. Keys starting with "_" are notes
and are not checked.

Not in environment.json (the repo is public) and so not printed here: the
subscription IDs (common.sh looks them up by name), the Mercury / AI Hub
URLs, the address ranges and the jump box admin name (common.sh
load_private_values / load_runtime_values).
"""

from __future__ import annotations

import json
import shlex
import sys


def region_abbreviation(location: str) -> str:
    return {"canadacentral": "cac", "canadaeast": "cae"}.get(location, location)


def resource_name(abbreviation: str, service: str, env: str, instance: str) -> str:
    return f"{abbreviation}-rsbc-dmer-{service}-{env}-{instance}"


def unset_values(node: object, path: str = "") -> list[str]:
    """Paths of values still set to a __SET_ME__ placeholder (notes skipped)."""
    found: list[str] = []
    if isinstance(node, dict):
        for key, value in node.items():
            if not key.startswith("_"):
                found += unset_values(value, f"{path}.{key}" if path else key)
    elif isinstance(node, list):
        for index, value in enumerate(node):
            found += unset_values(value, f"{path}[{index}]")
    elif isinstance(node, str) and node.startswith("__SET_ME__"):
        found.append(path)
    return found


def main() -> int:
    env_file, namespace = sys.argv[1], sys.argv[2]
    with open(env_file, encoding="utf-8") as handle:
        cfg = json.load(handle)

    missing = unset_values(cfg)
    if missing:
        print("Values still to fill in: " + ", ".join(missing), file=sys.stderr)
        return 2

    env, loc, inst = cfg["environment"], cfg["location"], cfg["instance"]
    region = region_abbreviation(loc)
    net = cfg["network"]
    registry = cfg["containerApps"]["registry"]
    funcs = {
        "INTAKE": f"func-rsbc-dmer-intake-processor-{env}",
        "WORKFLOW": f"func-rsbc-dmer-workflow-orchestrator-{env}",
        "DRIVER": f"func-rsbc-dmer-driver-orchestrator-{env}",
        "RELIABILITY": f"func-rsbc-dmer-reliability-{env}",
    }

    values = {
        "ENV": env,
        "LOCATION": loc,
        "INSTANCE": inst,
        "RG": cfg["resourceGroup"],
        "VNET_RG": net["vnetResourceGroup"].replace("{namespace}", namespace),
        "VNET_NAME": net["vnetName"].replace("{namespace}", namespace),
        "SUBNET_BASTION": "AzureBastionSubnet",
        "SUBNET_PE": f"snet-rsbc-dmer-pe-{env}-{inst}",
        "SUBNET_INTAKE": f"snet-rsbc-dmer-intake-processor-{env}",
        "SUBNET_CAE": f"snet-rsbc-dmer-cae-{env}",
        "SUBNET_ORCH": f"snet-rsbc-dmer-orchestrator-{env}",
        "DATA_STORAGE": f"stdmer{env}{region}{inst}".lower(),
        "RUNTIME_STORAGE": f"stdmerrt{env}{region}{inst}".lower(),
        "KEY_VAULT": f"kv-rsbc-dmer-{env}-{inst}",
        "SERVICE_BUS": resource_name("sb", "shared", env, inst),
        "POSTGRES": resource_name("psql", "shared", env, inst),
        "POSTGRES_HOST": f"{resource_name('psql', 'shared', env, inst)}.postgres.database.azure.com",
        "POSTGRES_DB": "dmer",
        "DOC_INTEL": resource_name("di", "shared", env, inst),
        "DOC_INTEL_ENDPOINT": f"https://{resource_name('di', 'shared', env, inst)}.cognitiveservices.azure.com/",
        "DI_MODEL_ID": cfg["documentIntelligence"]["customModelId"],
        "DI_IDENTITY": resource_name("id", "di-processor", env, inst),
        "DI_CONTAINER_APP": resource_name("ca", "di-proc", env, inst),
        "LOG_ANALYTICS": resource_name("log", "shared", env, inst),
        "CAE": resource_name("cae", "shared", env, inst),
        "JUMPBOX_VM": cfg["jumpbox"]["vmName"],
        "BASTION": cfg["jumpbox"]["bastionName"],
        "REGISTRY_RG": registry["resourceGroup"],
        "REGISTRY_NAME": registry["name"],
        "REGISTRY_SERVER": registry["server"],
        "DI_PROCESSOR_IMAGE": cfg["containerApps"]["diProcessorImage"],
        "RULES_FILE": cfg["rules"]["file"],
        "RULES_VERSION": cfg["rules"]["version"],
        "LOCKS_ENABLED": str(cfg["locks"]["enabled"]).lower(),
        "SKUS_CONFIRMED": str(cfg.get("skusConfirmed", False)).lower(),
        "TRIGGERS_ENABLED_DEFAULT": str(cfg["functionApps"]["triggersEnabled"]).lower(),
    }
    for key, name in funcs.items():
        values[f"FUNC_{key}"] = name
    values["FUNC_APPS"] = " ".join(funcs.values())
    # Every di-processor app: the first, then one per extra shard (main.bicep
    # diProcessorShards), each OCRing against its own Document Intelligence
    # account.
    shards = int(cfg["containerApps"].get("diProcessorShards", 1))
    values["DI_CONTAINER_APPS"] = " ".join(
        [values["DI_CONTAINER_APP"]]
        + [resource_name("ca", f"di-proc{n}", env, inst) for n in range(2, shards + 1)]
    )
    values["DOC_INTEL_SHARDS"] = " ".join(
        resource_name("di", f"ocr{n}", env, inst) for n in range(2, shards + 1)
    )

    for key, value in values.items():
        print(f"{key}={shlex.quote(str(value))}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
