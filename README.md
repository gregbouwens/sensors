# sensors

Environmental sensor collection for the homelab, running on
**officepi.dbmob.nl** (Raspberry Pi 3B, Debian 12 aarch64) and writing to
**InfluxDB on docker20.dbmob.nl:8086** (`influx-homelab`).

Two collectors, both on a 5-minute cron:

| Collector | Reads | Over | Bucket | Entrypoint |
| --- | --- | --- | --- | --- |
| **Aranet4** | CO2, temperature, humidity, pressure at the office desk | Bluetooth LE | `aranet4` | `aranet_logger.py` |
| **Ecowitt GW1200B** | soil moisture, soil temperature, EC and battery for each houseplant probe, plus gateway ambient temp/humidity | HTTP, across the VLAN boundary | `sensors` | `ecowitt_logger.py` |

The Ecowitt collector also publishes each probe to **Home Assistant** over MQTT
(see [Home Assistant](#home-assistant)).

**To query any of it, see [docs/QUERYING.md](docs/QUERYING.md).**

## Layout

`sensorcore` is the machinery neither collector owns; each collector package is
only what is specific to its device. The core is dependency-free, so the whole
control flow of either job runs in tests with no Bluetooth adapter, no weather
gateway and no database.

| Module | Responsibility | Imports |
| --- | --- | --- |
| `sensorcore/config.py` | shared settings + all-at-once validation | stdlib |
| `sensorcore/retry.py` | retry helper for reads and writes | stdlib |
| `sensorcore/textfile.py` | node_exporter publishing, labels, run invariants | stdlib |
| `sensorcore/job.py` | read → write → publish orchestration | stdlib |
| `sensorcore/exit_codes.py` | the numeric contract with observethis | stdlib |
| `sensorcore/logging_setup.py` | local-timezone logging | stdlib |
| `sensorcore/mqtt.py` | MQTT publisher with bounded waits, shared by every Home Assistant feed | `paho-mqtt` (only when a real client is built) |
| `aranet/readings.py`, `aranet/metrics.py`, … | the Aranet4's own settings, values and gauges | stdlib |
| `aranet/sensor.py` | Aranet4 over BLE | `aranet4`, `bleak` |
| `aranet/sink.py` | InfluxDB write path | `influxdb_client` |
| `ecowitt/readings.py`, `ecowitt/metrics.py`, … | the gateway's payload parsing and gauges | stdlib |
| `ecowitt/gateway.py` | the gateway's local HTTP API | stdlib (`urllib`) |
| `ecowitt/sink.py` | InfluxDB write path, N points per run | `influxdb_client` |
| `ecowitt/homeassistant.py` | Home Assistant discovery + state messages, and the never-fail-the-run publish | stdlib |
| `deploy/render_env.py` | officepi's `.env`, rendered from `deploy/officepi.env.template` and 1Password, shipped and verified (runs on the Mac) | `python-dotenv` |

A collector supplies four things: a Config, a sensor adapter with `.read()`, a
sink adapter with `.write(payload)`, and a `TextfilePublisher` that knows its own
gauges.

`aranet_recovery.py` and `aranet_import_csv.py` are standalone one-shot backfill
tools; they predate this structure and are not on the cron path.

## The Ecowitt gateway

Lives at `10.20.10.156` on the **Arlo (untrusted IoT) VLAN**. officepi can reach
it; **it cannot reach the homelab.**

That one-way rule is the whole architecture. The gateway supports a "Customized
upload" push mode, which would be less work — and cannot be used, because a push
would have to cross the blocked direction. So this is a poller, and the untrusted
device is never able to initiate anything.

The gateway has **no authentication**: every endpoint answers unauthenticated,
including `/get_network_info`, which returns the Arlo SSID's password
base64-encoded. The VLAN placement contains this (anything that can read it is
already on Arlo and already has that PSK), but the same surface also means
anything on Arlo can reconfigure or factory-reset the gateway.

Useful endpoints, all plain GET, all returning JSON as `text/html`:

| Endpoint | Returns |
| --- | --- |
| `/get_livedata_info` | **the one the collector uses** — live readings, all channels |
| `/get_sensors_info?page=N` | paired sensors, IDs, battery, RSSI |
| `/get_cli_soilad` | raw ADC values and calibration endpoints per channel |
| `/get_version`, `/get_units_info` | firmware and display units |

Two traps the parser handles, both proven by mutation tests:

- **Every value is a string with the unit baked in** (`"11%"`, `"0 uS/cm"`), and
  `"--"` means "no value" — coerced to `0` it would write a plausible-looking lie
  into history, so it is rejected.
- **The temperature unit follows a gateway-wide display setting**, arriving per
  channel as `F` or `C`. It is honoured, never assumed; reading a Celsius payload
  as Fahrenheit turns 21 °C into −6.1 °C and poisons the history without ever
  failing a run.

### `ECOWITT_CHANNELS` is the watchlist

When a probe's battery dies, the gateway **stops listing that channel** rather
than reporting an error. So the config declares which channels are *expected*,
and `ecowitt_channel_reporting` is published for each of them — 1 answered, 0
silent. A threshold rule can only fire on a series that exists.

**Dropping a channel from this setting silently stops watching that plant.**

Naming the channels (`ECOWITT_CHANNELS=1:Fiddle Leaf Fig,2:Monstera`) makes every
metric, log line and alert say the plant's name instead of a number.

## Home Assistant

With `ECOWITT_MQTT_HOST` set, every run also publishes to the Mosquitto broker
add-on on `homeassistant.dbmob.nl:1883`, using Home Assistant's **MQTT
discovery**. Nothing is configured in Home Assistant by hand: each expected
probe appears as a device named after its plant, with five sensors
(`sensor.big_plant_soil_moisture`, `_soil_temperature`, `_soil_conductivity`,
and the diagnostic `_battery_level` / `_battery_voltage`).

The feed is a display, so it never fails a run: it is published after
InfluxDB, outside the exit code, and a broker failure is logged as an ERROR
naming the cause. Three choices keep the display honest, all with tests:

- **Entities are keyed on the channel, not the plant name**, so renaming a
  plant in `ECOWITT_CHANNELS` relabels the device and keeps its history.
- **A probe the gateway stopped listing is published offline**, so Home
  Assistant shows it `unavailable` instead of its last reading forever.
- **State is not retained and every entity expires after 20 minutes** (four
  missed runs), so if the job itself dies the entities go `unavailable`
  rather than showing old moisture as current.

Alerting does **not** go through Home Assistant: Big Plant's below-20% push is
a Prometheus rule in observethis (`EcowittPlantThirsty`), fed by the
textfile metrics below. A broken MQTT feed cannot silence it.

## Monitoring

Health is reported to Prometheus through **node_exporter's textfile collector**.
Each run atomically rewrites its own file in
`/var/lib/node_exporter/textfile_collector/` — `aranet.prom`, `ecowitt.prom`.

Both publish the same run-health metrics under their own prefix:
`{prefix}_run_last_timestamp_seconds`, `_run_last_success_timestamp_seconds`,
`_run_exit_code` (0 ok · 1 config · 2 sensor · 3 influx), `_run_duration_seconds`,
`_sensor_read_ok`, `_influx_write_ok`.

Ecowitt adds per-channel gauges labelled `channel` and `plant`:
`ecowitt_channel_reporting`, `ecowitt_soil_moisture_percent`,
`ecowitt_soil_temperature_fahrenheit`, `ecowitt_soil_ec_microsiemens_per_cm`,
`ecowitt_battery_level` (0-5, **not** a percentage), `ecowitt_battery_volts`, plus
unlabelled `ecowitt_ambient_temperature_fahrenheit` / `_ambient_humidity_percent`.

Three invariants are load-bearing and have tests:

- **A failed run carries the previous success timestamp forward.** Resetting it
  would re-arm the staleness alert on every failure, so a permanently broken job
  would never look stale and the alert would never fire.
- **A job that has never succeeded omits the watermark** rather than writing 0,
  which would read as "last succeeded in 1970" and page the moment the collector
  is switched on.
- **HELP/TYPE are declared once per metric name, not per sample.** A duplicate
  HELP line makes node_exporter reject the *whole file* — which, since both
  collectors share one scrape, would take the Aranet4's metrics down alongside
  the soil probes'.

Alerts live in `observethis/config/alert_rules.yml` (`sensors_alerts`), with
promtool tests in `observethis/config/tests/sensors_test.yml`.

One soil-moisture threshold exists: **`EcowittPlantThirsty`**, Big Plant
(channel 1) under 20% for 30 minutes, pushed to Greg's phone (2026-12-14,
set from four months of dry-down history). Little Plant has none yet.
Background: [docs/SOIL_CALIBRATION.md](docs/SOIL_CALIBRATION.md).

## Tests

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/pytest
```

TDD is mandatory here (see the global rule). Tests are also verified by
**mutation**: breaking an invariant in the production code must turn its test
red, with a message describing the real bug. The commit history records which
mutations were run for each invariant.

## Deploy

officepi is **pull-only** — never edit files on the host.

```bash
# ssh -A is REQUIRED: officepi has no GitHub key of its own (~/.ssh holds only
# authorized_keys), so the pull authenticates through the Mac's forwarded
# 1Password SSH agent. Without -A the pull fails with the misleading
# "Please make sure you have the correct access rights and the repository
# exists" — which reads like the repo is gone, not like an auth problem.
ssh -A officepi 'git -C ~/repos/sensors pull --ff-only'
ssh officepi 'cd ~/repos/sensors && sensors_env/bin/pip install -r requirements.txt'
```

A changed setting or secret is a render, from the Mac (see [Secrets](#secrets)):

```bash
.venv/bin/python deploy/render_env.py --dry-run
.venv/bin/python deploy/render_env.py
```

Verify the deploy landed — a successful pull is not proof the job still runs:

```bash
ssh officepi 'cd ~/repos/sensors && sensors_env/bin/python3 ecowitt_logger.py; echo "exit=$?"'
ssh officepi 'cat /var/lib/node_exporter/textfile_collector/ecowitt.prom'
```

Cron lines: `deploy/crontab.example` (the two jobs are staggered so they do not
both wake a Pi 3B on the same minute).
Log rotation: `deploy/logrotate/aranet-logger` — covers both logs.

## Secrets

officepi's `.env` is **rendered, never edited by hand**.
`deploy/officepi.env.template` is the whole file: every setting as a plain
value, every secret as a 1Password reference (`op://vault/item/field`).
`deploy/render_env.py` runs on the Mac, reads each reference with `op read`,
and ships the finished file to officepi as mode 600. That is pattern B,
render-and-ship, of the homelab secrets rule: officepi never gets 1Password
access, and the collectors never call it, so 1Password is needed only to deploy.

```bash
.venv/bin/python deploy/render_env.py --dry-run   # each key: unchanged, changed or added
.venv/bin/python deploy/render_env.py             # render, ship, read back, verify
```

`op` asks the 1Password app for approval; `OP_BIN=op-sa` uses the service
account instead. The script refuses, each with a test:

- to ship a file that would **drop a key** officepi has (how observethis
  nearly erased its ntfy tunnel token). `--allow-drop KEY` when it is meant to go;
- to write a secret that python-dotenv and bash would read differently (one
  holding a `'`, a `\` or a line break), or an empty one;
- to leave any `op://` reference unrendered;
- to report success without reading the file back from the Pi and checking
  its content and its `-rw-------` mode.

It never prints a secret, only whether each one changed, and never puts one
in a command line: the file travels over ssh's stdin.

- **Rotate a secret:** change it at its source (InfluxDB, the Mosquitto
  add-on), update its 1Password item, re-run the script.
- **Change a setting:** edit the template, merge, re-run.

This repo is **public**: anything in the template that is not an `op://`
reference is published. Note too that the **bucket is per-collector**: both
jobs read the same file, so a single `INFLUX_BUCKET` would put soil readings
in with a year of CO2 history.

## History

- **2026-12-14** — officepi's `.env` is rendered from
  `deploy/officepi.env.template` and 1Password by `deploy/render_env.py`,
  replacing the hand-kept file and `.env.example`. Test-first and
  mutation-checked: 27 mutations of its guards and of the template, each killed
  by the test named for it.
- **2026-12-14** — the Ecowitt collector publishes each probe to Home
  Assistant over MQTT discovery (`ecowitt/homeassistant.py`, `ecowitt/mqtt.py`),
  test-first and mutation-checked: 20 mutations of the new guards, each killed by
  the test named for it.
- **2026-08-12** — added the Ecowitt soil collector; extracted `sensorcore` so
  both jobs share one tested core (behaviour equivalence verified byte-for-byte,
  which caught a HELP string the tests did not). Fixed a duplicate-write bug
  found on the new collector's first production run — a client-side timeout on a
  write InfluxDB had already committed, retried with a fresh timestamp, wrote the
  reading twice. See [docs/IDEMPOTENCY_ANALYSIS.md](docs/IDEMPOTENCY_ANALYSIS.md).
- **2026-08-04** — split into the package structure above, instrumented for
  Prometheus, fixed the retry bug below, bounded the logs, added CI + branch
  protection.
- **2026-08-03** — the office trunk cat6 was re-terminated and officepi's switch
  was unplugged for 45 minutes. Nine consecutive runs failed. `HostDown` paged
  correctly, but the job's own retry loop only retried `InfluxDBError`, so DNS
  failures re-raised on the first attempt instead of being retried. Fixed, with a
  regression test (`tests/test_retry.py`).
- **2025-08** — original single-file logger; edited in place on the Pi.
