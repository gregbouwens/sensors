"""Environment-driven configuration for the Weather Underground PWS collector.

Every setting is this collector's own, so every one is prefixed WU_: all the
collectors on officepi read one .env, and an unprefixed setting would
silently reconfigure a neighbour. Only the textfile directory and the log
timezone are shared, through sensorcore.

WU_STATION_IDS names the personal weather stations to poll, comma-separated::

    WU_STATION_IDS=KWASNOHO283
    WU_STATION_IDS=KWASNOHO283,KWAEVERE123

Each becomes its own Home Assistant sensor, so Home Assistant can choose
between them. Each costs one API call per run.

Unlike the Ecowitt job, the MQTT block is required: Home Assistant is the only
thing this collector feeds, so without a broker it has no reason to run.
"""

import os
import re
from dataclasses import dataclass, field

from sensorcore import config as core
from sensorcore.mqtt import MqttSettings

ENV_API_KEY = "WU_API_KEY"
ENV_STATION_IDS = "WU_STATION_IDS"
ENV_TIMEOUT_SECONDS = "WU_TIMEOUT_SECONDS"
ENV_MAX_OBSERVATION_AGE_SECONDS = "WU_MAX_OBSERVATION_AGE_SECONDS"
ENV_LOG_PATH = "WU_LOG_PATH"

ENV_MQTT_HOST = "WU_MQTT_HOST"
ENV_MQTT_PORT = "WU_MQTT_PORT"
ENV_MQTT_USERNAME = "WU_MQTT_USERNAME"
ENV_MQTT_PASSWORD = "WU_MQTT_PASSWORD"

REQUIRED_SETTINGS = (
    ENV_API_KEY,
    ENV_STATION_IDS,
    ENV_MQTT_HOST,
    ENV_MQTT_USERNAME,
    ENV_MQTT_PASSWORD,
)

DEFAULT_MQTT_PORT = 1883
# Distinct from the Ecowitt collector's: both may log in as the same Mosquitto
# user, and two clients sharing a client id knock each other off the broker.
MQTT_CLIENT_ID = "wunderground-logger"

# api.weather.com answers in well under a second. The bound is there so a hung
# socket cannot run a 5-minute cron job into the next one.
DEFAULT_TIMEOUT_SECONDS = 10.0

# An observation older than this is not published: Home Assistant would
# otherwise show a temperature from the afternoon as the temperature now. A
# PWS normally uploads every few minutes, so thirty minutes is a station that
# has stopped, not one that is slow.
DEFAULT_MAX_OBSERVATION_AGE_SECONDS = 30 * 60

DEFAULT_LOG_FILENAME = "wunderground_logger.log"

STATION_SEPARATOR = ","
# The id goes into a URL query string and into MQTT topics. WU ids are letters
# and digits; anything else is a typo or an injection.
STATION_ID_PATTERN = re.compile(r"^[A-Z0-9]+$")


def _parse_station_ids(raw):
    """'kwasnoho283, KWAEVERE123' -> ('KWASNOHO283', 'KWAEVERE123')."""
    stations = []
    for item in raw.split(STATION_SEPARATOR):
        station_id = item.strip().upper()
        if not station_id:
            continue
        if not STATION_ID_PATTERN.match(station_id):
            raise core.ConfigError(
                f"{ENV_STATION_IDS}: {item.strip()!r} is not a Weather Underground "
                "station id (letters and digits only, as in KWASNOHO283)"
            )
        if station_id not in stations:
            stations.append(station_id)

    if not stations:
        raise core.ConfigError(
            f"{ENV_STATION_IDS} lists no stations -- a collector polling nothing "
            "would report perfect health forever"
        )
    return tuple(stations)


def _positive_seconds(env, name, default):
    seconds = core.number(env, name, default, float)
    if seconds <= 0:
        raise core.ConfigError(f"{name} must be a positive number of seconds, got {seconds:g}")
    return seconds


@dataclass(frozen=True)
class Config:
    api_key: str = field(repr=False)  # it rides in a URL; never let a traceback show it
    station_ids: tuple
    mqtt: MqttSettings
    textfile_dir: str
    log_path: str
    timezone: str
    timeout_seconds: float
    max_observation_age_seconds: float

    @classmethod
    def from_env(cls, env=None):
        env = os.environ if env is None else env
        values = core.require_all(env, REQUIRED_SETTINGS)
        timeout_seconds = _positive_seconds(env, ENV_TIMEOUT_SECONDS, DEFAULT_TIMEOUT_SECONDS)

        return cls(
            api_key=values[ENV_API_KEY],
            station_ids=_parse_station_ids(values[ENV_STATION_IDS]),
            mqtt=MqttSettings(
                host=values[ENV_MQTT_HOST],
                port=core.number(env, ENV_MQTT_PORT, DEFAULT_MQTT_PORT, int),
                username=values[ENV_MQTT_USERNAME],
                password=values[ENV_MQTT_PASSWORD],
                client_id=MQTT_CLIENT_ID,
                timeout_seconds=timeout_seconds,
            ),
            textfile_dir=core.textfile_dir(env),
            log_path=core.optional(
                env, ENV_LOG_PATH, os.path.join(core.repo_root(), DEFAULT_LOG_FILENAME)
            ),
            timezone=core.timezone(env),
            timeout_seconds=timeout_seconds,
            max_observation_age_seconds=_positive_seconds(
                env, ENV_MAX_OBSERVATION_AGE_SECONDS, DEFAULT_MAX_OBSERVATION_AGE_SECONDS
            ),
        )
