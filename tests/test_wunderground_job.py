"""Tests for one Weather Underground collection run.

The contract, end to end:

* exactly ONE API call per configured station per run, whatever happens;
* exit 0 when Weather Underground answered for every station -- even if a
  station had nothing usable, which, like a dead Ecowitt probe, is the
  station's problem and shows as wunderground_station_reporting=0;
* exit 2 when WU could not be asked for some station (unreachable, key
  rejected, rate-limited, garbage answer);
* the metrics file is written every run, and Home Assistant is published to
  every run, outside the exit code;
* the API key appears in no log line, no metric and no MQTT message.

Everything runs against doubles: no network, no broker, no officepi.
"""

import http.client
import io
import json
import logging
import pathlib
import urllib.error
import uuid

import pytest

from sensorcore.exit_codes import EXIT_OK, EXIT_SENSOR_READ_FAILED
from sensorcore.mqtt import MqttPublishError
from wunderground.api import HttpResponse, WundergroundApi
from wunderground.config import Config
from wunderground.job import run
from wunderground.metrics import METRICS_FILENAME, PUBLISHER

FIXTURE = pathlib.Path(__file__).parent / "fixtures" / "wu_current_kwasnoho283.json"
FAKE_API_KEY = "fakeWuKey0123456789abcdef0123456"
OBSERVED_AT = 1797899753
NOW = OBSERVED_AT + 120


def fixture_for(station_id):
    raw = json.loads(FIXTURE.read_text())
    raw["observations"][0]["stationID"] = station_id
    return HttpResponse(200, json.dumps(raw).encode())


def config(tmp_path, stations="KWASNOHO283"):
    return Config.from_env(
        {
            "WU_API_KEY": FAKE_API_KEY,
            "WU_STATION_IDS": stations,
            "WU_MQTT_HOST": "homeassistant.dbmob.nl",
            "WU_MQTT_USERNAME": "ecowitt",
            "WU_MQTT_PASSWORD": "fake-mqtt-password",
            "TEXTFILE_COLLECTOR_DIR": str(tmp_path),
        }
    )


class StationGet:
    """Transport double: answers per station id, records every URL asked."""

    def __init__(self, answers):
        self._answers = answers
        self.urls = []

    def __call__(self, url, timeout_seconds):
        self.urls.append(url)
        station = url.split("stationId=", 1)[1].split("&", 1)[0]
        answer = self._answers[station]
        answer = answer(url) if callable(answer) else answer
        if isinstance(answer, BaseException):
            raise answer
        return answer

    def stations_asked(self):
        return [url.split("stationId=", 1)[1].split("&", 1)[0] for url in self.urls]


class RecordingMqtt:
    def __init__(self, error=None):
        self.messages = []
        self._error = error

    def publish(self, messages):
        self.messages.extend(messages)
        if self._error is not None:
            raise self._error


@pytest.fixture
def log():
    """A real logger writing to a buffer, so formatting is exercised too."""
    stream = io.StringIO()
    logger = logging.getLogger(f"test-wunderground-{uuid.uuid4()}")
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
    logger.addHandler(handler)
    yield logger, stream
    logger.removeHandler(handler)


def run_with(tmp_path, log, answers, stations="KWASNOHO283", mqtt=None):
    logger, stream = log
    cfg = config(tmp_path, stations)
    get = StationGet(answers)
    mqtt = mqtt or RecordingMqtt()
    outcome = run(
        cfg,
        WundergroundApi(cfg.api_key, cfg.timeout_seconds, get=get),
        PUBLISHER,
        mqtt,
        logger=logger,
        now=lambda: NOW,
    )
    return outcome, get, mqtt, stream.getvalue()


def metrics(tmp_path):
    return (tmp_path / METRICS_FILENAME).read_text()


def state_topics(mqtt):
    return {m.topic: json.loads(m.payload) for m in mqtt.messages if m.topic.endswith("/state")}


def http_error(status):
    return lambda url: urllib.error.HTTPError(url, status, f"error for {url}", {}, None)


# ── exit code and one call per station ───────────────────────────────────────


def test_run_every_station_answering_exits_zero_and_publishes_its_temperature(tmp_path, log):
    outcome, _, mqtt, _ = run_with(tmp_path, log, {"KWASNOHO283": fixture_for("KWASNOHO283")})

    assert outcome.exit_code == EXIT_OK
    assert state_topics(mqtt)["wunderground/kwasnoho283/state"]["temperature_f"] == 35.1
    assert "wunderground_run_exit_code 0" in metrics(tmp_path)


def test_run_makes_exactly_one_api_call_per_configured_station(tmp_path, log):
    answers = {"KWASNOHO283": http_error(429), "KWAEVERE123": fixture_for("KWAEVERE123")}

    _, get, _, _ = run_with(tmp_path, log, answers, stations="KWASNOHO283,KWAEVERE123")

    assert get.stations_asked() == ["KWASNOHO283", "KWAEVERE123"]


@pytest.mark.parametrize(
    "failure",
    [
        http_error(401),
        http_error(403),
        http_error(429),
        http_error(503),
        urllib.error.URLError("dns went away"),
        TimeoutError("timed out"),
        HttpResponse(200, b"<html>maintenance</html>"),
        HttpResponse(200, b'{"observations": "not a list"}'),
    ],
    ids=["401", "403", "429", "503", "dns", "timeout", "not json", "malformed"],
)
def test_run_api_failure_for_a_station_exits_two(tmp_path, log, failure):
    outcome, _, mqtt, _ = run_with(tmp_path, log, {"KWASNOHO283": failure})

    assert outcome.exit_code == EXIT_SENSOR_READ_FAILED
    assert "wunderground_run_exit_code 2" in metrics(tmp_path)
    assert "wunderground_sensor_read_ok 0" in metrics(tmp_path)
    assert state_topics(mqtt) == {}


def test_run_station_with_nothing_usable_exits_zero_and_reports_zero(tmp_path, log):
    """WU answered 204: the collector is healthy, the station is not."""
    outcome, _, mqtt, _ = run_with(tmp_path, log, {"KWASNOHO283": HttpResponse(204, b"")})

    assert outcome.exit_code == EXIT_OK
    assert 'wunderground_station_reporting{station="KWASNOHO283"} 0' in metrics(tmp_path)
    assert state_topics(mqtt) == {}


def test_run_one_failed_station_still_publishes_the_others_temperature(tmp_path, log):
    answers = {"KWASNOHO283": http_error(503), "KWAEVERE123": fixture_for("KWAEVERE123")}

    outcome, _, mqtt, _ = run_with(tmp_path, log, answers, stations="KWASNOHO283,KWAEVERE123")

    assert outcome.exit_code == EXIT_SENSOR_READ_FAILED
    assert set(state_topics(mqtt)) == {"wunderground/kwaevere123/state"}


def test_run_failed_run_carries_the_previous_success_forward(tmp_path, log):
    run_with(tmp_path, log, {"KWASNOHO283": fixture_for("KWASNOHO283")})
    run_with(tmp_path, log, {"KWASNOHO283": http_error(401)})

    assert f"wunderground_run_last_success_timestamp_seconds {NOW}" in metrics(tmp_path)


# ── Home Assistant is outside the exit code ──────────────────────────────────


def test_run_broker_failure_is_logged_and_does_not_fail_the_run(tmp_path, log):
    mqtt = RecordingMqtt(error=MqttPublishError("broker refused: Not authorized"))

    outcome, _, _, text = run_with(
        tmp_path, log, {"KWASNOHO283": fixture_for("KWASNOHO283")}, mqtt=mqtt
    )

    assert outcome.exit_code == EXIT_OK
    assert "ERROR Home Assistant publish failed: broker refused: Not authorized" in text


def test_run_discovery_is_published_even_when_the_api_failed(tmp_path, log):
    """The entity must exist to show unavailable on a first run that fails."""
    _, _, mqtt, _ = run_with(tmp_path, log, {"KWASNOHO283": http_error(401)})

    assert [m.topic for m in mqtt.messages] == [
        "homeassistant/sensor/wunderground_kwasnoho283/temperature/config"
    ]


# ── what the log says ────────────────────────────────────────────────────────


def test_run_logs_a_reporting_station_with_its_temperature_and_age(tmp_path, log):
    _, _, _, text = run_with(tmp_path, log, {"KWASNOHO283": fixture_for("KWASNOHO283")})

    assert "INFO KWASNOHO283: 35.1°F observed 2026-12-22T00:35:53+00:00 (2 min ago)" in text


def test_run_logs_a_silent_station_as_a_warning_naming_the_reason(tmp_path, log):
    _, _, _, text = run_with(tmp_path, log, {"KWASNOHO283": HttpResponse(204, b"")})

    assert "WARNING KWASNOHO283: no temperature this run -- " in text
    assert "HTTP 204" in text


def test_run_logs_an_api_failure_as_an_error_naming_the_reason(tmp_path, log):
    _, _, _, text = run_with(tmp_path, log, {"KWASNOHO283": http_error(401)})

    assert "ERROR KWASNOHO283: no temperature this run -- " in text
    assert "rejected the API key (HTTP 401)" in text
    assert "ERROR Run failed with exit code 2" in text


# ── the API key never leaves the URL ─────────────────────────────────────────


EVERY_OUTCOME = {
    "200": lambda url: fixture_for("KWASNOHO283"),
    "204": HttpResponse(204, b""),
    "401": http_error(401),
    "403": http_error(403),
    "429": http_error(429),
    "500": http_error(500),
    "dns": lambda url: urllib.error.URLError(f"cannot resolve {url}"),
    "timeout": lambda url: TimeoutError(f"timed out fetching {url}"),
    "reset": lambda url: ConnectionResetError(54, f"reset reading {url}"),
    "truncated": lambda url: http.client.IncompleteRead(url.encode()),
    "not json": lambda url: HttpResponse(200, f"<html>{url}</html>".encode()),
}


@pytest.mark.parametrize("answer", EVERY_OUTCOME.values(), ids=EVERY_OUTCOME.keys())
def test_run_api_key_never_reaches_a_log_line_a_metric_or_home_assistant(tmp_path, log, answer):
    outcome, get, mqtt, text = run_with(tmp_path, log, {"KWASNOHO283": answer})

    assert FAKE_API_KEY in get.urls[0], "the double never saw the key; test proves nothing"
    assert text, "nothing was logged; test proves nothing"
    assert FAKE_API_KEY not in text, text
    assert FAKE_API_KEY not in metrics(tmp_path)
    assert FAKE_API_KEY not in repr(outcome)
    for message in mqtt.messages:
        assert FAKE_API_KEY not in message.topic + message.payload
