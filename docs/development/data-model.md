# Data Model Reference

Canonical reference for every PostgreSQL table in the DMER Intake Automation pipeline, derived
from the revised architecture (`docs/architecture/DMER_Intake_Automation_Revised_Architecture.docx`,
§7) and `docs/architecture/Figure2_Database_ERD.png` / `Figure3_Status_Lifecycle.png`.

**This supersedes** the `documents` table and `DocumentStatus` enum currently implemented in
`libs/dmer_common/src/dmer_common/db/documents.py` and `status.py`. Those model a five-state
`di-processor`-only lifecycle (`received → extracting → sectioning → combining → combined →
published`) from the original architecture. See [Alignment gaps](#alignment-gaps-vs-current-code)
below.

Every stage document under `docs/development/stages/` links back here instead of repeating table
definitions. Do not fork column lists into a stage doc — if a stage needs a column not listed
here, add it here first.

## Design principles (carried into every table)

- **Mercury stays the system of record.** Postgres is the system of record for *processing state,
  artifacts, decisions and audit* only. No column here replaces a Mercury field; several columns
  cache a Mercury value that gets refreshed at specific, documented points (never on every poll).
- **Messages carry pointers, not payloads.** No table stores an extracted/normalized document body
  as a queue payload; blob URLs are stored instead. See `message-contracts.md`.
- **Every stage is replayable.** Each stage's blob output is versioned by path, and `dmer_stage_run`
  records the URL so a stage can be re-run from its predecessor's output.
- **No implicit terminal states.** "Nothing to do yet" and "waiting on siblings" are rows
  (`pipeline_status = AWAITING_DRIVER_COMPLETION`, `driver_evaluation.status = WAITING`), not a
  function that returns without writing anything.
- **Stage status lives in an audit table, not widening columns.** `dmer_stage_run` is one row per
  document per stage per attempt. `dmer_document` carries only two denormalized pointers
  (`current_stage`, `pipeline_status`) for cheap current-state queries.

## Table reference

### `dmer_document`

One row per `document_guid` (Mercury's identifier). Mercury metadata as last received, plus the
document's current position in the pipeline.

| Column | Type | Notes |
|---|---|---|
| `id` | uuid PK | Internal identifier — use this, never `document_guid`, in queue messages, joins, and every log line. Generated once at ingest, constant for the document's life; serves as the tracing/correlation key on its own — there is no separate `correlation_id`. |
| `document_guid` | uuid, **UNIQUE** | Mercury's identifier. See [`document_guid` is not a content key](#document_guid-is-not-a-content-key) below — this uniqueness guards against redelivery, not duplicate content. |
| `document_name` | text | As received from Mercury. |
| `mercury_document_status` | text | Mercury's own status field (`Uploaded`, `Rejected`, ...). Refreshed only by the driver orchestration's completeness call ([Decision Gateway](stages/07-decision-gateway.md)), never by the poller. |
| `document_priority` | text | From Mercury. Per question I-3, does **not** override the rule engine's PR/PU/TCM/CR selection. |
| `received_date` / `dps_date` | timestamptz | `dps_date` empty = "not yet triaged" (question I-9). Stored for reference; completeness uses `document_status = Uploaded`, not `dps_date` (2026-11-19). Refreshed at decision time only. |
| `queue` / `business_area` | text | DPS General / DPS Unknown, etc. |
| `mercury_case_id` | text, nullable | Set when Mercury supplied a case. |
| `driver_key` | uuid FK → `driver.driver_key`, nullable | Null until Mercury supplies a driver object at Ingest. When Mercury supplies none it stays null — it is resolved by [Document Orchestration's Driver Lookup activity](stages/03-document-orchestration.md#activity-driver-lookup), not by Extraction. |
| `document_url` | text, nullable | Mercury's `documentUrl`, set by the Page Poller from the batch GET response: a path inside Mercury (`dfp_driver/<driverId>/…`), kept for reference. **Not used to download** — the Ingest Function fetches the PDF by `document_guid` (`GET dmers/{documentRecordId}/files`, see [Ingest](stages/01-ingest.md)). |
| `raw_blob_url` | text | Set by Ingest once the source PDF lands in `raw-dmer`. |
| `pipeline_status` | enum | Health/lifecycle state — see [Status modelling](#status-modelling). |
| `current_stage` | enum | Position — see [Status modelling](#status-modelling). A stage that finishes sets the **next** stage (Ingest → `EXTRACT` with `DOWNLOADED`; Extraction → `NORMALIZE` with `EXTRACTED`). Status-only writes such as `MANUAL_REVIEW` leave it unchanged, so it still shows where the document stopped. |
| `attempt_count` | int | Incremented on republish (sweeper) or stage retry. |
| `driver_resolved_by` | text, nullable | V0005, set by Driver Lookup: `MERCURY_SUPPLIED` (Mercury's batch record named the driver) or `LICENCE_LOOKUP` (the page's licence matched exactly one Mercury driver — the Decision Gateway records it as `proposed_driver_key` / `MAP_DRIVER`, I-11). |
| `licence_mismatch` | bool, nullable | V0005. The licence read off the page differs from the Mercury-supplied driver's. Since 2026-12-01 such a DMER goes to Intake as an error (`LICENCE_MISMATCH`), still counted into that driver's batch. |
| `first_seen_at` / `updated_at` | timestamptz | `updated_at` is set on **every** write to this row, by every stage — it is what the reconciliation sweeper's stall-detection query scans. |

`pipeline_status` changes are **atomic compare-and-set** writes (`UPDATE ... WHERE id = :id AND
pipeline_status = :expected`, validated against the state machine first) — never read, check in
code, then write. A caller whose expected status is stale gets `StaleStatusError` and must stop
without overwriting the other writer's result (`dmer_common.db.DmerDocumentRepository.upsert_status`).

Unique on `document_guid` — this is what makes re-polling and webhook overlap safe (idempotent
upsert; see [Ingest](stages/01-ingest.md)).

### `dmer_stage_run`

The audit trail. One row per document, per stage, per attempt. **Every stage writes one of these**
(insert `RUNNING` at start, update to `SUCCEEDED`/`FAILED` at end) — this convention is not
repeated in each stage doc.

| Column | Type | Notes |
|---|---|---|
| `id` | bigserial PK | |
| `document_id` | uuid FK → `dmer_document.id` | |
| `stage` | enum | `INGEST`, `EXTRACT`, `DRIVER_LOOKUP` (V0005), `NORMALIZE`, `RULES`, `DECISION`, `POST` (see stage docs for exact value per stage). |
| `status` | enum | `RUNNING`, `SUCCEEDED`, `FAILED`. |
| `attempt_no` | int | Previous attempts for the same `(document_id, stage)` + 1, computed by the writer — **not** the queue message's `attempt` (Service Bus redelivery doesn't change it). |
| `started_at` / `ended_at` | timestamptz | |
| `output_blob_url` | text, nullable | The blob this attempt produced, if any. |
| `model_version` | text, nullable | DI custom model version, GPT prompt/schema version, or rules version — whichever applies to the stage. Extraction writes `di=<custom model>;prompt=<prompt version>` (`prompt=unversioned` until prompt pinning is decided). |
| `error_code` / `error_detail` | text, nullable | Set on `FAILED`. `error_code = ABANDONED` marks a run left `RUNNING` by a crash or lost lock, closed when the next attempt starts. Extraction writes a step-based failure code (see [Extraction §Failure codes](stages/02-extraction.md#failure-codes)) and a PII-safe `key=value` detail — exception type, HTTP status, circuit state — **never the exception message**, which can carry extracted PII/clinical values. |

Index: `(document_id, stage, attempt_no DESC)` — the replay/timing query.

Shared writer: `dmer_common.db.StageRunRepository` (`start` / `succeed` / `fail`). A stage writes a row
only when it actually does its work — a replay that no-ops or only re-publishes writes none.

### `driver`

The grouping key, independent of Mercury, because documents must be grouped by licence even when
Mercury returns no driver object.

| Column | Type | Notes |
|---|---|---|
| `driver_key` | uuid PK | Internal identifier. **Never put the licence number on a queue message** — use `driver_key` (security requirement, §9.2). |
| `licence_number` | text, **UNIQUE** | Canonical 8-digit form before the uniqueness check: BC licences are digits only, 7 or 8 long (8-digit since July 2023); separators stripped, and around the number a leading `DL` / `DL#` / `DL No.` label and `:` / `#` too (a `:` or `#` between digits stays invalid); 7-digit numbers zero-padded to 8, anything else invalid (letters are never turned into digits). One shared normalizer — `dmer_common.licence.normalize_licence` — for Ingest and Extraction. |
| `mercury_driver_id` | text, nullable | |
| `first_name` / `last_name` | text | |
| `last_synced_at` | timestamptz | |

`INSERT ... ON CONFLICT (licence_number) DO UPDATE` — written by Ingest (when Mercury supplies
a driver object). Extraction does **not** write it; it records `dmer_extraction.licence_number_read`
only. Creating a row from a page-read licence belongs to [Document Orchestration's Driver Lookup
activity](stages/03-document-orchestration.md#activity-driver-lookup).

### `driver_evaluation`

The join unit — the row that makes "waiting on siblings" explicit and queryable.

| Column | Type | Notes |
|---|---|---|
| `id` | uuid PK | |
| `driver_key` | uuid FK → `driver.driver_key` | |
| `status` | enum | `WAITING`, `STALE`, `READY`, `EVALUATING`, `DECIDED`, `POSTED` — see [Status modelling](#status-modelling). |
| `expected_document_count` | int | Set from the Mercury `POST drivers/lookup` call — by [Document Orchestration's Driver Lookup activity](stages/03-document-orchestration.md#activity-driver-lookup), **not** by Extraction; **re-verified** at decision time (question: a new document may have arrived mid-wait). |
| `completed_document_count` | int | Incremented by the rule-engine activity each time a sibling document reaches `RULES_APPLIED`. |
| `last_mercury_check_at` | timestamptz | |
| `evaluated_at` | timestamptz, nullable | |
| `decision_summary` | jsonb | How many documents, how many duplicates, how many cut off, which document was retained, which rule path was taken. |

`INSERT ... ON CONFLICT (driver_key, open) DO UPDATE` per the architecture doc — **the meaning of
"open" is not fully specified**; see [Open Questions](#open-questions--decisions-required).

### `dmer_extraction`

One row per document (1:1 with `dmer_document`) — the extracted values that need to be *queried*,
not merely stored (the full extraction JSON lives in the `extracted-dmer` blob).

| Column | Type | Notes |
|---|---|---|
| `document_id` | uuid PK, FK → `dmer_document.id` | |
| `licence_number_read` | text, nullable | As read from the page (may disagree with Mercury's driver object), in the same canonical 8-digit form as `driver.licence_number`. Null only when absent or not a valid 7/8-digit licence — model confidence does not gate it (it stays in the extraction blobs). |
| `exam_date` | date, nullable | |
| `physician_name` | text, nullable | |
| `has_header` / `has_signature` / `is_cutoff` | bool | Three separate flags, deliberately not collapsed — Intake needs to know which half of the form is missing. |
| `page_count` | int | |
| `confidence_avg` | numeric | |
| `comparison_fields` | jsonb | The canonicalized subset used for duplicate detection (trimmed, lowercased, normalized dates/numbers). |
| `comparison_hash` | char(64) | sha256 of `comparison_fields`. Indexed — this is what makes duplicate detection a hash lookup instead of a blob diff. |

### `rule_evaluation`

One row **per evaluation, not per document** — a re-run creates a new row; nothing is overwritten.

| Column | Type | Notes |
|---|---|---|
| `id` | bigserial PK | |
| `document_id` | uuid FK → `dmer_document.id` | |
| `rules_version` | text FK → `rules_version.version` | |
| `all_outcomes` | jsonb | `{"rule_engine_outcome_code": ..., "candidates": [...]}` — every candidate outcome the engine returned, with its inputs (not just the winner), and the engine's own outcome. That differs from `selected_outcome_code` only when a clean pass needs the driving-record check (selected `IN`); `selected_reason` says why. |
| `selected_outcome_code` | text | |
| `selected_reason` | text | |
| `priority_rank` | int | |
| `evaluated_at` | timestamptz | |
| `fit_letter` | bool, nullable | V0007. A FIT letter applies to the outcome: true when any candidate at the engine's winning action has `fit_letter` (the per-candidate flags are in `all_outcomes`). Null on evaluations recorded before V0007. |

### `driver_evaluation_document`

V0004. Marks a document as counted toward its driver's `completed_document_count`, so the count is
incremented once per document however often the Rule Engine activity is retried or re-run.

| Column | Type | Notes |
|---|---|---|
| `driver_evaluation_id` | uuid FK → `driver_evaluation.id` | PK with `document_id`. |
| `document_id` | uuid FK → `dmer_document.id` | |
| `counted_at` | timestamptz | |

### `rules_version`

One row per published `rules.json`, so a past decision can be reproduced exactly.

**Written only by maintenance** — a person or agent publishing or correcting `rules.json` — never by
the pipeline. The Rule Engine activity looks up the active ruleset's row by `checksum` and refuses to
evaluate (`RulesetUnavailableError`, logged at ERROR with the checksum) when none matches.

- **`version` naming:** the date of the procedures the rules implement, ISO format —
  `2026-06-12` for the Triage Sort Procedures of 12 Jun 2026. A later published file for the same
  procedures adds a revision: `2026-06-12.2`, `2026-06-12.3`, … Unique per file, sorts as text,
  one spelling; display it as "Jun 12 2026" where a human reads it. V0008 enforces the format
  (`ck_rules_version_version`) and folded the activity's earlier `sha256-…` registrations into `2026-06-12`.
- **During development** corrections to the JSON keep the same version: maintenance uploads the
  file and updates that row's `checksum` (and `blob_url`) — no new row. The exact file behind
  an older dev evaluation is therefore not kept.
- **In production** every change to the file in Blob Storage gets a new version row.

| Column | Type | Notes |
|---|---|---|
| `version` | text PK | ISO procedures date, plus `.N` for a later file of the same procedures — e.g. `2026-06-12`, `2026-06-12.2`. |
| `blob_url` | text | Points into the `rules` container (see `azure-blob-storage.md`). |
| `checksum` | char(64) | |
| `activated_at` / `activated_by` | timestamptz, text | |

### `dmer_decision`

The final per-document outcome. Written **once, atomically with the outbox row**, by
[Post-Processing](stages/08-post-processing.md) — never by the Decision Gateway directly.

| Column | Type | Notes |
|---|---|---|
| `id` | uuid PK | |
| `document_id` | uuid FK → `dmer_document.id` | |
| `driver_evaluation_id` | uuid FK → `driver_evaluation.id` | |
| `outcome_code` | enum | `CP`, `IN`, `PR`, `PU`, `TCM`, `CR` — Mercury/business outcome codes. **Definitions are not in the architecture document**; source them from Intake/business-rules documentation before building the rule engine's outcome table. Flagged in [Open Questions](#open-questions--decisions-required). |
| `is_duplicate` | bool | |
| `duplicate_of_document_id` | uuid FK → `dmer_document.id`, nullable | Self-referencing via `dmer_decision`; see the `duplicate_of` edge on the ERD. |
| `duplicate_reason` | text, nullable | Human-readable, for Intake to inspect when they disagree. |
| `superseded_by_cutoff_rule` | bool | Set when a cut-off document was excluded from the outcome decision in favour of a clear sibling. |
| `driver_mapped` | bool | |
| `proposed_driver_key` | uuid, nullable | Set when Mercury had no driver object but a licence resolved to exactly one driver (question I-11: AI may map automatically). |
| `decision_reason` | jsonb | The rule path, the diff that forced `IN`, the cut-off flags that applied. For a fallback: the failure category, the failed stage, and the dead-letter reason. |
| `decided_by` | enum | `AI`, `FALLBACK`, `MANUAL` — a fallback outcome must never be mistaken for a considered one. A `FALLBACK` row is **only** ever produced by [DLQ Drain](stages/10-dlq-drain.md) for a `PERMANENT_BUSINESS` failure under an explicit business rule; it is never produced for a transient, processing, or unknown failure. |
| `fallback_reason_code` | text, nullable | Set only when `decided_by = FALLBACK`. The enumerated reason (e.g. `PERMANENT_UNREADABLE_DOCUMENT`) explaining why a fallback was permitted — see [DLQ Drain §Reason codes](stages/10-dlq-drain.md#reason-codes). Non-null on every fallback row; null otherwise. |
| `decided_at` | timestamptz | |

**Duplicate-decision prevention:** a document has **at most one** `dmer_decision` row, ever. The
DLQ Drain's fallback insert is guarded (`WHERE NOT EXISTS` on `document_id`) so a redrive cannot add
a second decision or overwrite a human/AI decision that landed first (see the immutability rule in
[Post-Processing](stages/08-post-processing.md#decision-immutability-after-human-review-question-i-2-answered)).
A partial unique index enforces this at the database level:

```sql
-- at most one decision per document
CREATE UNIQUE INDEX ON dmer_decision (document_id);
```

Duplicates and outcomes are recorded here, **not** on `dmer_document` — a document is a fact; being
a duplicate is a decision, and decisions can change when a new sibling arrives (question I-10).

### `mercury_outbox`

The delivery guarantee. One row per intended Mercury operation, written in the **same transaction**
as `dmer_decision`.

| Column | Type | Notes |
|---|---|---|
| `id` | uuid PK | |
| `document_id` | uuid FK → `dmer_document.id` | |
| `operation` | enum | `UPDATE_OUTCOME`, `MARK_DUPLICATE`, `MAP_DRIVER`, `CREATE_CASE` — see `message-contracts.md` for payload shape per operation. |
| `payload` | jsonb | |
| `idempotency_key` | text, **UNIQUE** | Sent to Mercury on every attempt so a retried POST/PUT is safe (pending question M-6: does Mercury actually honour an idempotency key?). |
| `status` | enum | `PENDING`, `SENT`, `FAILED`. |
| `attempt_count` | int | |
| `next_attempt_at` | timestamptz | Exponential backoff schedule. |
| `last_error` | text, nullable | |
| `sent_at` | timestamptz, nullable | |
| `mercury_response` | jsonb, nullable | |

### `processing_error`

The failure register — populated by the [DLQ Drain](stages/10-dlq-drain.md) and by handled errors
(e.g. the reconciliation sweeper detecting a stall), and by the Document Orchestration whenever
it routes a document to `MANUAL_REVIEW` (Driver Lookup's unresolvable licences as
`PERMANENT_BUSINESS`; an activity's poison result as `PERMANENT_BUSINESS`; exhausted retries as
`UNKNOWN`). `failure_category`, `reason_code` and `redrive_count` are added by V0006, which also
makes the legacy `error_class` nullable (`UNKNOWN` has no legacy equivalent).

| Column | Type | Notes |
|---|---|---|
| `id` | bigserial PK | |
| `document_id` | uuid FK → `dmer_document.id` | |
| `stage` | enum | Same stage enum as `dmer_stage_run`. |
| `error_class` | enum | Legacy classification, retained for back-compat: `TRANSIENT`, `POISON`, `DOWNSTREAM`. New rows should also set `failure_category` (below); `POISON` maps to `PERMANENT_BUSINESS`, `DOWNSTREAM` to `PROCESSING`. See `azure-service-bus.md` and [DLQ Drain](stages/10-dlq-drain.md#failure-categorization-the-first-thing-the-drain-does) for the classification rule. |
| `failure_category` | enum | `PERMANENT_BUSINESS`, `TRANSIENT`, `PROCESSING`, `UNKNOWN` — the category that governs whether a fallback decision may be produced. **Only `PERMANENT_BUSINESS` may accompany a `dmer_decision`.** |
| `reason_code` | text | Stable enumerated reason string (e.g. `PERMANENT_UNREADABLE_DOCUMENT`, `TRANSIENT_LOCK_EXPIRED`, `UNKNOWN_UNCLASSIFIED`) — see [DLQ Drain §Reason codes](stages/10-dlq-drain.md#reason-codes). Makes failures queryable/auditable rather than free-text-only. |
| `message` | text | Raw dead-letter reason string, verbatim. |
| `dlq_message_id` | text, nullable | |
| `redrive_count` | int, default 0 | On a DLQ Drain row that redrove the message: which redrive it was (1, 2, ...). The drain counts a document's `resolution = REDRIVEN` rows per stage against `DLQ_REDRIVE_MAX_ATTEMPTS`; past it, the row is `UNKNOWN` / `UNKNOWN_REDRIVE_EXHAUSTED`. |
| `occurred_at` | timestamptz | |
| `resolved_at` / `resolution` | timestamptz, text, nullable | On DLQ Drain rows, `resolution` is what the drain did: `REDRIVEN` (with `resolved_at`), `FALLBACK_QUEUED`, `MANUAL_REVIEW`, `RECORDED` or `STALE`. |

Unique on `(document_id, stage, dlq_message_id)` where `dlq_message_id` is set (V0012) — makes re-draining the same dead-lettered message
a no-op rather than a duplicate row (see [DLQ Drain §Idempotency](stages/10-dlq-drain.md#idempotency-requirements)).

### `poll_checkpoint`

Where the poller got to, per source (`BACKLOG` or `REALTIME`).

| Column | Type | Notes |
|---|---|---|
| `source` | text PK | |
| `last_cursor` | text, nullable | Mercury's `nextLink` URL from the last page fetched, followed as-is on the next poll — not a page number. Was `last_page int` (matching the architecture doc's ERD) until the poller was actually built and that type didn't fit cursor-based pagination (question M-2: confirmed). Null between poll cycles (last page of a cycle had no `nextLink`) or on first run. |
| `last_received_date` | timestamptz | |
| `last_run_at` | timestamptz | |

### `message_idempotency`

Durable consumer-side message idempotency (`dmer_common.messaging.PostgresIdempotencyStore`). One
row per consumer per message. Semantics and crash behaviour:
[message-contracts.md §Message idempotency](message-contracts.md#message-idempotency-consumer-side).

| Column | Type | Notes |
|---|---|---|
| `scope` | text | The consumer, e.g. `di-processor/dmer-raw`. |
| `message_id` | text | Service Bus `messageId`. |
| `status` | text | `PROCESSING` (claimed) or `COMPLETED`. |
| `claim_token` | text | Random per claim; only its holder may complete or release it. |
| `claimed_at` / `lease_expires_at` | timestamptz | A `PROCESSING` claim past `lease_expires_at` may be taken over. |
| `processed_at` | timestamptz, nullable | Set when `COMPLETED`. |
| `attempts` | int | Number of claims, for diagnostics. |

**Primary key `(scope, message_id)`** — the uniqueness that makes the claim atomic. Rows are never
updated to `COMPLETED` before the handler succeeds; a failed handler deletes its claim. No
retention/cleanup job exists yet: completed rows accumulate (one per message per consumer) — add a
purge older than the Service Bus duplicate/replay horizon when the migration tool is chosen.

## Status modelling

Two orthogonal fields on `dmer_document`, not one 20-value enum — `current_stage` says *where* a
document is, `pipeline_status` says *how it is doing*.

### `dmer_document.pipeline_status` (document lifecycle)

```
RECEIVED → DOWNLOADED → EXTRACTING → EXTRACTED → NORMALIZED → RULES_APPLIED
    → AWAITING_DRIVER_COMPLETION → DECIDED → POSTING → COMPLETED
```

`MANUAL_REVIEW` is reachable from `EXTRACTING`, `NORMALIZED` (retries exhausted), or any stage via
poison/DLQ. `AWAITING_DRIVER_COMPLETION` is an **explicit row**, never an implicit gap — it is
what the reconciliation sweeper and the driver orchestration both key off.

### `driver_evaluation.status` (the join, one per driver batch)

```
WAITING → READY → EVALUATING → DECIDED → POSTED
```

`WAITING → STALE` when no progress past SLA (found by the sweeper) → `READY` when the sweeper
re-signals. `READY` also re-verifies against Mercury before proceeding to `EVALUATING`. See
[Driver Orchestration](stages/06-driver-orchestration.md).

Full diagram: `docs/architecture/Figure3_Status_Lifecycle.png`.

## Indexes that matter

```sql
-- idempotent ingest
CREATE UNIQUE INDEX ON dmer_document (document_guid);
-- the sweeper's main scan
CREATE INDEX ON dmer_document (pipeline_status, updated_at);
-- the Page Poller's daily limit: records first stored since midnight (V0013)
CREATE INDEX ON dmer_document (first_seen_at);
-- driver completeness checks
CREATE INDEX ON dmer_document (driver_key, pipeline_status);
CREATE INDEX ON driver_evaluation (status, last_mercury_check_at);
-- outbox publisher poll
CREATE INDEX ON mercury_outbox (status, next_attempt_at) WHERE status = 'PENDING';
-- duplicate detection
CREATE INDEX ON dmer_extraction (comparison_hash);
-- stage timings and replay
CREATE INDEX ON dmer_stage_run (document_id, stage, attempt_no DESC);
-- at most one decision per document (duplicate-decision prevention)
CREATE UNIQUE INDEX ON dmer_decision (document_id);
-- re-drain idempotency: one processing_error row per dead-lettered message
CREATE UNIQUE INDEX ON processing_error (document_id, stage, dlq_message_id);
```

## `document_guid` is not a content key

`dmer_document.document_guid` is unique so that the same **delivery** (poller re-scan, webhook
retry, redelivered message) is a no-op. Per question M-7, Mercury confirmed `document_guid` is
**not** guaranteed stable across a re-upload of the same physical document — a re-uploaded PDF may
get a new guid while belonging to the same driver and case. This means:

- `document_guid` uniqueness prevents re-processing the *same delivery* twice. It does **not**
  detect duplicate *content* — that is `dmer_extraction.comparison_hash`'s job, evaluated at the
  driver join (see [Decision Gateway](stages/07-decision-gateway.md), step 3).
- Do not add logic anywhere that treats "new `document_guid`" as "definitely a new document" for
  business purposes — only for delivery idempotency.

## Alignment gaps vs. current code

`libs/dmer_common/src/dmer_common/db/documents.py` and `status.py` implement a `documents` table
and a `DocumentStatus` enum (`received → extracting → sectioning → combining → combined →
published`, plus `failed`) built for the original architecture's single `di-processor`
responsibility. Under the revised architecture:

- The table is `dmer_document`, with the column set above — not `documents`.
- Status is **two fields** (`current_stage`, `pipeline_status`), not one five-value enum scoped to
  extraction sub-steps.
- Ten more tables (`dmer_stage_run`, `driver`, `driver_evaluation`, `dmer_extraction`,
  `rule_evaluation`, `rules_version`, `dmer_decision`, `mercury_outbox`, `processing_error`,
  `poll_checkpoint`) have no repository code yet.

**Recommendation:** replace `documents.py`/`status.py` with a `dmer_document.py` repository (same
`ON CONFLICT` idempotency pattern is reusable) plus a repository per table above, and add a shared
`dmer_stage_run` writer (start/succeed/fail helper) that every stage's activity/function calls —
see each stage doc's "Implementation considerations" section. The transition-validation approach in
`status.py` (`is_valid_transition`, unit-testable without a database) is worth keeping as a pattern
for the new `pipeline_status` and `driver_evaluation.status` state machines.

## Open Questions / Decisions Required

- **`driver_evaluation (driver_key, open) DO UPDATE`** — the architecture document specifies this
  conflict target but does not define what "open" means (a boolean column? a partial unique index
  on `status NOT IN ('DECIDED', 'POSTED')`?). Needs a decision before the migration is written.
  Related to question I-10 (a new DMER after a batch is posted is "treated separately" — implying a
  *new* `driver_evaluation` row per batch, not a reopened one).
- **Outcome code definitions** (`CP`, `IN`, `PR`, `PU`, `TCM`, `CR`) are referenced throughout the
  architecture document but never defined there. Source the business definitions from Intake before
  building the rule engine's outcome table and `dmer_decision.outcome_code` enum.
- **Normalized clinical JSON in Postgres** (question I-17 answered "30–90 days" for blob retention,
  but whether the *normalized* JSON may also live as `jsonb` on `dmer_extraction` — for reporting
  and rule tuning — needs separate privacy/security sign-off per §9.2 and §7.3 of the architecture
  document). Until confirmed, do not add a normalized-content jsonb column.
