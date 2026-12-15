"""Tests for the MQTT publisher that feeds Home Assistant.

The adapter's job is narrow: connect, wait for the broker to ACCEPT the
connection, publish every message at QoS 1, wait for each acknowledgement, and
always hang up. Every way that can go wrong must surface as one exception type,
MqttPublishError, with a message naming the cause -- and must never hang a cron
job that runs every five minutes.

paho-mqtt connects asynchronously: `connect()` returning does NOT mean the
broker accepted the login. A refused password arrives later, in the
on_connect callback. A publisher that skipped that wait would report success
for messages the broker never accepted.
"""

import pytest

from ecowitt.mqtt import MqttPublisher, MqttPublishError, MqttSettings, paho_client
from ecowitt.homeassistant import MqttMessage

SETTINGS = MqttSettings(
    host="homeassistant.dbmob.nl",
    port=1883,
    username="ecowitt",
    password="secret",
    client_id="ecowitt-logger",
    timeout_seconds=0.05,
)

MESSAGES = [
    MqttMessage("homeassistant/sensor/x/moisture/config", '{"name": "Soil moisture"}', True),
    MqttMessage("ecowitt/x/ch1/state", '{"moisture": 22}', False),
]


class FakeReasonCode:
    def __init__(self, failure, text):
        self.is_failure = failure
        self._text = text

    def __str__(self):
        return self._text


ACCEPTED = FakeReasonCode(False, "Success")
REFUSED = FakeReasonCode(True, "Not authorized")


class FakeInfo:
    def __init__(self, acknowledged):
        self._acknowledged = acknowledged
        self.waited_with = None

    def wait_for_publish(self, timeout=None):
        self.waited_with = timeout

    def is_published(self):
        return self._acknowledged


class FakeClient:
    """Stands in for paho.mqtt.client.Client, driving on_connect like its loop."""

    def __init__(self, connack=ACCEPTED, unacknowledged=(), connect_error=None):
        self._connack = connack
        self._unacknowledged = set(unacknowledged)
        self._connect_error = connect_error
        self.on_connect = None
        self.credentials = None
        self.connected_to = None
        self.published = []
        self.infos = []
        self.disconnected = False
        self.loop_stopped = False

    def username_pw_set(self, username, password):
        self.credentials = (username, password)

    def connect(self, host, port, keepalive):
        if self._connect_error is not None:
            raise self._connect_error
        self.connected_to = (host, port)

    def loop_start(self):
        # paho's network thread delivers CONNACK through on_connect. None
        # models a broker that took the TCP connection and never answered.
        if self._connack is not None:
            self.on_connect(self, None, {}, self._connack, None)

    def publish(self, topic, payload, qos, retain):
        self.published.append((topic, payload, qos, retain))
        info = FakeInfo(acknowledged=topic not in self._unacknowledged)
        self.infos.append(info)
        return info

    def disconnect(self):
        self.disconnected = True

    def loop_stop(self):
        self.loop_stopped = True


def publisher_with(client):
    return MqttPublisher(SETTINGS, client_factory=lambda settings: client)


def test_every_message_is_published_at_qos_1_with_its_retain_flag():
    client = FakeClient()

    publisher_with(client).publish(MESSAGES)

    assert client.published == [
        ("homeassistant/sensor/x/moisture/config", '{"name": "Soil moisture"}', 1, True),
        ("ecowitt/x/ch1/state", '{"moisture": 22}', 1, False),
    ]


def test_it_logs_in_with_the_configured_credentials_on_the_configured_broker():
    client = FakeClient()

    publisher_with(client).publish(MESSAGES)

    assert client.credentials == ("ecowitt", "secret")
    assert client.connected_to == ("homeassistant.dbmob.nl", 1883)


def test_each_acknowledgement_is_awaited_with_a_bounded_timeout():
    client = FakeClient()

    publisher_with(client).publish(MESSAGES)

    assert [info.waited_with for info in client.infos] == [0.05, 0.05]


def test_a_refused_login_fails_naming_the_brokers_reason_and_publishes_nothing():
    client = FakeClient(connack=REFUSED)

    with pytest.raises(MqttPublishError, match="Not authorized"):
        publisher_with(client).publish(MESSAGES)

    assert client.published == []


def test_a_broker_that_never_answers_fails_instead_of_hanging_the_cron_job():
    client = FakeClient(connack=None)

    with pytest.raises(MqttPublishError, match="no answer"):
        publisher_with(client).publish(MESSAGES)

    assert client.published == []


def test_an_unacknowledged_message_fails_naming_its_topic():
    client = FakeClient(unacknowledged={"ecowitt/x/ch1/state"})

    with pytest.raises(MqttPublishError, match="ecowitt/x/ch1/state"):
        publisher_with(client).publish(MESSAGES)


def test_an_unreachable_broker_fails_as_a_publish_error_naming_the_host():
    client = FakeClient(connect_error=ConnectionRefusedError(61, "Connection refused"))

    with pytest.raises(MqttPublishError, match="homeassistant.dbmob.nl:1883"):
        publisher_with(client).publish(MESSAGES)


@pytest.mark.parametrize(
    "client",
    [
        FakeClient(),
        FakeClient(connack=REFUSED),
        FakeClient(connack=None),
        FakeClient(unacknowledged={"ecowitt/x/ch1/state"}),
    ],
    ids=["success", "refused", "silent broker", "unacknowledged"],
)
def test_the_connection_is_always_closed(client):
    try:
        publisher_with(client).publish(MESSAGES)
    except MqttPublishError:
        pass

    assert client.disconnected is True
    assert client.loop_stopped is True


def test_the_password_is_kept_out_of_the_settings_repr():
    assert "secret" not in repr(SETTINGS)


def test_the_real_client_factory_builds_a_paho_client_with_the_v2_callback_api():
    """Contract with paho-mqtt itself: the fake above is only worth something
    if the real client takes the same calls."""
    client = paho_client(SETTINGS)

    for method in ("username_pw_set", "connect", "loop_start", "publish", "disconnect", "loop_stop"):
        assert callable(getattr(client, method)), method
    assert client._client_id == b"ecowitt-logger"
