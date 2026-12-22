"""Tests for wunderground_logger.py, the cron entrypoint.

The entrypoint is wiring, but wiring that only ever runs on officepi is where a
typo hides until production. These run main() itself with the network and the
broker replaced, and pin the two outcomes cron and observethis see: the exit
code, and the metrics file.
"""

import json
import logging
import os
import pathlib

import pytest

import wunderground_logger
from sensorcore.exit_codes import EXIT_CONFIG_ERROR, EXIT_OK
from wunderground.api import HttpResponse, WundergroundApi
from wunderground.metrics import METRICS_FILENAME

FIXTURE = pathlib.Path(__file__).parent / "fixtures" / "wu_current_kwasnoho283.json"
FAKE_API_KEY = "fakeWuKey0123456789abcdef0123456"


@pytest.fixture
def isolated(monkeypatch, tmp_path):
    """No stray .env, no real network, no real broker, root logging restored."""
    for name in list(os.environ):
        if name.startswith("WU_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("TEXTFILE_COLLECTOR_DIR", str(tmp_path))
    monkeypatch.setattr(wunderground_logger, "load_dotenv", lambda: None)

    root = logging.getLogger()
    saved = (list(root.handlers), root.level)
    yield tmp_path
    for handler in root.handlers:
        if handler not in saved[0]:
            handler.close()
    root.handlers[:] = saved[0]
    root.setLevel(saved[1])


def test_logger_missing_settings_exits_one_and_publishes_a_config_error(isolated):
    status = wunderground_logger.main()

    assert status == EXIT_CONFIG_ERROR
    assert "wunderground_run_exit_code 1" in (isolated / METRICS_FILENAME).read_text()


def test_logger_complete_run_exits_zero_and_publishes_to_home_assistant(isolated, monkeypatch):
    log_path = isolated / "wunderground_logger.log"
    for name, value in {
        "WU_API_KEY": FAKE_API_KEY,
        "WU_STATION_IDS": "KWASNOHO283",
        "WU_MQTT_HOST": "homeassistant.dbmob.nl",
        "WU_MQTT_USERNAME": "ecowitt",
        "WU_MQTT_PASSWORD": "fake-mqtt-password",
        "WU_LOG_PATH": str(log_path),
        # The fixture observation is from 2026-12-22; let the test pass on any
        # later day without depending on the wall clock.
        "WU_MAX_OBSERVATION_AGE_SECONDS": str(10 * 365 * 24 * 3600),
    }.items():
        monkeypatch.setenv(name, value)

    published = []

    class RecordingMqtt:
        def __init__(self, settings):
            self.settings = settings

        def publish(self, messages):
            published.extend(messages)

    def fixture_get(url, timeout_seconds):
        return HttpResponse(200, FIXTURE.read_bytes())

    monkeypatch.setattr(wunderground_logger, "MqttPublisher", RecordingMqtt)
    monkeypatch.setattr(
        wunderground_logger,
        "WundergroundApi",
        lambda api_key, timeout_seconds: WundergroundApi(api_key, timeout_seconds, get=fixture_get),
    )

    status = wunderground_logger.main()

    assert status == EXIT_OK
    assert "wunderground_run_exit_code 0" in (isolated / METRICS_FILENAME).read_text()
    states = [json.loads(m.payload) for m in published if m.topic.endswith("/state")]
    assert states == [{"temperature_f": 35.1, "observed_at": "2026-12-22T00:35:53+00:00"}]
    log_text = log_path.read_text()
    assert "KWASNOHO283: 35.1°F" in log_text
    assert FAKE_API_KEY not in log_text
