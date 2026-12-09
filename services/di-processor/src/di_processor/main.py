"""di-processor entrypoint: start the health server, then run the consumer loop.

Wiring lives here (the composition root): load typed settings, construct the
shared ``dmer_common`` clients (Blob, DI, OpenAI, PostgreSQL, Service Bus), build
the :class:`Pipeline`, and drive the ``dmer-raw`` receive loop. All I/O is
delegated to ``dmer_common`` — no raw SDK client is opened here beyond the
Service Bus receiver/sender the shared consumer/publisher wrap.

Readiness (``/readyz``) reports ``True`` only after wiring completes so the
Container App does not receive traffic before it can process it (Requirement 1.4).

Graceful shutdown: Container Apps sends SIGTERM when it removes a replica
(scale-in, a new revision, maintenance) and kills it after the termination
grace period. On SIGTERM the loop stops taking messages, finishes the DMER in
hand (its lock is renewed meanwhile), and exits; a message that arrives after
SIGTERM is given straight back. Without a handler SIGTERM did nothing at all
(the process is PID 1, which ignores signals it doesn't handle), so a removed
replica was killed mid-DMER and the message waited out its 5-minute lock.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial
from typing import Any, Final

from dmer_common.db import (
    DmerDocumentRepository,
    DmerStageRunRepository,
    ExtractionRepository,
)
from dmer_common.doc_intelligence import DocumentIntelligenceClient
from dmer_common.messaging import (
    IdempotencyStore,
    PostgresIdempotencyStore,
    ServiceBusConsumer,
    ServiceBusPublisher,
)
from dmer_common.openai_client import OpenAIClient
from dmer_common.storage import BlobClient
from dmer_common.telemetry import get_logger
from sqlalchemy import event
from sqlalchemy.engine import URL
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

from .config import Settings, load_settings
from .consumer import idempotency_scope, make_handler
from .health import HealthServer
from .pipeline import Pipeline, PipelineConfig

_log = get_logger(__name__)

# Token scope for Microsoft Entra (Managed Identity) auth against Azure Database
# for PostgreSQL Flexible Server — the same scope Ingest uses.
AAD_POSTGRES_SCOPE = "https://ossrdbms-aad.database.windows.net/.default"

# Longest one receive call waits for a message: how quickly an idle replica
# notices a shutdown request.
RECEIVE_WAIT_SECONDS: Final = 5


def build_postgres_engine(settings: Settings, credential: Any) -> AsyncEngine:
    """Build the async engine for the pipeline database.

    Deployed, the password is a Microsoft Entra token for the di-processor
    Managed Identity, fetched on **every new connection** (``do_connect``)
    rather than once at startup: this is a long-running consumer and tokens
    expire, so a startup token would stop working mid-run. With ``NullPool``
    every operation opens a fresh connection; ``azure-identity`` caches the
    token until near expiry, so this does not call Entra per operation.

    ``POSTGRES_PASSWORD`` (local development only) replaces the token.

    NullPool: each message runs in its own event loop (``asyncio.run``), and
    pooled asyncpg connections are bound to the loop that created them —
    reusing one from the next message fails.
    """
    url = URL.create(
        "postgresql+asyncpg",
        username=settings.postgres_user,
        password=settings.postgres_password,
        host=settings.postgres_host,
        port=settings.postgres_port,
        database=settings.postgres_database,
    )
    connect_args = (
        {}
        if settings.postgres_sslmode == "disable"
        else {"ssl": settings.postgres_sslmode}
    )
    engine = create_async_engine(
        url,
        poolclass=NullPool,
        connect_args=connect_args,
        # Keep bound values (names, licence numbers, clinical fields) out of
        # SQLAlchemy error text, which reaches logs and error_detail.
        hide_parameters=True,
    )

    if not settings.postgres_password:

        @event.listens_for(engine.sync_engine, "do_connect")
        def _entra_token(dialect, conn_rec, cargs, cparams):
            cparams["password"] = credential.get_token(AAD_POSTGRES_SCOPE).token

    return engine


@dataclass
class Application:
    """Fully wired service components (composition root output)."""

    settings: Settings
    pipeline: Pipeline
    consumer: ServiceBusConsumer
    receiver: Any
    handler: Any
    # Makes a fresh ``azure.servicebus.AutoLockRenewer`` (or compatible) for
    # each message; None = no lock renewal.
    new_lock_renewer: Callable[[], Any] | None = None
    # Set on SIGTERM (see :func:`shutdown_handler`): stop taking messages.
    stop_requested: threading.Event = field(default_factory=threading.Event)


def shutdown_handler(stop_requested: threading.Event) -> Callable[[int, Any], None]:
    """A SIGTERM handler that only sets *stop_requested*.

    It does nothing else (no logging, no I/O): a signal handler runs between
    two bytecodes of whatever the main thread was doing, so taking a lock
    there could deadlock. :func:`run` notices the flag and logs.
    """

    def _handle(signum: int, frame: Any) -> None:
        stop_requested.set()

    return _handle


def _on_lock_renew_failure(renewable: Any, error: Exception | None) -> None:
    """Log that a message's lock stopped being renewed before it was settled.

    Called on the renewer's own thread when a renewal fails
    (``AutoLockRenewFailed``); not when the message is settled or the renewer
    closed, and **not** when the ``max_lock_renewal_seconds`` cap is reached
    (the SDK only reports that if the lock has already expired, and at the cap
    it was renewed seconds earlier; :func:`run` logs that case itself). The
    lock lapses and Service Bus redelivers the message; the idempotency claim
    and the pipeline's status compare-and-set keep that redelivery safe. Only
    the error *type* is logged.

    A renewal racing the message's own settlement fails harmlessly (the lock
    is already gone); that is not a lost lock, so it is not reported.
    """
    if getattr(renewable, "_settled", False):
        return
    _log.warning(
        "message lock renewal stopped; the message will be redelivered",
        extra={
            "message_id": getattr(renewable, "message_id", None),
            "error": type(error).__name__ if error is not None else None,
        },
    )


def build_lock_renewer(settings: Settings) -> Any:
    """An ``AutoLockRenewer`` that keeps one ``dmer-raw`` message locked while
    its DMER is processed, for at most ``settings.max_lock_renewal_seconds``.

    Without it the 5-minute lock expires during a slow extraction and Service
    Bus hands the message to another worker while the first is still on it.
    :func:`run` makes one per message and closes it when handling ends, so
    renewal never outlives the handling: a message left unsettled by a failure
    (e.g. the idempotency store unavailable) has its lock lapse and is
    redelivered within the 5-minute lock, exactly as without renewal. If the
    worker dies, renewal dies with it and the lock lapses the same way.
    """
    from azure.servicebus import AutoLockRenewer

    return AutoLockRenewer(
        max_lock_renewal_duration=settings.max_lock_renewal_seconds,
        on_lock_renew_failure=_on_lock_renew_failure,
    )


def build_application(
    settings: Settings,
    *,
    blob: BlobClient,
    di_custom: DocumentIntelligenceClient,
    di_ocr: DocumentIntelligenceClient,
    openai: OpenAIClient,
    repository: DmerDocumentRepository,
    extraction_repository: ExtractionRepository,
    stage_run_repository: DmerStageRunRepository,
    publisher: ServiceBusPublisher,
    receiver: Any,
    idempotency_store: IdempotencyStore,
    new_lock_renewer: Callable[[], Any] | None = None,
) -> Application:
    """Assemble the pipeline and consumer from pre-built clients.

    Kept separate from :func:`main` so tests can inject fakes without touching
    Azure. The receiver is the Service Bus receiver for ``dmer-raw``;
    ``new_lock_renewer`` makes the per-message lock renewer (see
    :func:`build_lock_renewer`).
    """
    pipeline = Pipeline(
        config=PipelineConfig(
            custom_model_id=settings.custom_model_id,
            prompt_version=settings.prompt_version,
            ocr_concurrency=settings.ocr_concurrency,
            not_a_dmer_check=settings.not_a_dmer_check,
            not_a_dmer_min_confidence=settings.not_a_dmer_min_confidence,
            doctor_signature_check=settings.doctor_signature_check,
        ),
        blob=blob,
        di_custom=di_custom,
        di_ocr_client=di_ocr,
        openai=openai,
        repository=repository,
        extraction_repository=extraction_repository,
        stage_run_repository=stage_run_repository,
        publisher=publisher,
    )
    consumer = ServiceBusConsumer(
        receiver,
        idempotency_scope=idempotency_scope(settings.dmer_raw_queue),
        idempotency_store=idempotency_store,
    )
    return Application(
        settings=settings,
        pipeline=pipeline,
        consumer=consumer,
        receiver=receiver,
        handler=make_handler(pipeline),
        new_lock_renewer=new_lock_renewer,
    )


def run(app: Application) -> None:
    """Serve health endpoints and process ``dmer-raw`` until asked to stop.

    Receives one message at a time (waiting at most ``RECEIVE_WAIT_SECONDS``
    per call, so an idle replica notices a shutdown quickly) and hands it to
    the shared consumer, which parses the envelope, enforces idempotency, and
    settles the message. While a message is handled its lock is renewed by a
    renewer of its own (``app.new_lock_renewer``), closed as soon as handling
    ends, whether it succeeded or failed.

    Once ``app.stop_requested`` is set (SIGTERM) no new message is started: the
    one in hand is finished, a message received after the request is given
    back (abandoned) for another replica, and the loop returns. The health
    server runs on a background thread and reports not-ready from then on.
    """
    ready = {"value": True}

    def is_ready() -> bool:
        return ready["value"] and not app.stop_requested.is_set()

    with HealthServer(app.settings.health_port, is_ready=is_ready):
        _log.info(
            "di-processor started; consuming",
            extra={"queue": app.settings.dmer_raw_queue},
        )
        try:
            while not app.stop_requested.is_set():
                for message in app.receiver.receive_messages(
                    max_message_count=1, max_wait_time=RECEIVE_WAIT_SECONDS
                ):
                    if app.stop_requested.is_set():
                        _give_back(app, message)
                    else:
                        _handle_one(app, message)
            _log.info(
                "shutdown requested; stopped taking messages",
                extra={"queue": app.settings.dmer_raw_queue},
            )
        except KeyboardInterrupt:  # pragma: no cover - local Ctrl+C
            _log.info("shutdown requested")
        finally:
            ready["value"] = False


def _handle_one(app: Application, message: Any) -> None:
    """Handle one message with its lock renewed; never raises (one bad message
    must not stop the replica consuming the rest of the queue)."""
    renewer = _start_lock_renewal(app, message)
    started = time.monotonic()
    try:
        app.consumer.handle(message, app.handler)
    except Exception as exc:  # noqa: BLE001 - keep the loop alive
        # The consumer has already logged the error and dead-lettered the
        # message (or left it unsettled, to be redelivered when its lock lapses).
        _log.debug(
            "message handling raised; continuing",
            extra={"error": type(exc).__name__},
        )
    finally:
        _stop_lock_renewal(renewer)
        _warn_if_past_renewal_cap(app, message, renewer, started)


def _give_back(app: Application, message: Any) -> None:
    """Abandon a message received after shutdown was requested, so another
    replica picks it up straight away instead of after its 5-minute lock.
    Nothing was claimed or started for it. Never raises."""
    message_id = getattr(message, "message_id", None)
    try:
        app.receiver.abandon_message(message)
        _log.info(
            "shutting down; message given back for redelivery",
            extra={"message_id": message_id},
        )
    except Exception as exc:  # noqa: BLE001 - its lock lapses instead
        _log.warning(
            "shutting down; could not give the message back, "
            "it is redelivered when its lock lapses",
            extra={"message_id": message_id, "error": type(exc).__name__},
        )


def _start_lock_renewal(app: Application, message: Any) -> Any:
    """Start renewing *message*'s lock with a new renewer, and return it.

    Never stops the message being handled: if the renewer can't be made or
    won't register the message, the message is processed without renewal (the
    behaviour before renewal existed) and None is returned.
    """
    if app.new_lock_renewer is None:
        return None
    renewer = None
    try:
        renewer = app.new_lock_renewer()
        renewer.register(app.receiver, message)
        return renewer
    except Exception as exc:  # noqa: BLE001 - renewal is best-effort
        _log.warning(
            "could not start message lock renewal; processing without it",
            extra={
                "message_id": getattr(message, "message_id", None),
                "error": type(exc).__name__,
            },
        )
        _stop_lock_renewal(renewer)
        return None


def _warn_if_past_renewal_cap(
    app: Application, message: Any, renewer: Any, started: float
) -> None:
    """Log when handling outlasted the renewal cap: the lock was then let go
    and the message was probably redelivered while this worker still had it
    (the SDK does not report this; see :func:`_on_lock_renew_failure`)."""
    if renewer is None:
        return
    elapsed = time.monotonic() - started
    if elapsed > app.settings.max_lock_renewal_seconds:
        _log.warning(
            "message handling outlasted the lock renewal cap; "
            "it may have been redelivered",
            extra={
                "message_id": getattr(message, "message_id", None),
                "elapsed_seconds": round(elapsed),
                "max_lock_renewal_seconds": app.settings.max_lock_renewal_seconds,
            },
        )


def _stop_lock_renewal(renewer: Any) -> None:
    """Stop *renewer* without waiting for its threads (a renewal call that is
    in flight must not hold up the next message); never raises."""
    if renewer is None:
        return
    try:
        renewer.close(wait=False)
    except Exception as exc:  # noqa: BLE001 - the message is already handled
        _log.warning(
            "could not stop message lock renewal",
            extra={"error": type(exc).__name__},
        )


def main() -> None:  # pragma: no cover - thin production wiring
    """Production entrypoint: build clients from config, then run.

    Constructs the shared clients using Managed Identity (Blob, DI, PostgreSQL,
    Service Bus) and the Key Vault OpenAI key, installs the SIGTERM handler,
    then delegates to :func:`run` and closes the Service Bus clients when it
    returns.
    """
    import signal

    from azure.identity import DefaultAzureCredential
    from azure.servicebus import ServiceBusClient

    settings = load_settings()
    credential = DefaultAzureCredential()

    sb_client = ServiceBusClient(settings.service_bus_namespace_fqdn, credential)
    receiver = sb_client.get_queue_receiver(settings.dmer_raw_queue)
    sender = sb_client.get_queue_sender(settings.dmer_extracted_queue)

    engine = build_postgres_engine(settings, credential)

    app = build_application(
        settings,
        blob=BlobClient(settings.blob_account_url, credential=credential),
        di_custom=DocumentIntelligenceClient(
            settings.doc_intelligence_endpoint, credential=credential
        ),
        di_ocr=DocumentIntelligenceClient(
            settings.doc_intelligence_endpoint, credential=credential
        ),
        openai=OpenAIClient(),
        repository=DmerDocumentRepository(engine),
        extraction_repository=ExtractionRepository(engine),
        stage_run_repository=DmerStageRunRepository(engine),
        publisher=ServiceBusPublisher(sender),
        receiver=receiver,
        idempotency_store=PostgresIdempotencyStore(engine),
        new_lock_renewer=partial(build_lock_renewer, settings),
    )
    signal.signal(signal.SIGTERM, shutdown_handler(app.stop_requested))
    try:
        run(app)
    finally:
        for client in (receiver, sender, sb_client):
            try:
                client.close()
            except Exception as exc:  # noqa: BLE001 - exiting anyway
                _log.debug(
                    "could not close a Service Bus client on exit",
                    extra={"error": type(exc).__name__},
                )


if __name__ == "__main__":  # pragma: no cover
    main()
