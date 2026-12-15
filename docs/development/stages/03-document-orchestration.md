# Stage 3 — Document Orchestration

Source: architecture doc §4.3. Figure: `docs/architecture/Figure1_Revised_Architecture.png`
("Stage 3 — Document Orchestration, Durable Function, one instance per document"). Data model:
`../data-model.md`. Messages: `../message-contracts.md`. Activities:
[Driver Lookup](#activity-driver-lookup) (below), [Normalize](04-activity-normalize.md),
[Rule Engine](05-activity-rule-engine.md).

## Purpose

A Durable Functions orchestration with `instanceId` set to `document_guid`, started from the
`dmer-extracted` queue. It runs three activities in sequence (Driver Lookup, Normalize, Rule
Engine) and then signals the driver. Using an
orchestration (rather than two more queue-triggered functions) buys automatic per-activity retry
semantics, a durable record of where the document reached, and the ability to add steps later
without adding queues.

## Trigger / reads / writes

| | |
|---|---|
| Type | Durable Functions orchestrator, started by a `dmer-extracted` queue trigger |
| Reads | Message: `{ document_id, driver_key, extracted_blob_url }` (`driver_key` may be null) |
| Runs | `Activity: Driver Lookup` → `Activity: Normalize` → `Activity: Rule Engine`, in sequence |
| Publishes | `driver-decision`, with `SessionId = driver_key`, at the end |

## How Durable Functions actually move work

Worth stating precisely — it determines how the normalizer is invoked and why it does not need to
be a separate service, and it is where developers new to Durable Functions most often go wrong.

The orchestrator does **not** send Service Bus messages to its steps. It calls
`CallActivityAsync("NormalizeDmer", input)`. Underneath, the Durable extension writes that
instruction to its own control queues in the task hub storage account and **replays the
orchestrator function from the beginning** each time an activity completes, using the event history
table to skip work already done. Three consequences follow:

1. **Orchestrator code must be deterministic.** No HTTP calls, no database access, no
   `DateTime.Now`, no `Guid.NewGuid()`, no random numbers, no environment reads. Use
   `context.CurrentUtcDateTime` and `context.NewGuid()`. Every piece of input/output lives in an
   activity. A non-deterministic orchestrator does not fail loudly — it produces different results
   on replay and corrupts its own history.
2. **Activity inputs/outputs are serialized through storage.** Pass `document_id`, `driver_key`,
   and blob URLs. **Never** pass extracted or normalized JSON as an activity argument or return
   value — it inflates the history table and slows every subsequent replay.
3. **Long work has three patterns:**
   - A call of up to a few minutes → a plain activity.
   - Longer work → either the async HTTP pattern (activity starts the job, orchestrator polls
     between `context.CreateTimer` waits) or an external event (`RaiseEventAsync` +
     `WaitForExternalEvent` with a timeout).
   - For an Azure OpenAI call of 30–120 seconds (Normalize), **a plain activity is correct** — the
     other two patterns are unnecessary complexity.

## Orchestration flow

1. Receive `{ document_id, driver_key, extracted_blob_url }` from `dmer-extracted`.
2. `CallActivityAsync("DriverLookup", ...)` — see [Activity: Driver Lookup](#activity-driver-lookup).
   Returns the resolved `driver_key`, or routes the document to `MANUAL_REVIEW` (the orchestration
   then ends without publishing). **Must run first**: the Rule Engine activity increments the
   driver's `driver_evaluation.completed_document_count`, so the driver and its evaluation must
   exist before it runs.
3. `CallActivityAsync("NormalizeDmer", ...)` — see [Activity: Normalize](04-activity-normalize.md).
4. `CallActivityAsync("RunRuleEngine", ...)` — see [Activity: Rule Engine](05-activity-rule-engine.md).
5. Publish to `driver-decision` with `SessionId = driver_key` (the one resolved in step 2) — this
   is the hand-off to [Driver Orchestration](06-driver-orchestration.md); the per-document
   orchestration's job ends here. **Implemented** as the `SignalDriver` activity (orchestrators
   can't do I/O): a `DriverDecisionMessage` with `message_id = event_message_id("driver-decision",
   document_id)` and `blob_url` = the normalized document, then `RULES_APPLIED` →
   `AWAITING_DRIVER_COMPLETION`. A document already signalled isn't published again; a retry that
   republishes sends the same `message_id`.

Two conventions apply to every activity in this orchestration (and to every stage in the pipeline)
and are not repeated per-activity: each activity writes its own `dmer_stage_run` row
(`RUNNING` → `SUCCEEDED`/`FAILED`), and each activity updates `dmer_document.current_stage` /
`pipeline_status` on success. See `../data-model.md`.

## Activity: Driver Lookup

**Decided (2026-09-23):** driver identification and document counting run here, not in
[Extraction](02-extraction.md#driver-resolution-is-not-performed-in-extraction), so they complete
before `driver-decision` (which requires `driver_key`) is published.

| | |
|---|---|
| Type | Durable activity, first in the orchestration |
| Reads | `dmer_document.driver_key` (from Ingest, when Mercury supplied a driver), `dmer_extraction.licence_number_read` (canonical 8-digit, from Extraction), Mercury `POST drivers/lookup` |
| Writes | `driver`, `driver_evaluation`, `dmer_document.driver_key` |
| Returns | The resolved `driver_key` (never the licence number, per §9.2) |

Steps:

1. **Mercury supplied a driver** (`driver_key` already set by Ingest): if `licence_number_read` is
   present and differs from `driver.licence_number`, record the discrepancy; keep Mercury's driver.
2. **Mercury supplied none**: use `licence_number_read`.
   - Null (unreadable, invalid, or the top of the page cut off) → route to `MANUAL_REVIEW` (I-12).
   - Look it up with Mercury `POST drivers/lookup`. Exactly one driver → upsert `driver` on
     `licence_number` (`INSERT ... ON CONFLICT (licence_number) DO UPDATE`) and attach its
     `driver_key` to `dmer_document`. Flag the document so [Decision Gateway](07-decision-gateway.md)
     step 6 records `proposed_driver_key` / `MAP_DRIVER` (I-11: the AI may map automatically).
   - No match, or more than one → route to `MANUAL_REVIEW`, carrying the licence information and
     reason for the Mercury comment (I-12).
3. **Create or attach the driver's open `driver_evaluation`** and set `expected_document_count`
   from the same Mercury `POST drivers/lookup` response (`status = WAITING`,
   `last_mercury_check_at`). Applies to both branches above.

Licences are compared in the canonical form from `dmer_common.licence.normalize_licence`, the same
one Ingest uses for `driver.licence_number`. Never log the licence or put it in an activity return
value or queue message; use `driver_key`.

Idempotency: an activity retry must not create a second driver or evaluation, or double-count.
`driver` upserts on `licence_number`; `driver_evaluation` upserts on its open-evaluation conflict
target; `expected_document_count` is **set** from Mercury, not incremented, so a retry rewrites the
same value.

**Implemented** (`workflow_orchestrator/activities/driver_lookup.py`, DB unit of work
`dmer_common.db.driver_lookup`), on these working assumptions until the open questions below are
answered:

- **Mercury `POST drivers/lookup`** is `POST {MERCURY_DRIVER_LICENCE_API_BASE_URL}/lookup` with
  `{"driverLicenceNumber": "<licence>"}` (the licence travels in the body, never the URL) and the
  bearer token. The **response shape is Mercury's** (Mercury DEV's Swagger, checked 2026-11-24):
  one driver — `driver_id`, `first_name`, `middle_name`, `last_name`, `licence_number` in
  snake_case; `documents[]` in camelCase (`fileName`, `documentType`, `submittalStatus`,
  `uploadedDate`, `documentRecordId`); and the driver's open case as `activeCase` (`caseId`,
  `caseTitle`, `caseType`, `casePriority`, `caseOwner`, `caseStatus`). A document's
  `documentRecordId` is our `document_guid`. (Mercury's earlier sample, 2026-11-19, showed
  snake_case documents and a `case` object; both are still read.) The
  client translates it to the pipeline's shape (`documents[]` → `active_documents[]`,
  `document_id` → `document_guid`, `file_name` → `document_name`); a list of drivers, the
  camelCase of `GET dmers`' `driver` object, and 404 / an empty answer (no driver) are handled too.
  The dev mock (`func-mock-mercury-api-dev`,
  `services/intake-processor/tests/local/mock-mercury-function-app/`) serves the same shape.
- **`expected_document_count`** = the driver's `active_documents` whose `document_type` is in
  `MERCURY_COUNTED_DOCUMENT_TYPES` (default `DMER`) and whose `document_status` is in
  `MERCURY_WAITING_DOCUMENT_STATUSES` (default `Uploaded`). Only `Uploaded` documents are still
  waiting; `dps_date` is not consulted (decided 2026-11-19). The Decision Gateway's re-count uses
  the same rule.
- **"Open"** is the V0001 `open` boolean: the activity upserts `ON CONFLICT (driver_key, open)` with
  `open = true`.
- **Licence check** (decided 2026-12-01): when Mercury supplied the driver, the licence read off
  the page must confirm it. A different licence (`LICENCE_MISMATCH`, also recorded as
  `dmer_document.licence_mismatch`, V0005) or none readable (`LICENCE_NOT_VERIFIED`) sends the DMER
  to Intake as an error naming both licences, in one transaction with attaching Mercury's driver
  and counting the DMER into that driver's open batch — so the driver's other DMERs are decided
  without it. The orchestrator then signals the driver through `RouteToManualReview` (already
  routed, so it only signals). `driver_resolved_by` (`MERCURY_SUPPLIED` / `LICENCE_LOOKUP` — the
  latter is the Decision Gateway's `MAP_DRIVER` flag) is recorded as before.
- **Manual review**: `pipeline_status = MANUAL_REVIEW`, with the reason (`LICENCE_UNREADABLE`,
  `DRIVER_NOT_FOUND`, `DRIVER_AMBIGUOUS`) as the `DRIVER_LOOKUP` stage run's `error_code` and a
  `processing_error` row (`PERMANENT_BUSINESS`: the pipeline worked; I-12 sends these to a human).
  The orchestration ends there.

The licence is never logged or returned; the activity returns `{"driver_key": ...}` or
`{"manual_review": true, "reason": ...}`, and a retry after a committed result returns it without
calling Mercury again.

## Failure handling

Durable Functions' built-in activity retry policy (`RetryOptions`) covers transient failures inside
an activity without custom code. Distinguish, same as every other stage:

- Transient (429s, timeouts) → activity-level retry with backoff.
- Poison (malformed normalized JSON, schema validation failure with no retry path) → the activity
  raises a terminal exception; the orchestrator catches it and routes the document to
  `MANUAL_REVIEW` (`pipeline_status`) rather than letting the orchestration instance fail silently.
  This is what "retries exhausted → MANUAL_REVIEW" means on
  `docs/architecture/Figure3_Status_Lifecycle.png`.
**Implemented** in `orchestrators/document_orchestration.py`: every activity is called with
`call_activity_with_retry`, the policy coming from the orchestration input (the starter reads
`ORCHESTRATION_RETRY_FIRST_INTERVAL_SECONDS` / `ORCHESTRATION_RETRY_MAX_ATTEMPTS`, because the
orchestrator itself may not read the environment). Each activity returns errors retrying can't fix
as `{"poison": true, "error_code": ...}` instead of raising (`POISON` in each activity module), so
they aren't retried — and Normalize's model calls aren't paid for again. A poison result or
exhausted retries → the `RouteToManualReview` activity sets `MANUAL_REVIEW` and writes a
`processing_error` row in the same transaction: the activity's stage, `failure_category`
(`PERMANENT_BUSINESS` for a poison result — the document itself can't be processed; `UNKNOWN` for
exhausted retries — the conservative default, since the orchestrator can't see which dependency
failed) and `reason_code` `<activity>:<error>` (e.g. `NormalizeDmer:RETRIES_EXHAUSTED`). The
orchestration then ends. A corrupt or missing active `rules.json` is retried (it isn't the
document's fault) and logged at ERROR each time for alerting.

**DriverLookup has its own, longer retry policy**, because it calls Mercury, whose outages last
minutes (02:50–03:32 UTC on 2026-12-10), far longer than the general policy's ~1 minute. The starter
passes it as `driver_lookup_retry` from `ORCHESTRATION_DRIVER_LOOKUP_RETRY_INTERVAL_SECONDS` /
`ORCHESTRATION_DRIVER_LOOKUP_RETRY_MAX_ATTEMPTS` (defaults 300 s, 10 attempts: about 45 minutes).
Only a Mercury answer that may change is retried (timeouts, 401, 403, 408, 429, 5xx); any other 4xx
means Mercury rejected the lookup itself, and the activity returns it as poison
(`DriverLookup:DriverLookupMercuryRejectedError`). An orchestration whose input has no
`driver_lookup_retry` (started before it existed) uses the general policy, so its replay schedules
the same retries as before.

- Driver not resolvable (Driver Lookup: no readable licence, no match, or ambiguous match) → the
  activity routes the document to `MANUAL_REVIEW` (I-12) and the orchestrator ends **without**
  publishing to `driver-decision`; a document with no `driver_key` can never join a driver batch.
- Mercury `POST drivers/lookup` failure → transient; activity-level retry with backoff. Never
  guess a driver on retry exhaustion; route to `MANUAL_REVIEW`.

## Interaction with upstream/downstream stages

Started by `dmer-extracted` (from [Extraction](02-extraction.md)). Publishes to `driver-decision`,
consumed by [Driver Orchestration](06-driver-orchestration.md). This is the last per-document,
fully-parallel stage — everything after this point is serialized per driver.

## Configuration / environment variables

| Variable | Purpose |
|---|---|
| `AzureWebJobsStorage` / task hub storage account | Durable Functions history/control-queue storage — separate from `dmer_common`'s own storage client. |
| `SERVICE_BUS_NAMESPACE_FQDN`, `DMER_EXTRACTED_QUEUE`, `DRIVER_DECISION_QUEUE` | See `../message-contracts.md`. `DRIVER_DECISION_QUEUE` defaults to `driver-decision`. |
| `ORCHESTRATION_RETRY_FIRST_INTERVAL_SECONDS`, `ORCHESTRATION_RETRY_MAX_ATTEMPTS` | Activity retry policy (defaults 30 s, 3 attempts); read by the starter and passed in the orchestration input. |
| `ORCHESTRATION_DRIVER_LOOKUP_RETRY_INTERVAL_SECONDS`, `ORCHESTRATION_DRIVER_LOOKUP_RETRY_MAX_ATTEMPTS` | DriverLookup's retry policy (defaults 300 s, 10 attempts), so a Mercury outage of up to ~45 minutes is ridden out; passed in the orchestration input the same way. |
| `MERCURY_DRIVER_LICENCE_API_BASE_URL` + `MERCURY_AUTH_TOKEN_URL` + `MERCURY_API_KEY` | Driver Lookup's `POST drivers/lookup` call (`POST {base}/lookup`, body `{"driverLicenceNumber": ...}`), with a bearer token bought with the key (see [Ingest](01-ingest.md#configuration--environment-variables)); shared with [Decision Gateway](07-decision-gateway.md). Dev: `https://func-mock-mercury-api-dev.azurewebsites.net/api/mercury/drivers`. |
| `MERCURY_COUNTED_DOCUMENT_TYPES` | Comma-separated `document_type`s counted toward `expected_document_count`; default `DMER`. |
| `MERCURY_WAITING_DOCUMENT_STATUSES` | Comma-separated `document_status`es that mean a document is still waiting (counted); default `Uploaded`. |

## Authentication / identity

Managed identity for the task hub storage account, Service Bus, PostgreSQL. Mercury credentials
(Key Vault) for the Driver Lookup activity. No direct external calls from the orchestrator itself
— those live in the activities.

## Idempotency requirements

Durable Functions' replay model gives idempotency **within** an orchestration instance for free
(an activity that already succeeded is not re-run on replay). The remaining requirement is at the
boundary: the `dmer-extracted` trigger must not start a second orchestration instance for the same
`document_guid` if the message is redelivered — set `instanceId = document_guid` explicitly when
starting the orchestration; the Durable extension rejects a duplicate `instanceId` for an
already-running or completed instance (configurable via `overridable_existing_instances`).

## Logging / auditing

`document_id` flows from the queue message through both activities (bind it once at the top of
the orchestrator's activity-input construction — but remember step 1's determinism rule: the bind
itself must not do I/O). `dmer_stage_run` rows from both activities are the audit trail; no
additional orchestrator-level audit table is needed.

## Implementation considerations for Claude Code

- `services/workflow-orchestrator/` is the placeholder folder for this stage (currently an empty
  `FunctionApp()`) — this is the natural home for the Document Orchestrator, and (per the
  architecture) for the Normalize and Rule Engine activities as well, since both now run
  **in-process** rather than as separate deployables. See
  [Alignment gaps](#alignment-gaps-vs-current-code).
- The `durable-functions` Python package is not yet in any `requirements.txt` (all are placeholder
  stubs — see `services/workflow-orchestrator/requirements.txt`); add it here.
- No orchestrator/activity code exists yet to reuse or rework — this is greenfield within the
  existing placeholder file.

## Alignment gaps vs. current code

`docs/services/workflow-orchestrator.md` (old) describes a **single** orchestration covering
metadata loading, duplicate validation, case creation, normalization, rule evaluation, Mercury
update, and completion marking — i.e., everything through Mercury write-back in one instance. The
revised architecture **splits** this into two orchestrations:

- **Document Orchestration** (this doc): Normalize + Rule Engine only, per document, ends by
  signalling the driver.
- **Driver Orchestration** ([06](06-driver-orchestration.md)): Decision Gateway + Post-Processing,
  per driver, serialized.

Duplicate validation and Mercury write-back moved to the Driver Orchestration, because they require
seeing every sibling document for the driver — a single per-document orchestration cannot do this
safely (see [Driver Orchestration §Why serialization is required](06-driver-orchestration.md)).
`services/workflow-orchestrator/` should be read as covering *this* stage only going forward; the
driver-level work needs its own service (see `06-driver-orchestration.md`'s implementation notes
for the recommended folder).

## Open Questions / Decisions Required

- **`driver_evaluation (driver_key, open)`**: what "open" means. Driver Lookup currently uses the
  V0001 `open` boolean (see [Activity: Driver Lookup](#activity-driver-lookup)).
- **Mercury `POST drivers/lookup` contract**: request and response shape are Mercury's (above).
  Still to confirm: how "not found" is answered (404 or an empty body assumed). Confirmed
  2026-11-19: a DMER stays `Uploaded` until a person reviews it in Mercury (our AI Processed mark
  and posted outcome don't change it); the Decision Gateway's re-count therefore skips the
  driver's documents we've already given an outcome, by `document_id` (see
  [Decision Gateway, step 1](07-decision-gateway.md#step-1--completeness)). This
  `expected_document_count` does not, so it can over-count; it is only the first estimate.
- **Which documents count toward `expected_document_count`**: DMERs whose status is `Uploaded`
  (decided 2026-11-19, replacing the empty-`dps_date` rule); configurable.
- **Discrepancy handling**: decided 2026-12-01 — a licence that differs from, or can't confirm,
  Mercury's driver goes to Intake as an error (see "Licence check" above).
- **The I-12 Mercury comment for unresolvable licences**: Driver Lookup routes a document with no
  readable licence, no matching Mercury driver, or several, to `MANUAL_REVIEW` and ends its
  orchestration (this doc is followed over the architecture document, which instead creates a
  driver row from the page's licence and leaves I-12 to the Decision Gateway). I-12 still requires
  the licence information and reason in a Mercury comment. **Resolved** (I-22, confirmed by
  email): Driver Lookup's manual-review route queues an `UPDATE_OUTCOME` IN to `mercury_outbox`
  in the same transaction, with the reason and the driver's details as read from the form
  (licence, first name and surname, from the extraction's `combined.json`; the page's licence
  read when that can't be read); no driver file is created. See
  [Post-Processing](08-post-processing.md#implementation).
- Whether Normalize and Rule Engine activity code lives as Python functions directly inside
  `services/workflow-orchestrator/`, or as importable modules in `libs/dmer_common` invoked from
  there — the architecture document specifies them as "a Durable Functions activity" and "a library
  call inside a Durable activity" respectively, but not the module boundary. Recommendation: keep
  activity *triggers* thin in `workflow-orchestrator`, put the normalization-schema logic and the
  rule-engine wrapper in `libs/dmer_common` (or a new `libs/dmer_rules` if the rule library gets
  large) so both are unit-testable without a Functions host.
