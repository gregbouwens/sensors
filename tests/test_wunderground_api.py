"""Tests for the Weather Underground API adapter.

Two jobs: ask once per station and say plainly what went wrong, and keep the
API key out of every error. WU takes the key in the URL's query string, so
anything that echoes the URL -- urllib's own exceptions carry it, and a
traceback prints its exception chain -- is a leak into cron.log.

The fake transport raises errors that EMBED the full URL, the worst case, so
the redaction is tested against a leak that is actually there. The loopback
server tests drive the real urllib against canned responses, so the 204 and
4xx handling is checked against what urllib really does, not what a fake
assumes it does. Nothing here touches api.weather.com.
"""

import http.client
import http.server
import json
import pathlib
import threading
import traceback
import urllib.error
import urllib.parse

import pytest

from wunderground.api import (
    API_URL,
    HttpResponse,
    WundergroundApi,
    WundergroundApiError,
    redact,
)

FIXTURE = pathlib.Path(__file__).parent / "fixtures" / "wu_current_kwasnoho283.json"
FAKE_API_KEY = "fakeWuKey0123456789abcdef0123456"
STATION = "KWASNOHO283"


def leaked(error, secret=FAKE_API_KEY):
    """Everything a log line or a traceback could show of this exception."""
    rendered = "".join(traceback.format_exception(error))
    return secret in rendered or secret in repr(error) or secret in str(error)


class RecordingGet:
    """A transport double: records each URL, then answers or raises."""

    def __init__(self, answer):
        self._answer = answer
        self.urls = []

    def __call__(self, url, timeout_seconds):
        self.urls.append((url, timeout_seconds))
        answer = self._answer(url) if callable(self._answer) else self._answer
        if isinstance(answer, BaseException):
            raise answer
        return answer


def api_with(answer, timeout_seconds=10.0):
    get = RecordingGet(answer)
    return WundergroundApi(FAKE_API_KEY, timeout_seconds, get=get), get


def http_error(status, reason):
    """urllib's HTTPError, made as leaky as it can be: URL in the message too."""
    return lambda url: urllib.error.HTTPError(url, status, f"{reason} for {url}", {}, None)


# ── the request ──────────────────────────────────────────────────────────────


def test_api_request_asks_for_one_station_in_imperial_decimal_json():
    api, get = api_with(HttpResponse(200, FIXTURE.read_bytes()))

    api.current(STATION)

    [(url, timeout)] = get.urls
    base, _, query = url.partition("?")
    assert base == API_URL == "https://api.weather.com/v2/pws/observations/current"
    assert urllib.parse.parse_qs(query) == {
        "stationId": [STATION],
        "format": ["json"],
        "units": ["e"],
        "numericPrecision": ["decimal"],
        "apiKey": [FAKE_API_KEY],
    }
    assert timeout == 10.0


def test_api_current_returns_the_decoded_observation():
    api, _ = api_with(HttpResponse(200, FIXTURE.read_bytes()))

    assert api.current(STATION) == json.loads(FIXTURE.read_text())


def test_api_no_content_returns_none_instead_of_failing_to_decode():
    """204 has no body. Handing b'' to the JSON decoder would turn WU's
    documented 'no recent data' into an API failure."""
    api, _ = api_with(HttpResponse(204, b""))

    assert api.current(STATION) is None


# ── what went wrong, said plainly ────────────────────────────────────────────


@pytest.mark.parametrize("status", [401, 403])
def test_api_rejected_key_fails_naming_the_key_and_the_status(status):
    api, _ = api_with(http_error(status, "Unauthorized"))

    with pytest.raises(WundergroundApiError) as raised:
        api.current(STATION)

    assert "API key" in str(raised.value)
    assert f"HTTP {status}" in str(raised.value)


def test_api_rate_limit_fails_saying_so():
    api, _ = api_with(http_error(429, "Too Many Requests"))

    with pytest.raises(WundergroundApiError, match=r"rate-limit.*HTTP 429"):
        api.current(STATION)


def test_api_server_error_fails_naming_the_status():
    api, _ = api_with(http_error(500, "Internal Server Error"))

    with pytest.raises(WundergroundApiError, match="HTTP 500"):
        api.current(STATION)


@pytest.mark.parametrize(
    "make_error",
    [
        lambda url: urllib.error.URLError(f"nodename nor servname provided: {url}"),
        lambda url: TimeoutError(f"timed out fetching {url}"),
        lambda url: ConnectionResetError(54, f"reset by peer at {url}"),
        lambda url: http.client.IncompleteRead(url.encode()),
        lambda url: http.client.RemoteDisconnected(f"closed while reading {url}"),
    ],
    ids=["dns", "timeout", "reset", "truncated body", "remote closed"],
)
def test_api_transport_failure_fails_as_an_api_error(make_error):
    api, _ = api_with(make_error)

    with pytest.raises(WundergroundApiError, match="could not reach Weather Underground"):
        api.current(STATION)


def test_api_unreadable_body_fails_as_an_api_error():
    api, _ = api_with(HttpResponse(200, b"<html>maintenance</html>"))

    with pytest.raises(WundergroundApiError, match="unreadable"):
        api.current(STATION)


def test_api_failure_makes_exactly_one_request():
    """One call per station per run, even when it fails: no retry loop here.
    Retrying a 429 is how a rate limit becomes a longer one."""
    api, get = api_with(http_error(429, "Too Many Requests"))

    with pytest.raises(WundergroundApiError):
        api.current(STATION)

    assert len(get.urls) == 1


# ── the key never leaves the URL ─────────────────────────────────────────────


LEAKY_FAILURES = {
    "401": http_error(401, "Unauthorized"),
    "403": http_error(403, "Forbidden"),
    "429": http_error(429, "Too Many Requests"),
    "500": http_error(500, "Internal Server Error"),
    "dns": lambda url: urllib.error.URLError(f"cannot resolve {url}"),
    "timeout": lambda url: TimeoutError(f"timed out fetching {url}"),
    "truncated": lambda url: http.client.IncompleteRead(url.encode()),
    "bad json": lambda url: HttpResponse(200, f"<html>{url}</html>".encode()),
}


@pytest.mark.parametrize("failure", LEAKY_FAILURES.values(), ids=LEAKY_FAILURES.keys())
def test_api_error_never_holds_the_key_in_message_repr_or_traceback(failure):
    api, get = api_with(failure)

    with pytest.raises(WundergroundApiError) as raised:
        api.current(STATION)

    assert FAKE_API_KEY in get.urls[0][0], "the double never saw the key; test proves nothing"
    assert not leaked(raised.value), "".join(traceback.format_exception(raised.value))


def test_api_repr_never_holds_the_key():
    api, _ = api_with(HttpResponse(204, b""))

    assert FAKE_API_KEY not in repr(api)


def test_redact_removes_the_key_wherever_it_appears():
    text = f"GET /x?stationId=K&apiKey={FAKE_API_KEY}&format=json failed; key={FAKE_API_KEY}"

    redacted = redact(text, FAKE_API_KEY)

    assert FAKE_API_KEY not in redacted
    assert "stationId=K" in redacted and "format=json" in redacted


def test_redact_removes_an_apikey_parameter_even_in_another_spelling():
    """A percent-encoded key is not the raw string; the parameter is still caught."""
    redacted = redact("GET /x?apiKey=ab%2Fcd&format=json", "ab/cd")

    assert "ab%2Fcd" not in redacted
    assert "format=json" in redacted


# ── the real urllib, against a loopback server ───────────────────────────────


CANNED = {
    "KOK": (200, FIXTURE.read_bytes()),
    "KNODATA": (204, b""),
    # Synthetic bodies: only the status matters to the adapter.
    "KBADKEY": (401, b'{"synthetic": "401 body"}'),
    "KLIMITED": (429, b'{"synthetic": "429 body"}'),
}


@pytest.fixture
def loopback():
    seen = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.path)
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            status, body = CANNED[query["stationId"][0]]
            self.send_response(status)
            if body:
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)

        def log_message(self, *args):  # keep the test output clean
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
    thread.start()
    host, port = server.server_address
    try:
        yield (
            WundergroundApi(
                FAKE_API_KEY, 5.0, base_url=f"http://{host}:{port}/v2/pws/observations/current"
            ),
            seen,
        )
    finally:
        server.shutdown()
        server.server_close()


def test_real_urllib_reads_a_200_observation(loopback):
    api, seen = loopback

    assert api.current("KOK")["observations"][0]["imperial"]["temp"] == 35.1
    assert f"apiKey={FAKE_API_KEY}" in seen[0], "WU takes the key in the query string"


def test_real_urllib_204_is_no_data_not_an_error(loopback):
    api, _ = loopback

    assert api.current("KNODATA") is None


@pytest.mark.parametrize("station, expected", [("KBADKEY", "API key"), ("KLIMITED", "rate-limit")])
def test_real_urllib_error_status_fails_without_leaking_the_key(loopback, station, expected):
    api, _ = loopback

    with pytest.raises(WundergroundApiError, match=expected) as raised:
        api.current(station)

    assert not leaked(raised.value), "".join(traceback.format_exception(raised.value))
