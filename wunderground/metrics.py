"""node_exporter textfile metrics for the Weather Underground collector.

The generic half -- run health, the atomic write, the carry-forward
watermark -- lives in sensorcore.textfile. What is here is this collector's
own gauges, labelled by station.

`wunderground_station_reporting` is emitted for every CONFIGURED station, 1
when it produced a usable temperature and 0 when it did not. It is the series
an alert can watch for a station that has gone quiet, the twin of
`ecowitt_channel_reporting`: a metric that is absent never fires a rule.

There is no influx_write_ok: this collector writes no InfluxDB, and a gauge
reading 1 for a write that never happened would mislead any alert built on it.
"""

from sensorcore import textfile
from sensorcore.textfile import Sample, TextfilePublisher

METRICS_FILENAME = "wunderground.prom"
METRIC_PREFIX = "wunderground"

LABEL_STATION = "station"

SUFFIX_STATION_REPORTING = "station_reporting"
SUFFIX_TEMPERATURE_F = "temperature_fahrenheit"

HELP_STATION_REPORTING = (
    "1 if this weather station produced a usable temperature in the last run, "
    "0 if it was configured but had none (no data, failed QC, stale, or API error)."
)
HELP_TEMPERATURE_F = "Outdoor temperature in degrees Fahrenheit from the last usable observation."

RUN_HELP = {
    textfile.SUFFIX_RUN_EXIT_CODE: (
        "Exit code of the last run (0 ok, 1 config, 2 Weather Underground API failed "
        "for at least one station)."
    ),
    textfile.SUFFIX_LAST_SUCCESS: (
        "Unix time of the last run in which Weather Underground answered for every station."
    ),
    textfile.SUFFIX_SENSOR_READ_OK: (
        "1 if Weather Underground answered for every station in the last run, 0 otherwise."
    ),
}


def _labels(station_id):
    return {LABEL_STATION: station_id}


def snapshot_samples(snapshot):
    """Gauges for one run."""
    samples = [
        Sample(
            SUFFIX_STATION_REPORTING,
            result.reporting,
            HELP_STATION_REPORTING,
            _labels(result.station_id),
        )
        for result in snapshot.results
    ]
    samples.extend(
        Sample(
            SUFFIX_TEMPERATURE_F,
            result.observation.temperature_f,
            HELP_TEMPERATURE_F,
            _labels(result.station_id),
        )
        for result in snapshot.reporting
    )
    return samples


PUBLISHER = TextfilePublisher(
    prefix=METRIC_PREFIX,
    filename=METRICS_FILENAME,
    payload_samples=snapshot_samples,
    run_help=RUN_HELP,
    writes_influx=False,
)
