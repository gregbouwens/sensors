"""Tests for classifying one Weather Underground current-observation response.

The heat lamp follows whatever number Home Assistant shows, so the one rule
that matters is the Ecowitt parser's rule for "--": a value that is missing,
untrusted or old is NOT a temperature. It is never coerced to 0 (0 F would
switch the lamp on for nothing) and never stands in for "now". Each such case
yields a result with no observation and a reason, so the run publishes no
temperature and Home Assistant's expire_after turns the sensor unavailable.

A response that is not the shape WU documents is different: that is the API
breaking, and raises ReadingError so the run fails loudly.

The fixture is a real 200 response for KWASNOHO283 with the location fields
(neighborhood, country, elevation) removed: this repo is public.
"""

import copy
import json
import pathlib

import pytest

from wunderground import readings
from wunderground.readings import (
    Observation,
    ReadingError,
    StationResult,
    StationsSnapshot,
    parse_current,
)

FIXTURE = pathlib.Path(__file__).parent / "fixtures" / "wu_current_kwasnoho283.json"

STATION = "KWASNOHO283"
OBSERVED_AT = 1797899753  # the fixture's epoch, 2026-12-22T00:35:53Z
LIMIT = 30 * 60
FRESH_NOW = OBSERVED_AT + 60


def payload():
    return json.loads(FIXTURE.read_text())


def with_observation(**changes):
    raw = payload()
    raw["observations"][0].update(changes)
    return raw


def with_imperial(**changes):
    raw = payload()
    raw["observations"][0]["imperial"].update(changes)
    return raw


def parse(raw, now=FRESH_NOW):
    return parse_current(STATION, raw, now=now, max_age_seconds=LIMIT)


# ── the good case ────────────────────────────────────────────────────────────


def test_parse_current_fresh_passing_observation_yields_its_temperature():
    result = parse(payload())

    assert result == StationResult(
        STATION, observation=Observation(STATION, temperature_f=35.1, observed_at=OBSERVED_AT)
    )
    assert result.reporting is True
    assert result.problem is None
    assert result.api_failed is False


def test_observation_time_renders_as_utc_iso8601_for_home_assistant():
    observation = parse(payload()).observation

    assert observation.observed_at_iso == "2026-12-22T00:35:53+00:00"


def test_parse_current_integer_temperature_is_published_as_a_float():
    result = parse(with_imperial(temp=35))

    assert result.observation.temperature_f == 35.0
    assert isinstance(result.observation.temperature_f, float)


# ── no usable temperature: publish nothing, never a stand-in ─────────────────


def test_parse_current_no_content_yields_no_temperature():
    """HTTP 204, no body: WU's answer when a station has no recent data."""
    result = parse(None)

    assert result.observation is None
    assert result.api_failed is False
    assert readings.NO_RECENT_DATA in result.problem


@pytest.mark.parametrize(
    "raw",
    [{"observations": []}, {}, {"observations": None}],
    ids=["empty list", "missing list", "null list"],
)
def test_parse_current_empty_or_missing_observations_yields_no_temperature(raw):
    result = parse(raw)

    assert result.observation is None
    assert result.api_failed is False
    assert readings.NO_OBSERVATION in result.problem


def test_parse_current_null_temperature_yields_no_temperature_never_zero():
    result = parse(with_imperial(temp=None))

    assert result.observation is None, f"a null temperature became {result.observation}"
    assert readings.NO_TEMPERATURE in result.problem


def test_parse_current_missing_temperature_or_imperial_block_yields_no_temperature():
    no_temp = payload()
    del no_temp["observations"][0]["imperial"]["temp"]
    no_block = payload()
    del no_block["observations"][0]["imperial"]

    for raw in (no_temp, no_block, with_observation(imperial=None)):
        result = parse(raw)
        assert result.observation is None
        assert readings.NO_TEMPERATURE in result.problem


@pytest.mark.parametrize(
    "qc_status", [-1, 0, None], ids=["qc not performed", "qc flagged", "qc null"]
)
def test_parse_current_qc_status_other_than_passed_yields_no_temperature(qc_status):
    """WU's docs: 1 passed quality control, 0 was flagged possibly incorrect,
    -1 had no check at all. Only a passed observation drives the lamp."""
    result = parse(with_observation(qcStatus=qc_status))

    assert result.observation is None
    assert result.api_failed is False
    assert readings.QC_NOT_PASSED in result.problem
    assert repr(qc_status) in result.problem


def test_parse_current_missing_qc_status_yields_no_temperature():
    raw = payload()
    del raw["observations"][0]["qcStatus"]

    result = parse(raw)

    assert result.observation is None
    assert readings.QC_NOT_PASSED in result.problem


def test_parse_current_observation_older_than_the_limit_yields_no_temperature():
    result = parse(payload(), now=OBSERVED_AT + LIMIT + 1)

    assert result.observation is None
    assert result.api_failed is False
    assert readings.STALE in result.problem
    assert "30 min" in result.problem


def test_parse_current_observation_exactly_at_the_limit_is_still_published():
    """The guard must not over-fire: the limit itself is fresh enough."""
    result = parse(payload(), now=OBSERVED_AT + LIMIT)

    assert result.observation is not None


def test_parse_current_observation_stamped_slightly_ahead_of_our_clock_is_published():
    """A station clock a minute fast is not a reason to drop the reading."""
    result = parse(payload(), now=OBSERVED_AT - 60)

    assert result.observation is not None


# ── not the shape WU documents: the API broke, fail the run ───────────────────


def _malformed_cases():
    base = payload()

    def observation(**changes):
        raw = copy.deepcopy(base)
        raw["observations"][0].update(changes)
        return raw

    def imperial(**changes):
        raw = copy.deepcopy(base)
        raw["observations"][0]["imperial"].update(changes)
        return raw

    no_epoch = copy.deepcopy(base)
    del no_epoch["observations"][0]["epoch"]

    return {
        "body is a list": [],
        "observations is a string": {"observations": "KWASNOHO283"},
        "observation is a string": {"observations": ["KWASNOHO283"]},
        "imperial is a string": observation(imperial="35.1"),
        "temperature is a string": imperial(temp="35.1"),
        "temperature is a boolean": imperial(temp=True),
        "epoch is missing": no_epoch,
        "epoch is a string": observation(epoch="1797899753"),
    }


@pytest.mark.parametrize("raw", _malformed_cases().values(), ids=_malformed_cases().keys())
def test_parse_current_malformed_response_raises_reading_error(raw):
    with pytest.raises(ReadingError):
        parse(raw)


# ── one run's snapshot ───────────────────────────────────────────────────────


def test_snapshot_api_failed_when_any_station_could_not_be_asked():
    good = StationResult("A", observation=Observation("A", 40.0, OBSERVED_AT))
    failed = StationResult("B", problem="HTTP 401", api_failed=True)

    assert StationsSnapshot((good, failed), read_at=FRESH_NOW).api_failed is True
    assert StationsSnapshot((good,), read_at=FRESH_NOW).api_failed is False


def test_snapshot_silent_station_is_not_an_api_failure():
    """WU answered; the station has nothing. Like a dead Ecowitt probe, that
    is the station's problem, not the collector's."""
    silent = StationResult("A", problem=readings.NO_RECENT_DATA)

    assert StationsSnapshot((silent,), read_at=FRESH_NOW).api_failed is False
