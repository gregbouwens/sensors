"""One Weather Underground collection run: ask each station once, record the
run's health, publish to Home Assistant.

Why not sensorcore.job.run: that loop retries the whole read and needs an
InfluxDB sink. Here each station gets exactly one API call per run, and Home
Assistant is the only consumer. What it shares with sensorcore is what the
alerts depend on: the exit-code contract, RunOutcome, and the textfile
publisher with its carry-forward watermark.

The exit code says whether Weather Underground could be asked:

    0  WU answered for every station. A station with nothing usable (no
       recent data, no temperature, failed QC, stale) is the STATION's
       problem, like a dead Ecowitt probe: it shows as
       wunderground_station_reporting=0, not as a failed run.
    2  WU could not be asked for at least one station: unreachable, key
       rejected, rate-limited, or an answer that is not the documented shape.

Home Assistant is published to after the metrics and outside the exit code,
as in the Ecowitt job: a broker failure is logged, never raised.
"""

import time

from sensorcore.exit_codes import EXIT_OK, EXIT_SENSOR_READ_FAILED
from sensorcore.job import RunOutcome
from sensorcore.textfile import RunMetrics
from wunderground import homeassistant
from wunderground.api import WundergroundApiError, redact
from wunderground.readings import ReadingError, StationResult, StationsSnapshot, parse_current

SECONDS_PER_MINUTE = 60


def read_stations(config, api, *, read_at):
    """One API call per configured station; every station gets a result."""
    results = []
    for station_id in config.station_ids:
        try:
            result = parse_current(
                station_id,
                api.current(station_id),
                now=read_at,
                max_age_seconds=config.max_observation_age_seconds,
            )
        except WundergroundApiError as error:
            result = StationResult(station_id, problem=str(error), api_failed=True)
        except ReadingError as error:
            # The payload never holds the key, but this text reaches a log
            # line, so it goes through the same redaction as everything else.
            result = StationResult(
                station_id,
                problem=redact(
                    f"unexpected response from Weather Underground: {error}", config.api_key
                ),
                api_failed=True,
            )
        results.append(result)
    return StationsSnapshot(tuple(results), read_at=read_at)


def _log_results(logger, snapshot):
    for result in snapshot.results:
        observation = result.observation
        if observation is not None:
            logger.info(
                "%s: %.1f°F observed %s (%.0f min ago)",
                result.station_id,
                observation.temperature_f,
                observation.observed_at_iso,
                (snapshot.read_at - observation.observed_at) / SECONDS_PER_MINUTE,
            )
        elif result.api_failed:
            logger.error("%s: no temperature this run -- %s", result.station_id, result.problem)
        else:
            # A WARNING, not an ERROR: the collector is fine, the station is not.
            logger.warning("%s: no temperature this run -- %s", result.station_id, result.problem)


def run(config, api, publisher, mqtt, *, logger, now=time.time):
    """Execute one collection run. Always publishes metrics, never raises for
    a Weather Underground or broker failure."""
    started_at = now()
    snapshot = read_stations(config, api, read_at=started_at)
    exit_code = EXIT_SENSOR_READ_FAILED if snapshot.api_failed else EXIT_OK
    _log_results(logger, snapshot)

    finished_at = now()
    duration_seconds = finished_at - started_at
    publisher.publish(
        RunMetrics(
            exit_code=exit_code,
            duration_seconds=duration_seconds,
            # As in sensorcore.job: a failed read carries no payload, so
            # sensor_read_ok reads 0 and no gauge looks live.
            payload=snapshot if exit_code == EXIT_OK else None,
        ),
        config.textfile_dir,
        now=finished_at,
    )

    if exit_code == EXIT_OK:
        logger.info(
            "%d of %d stations had a usable temperature (took %.2fs)",
            len(snapshot.reporting),
            len(snapshot.results),
            duration_seconds,
        )
    else:
        logger.error("Run failed with exit code %d after %.2fs", exit_code, duration_seconds)

    homeassistant.publish(snapshot, publisher=mqtt, logger=logger)

    return RunOutcome(exit_code=exit_code, payload=snapshot, duration_seconds=duration_seconds)
