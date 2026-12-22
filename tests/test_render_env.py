"""Tests for deploy/render_env.py: officepi's .env, rendered from the committed
template and 1Password on the Mac, then shipped.

The script exists so the .env on officepi stops being the only copy of its
secrets (homelab/.claude/rules/secrets-rendering.md, pattern B). Every test here
runs against doubles: a test that can reach the real 1Password or the real Pi is
not a test.
"""

from __future__ import annotations

import io
import os
import re
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from dotenv import dotenv_values

from deploy import render_env

REPO_DIR = Path(__file__).resolve().parent.parent
RENDER_SCRIPT = REPO_DIR / "deploy" / "render_env.py"

FAKE_INFLUX_TOKEN = "fake-influx-token-Zq9=="
FAKE_MQTT_USERNAME = "ecowitt"
# Characters that break a naive render: a space and '#' (a comment to an
# unquoted dotenv value), '$' (interpolation in bash and in double quotes), a
# double quote, '!' (bash history expansion in interactive shells).
FAKE_MQTT_PASSWORD = 'fake-mqtt pw#7$HOME"x!'
FAKE_WU_API_KEY = "fakeWuKey0123456789abcdef0123456"

INFLUX_REF = "op://Homelab/InfluxDB sensors write token/credential"
MQTT_USERNAME_REF = "op://Homelab/Mosquitto ecowitt/username"
MQTT_PASSWORD_REF = "op://Homelab/Mosquitto ecowitt/password"
WU_API_KEY_REF = "op://Homelab/Weather Underground API Key/credential"

FAKE_SECRETS = {
    INFLUX_REF: FAKE_INFLUX_TOKEN,
    MQTT_USERNAME_REF: FAKE_MQTT_USERNAME,
    MQTT_PASSWORD_REF: FAKE_MQTT_PASSWORD,
    WU_API_KEY_REF: FAKE_WU_API_KEY,
}

SMALL_TEMPLATE = f"""\
# The InfluxDB server
INFLUX_URL=http://docker20.dbmob.nl:8086
INFLUXDB_TOKEN={INFLUX_REF}
ECOWITT_CHANNELS="1:Big Plant,2:Little Plant"
ECOWITT_MQTT_PASSWORD={MQTT_PASSWORD_REF}
"""

# `op` matches an item title literally and rejects characters it uses as syntax.
SAFE_REF_SEGMENT = re.compile(r"^[A-Za-z0-9 ._-]+$")
# API_KEY: WU_API_KEY is a secret whose name says none of the other three.
SECRET_SHAPED_KEY = re.compile(r"(TOKEN|PASSWORD|SECRET|API_KEY)")


def fake_reader(secrets=FAKE_SECRETS):
    calls = []

    def read(ref):
        calls.append(ref)
        return secrets[ref]

    read.calls = calls
    return read


def parse(text):
    return dotenv_values(stream=io.StringIO(text))


def bash_values(path, keys):
    """What a shell one-liner that `source`s the file sees (docs/QUERYING.md)."""
    values = {}
    for key in keys:
        result = subprocess.run(
            ["bash", "-c", 'set -a; . "$1" >/dev/null; printf "%s" "${!2}"', "_", str(path), key],
            capture_output=True, text=True, env={"PATH": os.environ["PATH"]}, check=True,
        )
        values[key] = result.stdout
    return values


class FakeHost:
    def __init__(self, env=None, mode=render_env.EXPECTED_MODE, corrupt_read_back=False):
        self.env = env
        self.mode = mode
        self.corrupt_read_back = corrupt_read_back
        self.writes = []
        self.reads = 0

    def read_env(self):
        self.reads += 1
        return self.env

    def write_env(self, content):
        self.writes.append(content)
        self.env = content

    def read_back(self):
        content = self.env + "TAMPERED=1\n" if self.corrupt_read_back else self.env
        return self.mode, content


def run_main(args, host, secrets=FAKE_SECRETS, template=SMALL_TEMPLATE):
    out = io.StringIO()
    status = render_env.main(
        args, read_secret=fake_reader(secrets), host=host, template_text=template,
        stdout=out, stderr=out,
    )
    return status, out.getvalue()


# ── the committed template ──────────────────────────────────────────────────


def test_template_every_secret_shaped_key_is_a_1password_reference():
    """No secret value ever lands in git, and this repo is PUBLIC."""
    template = render_env.TEMPLATE_PATH.read_text()
    for line in template.splitlines():
        match = re.match(r"^([A-Z_][A-Z0-9_]*)=(.*)$", line)
        if match and SECRET_SHAPED_KEY.search(match.group(1)):
            assert match.group(2).startswith("op://"), (
                f"{match.group(1)} holds a literal value in a public repo; "
                "make it an op:// reference"
            )


def test_template_references_are_ones_op_can_resolve():
    """`op` rejects some characters in item titles; parentheses are the trap."""
    refs = re.findall(r"^[A-Z_][A-Z0-9_]*=(op://.*)$", render_env.TEMPLATE_PATH.read_text(), re.M)
    assert refs, "the template references no 1Password item at all"
    for ref in refs:
        segments = ref.removeprefix("op://").split("/")
        assert len(segments) == 3, f"{ref}: want op://vault/item/field"
        for segment in segments:
            assert SAFE_REF_SEGMENT.match(segment), (
                f"{ref}: segment {segment!r} has characters op rejects"
            )


def test_template_renders_so_bash_and_the_collector_read_identical_values(tmp_path):
    """The collector reads .env with python-dotenv; docs/QUERYING.md `source`s
    it from bash. A value the two parse differently is a value one of them gets
    wrong, silently."""
    template = render_env.TEMPLATE_PATH.read_text()
    secrets = {ref: FAKE_SECRETS.get(ref, "fake-" + ref.rsplit("/", 1)[-1])
               for ref in re.findall(r"=(op://.*)$", template, re.M)}
    rendered = render_env.render(template, fake_reader(secrets))
    env_file = tmp_path / ".env"
    env_file.write_text(rendered)

    collector = parse(rendered)
    assert collector, "the rendered template parsed to nothing"
    assert bash_values(env_file, collector) == collector


def test_template_wu_api_key_is_rendered_from_its_1password_item():
    """1Password is the only copy of the key; the template holds a reference."""
    values = dict(
        re.findall(r"^([A-Z_][A-Z0-9_]*)=(.*)$", render_env.TEMPLATE_PATH.read_text(), re.M)
    )

    assert values.get("WU_API_KEY") == WU_API_KEY_REF


def test_template_rendered_is_a_complete_wunderground_collector_config():
    """Every setting the Weather Underground collector requires is in the
    template, so the first render after merge starts it rather than exiting 1."""
    from wunderground.config import Config

    template = render_env.TEMPLATE_PATH.read_text()
    secrets = {ref: FAKE_SECRETS.get(ref, "fake-" + ref.rsplit("/", 1)[-1])
               for ref in re.findall(r"=(op://.*)$", template, re.M)}
    rendered = parse(render_env.render(template, fake_reader(secrets)))

    config = Config.from_env(rendered)

    assert config.station_ids == ("KWASNOHO283",)
    assert config.api_key == FAKE_WU_API_KEY
    assert config.mqtt.host == "homeassistant.dbmob.nl"


# ── render() ────────────────────────────────────────────────────────────────


def test_render_replaces_each_reference_with_its_secret_single_quoted():
    rendered = render_env.render(SMALL_TEMPLATE, fake_reader())

    assert f"INFLUXDB_TOKEN='{FAKE_INFLUX_TOKEN}'\n" in rendered
    assert parse(rendered)["ECOWITT_MQTT_PASSWORD"] == FAKE_MQTT_PASSWORD
    assert "op://" not in "".join(
        line for line in rendered.splitlines(keepends=True) if not line.startswith("#")
    )


def test_render_copies_every_other_line_verbatim_under_a_do_not_edit_banner():
    rendered = render_env.render(SMALL_TEMPLATE, fake_reader())

    assert rendered.startswith(render_env.RENDERED_BANNER)
    body = rendered.removeprefix(render_env.RENDERED_BANNER).splitlines()
    template = SMALL_TEMPLATE.splitlines()
    secret = render_env.secret_keys(SMALL_TEMPLATE)

    def not_secret(lines):
        return [line for line in lines if line.split("=", 1)[0] not in secret]

    assert len(body) == len(template), "lines were added or lost"
    assert not_secret(body) == not_secret(template)


def test_render_secret_with_shell_and_dotenv_metacharacters_reads_back_exactly(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text(render_env.render(SMALL_TEMPLATE, fake_reader()))

    assert parse(env_file.read_text())["ECOWITT_MQTT_PASSWORD"] == FAKE_MQTT_PASSWORD
    assert bash_values(env_file, ["ECOWITT_MQTT_PASSWORD"]) == {
        "ECOWITT_MQTT_PASSWORD": FAKE_MQTT_PASSWORD
    }


@pytest.mark.parametrize(
    "bad_value, named",
    [
        ("it's", "single quote"),
        ("back\\slash", "backslash"),
        ("two\nlines", "line break"),
        ("", "empty"),
    ],
)
def test_render_refuses_a_secret_it_cannot_quote_for_both_parsers(bad_value, named):
    secrets = dict(FAKE_SECRETS, **{MQTT_PASSWORD_REF: bad_value})

    with pytest.raises(render_env.RenderError) as raised:
        render_env.render(SMALL_TEMPLATE, fake_reader(secrets))

    message = str(raised.value)
    assert "ECOWITT_MQTT_PASSWORD" in message and MQTT_PASSWORD_REF in message
    assert named in message
    if bad_value:
        assert bad_value not in message, "the error message leaked the secret"


def test_render_rejects_a_reference_op_cannot_parse_before_reading_any_secret():
    template = SMALL_TEMPLATE + "BROKEN_TOKEN=op://Homelab/NUT users (gregbo22)/password\n"
    reader = fake_reader()

    with pytest.raises(render_env.RenderError, match=r"BROKEN_TOKEN.*\(gregbo22\)"):
        render_env.render(template, reader)
    assert reader.calls == [], "read secrets before validating every reference"


def test_render_refuses_to_leave_an_unrendered_reference_behind():
    """A quoted reference is not recognised as one; it must not ship as a
    literal credential."""
    template = SMALL_TEMPLATE + f'QUOTED_TOKEN="{INFLUX_REF}"\n'

    with pytest.raises(render_env.RenderError, match="QUOTED_TOKEN"):
        render_env.render(template, fake_reader())


def test_secret_keys_are_the_keys_whose_template_value_is_a_reference():
    assert render_env.secret_keys(SMALL_TEMPLATE) == {"INFLUXDB_TOKEN", "ECOWITT_MQTT_PASSWORD"}


# ── main(): report, guards, ship, verify ────────────────────────────────────


def test_main_dry_run_reports_without_shipping_and_never_prints_a_secret():
    host = FakeHost(env="INFLUX_URL=http://old.dbmob.nl:8086\nINFLUXDB_TOKEN='stale-token-111'\n")

    status, out = run_main(["--dry-run"], host)

    assert status == 0
    assert host.writes == []
    assert "dry run" in out.lower()
    assert re.search(r"INFLUX_URL\s.*http://old\.dbmob\.nl:8086.*->.*http://docker20\.dbmob\.nl:8086", out)
    assert re.search(r"INFLUXDB_TOKEN\s.*secret, CHANGED", out)
    assert re.search(r"ECOWITT_MQTT_PASSWORD\s.*secret, added", out)
    for secret in (FAKE_INFLUX_TOKEN, FAKE_MQTT_PASSWORD, "stale-token-111"):
        assert secret not in out


def test_main_reports_an_unchanged_secret_as_unchanged():
    host = FakeHost(env=render_env.render(SMALL_TEMPLATE, fake_reader()).replace(
        "http://docker20.dbmob.nl:8086", "http://old.dbmob.nl:8086"))

    status, out = run_main(["--dry-run"], host)

    assert status == 0
    assert re.search(r"INFLUXDB_TOKEN\s.*secret, unchanged", out)


def test_main_refuses_to_drop_a_key_the_host_has_and_ships_nothing():
    """observethis lost TUNNEL_TOKEN this way: a wholesale render silently
    drops any key the template does not know about."""
    current = render_env.render(SMALL_TEMPLATE, fake_reader()) + "HAND_ADDED_KEY=1\n"
    host = FakeHost(env=current)

    status, out = run_main([], host)

    assert status == 1
    assert host.writes == []
    assert "HAND_ADDED_KEY" in out


def test_main_drops_a_key_only_when_told_to_by_name():
    current = render_env.render(SMALL_TEMPLATE, fake_reader()) + "RETIRED_KEY=1\n"
    host = FakeHost(env=current)

    status, _ = run_main(["--allow-drop", "RETIRED_KEY"], host)

    assert status == 0
    assert len(host.writes) == 1 and "RETIRED_KEY" not in host.writes[0]


def test_main_ships_nothing_when_the_host_already_matches():
    host = FakeHost(env=render_env.render(SMALL_TEMPLATE, fake_reader()))

    status, out = run_main([], host)

    assert status == 0
    assert host.writes == []
    assert "already matches" in out


def test_main_ships_a_first_render_to_a_host_with_no_env_yet():
    host = FakeHost(env=None)

    status, out = run_main([], host)

    assert status == 0
    assert host.writes == [render_env.render(SMALL_TEMPLATE, fake_reader())]
    assert "verified" in out


def test_main_fails_when_the_file_read_back_is_not_what_was_shipped():
    host = FakeHost(env=None, corrupt_read_back=True)

    status, out = run_main([], host)

    assert status == 1
    assert "verified" not in out


def test_main_fails_when_the_shipped_file_is_readable_by_others():
    host = FakeHost(env=None, mode="-rw-r--r--")

    status, out = run_main([], host)

    assert status == 1
    assert "-rw-r--r--" in out


def test_main_contacts_no_host_when_a_secret_cannot_be_read():
    host = FakeHost(env="untouched")

    def failing_reader(ref):
        raise render_env.RenderError(f"cannot read {ref}\n  op said: [ERROR] item not found")

    out = io.StringIO()
    status = render_env.main([], read_secret=failing_reader, host=host,
                             template_text=SMALL_TEMPLATE, stdout=out, stderr=out)

    assert status == 1
    assert (host.reads, host.writes) == (0, [])
    assert "item not found" in out.getvalue()


# ── end to end: the real script, fake `op` and fake `ssh` ─────────────────


@pytest.fixture
def doubles(tmp_path):
    """A fake `op` and a fake `ssh`. The fake ssh runs the remote command for
    real, in a sandbox HOME, so the shell the script sends to the Pi is tested
    too, not just the Python around it."""
    bin_dir = tmp_path / "bin"
    log_dir = tmp_path / "log"
    home = tmp_path / "home"
    for directory in (bin_dir, log_dir, home / "repos" / "sensors"):
        directory.mkdir(parents=True)

    (bin_dir / "op").write_text(f"""#!/bin/bash
printf '%s\\n' "$*" >> "{log_dir}/op-argv"
[ "$1" = read ] || {{ echo "[ERROR] fake op: unsupported command $1" >&2; exit 1; }}
case "$2" in
  '{INFLUX_REF}')        printf '%s\\n' '{FAKE_INFLUX_TOKEN}' ;;
  '{MQTT_USERNAME_REF}') printf '%s\\n' '{FAKE_MQTT_USERNAME}' ;;
  '{MQTT_PASSWORD_REF}') printf '%s\\n' '{FAKE_MQTT_PASSWORD}' ;;
  '{WU_API_KEY_REF}')    printf '%s\\n' '{FAKE_WU_API_KEY}' ;;
  *) echo "[ERROR] \\"$2\\" isn't an item in the vault" >&2; exit 1 ;;
esac
""")
    (bin_dir / "ssh").write_text(f"""#!/bin/bash
printf '%s\\n' "$*" >> "{log_dir}/ssh-argv"
HOME="{home}" exec /bin/bash -c "${{@: -1}}"
""")
    for tool in ("op", "ssh"):
        (bin_dir / tool).chmod(0o755)

    env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}", OP_BIN=str(bin_dir / "op"))
    return {"env": env, "log": log_dir, "env_file": home / "repos" / "sensors" / ".env",
            "bin": bin_dir}


def run_script(doubles, *args):
    return subprocess.run(
        [sys.executable, str(RENDER_SCRIPT), "--host", "fake-host.invalid", *args],
        capture_output=True, text=True, env=doubles["env"], timeout=60,
    )


def test_script_end_to_end_installs_a_private_env_the_collector_can_read(doubles):
    result = run_script(doubles)

    assert result.returncode == 0, result.stdout + result.stderr
    env_file = doubles["env_file"]
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
    values = dotenv_values(env_file)
    assert values["INFLUXDB_TOKEN"] == FAKE_INFLUX_TOKEN
    assert values["ECOWITT_MQTT_USERNAME"] == FAKE_MQTT_USERNAME
    assert values["ECOWITT_MQTT_PASSWORD"] == FAKE_MQTT_PASSWORD, "op's trailing newline leaked in"
    assert values["WU_API_KEY"] == FAKE_WU_API_KEY
    assert [p.name for p in env_file.parent.iterdir()] == [".env"], "left a temp file behind"


def test_script_end_to_end_never_puts_a_secret_in_a_command_line(doubles):
    result = run_script(doubles)

    assert result.returncode == 0, result.stdout + result.stderr
    argv = (doubles["log"] / "ssh-argv").read_text() + (doubles["log"] / "op-argv").read_text()
    for secret in (FAKE_INFLUX_TOKEN, FAKE_MQTT_PASSWORD, FAKE_WU_API_KEY):
        assert secret not in argv, "a secret was visible in ps"
        assert secret not in result.stdout + result.stderr


def test_script_end_to_end_dry_run_leaves_the_host_file_alone(doubles):
    doubles["env_file"].write_text("INFLUXDB_TOKEN='live-token'\n")
    before = doubles["env_file"].read_text()

    result = run_script(doubles, "--dry-run")

    assert result.returncode == 0, result.stdout + result.stderr
    assert doubles["env_file"].read_text() == before


def test_script_end_to_end_reports_op_s_own_error_and_touches_no_host(doubles):
    op_error = '[ERROR] "Mosquitto ecowitt" is not an item in the "Homelab" vault'
    (doubles["bin"] / "op").write_text(f"#!/bin/bash\necho '{op_error}' >&2\nexit 1\n")

    result = run_script(doubles)

    assert result.returncode == 1
    assert op_error in result.stderr
    assert not (doubles["log"] / "ssh-argv").exists(), "contacted the host after op failed"
