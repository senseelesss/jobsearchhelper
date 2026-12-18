import urllib.error
import urllib.request

import pytest

from job_radar import http as http_module
from job_radar.http import HttpClient, SafeRedirectHandler, UnsafeRedirectError, is_public_http_url


class _Headers:
    def get_content_charset(self) -> str:
        return "utf-8"


class _Response:
    status = 200
    headers = _Headers()

    def __enter__(self) -> "_Response":
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def read(self) -> bytes:
        return b"<html>ok</html>"

    def geturl(self) -> str:
        return "https://example.com/final"


def test_http_client_retries_transport_failure_with_backoff(monkeypatch) -> None:
    calls: list[float] = []
    sleeps: list[float] = []

    def urlopen(request: object, timeout: float) -> _Response:
        calls.append(timeout)
        if len(calls) == 1:
            raise urllib.error.URLError("temporary failure")
        return _Response()

    monkeypatch.setattr(http_module._OPENER, "open", urlopen)
    monkeypatch.setattr("time.sleep", sleeps.append)

    response = HttpClient(
        timeout_seconds=7.5,
        rate_limit_seconds=0,
        retries=2,
    ).get("https://example.com/job")

    assert calls == [7.5, 7.5]
    assert sleeps == [0.5]
    assert response.status_code == 200
    assert response.final_url == "https://example.com/final"


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/latest/meta-data",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::1]:9001/2018-06-01/runtime/invocation/next",
        "http://10.0.0.5/admin",
        "http://localhost:8080/",
        "http://metadata.google.internal/computeMetadata/v1/",
        "http://printer.local/",
        "http://intranet/",
        "file:///etc/passwd",
        "ftp://example.com/x",
        "https://user:pass@example.com/",
        "https://example.com:bad/",
    ],
)
def test_non_public_urls_are_refused(url) -> None:
    assert not is_public_http_url(url)
    with pytest.raises(ValueError):
        HttpClient(1, 0, 0).get(url)


def test_public_urls_are_allowed() -> None:
    for url in (
        "https://boards-api.greenhouse.io/v1/boards/x/jobs",
        "https://acme.recruitee.com/api/offers/",
        "http://www.karriere.at/jobs/python",
    ):
        assert is_public_http_url(url)


def test_redirect_to_private_address_is_refused_without_retry(monkeypatch) -> None:
    handler = SafeRedirectHandler()
    request = urllib.request.Request("https://acme.recruitee.com/api/offers/")
    with pytest.raises(UnsafeRedirectError):
        handler.redirect_request(request, None, 302, "Found", {}, "http://169.254.169.254/")
    allowed = handler.redirect_request(
        request, None, 302, "Found", {}, "https://careers.acme.com/api/offers/"
    )
    assert allowed.full_url == "https://careers.acme.com/api/offers/"
    calls = []

    def redirecting(request, timeout):
        calls.append(request.full_url)
        raise UnsafeRedirectError("redirect to a non-public address refused")

    monkeypatch.setattr(http_module._OPENER, "open", redirecting)
    monkeypatch.setattr("time.sleep", lambda _seconds: None)
    with pytest.raises(RuntimeError, match="non-public"):
        HttpClient(1, 0, 3).get("https://acme.recruitee.com/api/offers/")
    assert len(calls) == 1
