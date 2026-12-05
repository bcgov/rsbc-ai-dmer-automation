"""Configuration loader — the only place environment configuration is read.

At runtime, App Configuration values and Key Vault references are surfaced as
environment variables (Container Apps secrets / Function App settings resolve
Key Vault references into env vars). This module centralizes reading them so no
service touches ``os.environ`` for config directly, and so the external Azure
OpenAI endpoint URL + API key (the single documented Managed-Identity exception)
have exactly one read site.

``config.get`` / ``config.require`` cover generic access; :func:`openai_settings`
returns the typed settings the OpenAI client needs.
"""

from __future__ import annotations

import os
from dataclasses import dataclass


class ConfigError(RuntimeError):
    """Raised when a required configuration value is missing."""


def get(key: str, default: str | None = None) -> str | None:
    """Return a configuration value, or ``default`` if unset."""
    return os.environ.get(key, default)


def require(key: str) -> str:
    """Return a required configuration value, raising if it is missing/empty."""
    value = os.environ.get(key)
    if value is None or value == "":
        raise ConfigError(f"Missing required configuration: {key}")
    return value


@dataclass(frozen=True)
class OpenAISettings:
    """External Azure OpenAI connection settings.

    ``api_key`` originates from a Key Vault reference; it must never be logged.
    """

    endpoint: str
    api_key: str
    deployment: str
    api_version: str


# Names of the environment variables to read the OpenAI settings from. These are
# themselves overridable (so the wiring can change without a code change); the
# defaults are the conventional variable names populated from App Configuration /
# Key Vault references.
OPENAI_ENDPOINT_KEY: str = os.environ.get(
    "OPENAI_ENDPOINT_ENV", "AZURE_OPENAI_ENDPOINT"
)
OPENAI_API_KEY_KEY: str = os.environ.get(  # pragma: allowlist secret
    "OPENAI_API_KEY_ENV", "AZURE_OPENAI_API_KEY"
)
OPENAI_DEPLOYMENT_KEY: str = os.environ.get(
    "OPENAI_DEPLOYMENT_ENV", "AZURE_OPENAI_DEPLOYMENT"
)
OPENAI_API_VERSION_KEY: str = os.environ.get(
    "OPENAI_API_VERSION_ENV", "AZURE_OPENAI_API_VERSION"
)

# Fallback OpenAI API version if the version env var is unset (also overridable).
DEFAULT_OPENAI_API_VERSION: str = os.environ.get(
    "OPENAI_API_VERSION_DEFAULT", "2024-10-21"
)


def openai_settings() -> OpenAISettings:
    """Load the external Azure OpenAI settings from configuration.

    The endpoint, deployment, and API version come from App Configuration; the
    API key comes from a Key Vault reference. This is the single read site for
    the documented OpenAI exception to "Managed Identity everywhere".
    """
    return OpenAISettings(
        endpoint=require(OPENAI_ENDPOINT_KEY),
        api_key=require(OPENAI_API_KEY_KEY),
        deployment=require(OPENAI_DEPLOYMENT_KEY),
        api_version=get(OPENAI_API_VERSION_KEY) or DEFAULT_OPENAI_API_VERSION,
    )


@dataclass(frozen=True)
class MercurySettings:
    """Mercury batch API connection settings (see ``docs/development/stages/01-ingest.md``).

    ``api_key`` originates from a Key Vault reference (Mercury is outside our
    tenant boundary, over ExpressRoute -- key/credential auth, not Managed
    Identity, per question M-4); it must never be logged.

    ``base_url`` is the ``GET dmers`` endpoint (``https://<host>/Dmers``); the
    AI Processed status call hangs off it. ``received_date_timezone`` is the
    IANA zone Mercury's ``receivedDate`` is read in when it carries no offset
    (Pacific until Mercury confirms otherwise).
    """

    base_url: str
    api_key: str
    received_date_timezone: str = "America/Vancouver"


def mercury_settings() -> MercurySettings:
    """Load Mercury batch API settings from configuration."""
    return MercurySettings(
        base_url=require("MERCURY_API_BASE_URL").rstrip("/"),
        api_key=require("MERCURY_API_KEY"),
        received_date_timezone=get("MERCURY_RECEIVED_DATE_TIMEZONE")
        or "America/Vancouver",
    )


@dataclass(frozen=True)
class MercuryAuthSettings:
    """How a Mercury bearer token is obtained (every Mercury API needs one).

    ``token_url`` is Mercury's ``Authentication/token`` endpoint
    (``https://<host>/Authentication/token``); it is called with
    ``?secret=<api_key>`` and answers with the bearer token. ``api_key`` is
    that secret (Key Vault reference) and must never be logged -- nor the
    token URL with it. ``default_ttl_seconds`` is how long a token is reused
    when Mercury's response gives no expiry; a 401 from any API fetches a new
    one regardless.
    """

    token_url: str
    api_key: str
    default_ttl_seconds: int = 1800


def mercury_auth_settings() -> MercuryAuthSettings:
    """Load the Mercury token settings from configuration."""
    return MercuryAuthSettings(
        token_url=require("MERCURY_AUTH_TOKEN_URL").rstrip("/"),
        api_key=require("MERCURY_API_KEY"),
        default_ttl_seconds=int(get("MERCURY_TOKEN_TTL_SECONDS") or "1800"),
    )


@dataclass(frozen=True)
class MercuryDriverSettings:
    """Mercury ``POST drivers/lookup`` settings (Driver Lookup and the
    Decision Gateway; see ``docs/development/stages/03-document-orchestration.md``).

    ``base_url`` is Mercury's drivers root (``https://<host>/drivers``); the
    lookup is ``POST {base_url}/lookup`` with ``{"driverLicenceNumber": ...}``.
    The driver's documents still waiting -- ``driver_evaluation.expected_document_count``
    and the Decision Gateway's re-count -- are those whose ``document_type`` is
    in ``counted_document_types`` (default DMER) and whose ``document_status``
    is in ``waiting_document_statuses`` (default Uploaded).
    ``date_timezone`` is the IANA zone a document's ``uploadedDate`` is read in
    when it carries no offset -- the same setting as ``GET dmers``'
    ``receivedDate`` (``MERCURY_RECEIVED_DATE_TIMEZONE``).
    ``api_key`` is shared with the batch API and must never be logged.
    """

    base_url: str
    api_key: str
    counted_document_types: frozenset[str]
    waiting_document_statuses: frozenset[str]
    date_timezone: str = "America/Vancouver"


@dataclass(frozen=True)
class MercuryWriteSettings:
    """Mercury write-back settings (the Outbox Publisher; see
    ``docs/development/stages/09-reliability-components.md``).

    ``base_url`` is the root the write endpoints hang off. **Provisional:**
    Mercury has not shared its POST/PUT structure yet (question M-6); the dev
    mock implements the shape :class:`dmer_common.mercury_client.MercuryClient`
    assumes. ``api_key`` is shared with the read APIs and must never be logged.
    """

    base_url: str
    api_key: str


def mercury_write_settings() -> MercuryWriteSettings:
    """Load the Mercury write-back settings from configuration."""
    return MercuryWriteSettings(
        base_url=require("MERCURY_WRITE_API_BASE_URL").rstrip("/"),
        api_key=require("MERCURY_API_KEY"),
    )


def _csv(value: str | None) -> frozenset[str]:
    return frozenset(
        part.strip().lower() for part in (value or "").split(",") if part.strip()
    )


def mercury_driver_settings() -> MercuryDriverSettings:
    """Load the Mercury driver-licence lookup settings from configuration."""
    return MercuryDriverSettings(
        base_url=require("MERCURY_DRIVER_LICENCE_API_BASE_URL").rstrip("/"),
        api_key=require("MERCURY_API_KEY"),
        counted_document_types=_csv(get("MERCURY_COUNTED_DOCUMENT_TYPES", "DMER")),
        waiting_document_statuses=_csv(
            get("MERCURY_WAITING_DOCUMENT_STATUSES", "Uploaded")
        ),
        date_timezone=get("MERCURY_RECEIVED_DATE_TIMEZONE") or "America/Vancouver",
    )
