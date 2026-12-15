"""Document Intelligence client wrapper.

Provides ``analyze(...) -> DIResult`` against a DI model (custom-trained model for
top-level fields, or ``prebuilt-read`` for tiled OCR), authenticated via Managed
Identity over the private endpoint, and wrapped by retry + circuit breaker.

The underlying SDK client is injectable so unit tests can supply a mock without a
network call.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..retry import CircuitBreaker, di_breaker, di_retry
from ..telemetry import get_logger

_log = get_logger(__name__)

# How long one analyze operation may run before it is given up and retried. A
# tile takes ~2 s and a DMER's custom-model call a few seconds; on 2026-12-10 an
# operation that never finished held a replica for 2 hours with no deadline.
DEFAULT_ANALYZE_TIMEOUT_SECONDS = 120.0


class DIAnalyzeTimeoutError(TimeoutError):
    """A Document Intelligence analyze operation did not finish in time.

    Retried like any other DI failure; the operation itself is left to finish
    (or expire) on the service side.
    """


@dataclass(frozen=True)
class DIResult:
    """Normalized Document Intelligence analysis result.

    ``content`` is the concatenated text; ``pages`` and ``documents`` hold the
    structured page/field data as plain dicts so callers do not depend on the
    raw SDK object graph.
    """

    content: str
    pages: list[dict[str, Any]] = field(default_factory=list)
    documents: list[dict[str, Any]] = field(default_factory=list)
    tables: list[dict[str, Any]] = field(default_factory=list)

    @classmethod
    def from_sdk(cls, result: Any) -> DIResult:
        """Adapt an ``AnalyzeResult`` (or mapping) into a :class:`DIResult`."""
        as_dict = result.as_dict() if hasattr(result, "as_dict") else dict(result)
        return cls(
            content=as_dict.get("content", "") or "",
            pages=list(as_dict.get("pages", []) or []),
            documents=list(as_dict.get("documents", []) or []),
            tables=list(as_dict.get("tables", []) or []),
        )


class DocumentIntelligenceClient:
    """Managed-Identity DI client wrapper with retry + circuit breaker.

    Parameters
    ----------
    endpoint:
        The DI resource endpoint (private endpoint URL).
    credential:
        Optional credential; defaults to ``DefaultAzureCredential`` (Managed
        Identity). Injectable for tests.
    sdk_client:
        Optional pre-built SDK client (used by tests to inject a mock). When
        provided, ``endpoint``/``credential`` are ignored.
    breaker:
        Optional shared circuit breaker (defaults to a DI-tuned breaker).
    timeout_seconds:
        Deadline for one analyze attempt (submit and polling); past it the
        attempt raises :class:`DIAnalyzeTimeoutError` and is retried.
    """

    def __init__(
        self,
        endpoint: str | None = None,
        *,
        credential: Any | None = None,
        sdk_client: Any | None = None,
        breaker: CircuitBreaker | None = None,
        timeout_seconds: float = DEFAULT_ANALYZE_TIMEOUT_SECONDS,
    ) -> None:
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        self._breaker = breaker or di_breaker()
        self._timeout = timeout_seconds
        if sdk_client is not None:
            self._client = sdk_client
        else:
            if not endpoint:
                raise ValueError("endpoint is required when sdk_client is not provided")
            from azure.ai.documentintelligence import (
                DocumentIntelligenceClient as _SdkClient,
            )
            from azure.identity import DefaultAzureCredential

            # Strip trailing slashes so the SDK does not produce a double slash
            # (e.g. ".../project//documentintelligence/...") when it appends paths.
            self._client = _SdkClient(
                endpoint=endpoint.rstrip("/"),
                credential=credential or DefaultAzureCredential(),
            )

    def analyze(
        self, model_id: str, document: bytes, *, pages: str | None = None
    ) -> DIResult:
        """Analyze ``document`` bytes with ``model_id`` and return a DIResult.

        The call is retried with backoff and guarded by the circuit breaker so a
        sustained DI outage fails fast (Requirements 4.1, 4.2, 5.2, 4.5). Each
        attempt waits at most ``timeout_seconds`` for the operation to finish.
        """

        @di_retry()
        def _run() -> DIResult:
            from azure.ai.documentintelligence.models import AnalyzeDocumentRequest

            kwargs: dict[str, Any] = {
                "model_id": model_id,
                "body": AnalyzeDocumentRequest(bytes_source=document),
            }
            if pages is not None:
                kwargs["pages"] = pages
            poller = self._client.begin_analyze_document(**kwargs)
            # result() alone never gives up: wait() bounds it, and done() tells
            # a finished operation from one still running.
            poller.wait(timeout=self._timeout)
            if not poller.done():
                _log.warning(
                    "analyze operation timed out",
                    extra={"model_id": model_id, "timeout_seconds": self._timeout},
                )
                raise DIAnalyzeTimeoutError(
                    f"analyze did not finish within {self._timeout:g} s"
                )
            return DIResult.from_sdk(poller.result())

        _log.info("analyzing document", extra={"model_id": model_id, "pages": pages})
        return self._breaker.call(_run)
