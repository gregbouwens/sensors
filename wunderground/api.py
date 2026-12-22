"""Weather Underground's PWS current-observation API (api.weather.com).

One GET per station per run, and no retry loop: a missed run costs five
minutes, and Home Assistant's expire_after already rides out a few of them.
Retrying a 429 is how a rate limit becomes a longer one.

**The API key travels in the URL's query string** -- that is how WU takes it.
So the URL is a secret. urllib's exceptions carry it (HTTPError.url) and can
print it, and a traceback prints the whole exception chain. Every failure is
therefore re-raised as WundergroundApiError with a redacted message and
`from None`, which cuts the chain: the reason survives, the URL does not.

Uses stdlib urllib, like the Ecowitt gateway adapter: one small GET does not
justify another package in officepi's venv.
"""

import http.client
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from http import HTTPStatus

API_URL = "https://api.weather.com/v2/pws/observations/current"

PARAM_STATION_ID = "stationId"
PARAM_API_KEY = "apiKey"
# Fahrenheit ("e" = English units), decimals rather than rounded integers.
FIXED_QUERY = {"format": "json", "units": "e", "numericPrecision": "decimal"}

USER_AGENT = "homelab-sensors/wunderground (+officepi)"

REDACTED = "<redacted>"
_API_KEY_PARAMETER = re.compile(rf"({PARAM_API_KEY}=)[^&\s'\"<>]+")

KEY_REJECTED_STATUSES = (HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN)

# Every way the request can fail short of an HTTP status. HTTPException
# covers a truncated body or a dropped connection mid-response, which are
# not OSErrors.
TRANSPORT_ERRORS = (urllib.error.URLError, OSError, http.client.HTTPException)


class WundergroundApiError(Exception):
    """Weather Underground could not be asked, refused, or answered garbage.

    The message never holds the API key.
    """


@dataclass(frozen=True)
class HttpResponse:
    status: int
    body: bytes


def http_get(url, timeout_seconds):
    """GET a URL. Returns any 2xx; urllib raises HTTPError for the rest."""
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=timeout_seconds) as response:
        return HttpResponse(response.status, response.read())


def redact(text, api_key):
    """`text` with the key, and any apiKey= parameter value, replaced."""
    if api_key:
        text = text.replace(api_key, REDACTED)
    return _API_KEY_PARAMETER.sub(rf"\g<1>{REDACTED}", text)


def _describe_status(status):
    if status in KEY_REJECTED_STATUSES:
        return f"Weather Underground rejected the API key (HTTP {status})"
    if status == HTTPStatus.TOO_MANY_REQUESTS:
        return f"Weather Underground is rate-limiting this API key (HTTP {status})"
    return f"Weather Underground answered HTTP {status}"


class WundergroundApi:
    """Asks for one station's current observation per call."""

    def __init__(self, api_key, timeout_seconds, *, get=http_get, base_url=API_URL):
        self._api_key = api_key
        self._timeout_seconds = timeout_seconds
        self._get = get
        self._base_url = base_url

    def _url(self, station_id):
        query = {PARAM_STATION_ID: station_id, **FIXED_QUERY, PARAM_API_KEY: self._api_key}
        return f"{self._base_url}?{urllib.parse.urlencode(query)}"

    def _fail(self, reason):
        return WundergroundApiError(redact(reason, self._api_key))

    def current(self, station_id):
        """The decoded JSON for one station, or None when WU answers 204.

        Raises WundergroundApiError, whose message never holds the key. The
        original exception is deliberately not chained (`from None`): it can
        carry the URL, and the reason is already in the message, redacted.
        """
        try:
            response = self._get(self._url(station_id), self._timeout_seconds)
        except urllib.error.HTTPError as error:
            raise self._fail(_describe_status(error.code)) from None
        except TRANSPORT_ERRORS as error:
            raise self._fail(
                f"could not reach Weather Underground: {type(error).__name__}: {error}"
            ) from None

        if response.status == HTTPStatus.NO_CONTENT:
            return None
        try:
            return json.loads(response.body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise self._fail(
                f"unreadable response (HTTP {response.status}): {type(error).__name__}: {error}"
            ) from None
