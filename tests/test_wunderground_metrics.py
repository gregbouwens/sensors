"""Tests for the Weather Underground collector's node_exporter metrics.

The run-health half (carry-forward watermark, atomic write, HELP once per
name) is sensorcore's and tested there. What is pinned here is what this
collector adds: a per-station `wunderground_station_reporting` gauge that
exists for every configured station, reporting or not -- the series an alert
can watch, the twin of `ecowitt_channel_reporting` -- and no gauge that
pretends this collector writes InfluxDB.
"""

from sensorcore.exit_codes import EXIT_OK
from sensorcore.textfile import RunMetrics
from wunderground.metrics import METRICS_FILENAME, PUBLISHER
from wunderground.readings import Observation, StationResult, StationsSnapshot

OBSERVED_AT = 1797899753


def render(*results, exit_code=EXIT_OK):
    snapshot = StationsSnapshot(tuple(results), read_at=OBSERVED_AT + 60)
    return PUBLISHER.render(
        RunMetrics(exit_code=exit_code, duration_seconds=0.4, payload=snapshot),
        now=OBSERVED_AT + 61,
    )


def reporting(station="KWASNOHO283", temperature_f=35.1):
    return StationResult(station, observation=Observation(station, temperature_f, OBSERVED_AT))


def silent(station="KWASNOHO283"):
    return StationResult(station, problem="the observation is too old")


def test_metrics_file_is_the_collectors_own():
    assert METRICS_FILENAME == "wunderground.prom"


def test_metrics_reporting_station_publishes_reporting_one_and_its_temperature():
    text = render(reporting())

    assert 'wunderground_station_reporting{station="KWASNOHO283"} 1' in text
    assert 'wunderground_temperature_fahrenheit{station="KWASNOHO283"} 35.1' in text


def test_metrics_silent_station_publishes_reporting_zero_and_no_temperature():
    """The reporting series must exist at 0, or an alert has nothing to fire
    on; the temperature must be absent, or a dashboard shows a stale value."""
    text = render(silent())

    assert 'wunderground_station_reporting{station="KWASNOHO283"} 0' in text
    assert "wunderground_temperature_fahrenheit" not in text


def test_metrics_every_configured_station_gets_a_reporting_series():
    text = render(reporting(), silent("KWAEVERE123"))

    assert 'wunderground_station_reporting{station="KWASNOHO283"} 1' in text
    assert 'wunderground_station_reporting{station="KWAEVERE123"} 0' in text


def test_metrics_publish_no_influx_write_gauge_for_a_collector_without_influxdb():
    text = render(reporting())

    assert "influx" not in text.lower(), text


def test_metrics_run_health_is_published_under_the_wunderground_prefix():
    text = render(reporting())

    assert "wunderground_run_exit_code 0" in text
    assert "wunderground_sensor_read_ok 1" in text
    assert "wunderground_run_last_success_timestamp_seconds" in text


def test_metrics_exit_code_help_names_this_collectors_codes():
    text = render(reporting())

    assert "# HELP wunderground_run_exit_code" in text
    help_line = next(
        line for line in text.splitlines() if line.startswith("# HELP wunderground_run_exit_code")
    )
    assert "Weather Underground" in help_line
