#!/usr/bin/env python3
"""Entrypoint for the 5-minute Weather Underground -> Home Assistant cron job on officepi.

Deliberately thin, like ecowitt_logger.py. Everything worth testing lives in
the wunderground and sensorcore packages; this file only wires the real API
and the real broker to the run and turns the outcome into an exit code.

    4-59/5 * * * * cd $HOME/repos/sensors && sensors_env/bin/python3 wunderground_logger.py

The exit code is a contract with observethis -- see sensorcore/exit_codes.py
and wunderground/job.py.
"""

import os
import sys
import time

from dotenv import load_dotenv

from sensorcore.config import (
    DEFAULT_TEXTFILE_DIR,
    ENV_TEXTFILE_DIR,
    ConfigError,
)
from sensorcore.exit_codes import EXIT_CONFIG_ERROR
from sensorcore.logging_setup import configure
from sensorcore.mqtt import MqttPublisher
from sensorcore.textfile import RunMetrics
from wunderground.api import WundergroundApi
from wunderground.config import Config
from wunderground.job import run
from wunderground.metrics import PUBLISHER

RUN_BANNER = "=" * 50


def _report_config_error(error):
    """Publish a config-error metric even though we have no usable Config.

    Without this, a broken .env would leave the metrics file untouched and the
    job would look merely stale rather than misconfigured. ConfigError never
    carries a setting's value except a malformed number or station id, so the
    API key cannot reach cron.log through here.
    """
    print(f"Configuration error: {error}", file=sys.stderr)
    PUBLISHER.publish(
        RunMetrics(exit_code=EXIT_CONFIG_ERROR, duration_seconds=0.0, payload=None),
        os.environ.get(ENV_TEXTFILE_DIR) or DEFAULT_TEXTFILE_DIR,
        now=time.time(),
    )
    return EXIT_CONFIG_ERROR


def main():
    load_dotenv()

    try:
        config = Config.from_env()
    except ConfigError as error:
        return _report_config_error(error)

    logger = configure(config.log_path, config.timezone)
    logger.info(RUN_BANNER)
    logger.info("Starting Weather Underground collection for %s...", ", ".join(config.station_ids))

    outcome = run(
        config,
        WundergroundApi(config.api_key, config.timeout_seconds),
        PUBLISHER,
        MqttPublisher(config.mqtt),
        logger=logger,
    )
    return outcome.exit_code


if __name__ == "__main__":
    sys.exit(main())
