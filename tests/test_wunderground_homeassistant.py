"""Tests for what the Weather Underground collector tells Home Assistant.

Home Assistant's heat-lamp automation reads `sensor.kwasnoho283_temperature`
and falls back to met.no when that entity has no number. So two things here
are contracts, not choices:

* the entity id, pinned through discovery, so renaming the device or HA's
  slug rules can never move it out from under the automation;
* "no usable temperature" means NO state message. Nothing stands in for a
  missing reading; expire_after turns the sensor unavailable on its own.
"""

import json

import pytest

from sensorcore.mqtt import MqttPublishError
from wunderground import homeassistant as ha
from wunderground.readings import Observation, StationResult, StationsSnapshot

OBSERVED_AT = 1797899753  # 2026-12-22T00:35:53Z
STATION = "KWASNOHO283"
DISCOVERY_TOPIC = "homeassistant/sensor/wunderground_kwasnoho283/temperature/config"
STATE_TOPIC = "wunderground/kwasnoho283/state"


def reporting(station=STATION, temperature_f=35.1):
    return StationResult(station, observation=Observation(station, temperature_f, OBSERVED_AT))


def silent(station=STATION, problem="no recent data", api_failed=False):
    return StationResult(station, problem=problem, api_failed=api_failed)


def snapshot(*results):
    return StationsSnapshot(tuple(results or (reporting(),)), read_at=OBSERVED_AT + 60)


def by_topic(messages):
    return {message.topic: message for message in messages}


def discovery(messages, topic=DISCOVERY_TOPIC):
    return json.loads(by_topic(messages)[topic].payload)


# ── discovery: the entity Home Assistant creates ─────────────────────────────


def test_discovery_kwasnoho283_pins_entity_id_sensor_kwasnoho283_temperature():
    config = discovery(ha.messages_for(snapshot()))

    assert config["default_entity_id"] == "sensor.kwasnoho283_temperature"


def test_discovery_entity_is_named_after_its_device_weather_station_kwasnoho283():
    """name: null makes the entity the device's main feature, so the friendly
    name is the device name alone, not 'Weather station KWASNOHO283 Temperature'."""
    message = by_topic(ha.messages_for(snapshot()))[DISCOVERY_TOPIC]
    config = json.loads(message.payload)

    assert "name" in config and config["name"] is None
    assert config["device"]["name"] == "Weather station KWASNOHO283"


def test_discovery_is_a_fahrenheit_temperature_measurement():
    config = discovery(ha.messages_for(snapshot()))

    assert config["unit_of_measurement"] == "°F"
    assert config["device_class"] == "temperature"
    assert config["state_class"] == "measurement"
    assert config["state_topic"] == STATE_TOPIC
    assert config["value_template"] == "{{ value_json.temperature_f }}"


def test_discovery_puts_the_observation_time_in_attributes():
    config = discovery(ha.messages_for(snapshot()))

    assert config["json_attributes_topic"] == STATE_TOPIC


def test_discovery_expires_the_sensor_after_four_missed_runs():
    """Long enough to ride out one failed poll, short enough that a dead
    station or a dead job hands the lamp to met.no within the half hour."""
    config = discovery(ha.messages_for(snapshot()))

    assert ha.EXPIRE_AFTER_SECONDS == 4 * ha.COLLECTOR_INTERVAL_SECONDS == 20 * 60
    assert config["expire_after"] == ha.EXPIRE_AFTER_SECONDS


def test_discovery_has_no_availability_topic_so_expiry_alone_decides():
    """An availability topic nobody publishes 'online' to would hold the
    sensor unavailable forever."""
    config = discovery(ha.messages_for(snapshot()))

    assert "availability_topic" not in config
    assert "availability" not in config


def test_discovery_is_retained_so_home_assistant_rediscovers_after_a_restart():
    message = by_topic(ha.messages_for(snapshot()))[DISCOVERY_TOPIC]

    assert message.retain is True


def test_discovery_each_station_gets_its_own_entity_device_and_unique_id():
    messages = ha.messages_for(snapshot(reporting(), reporting("KWAEVERE123", 33.0)))
    first = discovery(messages)
    second = discovery(messages, "homeassistant/sensor/wunderground_kwaevere123/temperature/config")

    assert second["default_entity_id"] == "sensor.kwaevere123_temperature"
    assert second["device"]["name"] == "Weather station KWAEVERE123"
    assert first["unique_id"] != second["unique_id"]
    assert first["device"]["identifiers"] != second["device"]["identifiers"]


def test_discovery_is_sent_even_for_a_silent_station_so_it_shows_unavailable():
    messages = ha.messages_for(snapshot(silent()))

    assert DISCOVERY_TOPIC in by_topic(messages)


# ── state: what each run says ────────────────────────────────────────────────


def test_state_carries_the_temperature_and_the_observation_time():
    state = json.loads(by_topic(ha.messages_for(snapshot()))[STATE_TOPIC].payload)

    assert state == {"temperature_f": 35.1, "observed_at": "2026-12-22T00:35:53+00:00"}


def test_state_is_not_retained_so_a_restart_never_shows_an_old_reading_as_current():
    message = by_topic(ha.messages_for(snapshot()))[STATE_TOPIC]

    assert message.retain is False


@pytest.mark.parametrize(
    "result",
    [
        silent(problem="Weather Underground has no recent data for this station (HTTP 204)"),
        silent(problem="the observation has no temperature"),
        silent(problem="the observation did not pass quality control (qcStatus -1)"),
        silent(problem="the observation is too old: 45 min old"),
        silent(problem="Weather Underground rejected the API key (HTTP 401)", api_failed=True),
        silent(problem="Weather Underground is rate-limiting (HTTP 429)", api_failed=True),
    ],
    ids=["204", "null temp", "qc", "stale", "401", "429"],
)
def test_state_station_without_a_usable_temperature_publishes_no_state(result):
    messages = ha.messages_for(snapshot(result))

    assert STATE_TOPIC not in by_topic(messages)
    assert [m.topic for m in messages if not m.topic.startswith(f"{ha.DISCOVERY_PREFIX}/")] == []


def test_state_one_silent_station_does_not_silence_another():
    messages = ha.messages_for(snapshot(silent(), reporting("KWAEVERE123", 33.0)))

    topics = by_topic(messages)
    assert STATE_TOPIC not in topics
    assert json.loads(topics["wunderground/kwaevere123/state"].payload)["temperature_f"] == 33.0


def test_discovery_is_published_before_state_so_a_first_run_is_not_lost():
    topics = [m.topic for m in ha.messages_for(snapshot(reporting(), reporting("KWAEVERE123")))]
    last_config = max(i for i, t in enumerate(topics) if t.startswith("homeassistant/"))
    first_state = min(i for i, t in enumerate(topics) if t.endswith("/state"))

    assert last_config < first_state


# ── publish: Home Assistant being down never fails the run ───────────────────


class RecordingPublisher:
    def __init__(self, error=None):
        self.calls = []
        self._error = error

    def publish(self, messages):
        self.calls.append(list(messages))
        if self._error is not None:
            raise self._error


class RecordingLogger:
    def __init__(self):
        self.errors = []
        self.infos = []

    def error(self, message, *args):
        self.errors.append(message % args)

    def info(self, message, *args):
        self.infos.append(message % args)


def test_publish_sends_every_message_for_the_snapshot():
    publisher = RecordingPublisher()
    taken = snapshot()

    sent = ha.publish(taken, publisher=publisher, logger=RecordingLogger())

    assert sent is True
    assert publisher.calls == [ha.messages_for(taken)]


def test_publish_broker_failure_is_logged_as_an_error_naming_the_cause_and_not_raised():
    logger = RecordingLogger()
    publisher = RecordingPublisher(error=MqttPublishError("broker refused: Not authorized"))

    sent = ha.publish(snapshot(), publisher=publisher, logger=logger)

    assert sent is False
    assert len(logger.errors) == 1
    assert "Not authorized" in logger.errors[0]
    assert "Home Assistant" in logger.errors[0]


def test_publish_unexpected_error_is_not_swallowed():
    """Only the publisher's own failure type is caught. A bug is a bug."""
    publisher = RecordingPublisher(error=KeyError("temperature_f"))

    with pytest.raises(KeyError):
        ha.publish(snapshot(), publisher=publisher, logger=RecordingLogger())
