"""Typed runtime settings for di-processor.

Every value is read through :mod:`dmer_common.config`, which is the single site
that touches the environment (App Configuration values and Key Vault references
are surfaced as environment variables in Container Apps). Nothing here is
hardcoded per environment (Requirement 8.3); missing required values fail fast
via :func:`dmer_common.config.require`.

The external Azure OpenAI settings (endpoint + Key Vault API key — the single
documented Managed-Identity exception) are loaded via
:func:`dmer_common.config.openai_settings`, not re-read here.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from dmer_common import config


@dataclass(frozen=True)
class Settings:
    """di-processor runtime configuration.

    Attributes
    ----------
    app_configuration_endpoint:
        Optional App Configuration endpoint. Not read by any code path today
        (all settings arrive as environment variables) and no App
        Configuration store exists yet, so it is not required.
    service_bus_namespace_fqdn:
        Fully-qualified Service Bus namespace (Managed Identity auth).
    dmer_raw_queue:
        Source queue this service consumes (``dmer-raw``).
    dmer_extracted_queue:
        Destination queue for the combined-extraction message (``dmer-extracted``).
    postgres_host:
        PostgreSQL host (Managed Identity token auth).
    postgres_user:
        PostgreSQL role to log in as — the name the di-processor Managed
        Identity was registered under (``create-principal.sql``), i.e. the
        identity's own name.
    blob_account_url:
        Blob storage account URL (``https://<account>.blob.core.windows.net``).
    doc_intelligence_endpoint:
        Document Intelligence private-endpoint URL (Managed Identity). The OCR
        tile calls (``prebuilt-read``) go here.
    doc_intelligence_custom_endpoint:
        Optional Document Intelligence endpoint for the custom-model call
        (``DOC_INTELLIGENCE_CUSTOM_ENDPOINT``); unset uses
        ``doc_intelligence_endpoint``. Set on the extra di-processor apps that
        each OCR against their own DI resource (to stay under one resource's
        analyze-rate limit), so the custom model stays trained on one resource
        only. That call is one per DMER, against ~130 OCR calls.
    custom_model_id:
        Custom-trained DI model id used for Stage A top-level extraction.
    prompt_version:
        Optional version tag for the LLM reconstruction prompt (recorded in the
        combined extraction metadata).
    health_port:
        Port the readiness/liveness HTTP server binds to.
    postgres_database:
        PostgreSQL database holding the pipeline schema (default ``dmer``, the
        database the Flyway migrations and Ingest use).
    postgres_port:
        PostgreSQL port (default ``5432``).
    postgres_sslmode:
        asyncpg ``ssl`` mode (default ``require``; Azure rejects non-TLS).
    postgres_password:
        Local development only. When set it is used as-is; when unset (every
        deployed environment) a fresh Entra token is fetched per connection.
    ocr_concurrency:
        Tiles analyzed in parallel by the tiled OCR stage (default 8; 1 = one
        at a time).
    not_a_dmer_check:
        Stop a document that is not a DMER form (``NOT_A_DMER_FORM``) before OCR
        and the LLM (``NOT_A_DMER_CHECK_ENABLED``, default on; ``false`` turns
        it off).
    not_a_dmer_min_confidence:
        The custom model's document confidence a page needs to count as a DMER
        form (``NOT_A_DMER_MIN_CONFIDENCE``, 0..1, default 0.95); below it the
        document is ``NOT_A_DMER_FORM``.
    doctor_signature_check:
        Stop a DMER whose doctor_signature box is not signed (or not found)
        as ``NO_DOCTOR_SIGNATURE``, before OCR and the LLM
        (``DOCTOR_SIGNATURE_CHECK_ENABLED``, default on).
    max_lock_renewal_seconds:
        How long the ``dmer-raw`` message lock is kept renewed while one DMER is
        processed (``MAX_LOCK_RENEWAL_SECONDS``, default 1800 = 30 minutes,
        never below 60).
        Past it the lock lapses and Service Bus redelivers the message, so a
        hung worker cannot hold a DMER forever.
    """

    app_configuration_endpoint: str | None
    service_bus_namespace_fqdn: str
    dmer_raw_queue: str
    dmer_extracted_queue: str
    postgres_host: str
    postgres_user: str
    blob_account_url: str
    doc_intelligence_endpoint: str
    custom_model_id: str
    prompt_version: str | None
    health_port: int
    postgres_database: str = "dmer"
    postgres_port: int = 5432
    postgres_sslmode: str = "require"
    postgres_password: str | None = field(default=None, repr=False)
    ocr_concurrency: int = 8
    not_a_dmer_check: bool = True
    not_a_dmer_min_confidence: float = 0.95
    doctor_signature_check: bool = True
    max_lock_renewal_seconds: int = 1800
    doc_intelligence_custom_endpoint: str | None = None

    @property
    def custom_model_endpoint(self) -> str:
        """Where the custom-model call goes (see the class docs)."""
        return self.doc_intelligence_custom_endpoint or self.doc_intelligence_endpoint


def _confidence(name: str, default: float) -> float:
    """A 0..1 setting; unset keeps *default*. Anything else fails startup."""
    raw = (config.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        value = -1.0
    if not 0.0 <= value <= 1.0:
        raise config.ConfigError(f"{name} must be a number from 0 to 1 (got {raw!r})")
    return value


def _flag(name: str, default: bool) -> bool:
    """A boolean setting: ``false``/``0``/``no``/``off`` turn it off, anything
    else non-empty turns it on, unset keeps *default*."""
    raw = (config.get(name) or "").strip().lower()
    if not raw:
        return default
    return raw not in ("false", "0", "no", "off")


def load_settings() -> Settings:
    """Load and validate di-processor settings from configuration.

    Raises :class:`dmer_common.config.ConfigError` if a required value is
    missing, so the service fails fast at startup rather than mid-pipeline.
    """
    port = config.get("HEALTH_PORT", "8080") or "8080"
    return Settings(
        app_configuration_endpoint=config.get("APP_CONFIGURATION_ENDPOINT") or None,
        service_bus_namespace_fqdn=config.require("SERVICE_BUS_NAMESPACE_FQDN"),
        dmer_raw_queue=config.get("DMER_RAW_QUEUE", "dmer-raw") or "dmer-raw",
        dmer_extracted_queue=config.get("DMER_EXTRACTED_QUEUE", "dmer-extracted")
        or "dmer-extracted",
        postgres_host=config.require("POSTGRES_HOST"),
        postgres_user=config.require("POSTGRES_USER"),
        blob_account_url=config.require("BLOB_ACCOUNT_URL"),
        doc_intelligence_endpoint=config.require("DOC_INTELLIGENCE_ENDPOINT"),
        custom_model_id=config.require("DI_CUSTOM_MODEL_ID"),
        prompt_version=config.get("LLM_PROMPT_VERSION"),
        health_port=int(port),
        postgres_database=config.get("POSTGRES_DATABASE", "dmer") or "dmer",
        postgres_port=int(config.get("POSTGRES_PORT", "5432") or "5432"),
        postgres_sslmode=config.get("POSTGRES_SSLMODE", "require") or "require",
        postgres_password=config.get("POSTGRES_PASSWORD") or None,
        ocr_concurrency=max(1, int(config.get("OCR_CONCURRENCY", "8") or "8")),
        not_a_dmer_check=_flag("NOT_A_DMER_CHECK_ENABLED", True),
        not_a_dmer_min_confidence=_confidence("NOT_A_DMER_MIN_CONFIDENCE", 0.95),
        doctor_signature_check=_flag("DOCTOR_SIGNATURE_CHECK_ENABLED", True),
        max_lock_renewal_seconds=max(
            60, int(config.get("MAX_LOCK_RENEWAL_SECONDS", "1800") or "1800")
        ),
        doc_intelligence_custom_endpoint=(
            config.get("DOC_INTELLIGENCE_CUSTOM_ENDPOINT") or None
        ),
    )
