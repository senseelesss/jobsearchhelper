import ipaddress
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from urllib.parse import urlsplit

# Host names that only make sense inside a private network.
PRIVATE_SUFFIXES = (".localhost", ".local", ".internal", ".lan", ".home.arpa")


class UnsafeRedirectError(urllib.error.URLError):
    """A redirect pointed outside public HTTP(S) hosts; the request is abandoned."""


def is_public_http_url(url: str) -> bool:
    """HTTP(S) URL with a DNS host name; no IP literals, credentials or internal names.

    Job boards and ATS APIs are always addressed by public host names, so this blocks
    redirect-based requests to loopback, link-local (cloud metadata) or private
    addresses without a DNS lookup.
    """
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").rstrip(".").lower()
        parsed.port  # noqa: B018 - raises ValueError for an invalid port
    except ValueError:
        return False
    if parsed.scheme not in {"http", "https"} or not host or parsed.username or parsed.password:
        return False
    if host == "localhost" or host.endswith(PRIVATE_SUFFIXES) or "." not in host:
        return False
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return True
    return False


class SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Follow redirects only to public HTTP(S) host names (SSRF guard)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not is_public_http_url(newurl):
            raise UnsafeRedirectError("redirect to a non-public address refused")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_OPENER = urllib.request.build_opener(SafeRedirectHandler)


@dataclass(frozen=True, slots=True)
class HttpResponse:
    status_code: int
    body: str
    final_url: str


class HttpClient:
    def __init__(
        self,
        timeout_seconds: float,
        rate_limit_seconds: float,
        retries: int,
    ) -> None:
        self.timeout_seconds = timeout_seconds
        self.rate_limit_seconds = rate_limit_seconds
        self.retries = retries
        self._last_request: dict[str, float] = {}

    def _wait(self, url: str) -> None:
        host = urlsplit(url).netloc
        elapsed = time.monotonic() - self._last_request.get(host, 0.0)
        if elapsed < self.rate_limit_seconds:
            time.sleep(self.rate_limit_seconds - elapsed)
        self._last_request[host] = time.monotonic()

    def get(self, url: str) -> HttpResponse:
        if not is_public_http_url(url):
            raise ValueError("Only public HTTP(S) URLs can be fetched")
        last_error: Exception | None = None
        for attempt in range(self.retries + 1):
            self._wait(url)
            request = urllib.request.Request(
                url,
                headers={
                    "User-Agent": (
                        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/136.0.0.0 Safari/537.36"
                    ),
                    "Accept": (
                        "text/html,application/xhtml+xml,application/xml;q=0.9,"
                        "image/avif,image/webp,*/*;q=0.8"
                    ),
                    "Accept-Language": "de-AT,de;q=0.9,en-US;q=0.8,en;q=0.7",
                    "Upgrade-Insecure-Requests": "1",
                },
            )
            try:
                with _OPENER.open(request, timeout=self.timeout_seconds) as response:
                    charset = response.headers.get_content_charset() or "utf-8"
                    body = response.read().decode(charset, errors="replace")
                    return HttpResponse(
                        status_code=response.status,
                        body=body,
                        final_url=response.geturl(),
                    )
            except urllib.error.HTTPError as error:
                charset = error.headers.get_content_charset() or "utf-8"
                body = error.read().decode(charset, errors="replace")
                if error.code not in {429, 500, 502, 503, 504} or attempt == self.retries:
                    return HttpResponse(error.code, body, error.geturl())
                last_error = error
            except UnsafeRedirectError:
                # Not retried; RuntimeError like other definitive transport failures.
                raise RuntimeError("Redirect to a non-public address refused") from None
            except (urllib.error.URLError, TimeoutError, OSError) as error:
                last_error = error
                if attempt == self.retries:
                    break
            time.sleep(0.5 * (2**attempt))

        raise RuntimeError(str(last_error) if last_error else "HTTP request failed")
