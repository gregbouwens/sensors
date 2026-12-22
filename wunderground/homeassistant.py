"""What the Weather Underground collector tells Home Assistant, as MQTT messages.

One Home Assistant temperature sensor per configured station, built by MQTT
discovery: a retained config message, then -- only when the station produced
a usable observation -- one JSON state message per run.

Three choices here are the whole design:

* **The entity id is pinned** with `default_entity_id`
  (`sensor.kwasnoho283_temperature`), because the heat-lamp automation reads
  it by name. HA uses it only when it first registers the entity, keyed on
  `unique_id`, so renaming the device later never moves it.
* **No usable temperature means no state message.** Nothing stands in for a
  missing, untrusted or old reading. `expire_after` turns the sensor
  unavailable after four missed runs, and the automation falls back to met.no.
  There is deliberately no availability topic: one that nobody publishes
  "online" to would hold the sensor unavailable forever.
* **State is not retained**, for the same reason as the Ecowitt feed: after a
  restart Home Assistant must not show an old reading as current.

The messages are built by pure functions; sensorcore.mqtt does the sending.
"""

import json

from sensorcore.mqtt import MqttMessage, MqttPublishError

DISCOVERY_PREFIX = "homeassistant"
COMPONENT = "sensor"
STATE_TOPIC_ROOT = "wunderground"
NODE_ID_PREFIX = "wunderground"
ENTITY_KEY = "temperature"

DEVICE_NAME_PREFIX = "Weather station"
MANUFACTURER = "Weather Underground"
MODEL = "Personal weather station"

UNIT_FAHRENHEIT = "°F"
DEVICE_CLASS_TEMPERATURE = "temperature"
STATE_CLASS_MEASUREMENT = "measurement"

STATE_KEY_TEMPERATURE = "temperature_f"
STATE_KEY_OBSERVED_AT = "observed_at"

# The collector's cron cadence (deploy/crontab.example). The sensor expires
# after four missed runs: long enough to ride out one failed poll, short
# enough that a dead station or a dead job hands the lamp to met.no within
# the half hour.
COLLECTOR_INTERVAL_SECONDS = 300
MISSED_RUNS_BEFORE_EXPIRY = 4
EXPIRE_AFTER_SECONDS = MISSED_RUNS_BEFORE_EXPIRY * COLLECTOR_INTERVAL_SECONDS


def _slug(station_id):
    # Config admits only [A-Z0-9], so lower-casing is all a topic or an
    # entity id needs.
    return station_id.lower()


def _node_id(station_id):
    return f"{NODE_ID_PREFIX}_{_slug(station_id)}"


def _state_topic(station_id):
    return f"{STATE_TOPIC_ROOT}/{_slug(station_id)}/state"


def entity_id(station_id):
    """The entity id Home Assistant gives this station's sensor."""
    return f"{COMPONENT}.{_slug(station_id)}_{ENTITY_KEY}"


def _discovery_config(station_id):
    node_id = _node_id(station_id)
    state_topic = _state_topic(station_id)
    return {
        # null: the entity is the device's main feature, so its friendly name
        # is the device name alone.
        "name": None,
        "default_entity_id": entity_id(station_id),
        "unique_id": f"{node_id}_{ENTITY_KEY}",
        "state_topic": state_topic,
        "value_template": f"{{{{ value_json.{STATE_KEY_TEMPERATURE} }}}}",
        "json_attributes_topic": state_topic,
        "unit_of_measurement": UNIT_FAHRENHEIT,
        "device_class": DEVICE_CLASS_TEMPERATURE,
        "state_class": STATE_CLASS_MEASUREMENT,
        "expire_after": EXPIRE_AFTER_SECONDS,
        "device": {
            "identifiers": [node_id],
            "name": f"{DEVICE_NAME_PREFIX} {station_id}",
            "manufacturer": MANUFACTURER,
            "model": MODEL,
        },
    }


def _state(observation):
    return {
        STATE_KEY_TEMPERATURE: observation.temperature_f,
        STATE_KEY_OBSERVED_AT: observation.observed_at_iso,
    }


def messages_for(snapshot):
    """Every message for one run: all discovery configs first, then state.

    Discovery goes first because Home Assistant drops a state message for an
    entity it has not been told about yet. Re-sending it every run is cheap
    and heals a broker that lost its retained messages.
    """
    discovery = []
    states = []

    for result in snapshot.results:
        station_id = result.station_id
        discovery.append(
            MqttMessage(
                topic=f"{DISCOVERY_PREFIX}/{COMPONENT}/{_node_id(station_id)}/{ENTITY_KEY}/config",
                payload=json.dumps(_discovery_config(station_id), ensure_ascii=False),
                retain=True,
            )
        )
        if result.observation is not None:
            states.append(
                MqttMessage(
                    topic=_state_topic(station_id),
                    payload=json.dumps(_state(result.observation)),
                    retain=False,
                )
            )

    return discovery + states


def publish(snapshot, *, publisher, logger):
    """Send one run to Home Assistant. Returns True if it was delivered.

    Never fails the run: a broker failure is logged as an ERROR naming the
    cause, and the sensors expire to unavailable on their own. Only the
    publisher's own error type is caught, so a bug still raises.
    """
    try:
        publisher.publish(messages_for(snapshot))
    except MqttPublishError as error:
        logger.error("Home Assistant publish failed: %s", error)
        return False

    logger.info(
        "Published %d of %d stations' temperatures to Home Assistant",
        len(snapshot.reporting),
        len(snapshot.results),
    )
    return True
