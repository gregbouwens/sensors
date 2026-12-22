"""MQTT publishing, shared by every collector that feeds Home Assistant.

One short-lived connection per run, like the InfluxDB sink. paho-mqtt is
imported only when a real client is built, so importing this module needs
nothing but the stdlib. paho-mqtt is asynchronous, which is where the traps
are:

* `connect()` returning means the TCP socket opened, NOT that the broker
  accepted the login. The verdict arrives later, in on_connect. Publishing
  without waiting for it would report success for messages a refused login
  never delivered.
* Every wait is bounded by the collector's own timeout. This runs from cron
  every five minutes; a broker that accepts the socket and then says nothing
  must not leave the job running into the next one.

Every failure surfaces as MqttPublishError with the cause in its message, so
the caller catches exactly one type and a bug of any other kind still raises.
"""

import threading
from dataclasses import dataclass, field

QOS_AT_LEAST_ONCE = 1
KEEPALIVE_SECONDS = 30


class MqttPublishError(Exception):
    """The broker could not be reached, refused us, or did not acknowledge."""


@dataclass(frozen=True)
class MqttMessage:
    topic: str
    payload: str
    retain: bool


@dataclass(frozen=True)
class MqttSettings:
    host: str
    port: int
    username: str
    password: str = field(repr=False)  # never let a traceback leak it
    client_id: str
    timeout_seconds: float


def paho_client(settings):
    """A real paho-mqtt client, on the v2 callback API (paho-mqtt >= 2.0)."""
    from paho.mqtt import client as paho

    return paho.Client(
        callback_api_version=paho.CallbackAPIVersion.VERSION2,
        client_id=settings.client_id,
    )


class MqttPublisher:
    """Publishes a batch of MqttMessage over one connection, then hangs up."""

    def __init__(self, settings, client_factory=paho_client):
        self._settings = settings
        self._client_factory = client_factory

    def publish(self, messages):
        settings = self._settings
        client = self._client_factory(settings)
        client.username_pw_set(settings.username, settings.password)

        connack = {}
        answered = threading.Event()

        def on_connect(_client, _userdata, _flags, reason_code, _properties):
            connack["reason"] = reason_code
            answered.set()

        client.on_connect = on_connect

        broker = f"{settings.host}:{settings.port}"
        try:
            client.connect(settings.host, settings.port, KEEPALIVE_SECONDS)
        except OSError as error:
            raise MqttPublishError(f"cannot reach MQTT broker {broker}: {error}") from error

        client.loop_start()
        try:
            if not answered.wait(settings.timeout_seconds):
                raise MqttPublishError(
                    f"no answer from MQTT broker {broker} within "
                    f"{settings.timeout_seconds:g}s of connecting"
                )
            reason = connack["reason"]
            if reason.is_failure:
                raise MqttPublishError(f"MQTT broker {broker} refused the login: {reason}")

            pending = [
                (
                    message.topic,
                    client.publish(
                        message.topic,
                        message.payload,
                        qos=QOS_AT_LEAST_ONCE,
                        retain=message.retain,
                    ),
                )
                for message in messages
            ]
            for topic, info in pending:
                try:
                    info.wait_for_publish(settings.timeout_seconds)
                except (RuntimeError, ValueError) as error:
                    raise MqttPublishError(f"could not publish {topic}: {error}") from error
                if not info.is_published():
                    raise MqttPublishError(
                        f"MQTT broker {broker} did not acknowledge {topic} within "
                        f"{settings.timeout_seconds:g}s"
                    )
        finally:
            client.disconnect()
            client.loop_stop()
