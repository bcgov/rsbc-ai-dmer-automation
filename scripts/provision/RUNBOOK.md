# Provisioning TEST and PROD: runbook

`scripts/provision/provision.sh` builds an environment (TEST or PROD) step by step from the
Bicep templates in `infrastructure/bicep/` and the parameters in `deployment/<env>/`. It records
each step it completes, so you can stop at any point and resume later. This runbook covers the
infrastructure only. Deploying the application code and switching the pipeline on come after it
(see [After provisioning](#after-provisioning)).

## How a run is split

The environment's databases, vaults and storage have no public access. Steps that talk to them
must run **inside the environment's network**, from its jump box. So a run has two halves:

| Half | Where | Steps |
|---|---|---|
| A | Your laptop (Git Bash, WSL, Linux or macOS) | 1 `resource_group` … 9 `operator_access` |
| B | The environment's jump box (via Bastion) | 10 `reachability` … 24 `verify` |

The script stops by itself at the first jump box step and tells you how to continue.
`./scripts/provision/provision.sh --env test --list-steps` shows every step, where it runs, and
its recorded state.

## Before you start

**Access**
- Owner on the environment's subscription (`<namespace>-test` or `<namespace>-prod`); activate
  it in PIM if it is eligible-only. The script finds the subscription IDs from these names, so
  they don't need to be in the repo.
- Owner on the tools subscription's `rg-rsbc-dmer-tools` (for the registry permission step).
- For the model copy: Cognitive Services User on the source environment's Document Intelligence
  account (DEV's for TEST, TEST's for PROD).

**On your laptop:** Azure CLI 2.61 or later (`az bicep` installs itself), git and Python 3.

**Values and secrets ready (never paste them into chat, tickets or files)**
- The Mercury API key for the environment.
- The AI Services Hub API key for the environment.
- A new jump box admin password, saved in your password manager. The script does not store it.
- The landing-zone namespace (the six characters at the start of the subscription name).

**Values kept out of the repo (it is public)**

The script asks for these once per machine and saves them in `.provision/<env>.values`, which git
ignores. Instead, you can export them before the run. You will enter them on both your laptop and
the jump box. The smoke checks confirm that both machines used the same Mercury URL.

| Variable | Value |
|---|---|
| `MERCURY_BASE_URL` | The Mercury adapter root for the environment, `https://<host>` with no path. The script adds DEV's paths (`/Authentication/token`, `/Dmers`, `/drivers`). |
| `AI_HUB_ENDPOINT` | The AI Services Hub endpoint for the environment. PROD must use the PROD gateway; the script refuses a test or dev gateway for PROD. |
| `ALERT_EMAIL_ADDRESSES` | Alert recipients, comma-separated. Leave it empty for no email. |
| `VNET_ADDRESS_SPACE` | The landing-zone spoke VNet's range, a `/24` (from the platform team). The five subnets always use the same layout within it: Bastion `.0/26`, private endpoints `.64/27`, intake `.96/27`, Container Apps `.128/26`, orchestrators `.192/26`. Pre-flight checks it against the VNet. |
| `ISOLATED_ADDRESS_PREFIXES` | The other environments' ranges, comma-separated (TEST: DEV's and PROD's; PROD: DEV's and TEST's). The NSGs deny traffic to and from them. |
| `JUMPBOX_ADMIN_USERNAME` | The jump box's local admin account (RDP only). Lower case; not a name Azure reserves (`admin`, `root`, ...). |

As a guard against a mix-up between environments, the TEST Mercury host must contain `-test.`
and the PROD host `-prod.`. `--force` overrides the guard.

**Asked of the platform team, from the environment's VNet range (`VNET_ADDRESS_SPACE`),
outbound 443**
- The shared tools registry `crrsbcdmersharedtools001.azurecr.io` (private endpoint in the tools VNet).
- The environment's Mercury adapter and AI Hub gateway (the hosts in `MERCURY_BASE_URL` and
  `AI_HUB_ENDPOINT`).
- `login.microsoftonline.com`, `management.azure.com`, `mcr.microsoft.com`.
- Jump box setup: `packages.microsoft.com`, the Ubuntu archive, `pypi.org`,
  `files.pythonhosted.org`, `github.com`, `raw.githubusercontent.com`.

The `reachability` step tests every one of these and lists any that are blocked, so you can send
the platform team a precise request.

**`deployment/<env>/environment.json` is complete.** The script refuses to run while any value
starts with `__SET_ME__`. For PROD it also requires `"skusConfirmed": true`.

## Run TEST

### Half A: from your laptop

```bash
az login                                   # as yourself
export LZ_NAMESPACE=<namespace>
./scripts/provision/provision.sh --env test --what-if   # optional: shows what would be created, changes nothing
./scripts/provision/provision.sh --env test
```

- **Pre-flight** runs first. It checks your access, the VNet and its free ranges, resource
  providers, name availability and soft-deleted resources. It asks before it registers anything
  (for example the `EncryptionAtHost` feature the jump box needs, which takes 10–20 minutes) or
  recovers a soft-deleted Key Vault.
- You confirm once, then steps 1–9 run. `core` takes 15–25 minutes (Postgres, Service Bus
  Premium, Document Intelligence). You become the Postgres Microsoft Entra admin.
- `jumpbox_vm` asks for the jump box admin password (twice; it is not echoed or stored).
- `operator_access` gives **you** the data-plane roles that Owner lacks, so you can set the
  secrets, upload the rules and authorize the model copy. Remove them when you are done (see
  [After provisioning](#after-provisioning)).
- The run then stops at `reachability` and prints the command to continue on the jump box.

### Half B: on the jump box

> **Azure changes need an MFA sign-in, and Conditional Access doesn't allow one from the jump
> box** (found on the first TEST run). Plain reads and data-plane work (Key Vault secrets,
> Postgres, blob storage, Document Intelligence) work on the jump box without MFA; deployments
> don't. So half B alternates between the two machines:
>
> | Order | Where | Command |
> |---|---|---|
> | 1 | Jump box | `--only-step reachability`, then `--only-step secrets` |
> | 2 | Laptop | `--from-step container_apps_env` (runs `container_apps_env` … `monitoring`, then stops at `database`) |
> | 3 | Jump box | `--from-step database` (runs `database`, `rules`, `di_model`; after the model hand-off, again from `di_model` through `verify`) |
> | 4 | Laptop | Only if `verify` printed it: the `az tag update` command that marks the environment complete; then `--only-step verify` on the jump box |
>
> All commands are `./scripts/provision/provision.sh --env <env> …`.

1. **Connect:** `./scripts/provision/jumpbox-vm.sh --env test status` prints the Bastion commands.
   SSH signs in as **you**, through Entra (`--auth-type AAD`). Password SSH is switched off on the
   jump box. The `operator_access` step gives you the Virtual Machine Administrator Login role it
   needs, which can take a few minutes to apply. The VM's local admin account (`jumpbox.adminUsername` in
   `environment.json`) and its password are for the RDP desktop only.
   - On the laptop, clear any proxy first (`unset HTTPS_PROXY HTTP_PROXY https_proxy http_proxy
     ALL_PROXY all_proxy`). A leftover proxy setting makes `az network bastion` fail with
     "Unable to connect to proxy".
   - **SSH and RDP are different accounts with different home folders:** SSH is you
     (`/home/<upn>`); RDP is the local admin account (`/home/<admin>`). A checkout, tools or `az login` in
     one aren't in the other.
   - **End an RDP session with Log Out**, not by closing the window. A session left running
     keeps its memory, and on a jump box set up before the `dbus-launch` fix it makes the next RDP
     login show a black screen and disconnect (fix: `sudo loginctl terminate-user <admin>`).
2. **Get the code** at the same commit you used in half A:
   `git clone https://github.com/bcgov/rsbc-ai-dmer-automation.git && cd rsbc-ai-dmer-automation && git checkout <commit>`
3. **Install the tools (first time only, per account):** `./scripts/provision/jumpbox-tools.sh`,
   then `source ~/.venv-provision/bin/activate`. **Activate the venv in every new terminal**: the
   system `python3` has no `pip` and none of the provisioning packages.
4. **Sign in as yourself:** `az login --use-device-code`. Use your own account, not the VM's
   identity. If the device-code sign-in is refused in the SSH session (seen on TEST), sign in from
   a terminal on the RDP desktop instead (`az login` opens Firefox there) and run the jump box
   steps from that terminal.
5. **Pick up where half A stopped.** The state file stays on your laptop, so first rebuild it here
   from Azure, then continue:

   ```bash
   export LZ_NAMESPACE=<namespace>
   ./scripts/provision/provision.sh --env test --verify-only
   ./scripts/provision/provision.sh --env test
   ```

What happens next:
- **`reachability`** waits up to 30 minutes per name for the platform's private DNS records, then
  tests the outbound list above. If anything is blocked, it stops and lists it.
- **`secrets`** prompts for the Mercury and AI Hub keys. They are written straight to Key Vault,
  with an expiry of 89 days (the Key Vault policy allows at most 90) and a content type. A secret
  that already exists is kept.
- **`container_apps_env` … `monitoring`** deploy the rest. The Function Apps are created with
  every trigger **off** and no code.
- **`database`** applies every `database/migrations/V*.sql` in order, each in its own
  transaction. As in DEV, nothing records which ones were applied: the migrations are written to
  be safe to re-run, and new ones must be too. It creates the database logins for the four Function Apps and
  di-processor, with the same grants as DEV.
- **`rules`** registers `rules.json` (as committed, version `rules.version` from
  `environment.json`) in `rules_version`, then uploads it to `rules/active/rules.json`.
- **`di_model`** needs the hand-off below.
- **`verify`** re-checks every step, runs the smoke checks, and tags the resource group
  `provisioningStatus=complete`. PROD will not start until TEST carries that tag.

### Model copy hand-off (`di_model`)

The custom model `rsbc-ocr-dmer-v9` is copied, not retrained, from DEV to TEST (and from TEST to
PROD). No single machine can reach both environments' private accounts, so the copy happens in
two halves. The copy itself runs between the two accounts inside Azure.

1. On the **TEST** jump box, `di_model` writes `.provision/di-copy-authorization-test.json`
   (owner-only) and stops with exit code 3. The file is a one-off credential for this copy. It
   expires after about an hour (the time is printed); re-running the step makes a new one.
2. Move the file to the **DEV** jump box (`rsbc-ai-jumpbox`):
   - **Recommended:** open a Bastion tunnel to each jump box from your laptop
     (`az network bastion tunnel … --resource-port 22 --port 2222`) and `scp` the file across
     through your laptop. Delete the laptop copy afterwards.
   - **Or:** open it in a text editor over RDP and paste it into a new file on the other jump box.
3. On the DEV jump box, from the repo with the provisioning venv active:

   ```bash
   python3 scripts/ci/document_intelligence_model.py copy-authorized \
       --endpoint https://di-rsbc-dmer-shared-dev-001.cognitiveservices.azure.com/ \
       --model-id rsbc-ocr-dmer-v9 --authorization <file>
   rm <file>
   ```
4. Back on the TEST jump box: `./scripts/provision/provision.sh --env test --from-step di_model`.

When DEV trains a new model (v10 and so on), repeat this and update
`documentIntelligence.customModelId`.

## Run PROD

The same as TEST, with these differences:

- **Merge to `main` first.** The jump box VM downloads `scripts/deployment/jumpbox-setup.sh`
  from `main` when it is created (`setupScriptRawUrl` in `jumpbox.bicep`), not from your
  checkout. The fixes found on TEST (needrestart, RDP session bus) reach a new VM only once they
  are on `main`.
- **Gates before anything changes:**
  - TEST must carry `provisioningStatus=complete`;
  - your checkout must have no uncommitted changes;
  - `skusConfirmed` must be true.

  `--force` overrides the first two. Use it only with approval.
- **Confirmation:**
  - you type `prod` to start;
  - **every deployment shows its what-if and waits for you to type `apply`.**
- The model is copied from **TEST**: run step 3 of the hand-off on the TEST jump box, with the
  TEST endpoint.
- `locks` adds CanNotDelete locks on Postgres, Key Vault, both storage accounts and Service Bus.
- There is no PROD teardown script.

## Options

| Option | Effect |
|---|---|
| `--list-steps` | Steps, where each runs, recorded state |
| `--what-if` | Shows deployment changes (for groups that exist); changes nothing |
| `--verify-only` | Checks each step against Azure and records what is in place; changes nothing |
| `--from-step <s>` | Runs `<s>` and every later step, even ones recorded done |
| `--only-step <s>` | Runs just `<s>` |
| `--rotate-secrets` | With `secrets`: sets new values even if the current ones are valid |
| `--revoke-operator-access` | Removes the roles `operator_access` gave you |
| `--force` | PROD: skips the TEST-complete and clean-checkout gates. `jumpbox_vm`: re-applies the template to an existing VM |

**Re-running is safe:**
- Deployments are incremental.
- Secrets that exist are kept.
- Migrations are safe to apply again.
- A rules version registered with a different file stops the run, rather than overwriting it.

Only one run per environment per machine at a time (lock: `.provision/<env>.lock`).

**Exit codes:**
- 0: done, or stopped at the jump box boundary;
- 1: failed (the message names the step and the `--from-step` command);
- 3: waiting for the model hand-off.

**State, logs and the copy authorization** live in `.provision/`, which git ignores. The logs never
contain secrets: they're read at hidden prompts and passed to Azure on standard input or as
secure deployment parameters.

## After provisioning

- **Deploy the code** to the four Function Apps, on the jump box (their deployment endpoints
  are private), from the commit you mean to deploy:
  ```bash
  export LZ_NAMESPACE=<namespace>
  ./scripts/provision/deploy-code.sh --env test                  # all four
  ./scripts/provision/deploy-code.sh --env test --app workflow   # or one: intake|workflow|driver|reliability
  ```
  It builds the `dmer_common` wheel (in a venv under `.provision/` if there is no `pip`) and
  publishes with a remote build. Each app should end `published; N functions listed` (intake 3,
  workflow 7, driver 1, reliability 4). Confirm di-processor's image tag, then run
  `./scripts/provision/smoke-test.sh --env <env>` on the jump box.
- **Switch the pipeline on** by re-running the four Function App steps with triggers enabled:
  ```bash
  TRIGGERS_ENABLED=true ./scripts/provision/provision.sh --env test --from-step func_intake
  ```
  This also re-runs the later steps, which is harmless. Use `--only-step` four times if you prefer.
- **Pause or resume taking new DMERs** (intake's poll only; everything already picked up keeps
  processing), from the laptop:
  ```bash
  az functionapp config appsettings set --subscription <sub> -g rg-rsbc-dmer-<env> \
      -n func-rsbc-dmer-intake-processor-<env> --settings AzureWebJobs.dmer_poll.Disabled=true   # false to resume
  ```
  Changing a setting restarts the app, so one more poll can still run in the minute after
  pausing (seen on TEST). Check the logs before assuming nothing new came in.
- **Remove your extra roles:** `./scripts/provision/provision.sh --env test --revoke-operator-access`.
- **Secrets expire after 89 days.** The smoke test warns at 14 days. Rotate with
  `./scripts/provision/provision.sh --env test --only-step secrets --rotate-secrets`.
- **Jump box cost:** `./scripts/provision/jumpbox-vm.sh --env test stop`, then `start` when
  needed. Bastion stays.
- **Database ownership:** the tables belong to the engineer who ran `database`. When a DB admin
  group exists, transfer them with `REASSIGN OWNED BY "<upn>" TO "<group>";` in `dmer`. A
  migration later run by a different engineer must be followed by re-running `database`, so the
  apps' grants cover the new tables.

## More extraction capacity: di-processor shards

One Document Intelligence account allows 15 analyze calls a second (S0), which caps extraction at
roughly 4,000 DMERs a day. `containerApps.diProcessorShards` in `environment.json` adds more
di-processor apps, each doing its OCR against its own account. All of them read `dmer-raw`, so
they share the queue.

- **What it creates for each extra shard N (2, 3, …):**
  - an account `di-rsbc-dmer-ocrN-<env>-<inst>`, with its private endpoint
    `pe-di-rsbc-dmer-ocrN-<env>-<inst>`;
  - Cognitive Services User on that account for the di-processor identity;
  - an app `ca-rsbc-dmer-di-procN-<env>-<inst>`.
- **What stays shared:** the image, identity, settings and grants, and the custom model. The
  extra apps send their one custom-model call per DMER to the shared account
  (`DOC_INTELLIGENCE_CUSTOM_ENDPOINT`), so the model is **not** copied to the new accounts.
- **Per app:** `diProcessorMinReplicas` and `diProcessorMaxReplicas` apply to each app. PROD: 3
  shards × 5 replicas is 15 replicas, about 10,000 DMERs a day.
- **Needs an image with `DOC_INTELLIGENCE_CUSTOM_ENDPOINT`.** An older image ignores the setting,
  and the extra apps' custom-model call fails on their own accounts. That is `di-processor:0.1.17`
  or later; `0.1.16` and earlier don't have it.

**Before you apply** (PROD: a person runs every step and types `apply` after the what-if):
1. **Check capacity:**
   - the private-endpoint subnet has a free address per new account;
   - the Container Apps environment and its subnet can run every app's maximum replicas at once
     (shards × `diProcessorMaxReplicas`);
   - Postgres has the connections for them;
   - Postgres is sized for the load: PROD's `postgres` is General Purpose `Standard_D2s_v3`
     (2 vCores, 8 GiB, no CPU credits to run out). If the server is still Burstable `Standard_B2s`,
     `core` resizes it, and the server **restarts** for a few minutes. That is one more reason to
     deploy with intake off.
2. **Check the downstream quotas:**
   - the AI Hub's GPT-5.1 tokens-per-minute quota: at roughly 42,000 tokens per DMER, 15 replicas
     need about 295,000 tokens a minute, against a PROD quota of 300,000. Raise
     `diProcessorMaxReplicas` only after the quota is raised (18 replicas need about 350,000);
   - the load agreed with the Mercury team.
3. **Push the image first.** Once `di_processor` has been run, the `core` step deploys the
   container apps too. So `core` creates the extra apps, and moves the first app to
   `diProcessorImage`, in the same deployment as the new accounts. `environment.json` already
   names `di-processor:0.1.17`: build it from the merged commit and push it to the registry
   (`docs/deployment/deployment-guide.md`, "Build and push the image") **before** the first
   environment is deployed. If the tag isn't in the registry, the existing app's new revision
   fails to pull (its current revision keeps running) and the extra apps never start.
4. **Deploy with an empty queue.** Keep intake off and wait until `dmer-raw` has no active
   messages. An app at 0 replicas starts only when a message arrives. The platform adds each new
   account's private DNS record some time after its private endpoint (`reachability` waits up to
   30 minutes). A message handled before that record exists fails its OCR calls and goes to the
   dead-letter queue.

**Then run:**
```bash
./scripts/provision/provision.sh --env prod --only-step core            # accounts, private endpoints, apps
# on the jump box: check that the new accounts resolve to private addresses
./scripts/provision/provision.sh --env prod --only-step reachability
./scripts/provision/provision.sh --env prod --only-step di_processor    # checks every app has a ready revision
./scripts/provision/provision.sh --env prod --only-step monitoring      # a throttling alert per account
```
Then check that intake (`dmer_poll`) and `TRIGGERS_ENABLED` are still off. Turning them back on is
a separate, explicit decision.

**Afterwards:**
- Each account has its own `…-document-intelligence[-ocrN]-throttled` alert.
- In the logs, every app writes to `ContainerAppConsoleLogs_CL`; the app is in
  `ContainerAppName_s`.

To go back to one app, set `diProcessorShards` to 1 and re-run `di_processor`. Deployments are
incremental, so they **don't delete** the extra apps and accounts. Delete the extra apps first,
then their accounts:
```bash
az containerapp delete -g rg-rsbc-dmer-<env> -n ca-rsbc-dmer-di-procN-<env>-<inst>
az cognitiveservices account delete -g rg-rsbc-dmer-<env> -n di-rsbc-dmer-ocrN-<env>-<inst>
```
A deleted account is soft-deleted, so purge it before using its name again.

## Delete TEST

`./scripts/provision/teardown-test.sh` (TEST only) shows everything it will remove and asks you
to type `rg-rsbc-dmer-test`. It removes:
- the AcrPull grant;
- the resource group;
- our subnets and NSGs;
- the local state.

Key Vault stays soft-deleted for 90 days (purge protection). The next `provision.sh` run offers to
recover it, with its secrets.

## Troubleshooting

| Symptom | Likely cause / action |
|---|---|
| `reachability` lists blocked hosts | Hub firewall rules (platform team), or private DNS not yet created; re-run `--from-step reachability` |
| `di_processor` has no ready revision | Image pull blocked (registry not reachable from the Container Apps subnet), AcrPull missing, or the `azure-openai-api-key` secret missing |
| Function App Key Vault references not Resolved | Secret missing/expired, or Key Vault DNS; check `secrets` and `reachability` |
| `database`: "not a Microsoft Entra admin" | Re-run `--only-step core` signed in as yourself; it adds you as an admin |
| `rules`: registered with a different file | `rules.json` changed: set a new `rules.version` (e.g. `2026-06-12.3`) in `environment.json` |
| A what-if removes `…/Microsoft.Security/datascanners/StorageDataScanner` from a storage account's `resourceAccessRules` | Microsoft Defender for Storage (Sensitive Data Discovery) added its scanner to the account. Set `defenderForStorage.dataScannerAccess` to `true` in `environment.json` so the templates keep it; don't apply a deployment that removes it |
| The `…-document-intelligence[-ocrN]-throttled` alert fires often, or extractions fail on 429s | Too many Document Intelligence calls at once on that account (S0 allows 15 analyze calls/s). Each replica averages about 1 call/s, with bursts while it OCRs, so each account takes about `diProcessorMaxReplicas` calls/s. Lower `diProcessorMaxReplicas` or `diProcessorOcrConcurrency` in `environment.json`, or add a shard (`diProcessorShards`), then re-run `--only-step di_processor` |
| `jumpbox_vm` fails on encryption at host | Register `Microsoft.Compute/EncryptionAtHost` (pre-flight offers to) |
| A soft-deleted Document Intelligence account blocks `core` | Pre-flight prints the recover and purge commands; choose one |
| `az network bastion`: "Unable to connect to proxy" / "500 Internal Privoxy Error" | A proxy variable is set in the laptop shell; `unset HTTPS_PROXY HTTP_PROXY https_proxy http_proxy ALL_PROXY all_proxy` |
| RDP: black screen, then disconnect | A session of the local admin account is still running: `sudo loginctl terminate-user <admin>` from an SSH session, then reconnect |
| `jumpbox_vm`: setup extension failed (package/service restart clash) | The step re-runs only the setup; if it keeps failing, the VM got a `jumpbox-setup.sh` from `main` without the needrestart fix: merge to `main` first |
| `deploy-code.sh`: remote build "No such file … dmer_common-….whl" | The wheel wasn't built: pull the latest branch (the script now stops before publishing), or activate the provisioning venv |
