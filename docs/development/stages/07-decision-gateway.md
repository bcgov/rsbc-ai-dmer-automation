# Activity: Decision Gateway

Source: architecture doc §4.4.3. Part of [Driver Orchestration](06-driver-orchestration.md).
Data model: `../data-model.md`.

## Purpose

Determines whether a driver's DMER batch is complete and, if so, computes the outcome for every
document in it: completeness, cut-off precedence, duplicate detection, differing-content handling,
single-document pass-through, and driver-mapping proposals. **Does not write `dmer_decision`** —
it computes the outcome; [Post-Processing](08-post-processing.md) commits it together with the
outbox rows so the decision and the intent to deliver it cannot be separated.

## Trigger / reads / writes

| | |
|---|---|
| Type | Durable activity inside the Driver Orchestrator |
| Reads | Mercury `POST drivers/lookup`; `dmer_document` and `dmer_extraction` for every document of the driver; `rule_evaluation` for each |
| Writes | `driver_evaluation` only — nothing else until the decision is final |
| Runs | Once per driver batch, never concurrently for the same driver (see `../06-driver-orchestration.md`) |

## Step 1 — Completeness

Call Mercury `POST drivers/lookup`. Take the documents whose `document_status` is
`Uploaded` (`MERCURY_WAITING_DOCUMENT_STATUSES`). Only the status is checked, **not `dps_date`**
(decided 2026-11-19; this replaces the earlier "and `dps_date` is empty" rule from I-9).
**Documents we have already given an outcome are skipped** (matched by the lookup's `document_id`,
our `document_guid`, against `UPDATE_OUTCOME` rows in `mercury_outbox`): Mercury keeps a DMER
`Uploaded` until a person reviews it — through our AI Processed mark and our posted outcome — so a
DMER decided in an earlier batch would otherwise count as waiting for the driver's next one
(I-10), e.g. a re-fax arriving before Intake has reviewed the first copy. Per question I-8 (answered): a document with status `Rejected` **does
count** toward "all documents processed" — do not wait on it.

If any qualifying document has not reached `RULES_APPLIED` in our database, set
`driver_evaluation.status = WAITING`, record `last_mercury_check_at`, and **stop**. This is an
explicit recorded state, not a silent return — the entire point of this stage's redesign.

## Step 2 — Cut-off precedence

| Situation | Outcome |
|---|---|
| All DMERs for the driver are cut off | `IN` — send to Intake for review, with the cut-off reason surfaced so Intake can request a re-fax rather than re-reading an illegible page (question I-5, answered). |
| Some cut off, at least one clear | Evaluate using the clear scan only; the cut-off documents are excluded from the outcome decision and marked `superseded_by_cutoff_rule`. |
| None cut off | Proceed to Step 3 with all documents. |

**Recency never wins over legibility** (question I-4, answered): if a driver has one cut-off and
one clear DMER and the cut-off one is newer, still use the clear one for the outcome — *unless*
their content actually differs, in which case send the case for manual review (`IN`) rather than
silently preferring either. Concretely: compare the cut-off document's readable fields against the
clear document's; if they agree, use the clear document; if they disagree (or disagreement can't be
established because the cut-off document doesn't have enough surviving content to compare), route
to manual review.

## Oldest and newest: Mercury's `uploadedDate`

Steps 3 and 4 pick the **newest** document by Mercury's `uploadedDate`. The gateway reads it from its
own `POST drivers/lookup` at decision time (step 1's call; each `documents[]` entry carries
`uploadedDate`, matched to our `document_guid` by `documentRecordId`). It is parsed like
`receivedDate` (`MERCURY_RECEIVED_DATE_TIMEZONE` when it has no offset) and recorded in each
decision's `decision_reason.uploaded_date`. Ties are broken by `received_date`, then `document_guid`;
a document Mercury gives no upload date for counts as the oldest (logged as a count). The order
documents were processed, created or loaded in is never used, so a retried evaluation gives the same
answer. Implemented 2026-12-04 (`decision/gateway.py` `_recency`, `batch.uploaded_dates`).

## Step 3 — Same content (duplicates)

Compare the canonical `comparison_hash` values from `dmer_extraction`. **Identical hash means the
same content**: one version of the DMER. Its **newest** copy is processed on its own rule engine
outcome; every older copy is marked `is_duplicate` with `duplicate_of_document_id` pointing at the
processed one (path `duplicate_rejected`) and Mercury receives `aiIsDuplicate: true` — **whatever the
outcomes** (requirement of 2026-12-04; previously only when every copy was CP). When identical copies
got different rule outcomes (the rule engine also reads handwriting, which can vary), the newest
copy's outcome is applied and the comment says so.

**Do not use full JSON equality for duplicate detection.** Two scans of the same physical page will
differ in whitespace, confidence values, and occasional characters — e.g. on the sample DMER,
section D contains handwritten scores such as "MMSE 26/30" and "MoCA 19/30", and two OCR passes can
easily disagree on a digit. This is exactly why `dmer_extraction.comparison_fields` is an explicit,
canonicalized (trimmed, lowercased, normalized dates/numbers) field set, hashed and compared as a
hash — not a blob diff. A **false negative** (two identical documents judged as differing) means
each is processed on its own outcome (step 4) — never merged. A false positive (two genuinely
different documents judged identical) is the failure to avoid — keep the comparison field set
conservative. A document without a hash is never the same content as another.

## Step 4 — Different content

When the batch holds more than one version (the newest copy of each `comparison_hash`, after step 3):

| Versions' rule outcomes | Result |
|---|---|
| **All CP** | The newest version stays `CP` (`duplicate_retained`); every older version is rejected as its duplicate (`clean_pass_superseded`, with the fields that differ kept in its `decision_reason`). |
| **Anything else** (different outcomes, or the same non-CP outcome) | Each version is processed on **its own** rule outcome (`differing_content`); nothing is rejected. The comment lists the fields that differ and notes that each was processed on its own outcome. |

This replaces the earlier "every copy `IN`" rule and the pending I-6 working answer ("newest wins"
for any differing DMERs) with the requirement of 2026-12-04. Three or more documents are handled by
collapsing each hash group to its newest copy first, then applying the table to the versions.

## Step 5 — Single document

If exactly one qualifying DMER exists, keep the rule engine outcome unchanged.

## Step 6 — Driver mapping

If Mercury returned no driver object but a licence was read from the page and resolves to exactly
one driver, record `driver_mapped = false` and `proposed_driver_key` so Post-Processing can request
the mapping. Per question I-11 (answered): **the AI may map the driver automatically** using the
Mercury API — this is not a human-confirm-every-mapping requirement. The mapping itself is made
earlier, by [Document Orchestration's Driver Lookup](03-document-orchestration.md#activity-driver-lookup)
(`dmer_document.driver_resolved_by = LICENCE_LOOKUP`), so this step only records it.

When the licence matches no driver or matches more than one (question I-12, answered: send for
human review, mentioning the licence information and reason in the comment), the document never
reaches this gateway: Driver Lookup routes it to `MANUAL_REVIEW` and its orchestration ends, since
without a driver it can't join a driver batch. Driver Lookup queues their I-12/I-22 outcome (IN, with
the reason and licence in the comment) itself — see [Post-Processing](08-post-processing.md#implementation).

## Database writes

| Table | Operation | Fields |
|---|---|---|
| `driver_evaluation` | `UPDATE` | `status` moves `WAITING` → `READY` → `EVALUATING` → `DECIDED`; `expected_document_count` refreshed from the live Mercury response; `completed_document_count`; `last_mercury_check_at`; `evaluated_at`; `decision_summary` (jsonb — how many documents, how many duplicates, how many cut off, which document was retained, which rule path was taken). |
| `dmer_document` | `UPDATE` | `mercury_document_status` and `dps_date` refreshed from the completeness call — **this is the safe point** to refresh Mercury-side metadata (see `01-ingest.md#why-do-nothing-not-do_update`); `pipeline_status = DECIDED` once step 6 completes. |
| `dmer_stage_run` | `INSERT` then `UPDATE` | `stage = DECISION`, `status`, `attempt_no`, timings. |

`dmer_decision` rows are **not** written here — see [Post-Processing](08-post-processing.md).

## Failure handling

A Mercury `POST drivers/lookup` failure at Step 1 is transient — retry with backoff; if the
retry budget is exhausted, leave `driver_evaluation.status = WAITING` rather than guessing at
completeness, and let the [Reconciliation Sweeper](09-reliability-components.md) retry the whole
gateway pass later. Never proceed to Steps 2–6 on stale or partial completeness data.

## Interaction with upstream/downstream

Reads the outputs of every sibling document's [Rule Engine activity](05-activity-rule-engine.md).
Feeds [Post-Processing](08-post-processing.md) within the same orchestration instance.

## Configuration / environment variables

Shares `MERCURY_DRIVER_LICENCE_API_BASE_URL` and Mercury credentials with
[Driver Orchestration](06-driver-orchestration.md).

## Idempotency requirements

Safe to re-run: it only ever reads plus updates `driver_evaluation`/`dmer_document` metadata fields
that are themselves idempotent (re-setting the same completeness state twice is harmless). The
serialization guarantee from [Driver Orchestration](06-driver-orchestration.md) is what prevents
two concurrent runs, not this activity's own logic.

## Logging / auditing

Log the full `decision_summary` structure at the point it's computed (into the DB row) — but keep
INFO-level logs to counts and outcome codes, not field-level diffs (those can carry
near-clinical content; see §9.2).

## Implementation considerations for Claude Code

- This activity has no placeholder code anywhere in the repo — see
  `06-driver-orchestration.md#alignment-gaps-vs-current-code` for the recommended service folder.
- `libs/dmer_common/src/dmer_common/mercury_client/__init__.py` needs the `POST drivers/lookup`
  call added (currently an empty docstring stub) — question M-5 confirms this endpoint returns only
  DMERs, which simplifies the completeness filter (no need to exclude non-DMER document types).
- The comparison-hash lookup (`dmer_extraction.comparison_hash`, indexed per `../data-model.md`)
  should be a simple equi-join across the driver's documents — no fuzzy matching needed given the
  canonicalization happens upstream in Extraction.

## Example payload — `decision_summary` (illustrative shape, not a fixed schema)

```json
{
  "document_count": 3,
  "duplicate_count": 1,
  "cut_off_count": 1,
  "retained_document_id": "8f3c1b2a-...",
  "rule_path": "PR",
  "notes": "one cut-off document superseded by a clear sibling; one duplicate by comparison_hash"
}
```

## Open Questions / Decisions Required

- **I-6** — superseded by the requirement of 2026-12-04 (steps 3 and 4): same content → newest
  processed, older rejected; different content → older rejected only when every version is CP,
  otherwise each processed on its own outcome. Still to confirm: which outcome identical copies get
  when the rule engine disagreed between them (implemented: the newest copy's).
- **Across batches** — steps 3 and 4 compare the documents decided **together** (one batch). A DMER
  that arrives after the driver's previous batch was decided gets its own batch and is not compared
  with the earlier one, whose outcome has already been sent.
- **I-4** cut-off-vs-clear content disagreement handling — **implemented 2026-11-23**
  (`decision/gateway.py`, `_cut_off_differences`): the cut-off copy is compared with the clear copy
  on what is readable on it — `medical_examination_date`, `medical_issued_date`, `physician.*`
  when read, and every ticked checkbox (unticked boxes and empty fields may be in the missing part,
  so they aren't compared). Any difference, or nothing readable to compare → every copy `IN`
  (path `cut_off_differs`, fields listed); a match → the cut-off copy is rejected as a duplicate
  of the clear version it matches (any outcome, since 2026-12-04). With several clear versions, a
  cut-off copy must match one of them. Confirm the field set with Intake.
