"""Unit tests for the Document Intelligence client wrapper (mocked SDK).

Behaviour specs (GIVEN/WHEN/THEN) for result normalization, retry on transient
failure, and circuit-breaker rejection.
"""

from __future__ import annotations

import pytest
from dmer_common.doc_intelligence import (
    DIAnalyzeTimeoutError,
    DIResult,
    DocumentIntelligenceClient,
)
from dmer_common.retry import CircuitBreaker, CircuitOpenError


class _FakePoller:
    def __init__(self, result, *, finishes: bool = True) -> None:
        self._result = result
        self._finishes = finishes
        self.wait_timeouts: list = []

    def wait(self, timeout=None):
        self.wait_timeouts.append(timeout)

    def done(self):
        return self._finishes

    def result(self):
        if not self._finishes:
            raise AssertionError("result() must not be called on an unfinished poller")
        return self._result


class _FakeSdkClient:
    """Mock DI SDK client capturing calls and returning a canned AnalyzeResult."""

    def __init__(
        self, result_dict, *, fail_times: int = 0, hang_times: int = 0
    ) -> None:
        self._result_dict = result_dict
        self._fail_times = fail_times
        self._hang_times = hang_times
        self.calls: list[dict] = []
        self.pollers: list[_FakePoller] = []

    def begin_analyze_document(self, **kwargs):
        self.calls.append(kwargs)
        if self._fail_times > 0:
            self._fail_times -= 1
            raise RuntimeError("transient DI error")

        class _Result:
            def __init__(self, d):
                self._d = d

            def as_dict(self):
                return self._d

        finishes = self._hang_times <= 0
        self._hang_times -= 1
        poller = _FakePoller(_Result(self._result_dict), finishes=finishes)
        self.pollers.append(poller)
        return poller


def test_analyze_normalizes_sdk_result():
    # GIVEN a mocked DI client returning content/pages/documents
    sdk = _FakeSdkClient(
        {
            "content": "hello",
            "pages": [{"pageNumber": 1}],
            "documents": [{"fields": {}}],
        }
    )
    client = DocumentIntelligenceClient(sdk_client=sdk)
    # WHEN analyzing page 1 with a custom model
    result = client.analyze("custom-dmer-top-level", b"%PDF-bytes", pages="1")
    # THEN a normalized DIResult is returned and the model/pages were passed through
    assert isinstance(result, DIResult)
    assert result.content == "hello"
    assert result.pages == [{"pageNumber": 1}]
    assert sdk.calls[0]["model_id"] == "custom-dmer-top-level"
    assert sdk.calls[0]["pages"] == "1"


def test_analyze_retries_transient_failures():
    # GIVEN a client that fails once then succeeds
    sdk = _FakeSdkClient({"content": "ok"}, fail_times=1)
    client = DocumentIntelligenceClient(sdk_client=sdk)
    # WHEN analyzing THEN the retry policy recovers and returns the result
    result = client.analyze("prebuilt-read", b"img")
    assert result.content == "ok"
    assert len(sdk.calls) == 2


def test_analyze_rejects_when_breaker_open():
    # GIVEN a client whose breaker is already open
    sdk = _FakeSdkClient({"content": "x"})
    breaker = CircuitBreaker(failure_threshold=1)
    with pytest.raises(RuntimeError):
        breaker.call(lambda: (_ for _ in ()).throw(RuntimeError("trip")))
    client = DocumentIntelligenceClient(sdk_client=sdk, breaker=breaker)
    # WHEN analyzing THEN it fails fast without calling the SDK
    with pytest.raises(CircuitOpenError):
        client.analyze("prebuilt-read", b"img")
    assert sdk.calls == []


def test_analyze_waits_at_most_the_timeout():
    # GIVEN a client with a 30 s deadline
    sdk = _FakeSdkClient({"content": "ok"})
    client = DocumentIntelligenceClient(sdk_client=sdk, timeout_seconds=30)
    # WHEN analyzing THEN the poller is waited on with that deadline
    assert client.analyze("prebuilt-read", b"img").content == "ok"
    assert sdk.pollers[0].wait_timeouts == [30]


def test_unfinished_operation_times_out_and_is_retried():
    # GIVEN an operation that hasn't finished when the deadline passes once
    sdk = _FakeSdkClient({"content": "ok"}, hang_times=1)
    client = DocumentIntelligenceClient(sdk_client=sdk, timeout_seconds=5)
    # WHEN analyzing THEN the attempt times out and the retry succeeds
    assert client.analyze("prebuilt-read", b"img").content == "ok"
    assert len(sdk.calls) == 2


def test_operation_that_never_finishes_raises_timeout():
    # GIVEN an operation that never finishes
    sdk = _FakeSdkClient({"content": "ok"}, hang_times=99)
    client = DocumentIntelligenceClient(sdk_client=sdk, timeout_seconds=5)
    # WHEN analyzing THEN every attempt times out and the error is raised
    with pytest.raises(DIAnalyzeTimeoutError):
        client.analyze("prebuilt-read", b"img")
    assert len(sdk.calls) == 4  # di_retry's attempts


def test_timeout_must_be_positive():
    with pytest.raises(ValueError):
        DocumentIntelligenceClient(sdk_client=object(), timeout_seconds=0)


def test_constructor_requires_endpoint_without_sdk_client():
    # GIVEN neither endpoint nor sdk_client
    # WHEN constructing THEN it raises
    with pytest.raises(ValueError):
        DocumentIntelligenceClient()
