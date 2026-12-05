"""Turn the driver's batch, as loaded from the database, into decision inputs."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime

from dmer_common.db.driver_decision import BatchDocument

from .decision import DocumentFacts, RuleOutcome


def uploaded_dates(drivers: list[dict]) -> dict[str, datetime]:
    """Each of the driver's documents' Mercury ``uploadedDate``, by lower-case
    ``document_guid``, from a ``drivers/lookup`` answer (the client gives it
    as ISO-8601 with an offset). Empty unless Mercury returned exactly one
    driver; a document without a readable date is left out."""
    if len(drivers) != 1:
        return {}
    out: dict[str, datetime] = {}
    for doc in drivers[0].get("active_documents") or []:
        if not isinstance(doc, Mapping):
            continue
        guid = str(doc.get("document_guid") or "").strip().lower()
        value = doc.get("uploaded_date")
        if not guid or not value:
            continue
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            continue
        if parsed.tzinfo is not None:  # never compare naive with aware
            out[guid] = parsed
    return out


def to_facts(
    doc: BatchDocument,
    *,
    driver_key: str,
    uploaded_date: datetime | None = None,
) -> DocumentFacts:
    """One :class:`BatchDocument` as :func:`decision.decide` input.

    A document without a complete rule evaluation (no outcome code or rank)
    gets ``rule=None``, which the gateway sends to Intake rather than guessing.
    *uploaded_date* is Mercury's, from the gateway's own lookup
    (:func:`uploaded_dates`).
    """
    rule = None
    if doc.outcome_code is not None and doc.priority_rank is not None:
        rule = RuleOutcome(
            outcome_code=doc.outcome_code,
            priority_rank=doc.priority_rank,
            reason=doc.outcome_reason,
            rules_version=doc.rules_version,
        )
    return DocumentFacts(
        document_id=doc.document_id,
        document_guid=doc.document_guid,
        received_date=doc.received_date,
        page_count=doc.page_count,
        is_cutoff=doc.is_cutoff,
        comparison_hash=doc.comparison_hash,
        comparison_fields=doc.comparison_fields,
        rule=rule,
        driver_key=driver_key,
        driver_resolved_by=doc.driver_resolved_by,
        uploaded_date=uploaded_date,
    )
