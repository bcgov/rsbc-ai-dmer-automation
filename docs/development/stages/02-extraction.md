# Stage 2 — Extraction

Source: architecture doc §4.2. Figure: `docs/architecture/Figure1_Revised_Architecture.png`
("Stage 2 — Extraction, the only container app"). Data model: `../data-model.md`. Messages:
`../message-contracts.md`.

## Purpose

Turn a scanned page into structured data, and record the licence number as read from the page.
Establishing which driver the document belongs to is **not** done here (see
[Driver resolution is not performed in Extraction](#driver-resolution-is-not-performed-in-extraction)).
This is **the only Container App in the design**. It earns that because it
runs for tens of seconds to minutes per document, loads models, splits images, and scales on a
completely different curve from the rest of the pipeline (bounded by Document Intelligence/OpenAI
quota, not by cost). See `../services/azure-container-apps.md` for the KEDA scale rule.

## Trigger / reads / writes

| | |
|---|---|
| Type | Azure Container App, Service Bus queue consumer on `dmer-raw`, KEDA scale rule on queue depth |
| Reads | `raw-dmer` blob; Document Intelligence custom model + `prebuilt-ocr`; Azure OpenAI GPT-5.1 |
| Writes | `extracted-dmer` blob, `dmer_extraction`, `dmer_document`, `dmer_stage_run` |
| Publishes | `dmer-extracted` |
| Concurrency | Max replicas bounded by Document Intelligence and Azure OpenAI quota, not cost |

## Processing steps, in order

1. **Replay guard and download.** If `pipeline_status` is already `EXTRACTED` or later, complete
   the message and return. Otherwise download the PDF from `raw-dmer`.
2. **Custom Document Intelligence model.** Produces the printed content as field/value JSON: the
   checkbox states across sections A–G, the physician block, the licence/DOB band, the reason for
   examination, and form identifiers. This is the deterministic half of extraction — trust it over
   anything a model infers later.
3. **Page segmentation.** Split the document into the regions that carry handwriting: principally
   section D (details of conditions), the visual acuity entries in section B, the follow-up
   interval in section C, and the examination date/signature in section F. Segmenting first and
   running OCR on smaller regions materially improves handwriting accuracy versus a single
   full-page pass.
4. **`prebuilt-ocr` over the handwriting regions.** Returns raw text plus positional information,
   per region.
5. **GPT-5.1 structuring.** Send the OCR output, region by region, with the target schema, to
   obtain structured JSON for the handwritten content. **Keep the prompt and schema versioned and
   record the version on the stage run** — a prompt change alters output, and future disputes will
   turn on which version produced a given result.
6. **Cut-off detection.** Determine whether the top and bottom bands of the form survived the
   fax/scan. Persist **three separate booleans** — `has_header`, `has_signature`, `is_cutoff` —
   rather than one collapsed flag, because Intake needs to know which half was missing.
7. **Licence read.** Record the licence number as read from the page on
   `dmer_extraction.licence_number_read` (canonical 8-digit form). This step only *records* the
   read — it does not resolve a `driver`, attach a `driver_key`, or touch `driver_evaluation`.
8. **Combine and hash.** Merge the custom-model result and the handwriting result into one JSON,
   write it to `extracted-dmer`, and compute the canonical comparison hash used later for duplicate
   detection. For every handwritten field the custom model also output, the confidences decide.
   The six visual acuity fields (`visual_acuity.corrected_*` / `uncorrected_*`, right, left and
   both) keep the custom-model value whenever the custom model read them with confidence 0.95 or
   above — an empty value included — whatever the handwriting result. Otherwise,
   a `high` handwriting result replaces the custom-model value; a `low` one replaces it unless the
   custom model read the field with confidence above 0.75, in which case the custom-model value is
   kept. The handwriting value used can be empty. The custom model defines the keys, and the
   handwriting result never adds one.
9. **Publish.** Send to `dmer-extracted` with `document_id`, the `driver_key` as received on
   `dmer-raw` (null when Mercury supplied none), and the extracted blob URL. `message_id` is
   `event_message_id("dmer-extracted", document_id)` — the same for every publish or replay of
   this document's extraction, and never the incoming `dmer-raw` ID (see
   [message-contracts.md](../message-contracts.md#message-envelope)).

### Cut-off detection in practice

On the MV2011C form, the top band carries the fax banner and the heading "DRIVER'S MEDICAL
EXAMINATION"; the bottom band carries the physician signature block, clinic address, and the
MV2011C form footer. Both are printed elements at fixed relative positions, so presence can be
determined from the `prebuilt-ocr` layout output **without an LLM call**. Treat the page as cut off
when **either** band is absent. Run this check before the expensive structuring call if you want to
save quota — but still extract the content, because a cut-off document's fields are needed for
duplicate comparison even when its outcome is superseded (see
[Decision Gateway](07-decision-gateway.md), step 2).

> **As implemented** (`services/di-processor/src/di_processor/extraction/cutoff.py`): the check
> reads the **custom-model** call's page layout, not the tiled `prebuilt-read` output — the tiled
> path runs on an image with the top Protected B band cropped off, so it can never see the header.
> A band is present when ≥ 2 of its printed labels fuzzy-match (≥ 0.80) inside its expected
> vertical band (header: top 20%; examiner/signature block: bottom 40%). The bottom band is also
> present if the model *located* one of its fields (`doctor_signature`, `medical_examination_date`,
> `physician_or_np_fax_present`) — located means a value or bounding region; an absent field still
> carries a high confidence, so confidence is ignored. **In addition**, the header needs the
> printed text the model reads into `reason_for_examination_and_class_present` to **equal**
> `REASON FOR EXAMINATION AND CLASS` exactly (case and spacing included). The bottom band does not
> need a text. Whether `physician_or_np_fax_present` **contains** `PHYSICIAN OR NP:` is recorded too;
> both results (`header_field_matched` / `signature_field_matched`) feed the not-a-DMER check below. The fax-machine banner is not an anchor. No
> page layout → all three flags `null` (undeterminable). Flags are written to `dmer_extraction` and
> to `combined.json` (`cutoff` section, with the matched evidence).

### Not a DMER form (`NOT_A_DMER_FORM`)

The page poller only checks Mercury's `documentType`, so a file Mercury labels DMER but that is
not an MV2011C (a letter, a lab report, a fax cover sheet, a blank page) used to be extracted as if
it were one: most fields came back empty, normalization found no conditions, and a single rule
(typically "visual acuity and visual field info not provided") sent it to Intake as IN.

Right after Stage A (and after `top_level.json` is written, which keeps the evidence), extraction
decides whether page 1 is an MV2011C (`cutoff.not_a_dmer_reason`). It is a DMER only when **both**:

1. **the custom model's document confidence is at least 0.95**
   (`analyzeResult.documents[0].confidence`, the model's confidence that page 1 is the form it was
   trained on; missing counts as below; `NOT_A_DMER_MIN_CONFIDENCE` overrides 0.95); **and**
2. **at least one of the form's printed texts** was read into its field, compared exactly:
   `reason_for_examination_and_class_present` **equals** `REASON FOR EXAMINATION AND CLASS`,
   **or** `physician_or_np_fax_present` **contains** `PHYSICIAN OR NP:`.

Otherwise it is not a DMER. These rules replaced "neither the header nor the examiner block found"
after TEST showed other RoadSafetyBC forms (e.g. an MV 2402) passing it: their "RoadSafetyBC"
header and generic bottom labels ("Examination Date", "TELEPHONE NO.") made them look like DMERs
cut off at the top, so they were linked to drivers, given cases and sent as Processed.
Measured on DEV and TEST (2026-12-02): real MV2011C pages, cut-off copies included, scored
**0.988-0.999** and had 61+ fields located; other documents scored **0.001-0.228** with 0-20
fields located. 0.95 sits in that gap.

When it stops:

- the run fails with `NOT_A_DMER_FORM` **before OCR and the LLM**, with a safe detail naming the
  rule: `document_confidence=0.067 < 0.95`, `document_confidence missing (need >= 0.95)` or
  `form text not found (reason_for_examination_and_class_present, physician_or_np_fax_present)`.
  No `ocr.json`, `handwritten.json`, `combined.json` or
  `dmer_extraction` row;
- the document goes to `MANUAL_REVIEW` and the message is dead-lettered;
- the [DLQ Drain](10-dlq-drain.md) classifies it `PERMANENT_BUSINESS` /
  `PERMANENT_NOT_A_DMER_FORM` (no redrive) and queues the Error outcome for Mercury (Team - Intake):
  "Unable to AI process due to error. The document does not appear to be a DMER form, or is too
  incomplete to identify." No driver link and no case are made for it.

A cut-off copy that kept one of the two texts (top or bottom), with the model confident it is its
form, is still a DMER: it carries on, and the [Decision Gateway](07-decision-gateway.md) handles it
as cut off. A copy that lost both is caught, which is why the note says "or is too incomplete to
identify".

The check is on by default; `NOT_A_DMER_CHECK_ENABLED=false` on the container app turns both rules
off without a code change. `top_level.json` keeps the evidence for every document:
`document_confidence`, `located_field_count` and the `cutoff` section (flags and the labels and
fields found); the Stage A log line records the same numbers and flags.

**Known limit:** only page 1 is checked, as only page 1 is extracted. A DMER sent behind a fax
cover sheet is reported as not a DMER rather than extracted from page 2.

### No doctor signature (`NO_DOCTOR_SIGNATURE`)

A DMER must be signed by the examining physician or NP. Right after the not-a-DMER check (so a
document that isn't a DMER is reported as that, not as unsigned), extraction reads the custom
model's signature-type field `doctor_signature`: Document Intelligence returns `valueSignature`
`signed` or `unsigned` when it finds the signature box, and nothing when the box isn't on page 1.
Anything but `signed` stops the document the same way as `NOT_A_DMER_FORM`:

- the run fails with `NO_DOCTOR_SIGNATURE` before OCR and the LLM, detail
  `doctor_signature=unsigned` or `doctor_signature=not found`;
- the [DLQ Drain](10-dlq-drain.md) classifies it `PERMANENT_BUSINESS` /
  `PERMANENT_NO_DOCTOR_SIGNATURE` and queues the Error outcome for Mercury (Team - Intake):
  "Unable to AI process due to error. No doctor signature was found on the DMER."

`top_level.json` records `doctor_signature` (`signed` / `unsigned` / `not found`), and the signature
field's own value is kept as `signed` / `unsigned`. `DOCTOR_SIGNATURE_CHECK_ENABLED=false` turns
the check off.

**Effect on cut-off copies:** a copy cut off at the bottom has lost its signature box, so it now
goes to Intake as unsigned instead of reaching the [Decision Gateway](07-decision-gateway.md),
where it could have been superseded by a clear copy of the same DMER. Copies cut off at the top
keep their signature and are unaffected.

### Driver resolution is not performed in Extraction

**Decided (2026-09-23):** Extraction does **not** do driver identification (resolving/creating the
`driver` row and attaching `driver_key` when Mercury supplied none) or document counting (creating
or attaching `driver_evaluation` and setting `expected_document_count`). This reverses the
architecture document's placement of driver resolution in this stage.

**Now owned by** [Document Orchestration's Driver Lookup activity](03-document-orchestration.md#activity-driver-lookup)
(the first activity, so it completes before `driver-decision`, which requires `driver_key`, is
published).

What Extraction provides for it: `dmer_extraction.licence_number_read`, normalized with
`dmer_common.licence.normalize_licence` so it matches `driver.licence_number` exactly.
`dmer-extracted` carries `driver_key` only when Ingest set it from Mercury; otherwise it is null.

## Database writes

| Table | Operation | Fields |
|---|---|---|
| `dmer_extraction` | `INSERT` (one row per document) | `document_id`, `licence_number_read`, `exam_date`, `physician_name`, `has_header`, `has_signature`, `is_cutoff`, `page_count`, `confidence_avg`, `comparison_fields` (jsonb, canonicalized subset), `comparison_hash` (sha256 of the canonicalized subset). |
| `dmer_document` | `UPDATE` | `pipeline_status = EXTRACTED`, `current_stage = NORMALIZE`, `updated_at`. |
| `dmer_stage_run` | `INSERT` then `UPDATE` | `stage = EXTRACT`, `status`, `attempt_no`, `started_at`, `ended_at`, `output_blob_url` = the combined extraction blob, `model_version` (custom DI model version **and** the GPT prompt/schema version — record both), error fields on failure. |

## Blob writes

**Decided:** four separate files per document, under a `document_id` path in `extracted-dmer`:

```
extracted-dmer/<document_id>/top_level.json    custom-model fields (+ cut-off flags)
extracted-dmer/<document_id>/ocr.json          tiled prebuilt-read OCR
extracted-dmer/<document_id>/handwritten.json  LLM-reconstructed handwritten fields
extracted-dmer/<document_id>/combined.json     merged result — the one downstream reads
```

`combined.json` is self-contained (merged fields, cut-off flags, model and prompt versions), so a
replay of normalization still needs a single fetch; the `dmer-extracted` message's `blob_url` and
`dmer_stage_run.output_blob_url` point at it. The other three are intermediate artifacts kept for
audit and for re-running a later sub-step without repeating earlier ones. Built by
`libs/dmer_common/src/dmer_common/storage/paths.py`.

## Failure handling

- HTTP 429 from Document Intelligence or Azure OpenAI is **transient**: retry inside the handler
  with exponential backoff, never by abandoning the message — abandoning consumes delivery count
  and will dead-letter a perfectly good document during a busy period.
- **Every Document Intelligence call has a deadline** (`DocumentIntelligenceClient`'s
  `timeout_seconds`, default 120 s per attempt): an operation not finished by then raises
  `DIAnalyzeTimeoutError` and is retried like any other DI failure. Without it, an operation that
  never finished held a replica for 2 hours (2026-12-10).
- A copy of a message whose claim another replica holds is **left unsettled**, not abandoned: it
  comes back when its lock lapses, by when the other replica has usually finished and it is
  completed as a duplicate. The claim's lease is renewed every minute while the DMER is processed
  (see `docs/development/message-contracts.md`).
- Each model call logs `completion usage` (prompt, completion, cached and reasoning tokens, the
  calling step as `purpose`, and duration), never content, so token use per minute can be queried
  against the deployment's quota.
- An unreadable or malformed PDF is **poison**: dead-letter it explicitly with a reason rather than
  retrying five times.
- **The Service Bus lock is renewed while extraction runs**, so a slow document is not redelivered
  while it is still being processed. `main.run` gives each message its own `AutoLockRenewer` and
  closes it as soon as handling ends, successful or not. The lock duration on `dmer-raw` is
  5 minutes (the Service Bus maximum); extraction typically takes 3 minutes at `OCR_CONCURRENCY` 2
  and has taken over 15. Renewal stops when handling ends, when the worker dies, or after
  `MAX_LOCK_RENEWAL_SECONDS` (default 1800 = 30 minutes, so a hung worker can't hold a DMER
  forever). A message left unsettled (for example, the idempotency store was unavailable) then has
  its lock lapse and is redelivered within 5 minutes, as before renewal existed. Logged warnings:
  `message lock renewal stopped; the message will be redelivered` (a renewal failed) and
  `message handling outlasted the lock renewal cap; it may have been redelivered`.
- **Graceful shutdown.** Container Apps removes replicas on scale-in (KEDA lowers the count as
  `dmer-raw` drains, and Kubernetes picks which replica goes without knowing which are busy), on a
  new revision and during maintenance: it sends SIGTERM, then kills the replica after
  `terminationGracePeriodSeconds` (set to 600, the Consumption maximum, by
  `diProcessorTerminationGracePeriodSeconds` in `main.bicep`; the platform default is 30). On
  SIGTERM the loop stops taking messages, finishes the DMER in hand (its lock renewed meanwhile),
  and exits; a message received after SIGTERM is abandoned at once so another replica takes it.
  The loop receives one message per call with a 5-second wait, so an idle replica exits within
  5 seconds. Before this, SIGTERM was ignored (the process is PID 1, which ignores signals it has
  no handler for), the replica was killed 30 seconds later mid-DMER, and the message waited out its
  5-minute lock (seen in PROD on the first run: 4 runs `ABANDONED`, 2 DMERs about 13 minutes late).
- **Scale rule.** KEDA runs one replica per `diProcessorScaleMessageCount` active `dmer-raw`
  messages (default 1, up to `diProcessorMaxReplicas`). Service Bus counts a locked, in-progress
  message as active, so with 1 the replica count follows the DMERs waiting plus in progress and
  replicas are only removed once there is less work. The earlier value of 5 assumed five DMERs per
  replica; as the queue drained it scaled from 10 replicas to 2 while several were still extracting.

### Failure codes

Every failure is reported by **which step failed**
(`services/di-processor/src/di_processor/failures.py`). The same code goes to
`dmer_stage_run.error_code`, the Service Bus dead-letter `reason`, and the error log; the detail
goes to `dmer_stage_run.error_detail` and the dead-letter `description`. On any failure the
document still goes to `MANUAL_REVIEW` and the message is dead-lettered.

| Code | Step |
|---|---|
| `DB_READ_FAILED` | Reading the document's status or stored pointer |
| `DB_WRITE_FAILED` | Status writes, stage-run start, `dmer_extraction` write |
| `INVALID_STATUS_TRANSITION` | A status change the state machine forbids (e.g. a `MANUAL_REVIEW` document redelivered) |
| `STALE_STATUS` | **Not a document failure.** Another worker changed the status first (a compare-and-set write lost the race — see [Idempotency requirements](#idempotency-requirements)). The run stops quietly: no `MANUAL_REVIEW`, no dead-letter; only its stage run is closed with this code |
| `SOURCE_DOWNLOAD_FAILED` | Downloading the source PDF |
| `PDF_UNREADABLE` | Rendering page 1 (missing page, corrupt PDF) |
| `NOT_A_DMER_FORM` | **Deliberate stop after Stage A:** page 1 shows neither the form header nor the examiner block (see [Not a DMER form](#not-a-dmer-form-not_a_dmer_form)). Permanent: the DLQ Drain sends the Error outcome |
| `DI_CUSTOM_MODEL_FAILED` | Custom-model analyze (Stage A) |
| `OCR_FAILED` | Tiled OCR — only when **every** tile fails; individual failed tiles are skipped and counted in the log |
| `LLM_CALL_FAILED` | The Azure OpenAI call (Stage C) |
| `LLM_OUTPUT_INVALID` | Unparseable or schema-violating LLM output (Stage C) |
| `ARTIFACT_WRITE_FAILED` | Uploading any of the four extraction files |
| `PUBLISH_FAILED` | Publishing to `dmer-extracted` |
| `UNEXPECTED` | Anything else (a code bug, e.g. in merge) |

The detail is `key=value; ...` text built only from safe facts, e.g.
`error=ResourceNotFoundError; http_status=404`, `error=CircuitOpenError; circuit_open=true`,
`error=AllTilesFailed; failed_tiles=12; tiles=12`. **The exception message is never recorded or
logged** — it can carry extracted licence or clinical values (a schema-validation error echoes the
offending field values), and key-based log redaction cannot catch it.

## Interaction with upstream/downstream stages

Consumes `dmer-raw` (from [Ingest](01-ingest.md)). Publishes `dmer-extracted`, consumed by
[Document Orchestration](03-document-orchestration.md). Does not create or update `driver` or
`driver_evaluation` (see [above](#driver-resolution-is-not-performed-in-extraction)).

## Configuration / environment variables

| Variable | Purpose |
|---|---|
| `DOCUMENT_INTELLIGENCE_ENDPOINT` | Private endpoint URL. |
| `DI_CUSTOM_MODEL_ID` | Custom DMER model version — record on `dmer_stage_run.model_version`. |
| `AZURE_OPENAI_ENDPOINT` / `AZURE_OPENAI_API_KEY` / `AZURE_OPENAI_DEPLOYMENT` / `AZURE_OPENAI_API_VERSION` | See `../services/azure-openai.md`; sourced via `dmer_common.config.openai_settings()`. |
| `EXTRACTED_DMER_CONTAINER` | Default `extracted-dmer`. |
| `KEDA_MAX_REPLICAS` | Bounded by DI/OpenAI quota — see `../services/azure-container-apps.md`. |
| `SERVICEBUS_NAMESPACE`, `DMER_RAW_QUEUE`, `DMER_EXTRACTED_QUEUE` | See `../message-contracts.md`. |

## Authentication / identity

Managed identity for Document Intelligence (private endpoint), Blob, Service Bus, PostgreSQL.
Azure OpenAI is the one documented exception — key-based auth via Key Vault secret, because the
GPT-5.1 deployment is hosted in a separate AI Hub subscription (see `../services/azure-openai.md`).

## Idempotency requirements

Every `dmer_document.pipeline_status` write is an **atomic compare-and-set**: the caller passes the
status it last saw (`expected`) and the write applies only if the row is still in it
(`UPDATE ... WHERE id = :id AND pipeline_status = :expected`). Two workers on one document — e.g. a
Service Bus redelivery running alongside the original — can therefore never move the status
backwards or have one's failure (`MANUAL_REVIEW`) overwrite the other's success; the loser gets
`StaleStatusError` and stops. `EXTRACTING -> EXTRACTING` re-entry is still allowed.

Message-level idempotency is the consumer's durable claim in `message_idempotency` (scope
`di-processor/dmer-raw`) — see
[message-contracts.md §Message idempotency](../message-contracts.md#message-idempotency-consumer-side).
It suppresses duplicate deliveries across restarts and replicas but is not exactly-once, so the
pipeline's own guards below still apply.

Replay guard on `pipeline_status >= EXTRACTED` (step 1). Re-running extraction for an already
`EXTRACTED` document (e.g. a redelivered message after a lock-renewal failure) must not create a
duplicate `dmer_extraction` row — use `document_id` as the natural upsert key on `dmer_extraction`.

## Logging / auditing

No licence numbers or clinical content in logs (§9.2) — log `document_id`, `driver_key`,
confidence scores, and stage timings only. Record `model_version` on every `dmer_stage_run` row so
a disputed extraction can be traced to the exact model/prompt combination that produced it.

## Example payload — `dmer-extracted` message

```json
{
  "schema_version": "1.0",
  "document_id": "8f3c1b2a-...",
  "document_guid": "123e4567-e89b-...",
  "driver_key": "a91b77e4-...",
  "blob_url": "https://.../extracted-dmer/8f3c1b2a/combined.json",
  "attempt": 1,
  "enqueued_at": "2026-09-18T12:05:00Z"
}
```

## Implementation considerations for Claude Code

- `libs/dmer_common/src/dmer_common/doc_intelligence/client.py` (`DocumentIntelligenceClient`,
  `analyze()`) and `openai_client/client.py` (`OpenAIClient.complete()`) are reusable as-is — both
  already wrap retry + circuit breaker (`retry/policies.py`: `di_retry`/`di_breaker`,
  `openai_retry`/`openai_breaker`) matching the failure-handling rules above.
- `libs/dmer_common/src/dmer_common/storage/containers.py` uses the single `extracted-dmer`
  container and `paths.py` builds the four per-document paths — matches the
  [Blob writes](#blob-writes) layout.
- `services/di-processor/` is the placeholder folder for this stage (currently
  `main() -> raise NotImplementedError`) — this is where the Container App entrypoint, KEDA scaling
  config, and the nine processing steps above belong.
- `dmer_document`, `dmer_extraction`, and `dmer_stage_run` repositories exist in
  `libs/dmer_common/src/dmer_common/db/`. No `driver`/`driver_evaluation` repository is needed in
  this stage.

## Open Questions / Decisions Required

- ~~Owner of driver resolution and document counting~~ — **resolved 2026-09-23**: Document
  Orchestration's [Driver Lookup activity](03-document-orchestration.md#activity-driver-lookup).
  I-12 (no/ambiguous licence match → human review) is handled there.
- **M-9** — confirmed: no multi-DMER-per-PDF and no DMER-split-across-files cases. The one-document,
  one-decision assumption holds; no branch needed for either case.
- Exact schema/version pinning strategy for the GPT-5.1 structuring prompt (a config value, a blob
  in a `prompts/` container, or hardcoded per deployment) is not specified in the architecture
  document — decide before Phase 2 build so `model_version` has something concrete to record.
