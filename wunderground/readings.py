"""Value objects for the Weather Underground collector, and the classifier for
one /v2/pws/observations/current response.

A response either yields an Observation -- a temperature that is present,
passed WU's quality control, and is fresh -- or a reason why there is none.
There is no third outcome. A temperature that is missing, untrusted or old is
never coerced to 0 and never stands in for "now": the heat lamp follows this
number, and 0 F would switch it on for nothing. The Ecowitt parser rejects
"--" for the same reason.

A response that is not the shape WU documents raises ReadingError instead.
That is the API breaking, not the station going quiet, and it fails the run.
"""

import datetime
from dataclasses import dataclass

FIELD_OBSERVATIONS = "observations"
FIELD_EPOCH = "epoch"
FIELD_QC_STATUS = "qcStatus"
FIELD_IMPERIAL = "imperial"
FIELD_TEMPERATURE = "temp"

# WU's qcStatus: 1 passed quality control, 0 was flagged as possibly
# incorrect, -1 had no check performed. Only a passed observation is trusted.
QC_PASSED = 1

SECONDS_PER_MINUTE = 60

NO_RECENT_DATA = "Weather Underground has no recent data for this station (HTTP 204)"
NO_OBSERVATION = "the response held no observation"
NO_TEMPERATURE = "the observation has no temperature"
QC_NOT_PASSED = "the observation did not pass Weather Underground's quality control"
STALE = "the observation is too old"


class ReadingError(ValueError):
    """The response is not the shape Weather Underground documents."""


@dataclass(frozen=True)
class Observation:
    """One station's usable temperature at one moment."""

    station_id: str
    temperature_f: float
    observed_at: float  # unix seconds, WU's `epoch`

    @property
    def observed_at_iso(self):
        return datetime.datetime.fromtimestamp(self.observed_at, datetime.UTC).isoformat()


@dataclass(frozen=True)
class StationResult:
    """What one station's API call produced this run.

    Exactly one of `observation` and `problem` is set. `api_failed` marks a
    problem with Weather Underground itself (unreachable, refused the key,
    rate-limited, malformed answer) as opposed to a station with nothing
    usable to say.
    """

    station_id: str
    observation: Observation | None = None
    problem: str | None = None
    api_failed: bool = False

    @property
    def reporting(self):
        return self.observation is not None


@dataclass(frozen=True)
class StationsSnapshot:
    """Every configured station's result from one run, in configured order."""

    results: tuple
    read_at: float

    @property
    def api_failed(self):
        return any(result.api_failed for result in self.results)

    @property
    def reporting(self):
        return tuple(result for result in self.results if result.reporting)


def _is_number(value):
    # bool is an int subclass; True is not 1 F.
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _first_observation(payload):
    if not isinstance(payload, dict):
        raise ReadingError(f"expected a JSON object, got {type(payload).__name__}")
    observations = payload.get(FIELD_OBSERVATIONS)
    if observations is None:
        return None
    if not isinstance(observations, list):
        raise ReadingError(f"'{FIELD_OBSERVATIONS}' is {type(observations).__name__}, not a list")
    if not observations:
        return None
    # The current-conditions endpoint returns one observation per station.
    observation = observations[0]
    if not isinstance(observation, dict):
        raise ReadingError(f"observation is {type(observation).__name__}, not an object")
    return observation


def _temperature(observation):
    imperial = observation.get(FIELD_IMPERIAL)
    if imperial is None:
        return None
    if not isinstance(imperial, dict):
        raise ReadingError(f"'{FIELD_IMPERIAL}' is {type(imperial).__name__}, not an object")
    temperature = imperial.get(FIELD_TEMPERATURE)
    if temperature is None:
        return None
    if not _is_number(temperature):
        raise ReadingError(f"temperature is {temperature!r}, not a number")
    return float(temperature)


def _observed_at(observation):
    epoch = observation.get(FIELD_EPOCH)
    if not _is_number(epoch):
        raise ReadingError(f"observation time '{FIELD_EPOCH}' is {epoch!r}, not unix seconds")
    return epoch


def parse_current(station_id, payload, *, now, max_age_seconds):
    """Classify one response. `payload` is None when WU answered 204 No Content."""

    def silent(problem):
        return StationResult(station_id, problem=problem)

    if payload is None:
        return silent(NO_RECENT_DATA)

    observation = _first_observation(payload)
    if observation is None:
        return silent(NO_OBSERVATION)

    temperature_f = _temperature(observation)
    observed_at = _observed_at(observation)
    if temperature_f is None:
        return silent(NO_TEMPERATURE)

    qc_status = observation.get(FIELD_QC_STATUS)
    if qc_status != QC_PASSED or not _is_number(qc_status):
        return silent(f"{QC_NOT_PASSED} (qcStatus {qc_status!r}; only {QC_PASSED} is trusted)")

    age_seconds = now - observed_at
    if age_seconds > max_age_seconds:
        return silent(
            f"{STALE}: {age_seconds / SECONDS_PER_MINUTE:.0f} min old, past the "
            f"{max_age_seconds / SECONDS_PER_MINUTE:g} min freshness limit"
        )

    return StationResult(
        station_id,
        observation=Observation(station_id, temperature_f=temperature_f, observed_at=observed_at),
    )
