"""Tests for the Weather Underground collector's configuration.

The collector exists to feed Home Assistant, so unlike the Ecowitt job its
MQTT block is required, not optional: without a broker it would poll the API
every five minutes and tell no one. Every missing setting is reported at once,
and the API key never reaches a repr, because a traceback in cron.log is a
log line like any other.
"""

import pytest

from sensorcore.config import ConfigError
from wunderground.config import (
    DEFAULT_MAX_OBSERVATION_AGE_SECONDS,
    DEFAULT_MQTT_PORT,
    DEFAULT_TIMEOUT_SECONDS,
    Config,
)

FAKE_API_KEY = "fake-wu-api-key-0123456789"

BASE_ENV = {
    "WU_API_KEY": FAKE_API_KEY,
    "WU_STATION_IDS": "KWASNOHO283",
    "WU_MQTT_HOST": "homeassistant.dbmob.nl",
    "WU_MQTT_USERNAME": "ecowitt",
    "WU_MQTT_PASSWORD": "fake-mqtt-password",
}


def env(**overrides):
    merged = {**BASE_ENV, **overrides}
    return {key: value for key, value in merged.items() if value is not None}


def test_config_complete_environment_builds_a_usable_config():
    config = Config.from_env(env())

    assert config.station_ids == ("KWASNOHO283",)
    assert config.api_key == FAKE_API_KEY
    assert config.mqtt.host == "homeassistant.dbmob.nl"
    assert config.mqtt.port == DEFAULT_MQTT_PORT
    assert config.mqtt.username == "ecowitt"
    assert config.timeout_seconds == DEFAULT_TIMEOUT_SECONDS
    assert config.max_observation_age_seconds == DEFAULT_MAX_OBSERVATION_AGE_SECONDS


def test_config_freshness_limit_defaults_to_thirty_minutes():
    assert DEFAULT_MAX_OBSERVATION_AGE_SECONDS == 30 * 60


def test_config_every_missing_setting_is_reported_at_once():
    """One fix, not one cron cycle per mistake."""
    with pytest.raises(ConfigError) as raised:
        Config.from_env(
            env(WU_API_KEY=None, WU_STATION_IDS=None, WU_MQTT_HOST=None, WU_MQTT_PASSWORD=None)
        )

    message = str(raised.value)
    for name in ("WU_API_KEY", "WU_STATION_IDS", "WU_MQTT_HOST", "WU_MQTT_PASSWORD"):
        assert name in message, f"{name} missing from: {message}"


def test_config_several_stations_each_become_one_entry_in_order():
    config = Config.from_env(env(WU_STATION_IDS="KWASNOHO283,KWAEVERE123"))

    assert config.station_ids == ("KWASNOHO283", "KWAEVERE123")


def test_config_station_ids_are_trimmed_uppercased_and_deduplicated():
    """WU station ids are upper case; one typed in lower case is the same
    station, and must not become a second entity polling the API twice."""
    config = Config.from_env(env(WU_STATION_IDS=" kwasnoho283 , KWASNOHO283,"))

    assert config.station_ids == ("KWASNOHO283",)


def test_config_empty_station_list_is_rejected():
    """A collector polling nothing would report perfect health forever."""
    with pytest.raises(ConfigError, match="WU_STATION_IDS"):
        Config.from_env(env(WU_STATION_IDS=" , "))


@pytest.mark.parametrize("bad", ["KWA SNOHO", "KWASNOHO283&apiKey=x", "../KW", "KWAS/NOHO"])
def test_config_station_id_outside_letters_and_digits_is_rejected(bad):
    """The id goes into a URL query string and into MQTT topics; anything
    but letters and digits is either a typo or an injection."""
    with pytest.raises(ConfigError, match="WU_STATION_IDS"):
        Config.from_env(env(WU_STATION_IDS=bad))


@pytest.mark.parametrize("name", ["WU_TIMEOUT_SECONDS", "WU_MAX_OBSERVATION_AGE_SECONDS"])
@pytest.mark.parametrize("value", ["0", "-5"])
def test_config_non_positive_duration_is_rejected(name, value):
    """A zero freshness limit would reject every observation; a zero timeout
    every request. Both would look like a dead station, not a typo."""
    with pytest.raises(ConfigError, match=name):
        Config.from_env(env(**{name: value}))


def test_config_durations_can_be_overridden():
    config = Config.from_env(
        env(WU_TIMEOUT_SECONDS="4", WU_MAX_OBSERVATION_AGE_SECONDS="900", WU_MQTT_PORT="8883")
    )

    assert config.timeout_seconds == 4.0
    assert config.max_observation_age_seconds == 900.0
    assert config.mqtt.port == 8883


def test_config_mqtt_timeout_is_the_collectors_own_bounded_timeout():
    config = Config.from_env(env(WU_TIMEOUT_SECONDS="7"))

    assert config.mqtt.timeout_seconds == 7.0


def test_config_mqtt_client_id_differs_from_the_ecowitt_collectors():
    """Both collectors may log in as the same Mosquitto user. Two clients
    with one client id knock each other off the broker."""
    config = Config.from_env(env())

    assert config.mqtt.client_id == "wunderground-logger"


def test_config_repr_never_holds_the_api_key_or_the_mqtt_password():
    config = Config.from_env(env())

    assert FAKE_API_KEY not in repr(config)
    assert "fake-mqtt-password" not in repr(config)


def test_config_does_not_need_any_influxdb_setting():
    """This collector writes no InfluxDB; it must start without those settings."""
    config = Config.from_env(env())

    assert not any("influx" in name for name in vars(config))
