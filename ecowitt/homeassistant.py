"""What the Ecowitt collector tells Home Assistant, as MQTT messages.

Home Assistant builds its entities from MQTT discovery: a retained config
message per sensor, under `homeassistant/sensor/<node>/<key>/config`. Each
probe becomes a device named after its plant ("Big Plant"), carrying five
sensors. Each run then publishes, per expected channel, an availability
message and -- if the probe answered -- one JSON state message.

Three choices here are the whole design:

* **Entities are keyed on the CHANNEL, never the plant name.** `plant` is
  display text from .env; keying on it would make a rename into a new entity
  and orphan the old one's history. The name only labels the device.
* **A silent probe is published OFFLINE.** The gateway drops a dead probe from
  its payload instead of reporting an error, so "publish what was reported"
  would leave Home Assistant showing the last reading forever. This is the
  display-side twin of `ecowitt_channel_reporting`.
* **Every entity has `expire_after`, and state is not retained.** If the cron
  job itself stops, nothing would ever publish OFFLINE; the entities go
  unavailable on their own instead of showing last week's moisture as current.

The messages are built by pure functions; ecowitt.mqtt does the sending.
"""

import json
import re
from dataclasses import dataclass

from ecowitt.mqtt import MqttPublishError

DISCOVERY_PREFIX = "homeassistant"
STATE_TOPIC_ROOT = "ecowitt"
COMPONENT = "sensor"

AVAILABLE = "online"
UNAVAILABLE = "offline"

MANUFACTURER = "Ecowitt"

# The collector's cron cadence (deploy/crontab.example). Entities expire after
# four missed runs: long enough to ride out one slow or failed poll, short
# enough that a dead job shows within the half hour.
COLLECTOR_INTERVAL_SECONDS = 300
EXPIRE_AFTER_SECONDS = 4 * COLLECTOR_INTERVAL_SECONDS

STATE_CLASS_MEASUREMENT = "measurement"
ENTITY_CATEGORY_DIAGNOSTIC = "diagnostic"

# Home Assistant ignores a discovery topic whose node id has anything else.
_UNSAFE_NODE_CHARACTERS = re.compile(r"[^a-zA-Z0-9_-]")


@dataclass(frozen=True)
class MqttMessage:
    topic: str
    payload: str
    retain: bool


@dataclass(frozen=True)
class SensorEntity:
    """One Home Assistant sensor per probe. `key` names its value in the state JSON."""

    key: str
    name: str
    unit: str | None
    device_class: str | None = None
    diagnostic: bool = False


SENSORS = (
    SensorEntity("moisture", "Soil moisture", "%", device_class="moisture"),
    SensorEntity("temperature_f", "Soil temperature", "°F", device_class="temperature"),
    SensorEntity("ec", "Soil conductivity", "µS/cm"),
    SensorEntity("battery_level", "Battery level", None, diagnostic=True),
    SensorEntity("battery_volts", "Battery voltage", "V", device_class="voltage", diagnostic=True),
)


def _node_id(device_name, channel):
    return _UNSAFE_NODE_CHARACTERS.sub("_", f"ecowitt_{device_name}_ch{channel}")


def _channel_topic(device_name, channel, leaf):
    return f"{STATE_TOPIC_ROOT}/{device_name}/ch{channel}/{leaf}"


def _discovery_config(sensor, *, channel, plant, device_name):
    node_id = _node_id(device_name, channel)
    config = {
        "name": sensor.name,
        "unique_id": f"{node_id}_{sensor.key}",
        "state_topic": _channel_topic(device_name, channel, "state"),
        "value_template": f"{{{{ value_json.{sensor.key} }}}}",
        "availability_topic": _channel_topic(device_name, channel, "availability"),
        "expire_after": EXPIRE_AFTER_SECONDS,
        "state_class": STATE_CLASS_MEASUREMENT,
        "device": {
            "identifiers": [node_id],
            "name": plant,
            "manufacturer": MANUFACTURER,
            "model": f"Soil probe, channel {channel}",
        },
    }
    if sensor.unit is not None:
        config["unit_of_measurement"] = sensor.unit
    if sensor.device_class is not None:
        config["device_class"] = sensor.device_class
    if sensor.diagnostic:
        config["entity_category"] = ENTITY_CATEGORY_DIAGNOSTIC
    return config


def _state(reading):
    return {
        "moisture": int(reading.moisture_percent),
        "temperature_f": round(reading.temperature_f, 1),
        "ec": round(float(reading.ec_microsiemens_per_cm), 1),
        "battery_level": int(reading.battery_level),
        "battery_volts": round(float(reading.battery_volts), 2),
    }


def messages_for(snapshot, *, device_name):
    """Every message for one poll: all discovery configs first, then state.

    Discovery goes first because Home Assistant drops a state message for an
    entity it has not been told about yet. Re-sending it every run is cheap
    and makes a plant rename, or a broker that lost its retained messages,
    heal on the next poll.
    """
    discovery = []
    status = []

    for channel in snapshot.expected_channels:
        plant = snapshot.plant_for(channel)
        node_id = _node_id(device_name, channel)
        for sensor in SENSORS:
            discovery.append(
                MqttMessage(
                    topic=f"{DISCOVERY_PREFIX}/{COMPONENT}/{node_id}/{sensor.key}/config",
                    payload=json.dumps(
                        _discovery_config(
                            sensor, channel=channel, plant=plant, device_name=device_name
                        ),
                        ensure_ascii=False,
                    ),
                    retain=True,
                )
            )

        reading = snapshot.reading_for(channel)
        status.append(
            MqttMessage(
                topic=_channel_topic(device_name, channel, "availability"),
                payload=AVAILABLE if reading is not None else UNAVAILABLE,
                retain=True,
            )
        )
        if reading is not None:
            status.append(
                MqttMessage(
                    topic=_channel_topic(device_name, channel, "state"),
                    payload=json.dumps(_state(reading)),
                    retain=False,
                )
            )

    return discovery + status


def publish(snapshot, *, device_name, publisher, logger):
    """Send one poll to Home Assistant. Returns True if it was delivered.

    Never fails the run: InfluxDB is the system of record and has already been
    written by the time this is called, and Home Assistant is a display. A
    broker failure is logged as an ERROR naming the cause, and the entities
    expire to 'unavailable' on their own. Only the publisher's own error type
    is caught, so a bug still raises.
    """
    if snapshot is None:
        return False

    try:
        publisher.publish(messages_for(snapshot, device_name=device_name))
    except MqttPublishError as error:
        logger.error(
            "Home Assistant publish failed (readings are safe in InfluxDB): %s", error
        )
        return False

    logger.info(
        "Published %d of %d expected probes to Home Assistant",
        len(snapshot.channels),
        len(snapshot.expected_channels),
    )
    return True
