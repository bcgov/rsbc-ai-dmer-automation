"""Document Orchestration: the per-document Durable orchestrator.

See docs/development/stages/03-document-orchestration.md. Deterministic only
per that doc's replay rules -- no I/O, no environment reads, no
``datetime.now()``/random values here; all of that lives in the activities
this calls (the retry settings arrive in the orchestration input, read from
the environment by the starter).

DriverLookup -> NormalizeDmer -> RunRuleEngine -> SignalDriver.

Failure handling: every activity runs with the retry policy, so a transient
failure is retried with backoff. A document that still can't be processed --
retries exhausted, or a *poison* result (an error retrying can't fix, which
the activity returns instead of raising) -- is routed to ``MANUAL_REVIEW`` by
``RouteToManualReview``, which records a ``processing_error`` row, and the
orchestration ends:

- poison: ``PERMANENT_BUSINESS``, reason ``<activity>:<error>`` -- the
  document itself can't be processed;
- retries exhausted: ``UNKNOWN`` (the conservative default), reason
  ``<activity>:RETRIES_EXHAUSTED`` -- the orchestrator can't see which
  dependency failed; the activity's logs and stage run can.

Driver Lookup routes its own unresolvable documents. When it does so with
Mercury's driver attached (the page's licence doesn't confirm that driver),
``RouteToManualReview`` is still called, only to signal the driver.
"""

from __future__ import annotations

import azure.durable_functions as df

ORCHESTRATION_NAME = "DocumentOrchestration"

# Used when the orchestration input carries no retry settings.
DEFAULT_RETRY = {"first_retry_interval_ms": 30_000, "max_attempts": 3}
RETRIES_EXHAUSTED = "RETRIES_EXHAUSTED"

# The pipeline stage each activity's failures are recorded under.
ACTIVITY_STAGES = {
    "DriverLookup": "DRIVER_LOOKUP",
    "NormalizeDmer": "NORMALIZE",
    "RunRuleEngine": "RULES",
    "SignalDriver": "DECISION",
}


def _retry_options(settings: dict | None) -> df.RetryOptions:
    settings = {**DEFAULT_RETRY, **(settings or {})}
    return df.RetryOptions(
        int(settings["first_retry_interval_ms"]), int(settings["max_attempts"])
    )


def _driver_lookup_retry_options(trigger_input: dict) -> df.RetryOptions:
    """DriverLookup's own, longer retry policy (``driver_lookup_retry``): it
    calls Mercury, whose outages last minutes (02:50-03:32 UTC on 2026-12-10),
    longer than the general policy's ~1 minute. A Mercury rejection (4xx)
    isn't retried at all: the activity returns it as poison. An input without
    ``driver_lookup_retry`` (an orchestration started before it existed) uses
    the general policy, so its replay schedules the same retries as before."""
    return _retry_options(
        trigger_input.get("driver_lookup_retry") or trigger_input.get("retry")
    )


def _failure(name: str, category: str, reason: str) -> dict:
    return {"stage": ACTIVITY_STAGES[name], "category": category, "reason": reason}


def _call(context, name: str, payload: dict, retry: df.RetryOptions):
    """Run one activity with the retry policy; returns ``(result, failure)``."""
    try:
        result = yield context.call_activity_with_retry(name, retry, payload)
    # Retries exhausted; the cause is in the activity's logs and stage run.
    except Exception:  # noqa: BLE001
        return None, _failure(name, "UNKNOWN", f"{name}:{RETRIES_EXHAUSTED}")
    if isinstance(result, dict) and result.get("poison"):
        code = result.get("error_code") or "Poison"
        return None, _failure(name, "PERMANENT_BUSINESS", f"{name}:{code}")
    return result, None


def _manual_review(
    context, document_id: str, blob_url: str, failure: dict, retry: df.RetryOptions
):
    # blob_url (a pointer, never content) lets the activity signal the
    # document's driver: a failed document with a driver is counted into the
    # driver's batch, which can then be decided without waiting for it.
    yield context.call_activity_with_retry(
        "RouteToManualReview",
        retry,
        {"document_id": document_id, "blob_url": blob_url, **failure},
    )
    return {"manual_review": True, "reason": failure["reason"]}


def document_orchestration(context: df.DurableOrchestrationContext):
    """DriverLookup -> NormalizeDmer -> RunRuleEngine -> SignalDriver.

    Input: ``{"document_id", "driver_key", "extracted_blob_url", "retry",
    "driver_lookup_retry"}`` (the Document Orchestration trigger contract; each
    retry is ``{"first_retry_interval_ms", "max_attempts"}``, and
    ``driver_lookup_retry`` applies to DriverLookup only). Driver Lookup reads the
    document's driver from the database, where Ingest recorded Mercury's.
    Activities get ids and blob URLs only, never document content.
    """
    trigger_input = context.get_input()
    document_id = trigger_input["document_id"]
    retry = _retry_options(trigger_input.get("retry"))

    driver, failure = yield from _call(
        context,
        "DriverLookup",
        {"document_id": document_id},
        _driver_lookup_retry_options(trigger_input),
    )
    if failure:
        return (
            yield from _manual_review(
                context,
                document_id,
                trigger_input["extracted_blob_url"],
                failure,
                retry,
            )
        )
    if driver.get("manual_review"):
        # Driver Lookup already routed it. A licence-check failure keeps
        # Mercury's driver (the DMER is counted into that driver's batch):
        # Route To Manual Review finds it already routed and signals the
        # driver, so the driver's other DMERs are decided without it.
        if driver.get("driver_key"):
            yield from _manual_review(
                context,
                document_id,
                trigger_input["extracted_blob_url"],
                _failure(
                    "DriverLookup",
                    "PERMANENT_BUSINESS",
                    f"DriverLookup:{driver['reason']}",
                ),
                retry,
            )
        return driver

    normalized, failure = yield from _call(
        context,
        "NormalizeDmer",
        {
            "document_id": document_id,
            "extracted_blob_url": trigger_input["extracted_blob_url"],
        },
        retry,
    )
    if failure:
        return (
            yield from _manual_review(
                context,
                document_id,
                trigger_input["extracted_blob_url"],
                failure,
                retry,
            )
        )
    normalized_blob_url = normalized["normalized_blob_url"]

    rules, failure = yield from _call(
        context,
        "RunRuleEngine",
        {"document_id": document_id, "normalized_blob_url": normalized_blob_url},
        retry,
    )
    if failure:
        return (
            yield from _manual_review(
                context,
                document_id,
                trigger_input["extracted_blob_url"],
                failure,
                retry,
            )
        )

    signal, failure = yield from _call(
        context,
        "SignalDriver",
        {"document_id": document_id, "normalized_blob_url": normalized_blob_url},
        retry,
    )
    if failure:
        return (
            yield from _manual_review(
                context,
                document_id,
                trigger_input["extracted_blob_url"],
                failure,
                retry,
            )
        )

    return {
        **rules,
        "driver_key": driver["driver_key"],
        "driver_signalled": bool(signal.get("published")),
    }


def register(app: df.DFApp) -> None:
    """Register the Document Orchestration orchestrator on *app* -- called
    once from function_app.py. Kept separate from the module-level function
    (matching activities/normalize.py's convention) so ``document_orchestration``
    has no import-time dependency on a live DFApp instance and can be driven
    directly as a generator in a unit test.
    """

    @app.function_name(name=ORCHESTRATION_NAME)
    @app.orchestration_trigger(context_name="context")
    def _document_orchestration(context: df.DurableOrchestrationContext):
        return document_orchestration(context)
