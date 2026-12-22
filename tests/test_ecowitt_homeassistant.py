"""Tests for what the Ecowitt collector tells Home Assistant over MQTT.

Home Assistant learns about the probes through MQTT discovery: one retained
config message per sensor entity, then a state message per probe per run. The
behaviour that matters most mirrors `ecowitt_channel_reporting`: a probe whose
battery dies VANISHES from the gateway's payload, so a display fed only by
"whatever was reported" would keep showing the last moisture value forever.
Every expected channel therefore gets an explicit availability message, and a
silent one is published as offline.
"""

import json
import pathlib

import pytest

from ecowitt import homeassistant as ha
from sensorcore.mqtt import MqttPublishError
from ecowitt.readings import parse_livedata

FIXTURE = pathlib.Path(__file__).parent / "fixtures" / "livedata_two_soil_channels.json"

DEVICE = "ecowitt-gw1200b"
NAMES = {1: "Big Plant", 2: "Little Plant"}


def payload():
    return json.loads(FIXTURE.read_text())


def snapshot(raw=None, expected=(1, 2), names=NAMES):
    raw = raw if raw is not None else payload()
    return parse_livedata(raw, expected_channels=expected, channel_names=names)


def by_topic(messages):
    return {message.topic: message for message in messages}


def discovery_configs(messages):
    return {
        message.topic: json.loads(message.payload)
        for message in messages
        if message.topic.startswith(f"{ha.DISCOVERY_PREFIX}/")
    }


# ── discovery: the entities Home Assistant creates ───────────────────────────


def test_every_expected_channel_gets_one_discovery_config_per_sensor():
    configs = discovery_configs(ha.messages_for(snapshot(), device_name=DEVICE))

    assert len(configs) == 2 * len(ha.SENSORS), sorted(configs)
    for channel in (1, 2):
        for sensor in ha.SENSORS:
            topic = f"homeassistant/sensor/ecowitt_{DEVICE}_ch{channel}/{sensor.key}/config"
            assert topic in configs, f"no discovery config at {topic}"


def test_discovery_configs_are_retained_so_home_assistant_rediscovers_after_a_restart():
    messages = ha.messages_for(snapshot(), device_name=DEVICE)

    unretained = [
        m.topic for m in messages if m.topic.startswith("homeassistant/") and not m.retain
    ]
    assert unretained == []


def test_soil_moisture_is_a_percent_moisture_sensor_on_a_device_named_after_the_plant():
    configs = discovery_configs(ha.messages_for(snapshot(), device_name=DEVICE))
    moisture = configs[f"homeassistant/sensor/ecowitt_{DEVICE}_ch1/moisture/config"]

    assert moisture["name"] == "Soil moisture"
    assert moisture["device_class"] == "moisture"
    assert moisture["unit_of_measurement"] == "%"
    assert moisture["state_class"] == "measurement"
    assert moisture["state_topic"] == f"ecowitt/{DEVICE}/ch1/state"
    assert moisture["value_template"] == "{{ value_json.moisture }}"
    assert moisture["device"]["name"] == "Big Plant"
    assert moisture["device"]["manufacturer"] == "Ecowitt"


def test_unique_ids_are_keyed_on_the_channel_so_renaming_a_plant_keeps_its_history():
    """`plant` is display text from .env. Keying an entity on it would turn a
    rename into a brand-new entity, orphaning the old one and its history."""
    before = discovery_configs(ha.messages_for(snapshot(), device_name=DEVICE))
    renamed = discovery_configs(
        ha.messages_for(snapshot(names={1: "Big Guy", 2: "Little Plant"}), device_name=DEVICE)
    )

    assert {c["unique_id"] for c in before.values()} == {
        c["unique_id"] for c in renamed.values()
    }
    renamed_device = renamed[f"homeassistant/sensor/ecowitt_{DEVICE}_ch1/moisture/config"]
    assert renamed_device["device"]["name"] == "Big Guy"


def test_unique_ids_are_unique_across_every_entity():
    configs = discovery_configs(ha.messages_for(snapshot(), device_name=DEVICE))
    unique_ids = [config["unique_id"] for config in configs.values()]

    assert len(unique_ids) == len(set(unique_ids)), sorted(unique_ids)


def test_every_entity_expires_when_the_collector_stops_publishing():
    """If the cron job dies, Home Assistant must show 'unavailable', not a
    plausible moisture reading from last week."""
    configs = discovery_configs(ha.messages_for(snapshot(), device_name=DEVICE))

    expiries = {topic: config.get("expire_after") for topic, config in configs.items()}
    assert set(expiries.values()) == {ha.EXPIRE_AFTER_SECONDS}, expiries
    assert ha.EXPIRE_AFTER_SECONDS > ha.COLLECTOR_INTERVAL_SECONDS * 2


def test_every_entity_listens_to_its_own_channels_availability_topic():
    configs = discovery_configs(ha.messages_for(snapshot(), device_name=DEVICE))
    ch2 = configs[f"homeassistant/sensor/ecowitt_{DEVICE}_ch2/battery_level/config"]

    assert ch2["availability_topic"] == f"ecowitt/{DEVICE}/ch2/availability"


def test_battery_sensors_are_diagnostic_and_readings_are_not():
    configs = discovery_configs(ha.messages_for(snapshot(), device_name=DEVICE))

    def category(key):
        return configs[f"homeassistant/sensor/ecowitt_{DEVICE}_ch1/{key}/config"].get(
            "entity_category"
        )

    assert category("battery_level") == "diagnostic"
    assert category("battery_volts") == "diagnostic"
    assert category("moisture") is None


def test_a_device_name_with_unsafe_characters_still_yields_a_valid_discovery_topic():
    """Home Assistant silently ignores a discovery topic whose node id has
    anything outside [a-zA-Z0-9_-]; the entities would just never appear."""
    configs = discovery_configs(
        ha.messages_for(snapshot(), device_name="Living room/GW 1200")
    )

    for topic in configs:
        node_id = topic.split("/")[2]
        assert all(c.isalnum() or c in "_-" for c in node_id), topic


# ── state and availability: what each run says ───────────────────────────────


def test_a_reporting_probe_is_published_online_and_retained():
    messages = by_topic(ha.messages_for(snapshot(), device_name=DEVICE))
    availability = messages[f"ecowitt/{DEVICE}/ch1/availability"]

    assert availability.payload == ha.AVAILABLE
    assert availability.retain is True


def test_a_reporting_probe_publishes_its_readings_as_one_json_state():
    messages = by_topic(ha.messages_for(snapshot(), device_name=DEVICE))
    state = json.loads(messages[f"ecowitt/{DEVICE}/ch1/state"].payload)

    assert state == {
        "moisture": 11,
        "temperature_f": 69.6,
        "ec": 0.0,
        "battery_level": 5,
        "battery_volts": 1.56,
    }


def test_state_is_not_retained_so_a_restart_never_shows_an_old_reading_as_current():
    messages = by_topic(ha.messages_for(snapshot(), device_name=DEVICE))

    assert messages[f"ecowitt/{DEVICE}/ch1/state"].retain is False


def test_every_sensor_reads_a_key_that_the_state_message_carries():
    messages = ha.messages_for(snapshot(), device_name=DEVICE)
    state = json.loads(by_topic(messages)[f"ecowitt/{DEVICE}/ch1/state"].payload)

    for sensor in ha.SENSORS:
        assert sensor.key in state, f"{sensor.key} has an entity but no value"


def test_a_celsius_gateway_still_publishes_fahrenheit():
    """The unit is a gateway-wide display setting. 21 C is 69.8 F; assuming
    the number is already Fahrenheit would publish 21."""
    raw = payload()
    raw["ch_ec"][0] = {**raw["ch_ec"][0], "temp": "21.0", "unit": "C"}
    messages = by_topic(ha.messages_for(snapshot(raw), device_name=DEVICE))

    state = json.loads(messages[f"ecowitt/{DEVICE}/ch1/state"].payload)
    assert state["temperature_f"] == pytest.approx(69.8)


def test_a_silent_probe_is_published_offline_with_no_state():
    """The battery-died case: channel 2 is expected but absent from ch_ec."""
    raw = payload()
    raw["ch_ec"] = [entry for entry in raw["ch_ec"] if entry["channel"] == "1"]
    messages = by_topic(ha.messages_for(snapshot(raw), device_name=DEVICE))

    assert messages[f"ecowitt/{DEVICE}/ch2/availability"].payload == ha.UNAVAILABLE
    assert messages[f"ecowitt/{DEVICE}/ch2/availability"].retain is True
    assert f"ecowitt/{DEVICE}/ch2/state" not in messages


def test_a_silent_probe_keeps_its_entities_so_home_assistant_can_show_it_unavailable():
    raw = payload()
    raw["ch_ec"] = []
    configs = discovery_configs(ha.messages_for(snapshot(raw), device_name=DEVICE))

    assert f"homeassistant/sensor/ecowitt_{DEVICE}_ch2/moisture/config" in configs


def test_discovery_is_published_before_state_so_a_first_run_is_not_lost():
    """A state message that arrives before its entity exists is dropped."""
    topics = [m.topic for m in ha.messages_for(snapshot(), device_name=DEVICE)]
    last_config = max(i for i, t in enumerate(topics) if t.startswith("homeassistant/"))
    first_state = min(i for i, t in enumerate(topics) if t.endswith("/state"))

    assert last_config < first_state


# ── publish: the run never fails because Home Assistant is unreachable ───────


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

    sent = ha.publish(taken, device_name=DEVICE, publisher=publisher, logger=RecordingLogger())

    assert sent is True
    assert publisher.calls == [ha.messages_for(taken, device_name=DEVICE)]


def test_publish_does_nothing_when_there_was_no_reading():
    """A failed gateway read has nothing to say; expire_after turns the
    entities unavailable on its own."""
    publisher = RecordingPublisher()

    sent = ha.publish(None, device_name=DEVICE, publisher=publisher, logger=RecordingLogger())

    assert sent is False
    assert publisher.calls == []


def test_a_broker_failure_is_logged_as_an_error_naming_the_cause_and_not_raised():
    """InfluxDB is the system of record and has already been written; Home
    Assistant is a display. Its failure must be loud in the log but must not
    turn a good run into a failed one."""
    logger = RecordingLogger()
    publisher = RecordingPublisher(error=MqttPublishError("broker refused: Not authorized"))

    sent = ha.publish(snapshot(), device_name=DEVICE, publisher=publisher, logger=logger)

    assert sent is False
    assert len(logger.errors) == 1
    assert "Not authorized" in logger.errors[0]
    assert "Home Assistant" in logger.errors[0]


def test_an_unexpected_error_is_not_swallowed():
    """Only the publisher's own failure type is caught. A bug is a bug."""
    publisher = RecordingPublisher(error=KeyError("moisture"))

    with pytest.raises(KeyError):
        ha.publish(snapshot(), device_name=DEVICE, publisher=publisher, logger=RecordingLogger())
