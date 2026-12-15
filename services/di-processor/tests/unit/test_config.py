"""Unit tests for typed settings loading (Requirement 8.3).

Config is read only through ``dmer_common.config`` (env-backed); these tests set
environment variables and assert required-value validation and defaults. Written
as GIVEN/WHEN/THEN behaviour specs.
"""

from __future__ import annotations

import pytest
from di_processor.config import load_settings
from dmer_common.config import ConfigError

_REQUIRED = {
    "SERVICE_BUS_NAMESPACE_FQDN": "sb.example.servicebus.windows.net",
    "POSTGRES_HOST": "pg.example",
    "POSTGRES_USER": "id-rsbc-dmer-di-processor-dev-001",
    "BLOB_ACCOUNT_URL": "https://acct.blob.core.windows.net",
    "DOC_INTELLIGENCE_ENDPOINT": "https://di.example",
    "DI_CUSTOM_MODEL_ID": "rsbc-ocr-dmer-v9",
}


def _set_required(monkeypatch):
    for key, value in _REQUIRED.items():
        monkeypatch.setenv(key, value)
    # Ensure optional/defaulted vars are unset for a clean baseline.
    for key in (
        "APP_CONFIGURATION_ENDPOINT",
        "DMER_RAW_QUEUE",
        "DMER_EXTRACTED_QUEUE",
        "LLM_PROMPT_VERSION",
        "HEALTH_PORT",
        "POSTGRES_DATABASE",
        "POSTGRES_PORT",
        "POSTGRES_SSLMODE",
        "POSTGRES_PASSWORD",
        "OCR_CONCURRENCY",
        "NOT_A_DMER_CHECK_ENABLED",
        "NOT_A_DMER_MIN_CONFIDENCE",
        "DOCTOR_SIGNATURE_CHECK_ENABLED",
        "MAX_LOCK_RENEWAL_SECONDS",
        "DOC_INTELLIGENCE_CUSTOM_ENDPOINT",
    ):
        monkeypatch.delenv(key, raising=False)


def test_loads_required_and_applies_defaults(monkeypatch):
    """GIVEN all required vars WHEN load_settings THEN defaults fill the rest."""
    _set_required(monkeypatch)

    settings = load_settings()

    assert settings.custom_model_id == "rsbc-ocr-dmer-v9"
    assert settings.dmer_raw_queue == "dmer-raw"
    assert settings.dmer_extracted_queue == "dmer-extracted"
    assert settings.prompt_version is None
    assert settings.health_port == 8080
    # the pipeline schema lives in the "dmer" database (Flyway + Ingest)
    assert settings.postgres_database == "dmer"
    # deployed default: Entra token auth over TLS, no password
    assert settings.postgres_user == "id-rsbc-dmer-di-processor-dev-001"
    assert settings.postgres_port == 5432
    assert settings.postgres_sslmode == "require"
    assert settings.postgres_password is None
    # tiled OCR runs 8 tiles at a time unless configured
    assert settings.ocr_concurrency == 8
    # the not-a-DMER check is on unless turned off
    assert settings.not_a_dmer_check is True
    # a page needs the model's document confidence >= 0.95 to count as a DMER
    assert settings.not_a_dmer_min_confidence == 0.95
    # an unsigned DMER goes to Intake unless the check is turned off
    assert settings.doctor_signature_check is True
    # unused and no store exists yet: optional, not a startup failure
    assert settings.app_configuration_endpoint is None


def test_overrides_defaults_from_env(monkeypatch):
    """GIVEN overrides set WHEN load_settings THEN the env values win."""
    _set_required(monkeypatch)
    monkeypatch.setenv("DMER_RAW_QUEUE", "dmer-raw-alt")
    monkeypatch.setenv("DMER_EXTRACTED_QUEUE", "dmer-extracted-alt")
    monkeypatch.setenv("LLM_PROMPT_VERSION", "v3")
    monkeypatch.setenv("HEALTH_PORT", "9090")
    monkeypatch.setenv("POSTGRES_DATABASE", "dmer_test")

    settings = load_settings()

    assert settings.dmer_raw_queue == "dmer-raw-alt"
    assert settings.postgres_database == "dmer_test"
    assert settings.dmer_extracted_queue == "dmer-extracted-alt"
    assert settings.prompt_version == "v3"
    assert settings.health_port == 9090


def test_missing_required_raises_config_error(monkeypatch):
    """GIVEN a required var missing WHEN load_settings THEN ConfigError raised."""
    _set_required(monkeypatch)
    monkeypatch.delenv("BLOB_ACCOUNT_URL", raising=False)

    with pytest.raises(ConfigError):
        load_settings()


def test_missing_postgres_user_raises_config_error(monkeypatch):
    """GIVEN no POSTGRES_USER WHEN load_settings THEN ConfigError (no silent
    fallback to a role the Managed Identity isn't registered as)."""
    _set_required(monkeypatch)
    monkeypatch.delenv("POSTGRES_USER", raising=False)

    with pytest.raises(ConfigError):
        load_settings()


def test_postgres_password_is_not_in_repr(monkeypatch):
    """GIVEN a local-dev POSTGRES_PASSWORD WHEN settings are printed THEN the
    password is not."""
    _set_required(monkeypatch)
    monkeypatch.setenv("POSTGRES_PASSWORD", "FAKE-local-pw")

    settings = load_settings()

    assert settings.postgres_password == "FAKE-local-pw"  # pragma: allowlist secret
    assert "FAKE-local-pw" not in repr(settings)


@pytest.mark.parametrize(("raw", "expected"), [("4", 4), ("1", 1), ("0", 1)])
def test_ocr_concurrency_from_env(monkeypatch, raw, expected):
    """GIVEN OCR_CONCURRENCY WHEN load_settings THEN it is used, never below 1."""
    _set_required(monkeypatch)
    monkeypatch.setenv("OCR_CONCURRENCY", raw)

    assert load_settings().ocr_concurrency == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("false", False),
        ("FALSE", False),
        ("0", False),
        ("no", False),
        ("off", False),
        ("true", True),
        ("1", True),
        ("", True),
    ],
)
def test_not_a_dmer_check_flag_from_env(monkeypatch, raw, expected):
    """GIVEN NOT_A_DMER_CHECK_ENABLED WHEN load_settings THEN only an explicit
    false/0/no/off turns the check off; empty keeps the default (on)."""
    _set_required(monkeypatch)
    monkeypatch.setenv("NOT_A_DMER_CHECK_ENABLED", raw)

    assert load_settings().not_a_dmer_check is expected


@pytest.mark.parametrize(("raw", "expected"), [("0.9", 0.9), ("1", 1.0), ("0", 0.0)])
def test_not_a_dmer_min_confidence_from_env(monkeypatch, raw, expected):
    """GIVEN NOT_A_DMER_MIN_CONFIDENCE WHEN load_settings THEN it is used."""
    _set_required(monkeypatch)
    monkeypatch.setenv("NOT_A_DMER_MIN_CONFIDENCE", raw)

    assert load_settings().not_a_dmer_min_confidence == expected


@pytest.mark.parametrize("raw", ["1.5", "-0.1", "high"])
def test_not_a_dmer_min_confidence_out_of_range_fails_startup(monkeypatch, raw):
    """GIVEN a value that isn't a number from 0 to 1 THEN startup fails."""
    _set_required(monkeypatch)
    monkeypatch.setenv("NOT_A_DMER_MIN_CONFIDENCE", raw)

    with pytest.raises(ConfigError):
        load_settings()


@pytest.mark.parametrize(("raw", "expected"), [("false", False), ("true", True)])
def test_doctor_signature_check_flag_from_env(monkeypatch, raw, expected):
    _set_required(monkeypatch)
    monkeypatch.setenv("DOCTOR_SIGNATURE_CHECK_ENABLED", raw)

    assert load_settings().doctor_signature_check is expected


@pytest.mark.parametrize(
    ("raw", "expected"), [("", 1800), ("900", 900), ("3600", 3600), ("10", 60)]
)
def test_max_lock_renewal_seconds_from_env(monkeypatch, raw, expected):
    """GIVEN MAX_LOCK_RENEWAL_SECONDS WHEN load_settings THEN it is used (default
    30 minutes), never below 60."""
    _set_required(monkeypatch)
    monkeypatch.setenv("MAX_LOCK_RENEWAL_SECONDS", raw)

    assert load_settings().max_lock_renewal_seconds == expected


def test_custom_model_endpoint_defaults_to_the_ocr_endpoint(monkeypatch):
    """GIVEN no DOC_INTELLIGENCE_CUSTOM_ENDPOINT WHEN load_settings THEN the
    custom-model call uses DOC_INTELLIGENCE_ENDPOINT, as before."""
    _set_required(monkeypatch)

    settings = load_settings()

    assert settings.doc_intelligence_custom_endpoint is None
    assert settings.custom_model_endpoint == "https://di.example"


def test_custom_model_endpoint_can_point_at_another_resource(monkeypatch):
    """GIVEN an extra di-processor app that OCRs against its own DI resource
    WHEN DOC_INTELLIGENCE_CUSTOM_ENDPOINT is set THEN only the custom-model
    call goes there; OCR stays on DOC_INTELLIGENCE_ENDPOINT."""
    _set_required(monkeypatch)
    monkeypatch.setenv("DOC_INTELLIGENCE_ENDPOINT", "https://di-ocr2.example")
    monkeypatch.setenv("DOC_INTELLIGENCE_CUSTOM_ENDPOINT", "https://di.example")

    settings = load_settings()

    assert settings.doc_intelligence_endpoint == "https://di-ocr2.example"
    assert settings.custom_model_endpoint == "https://di.example"
