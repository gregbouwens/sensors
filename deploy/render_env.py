"""Render officepi's .env from deploy/officepi.env.template and 1Password, ship
it to the Pi, and verify what landed.

Runs on the Mac. officepi never gets 1Password access: the Mac reads each
op:// reference in the template, renders the whole file in memory, and streams
it to the Pi over ssh's stdin. No secret is ever in a command line (visible in
`ps`) or in a file on the Mac. This is pattern B, render-and-ship, of the
homelab secrets rule (homelab/.claude/rules/secrets-rendering.md); 1Password is
needed only to deploy, never by the collectors at runtime.

Usage, from the repo root (python-dotenv comes from requirements-dev.txt):

    .venv/bin/python deploy/render_env.py --dry-run     # what would change
    .venv/bin/python deploy/render_env.py               # render, ship, verify
    .venv/bin/python deploy/render_env.py --allow-drop OLD_KEY

OP_BIN chooses the 1Password CLI: `op` (default) goes through the desktop app
and asks for approval; OP_BIN=op-sa uses the service account, which reads the
Homelab vault without a prompt.

Rotating a secret: change it at its source, update its 1Password item, re-run.
"""

from __future__ import annotations

import argparse
import io
import os
import re
import subprocess
import sys
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import Protocol, TextIO

from dotenv import dotenv_values

TEMPLATE_PATH = Path(__file__).resolve().parent / "officepi.env.template"
DEFAULT_HOST = "officepi.dbmob.nl"
# Relative to $HOME on the host: the remote shell expands it.
REMOTE_ENV_PATH = "repos/sensors/.env"
EXPECTED_MODE = "-rw-------"

OP_BIN_ENV = "OP_BIN"
DEFAULT_OP_BIN = "op"
SECRET_PREFIX = "op://"
REFERENCE_SEGMENTS = 3  # vault/item/field

RENDERED_BANNER = (
    "# Rendered by deploy/render_env.py from deploy/officepi.env.template and\n"
    "# 1Password. DO NOT EDIT BY HAND: the next render replaces this file.\n"
)

ASSIGNMENT = re.compile(r"^([A-Z_][A-Z0-9_]*)=(.*)$")
# `op` matches an item title literally and rejects characters it uses as
# syntax; parentheses are the trap (see the homelab secrets rule).
SAFE_REFERENCE_SEGMENT = re.compile(r"^[A-Za-z0-9 ._-]+$")
# A secret is written single-quoted: the one quoting python-dotenv and bash
# agree on, provided the value holds none of these. Each one either ends the
# value early or is read differently by the two parsers.
UNQUOTABLE = {
    "'": "a single quote",
    "\\": "a backslash",
    "\n": "a line break",
    "\r": "a carriage return",
}

# The remote commands. Each starts by naming the file; ssh runs them in the
# login shell on the Pi, so they stay POSIX sh.
_REMOTE_FILE = f'F="$HOME/{REMOTE_ENV_PATH}"'
MISSING_FILE_STATUS = 3
READ_COMMAND = f'{_REMOTE_FILE}; [ -f "$F" ] || exit {MISSING_FILE_STATUS}; cat "$F"'
# mktemp creates the file 0600 before a byte is written, and mv replaces .env
# in one step, so the 5-minute cron never reads a half-written file.
WRITE_COMMAND = (
    f'set -e; {_REMOTE_FILE}; T=$(mktemp "$F.render.XXXXXX"); '
    "trap 'rm -f \"$T\"' EXIT; "
    'cat > "$T"; chmod 600 "$T"; mv -f "$T" "$F"'
)
READ_BACK_COMMAND = f'{_REMOTE_FILE}; ls -l "$F" | cut -c1-10; cat "$F"'

ReadSecret = Callable[[str], str]


class RenderError(Exception):
    """The render cannot produce a file that is safe to ship."""


class Host(Protocol):
    def read_env(self) -> str | None: ...

    def write_env(self, content: str) -> None: ...

    def read_back(self) -> tuple[str, str]: ...


# ── rendering ───────────────────────────────────────────────────────────────


def _assignment(line: str) -> tuple[str, str] | None:
    match = ASSIGNMENT.match(line.rstrip("\r\n"))
    return (match.group(1), match.group(2)) if match else None


def _assignments(text: str) -> Iterator[tuple[str, str]]:
    for line in text.splitlines():
        assignment = _assignment(line)
        if assignment:
            yield assignment


def _reference(value: str) -> str | None:
    stripped = value.strip()
    return stripped if stripped.startswith(SECRET_PREFIX) else None


def secret_keys(template_text: str) -> frozenset[str]:
    """The keys whose template value is a 1Password reference."""
    return frozenset(key for key, value in _assignments(template_text) if _reference(value))


def _check_reference(key: str, reference: str) -> None:
    segments = reference.removeprefix(SECRET_PREFIX).split("/")
    if len(segments) != REFERENCE_SEGMENTS or not all(
        SAFE_REFERENCE_SEGMENT.match(segment) for segment in segments
    ):
        raise RenderError(
            f"{key}: {reference} is not a reference op can read. Want "
            "op://vault/item/field, each part only letters, digits, spaces, dots, "
            "underscores and hyphens (op rejects parentheses)."
        )


def _check_secret(key: str, reference: str, value: str) -> None:
    if not value:
        raise RenderError(f"{key}: {reference} is empty in 1Password")
    for character, name in UNQUOTABLE.items():
        if character in value:
            raise RenderError(
                f"{key}: the secret in {reference} contains {name}, which python-dotenv "
                "and bash would read differently. Regenerate it without one (letters "
                "and digits are always safe)."
            )


def render(template_text: str, read_secret: ReadSecret) -> str:
    """The template with every op:// reference replaced by its secret.

    Every reference is validated before any secret is read, and the result is
    refused if a reference survives it: a half-rendered file would put a
    literal "op://..." in front of InfluxDB as a token.
    """
    lines = template_text.splitlines(keepends=True)
    for line in lines:
        assignment = _assignment(line)
        if assignment and (reference := _reference(assignment[1])):
            _check_reference(assignment[0], reference)

    rendered = [RENDERED_BANNER]
    for line in lines:
        assignment = _assignment(line)
        if assignment and (reference := _reference(assignment[1])):
            key = assignment[0]
            value = read_secret(reference)
            _check_secret(key, reference, value)
            rendered.append(f"{key}='{value}'\n")
        else:
            rendered.append(line)
    text = "".join(rendered)

    for key, value in _assignments(text):
        if SECRET_PREFIX in value:
            raise RenderError(
                f"{key} still holds a 1Password reference after the render "
                f"({value.strip()}). Only a bare KEY=op://... line is read from "
                "1Password: remove the quotes."
            )
    return text


def op_reader(op_bin: str) -> ReadSecret:
    """Read a secret with `op read`, reporting op's own error verbatim."""

    def read(reference: str) -> str:
        try:
            result = subprocess.run(
                [op_bin, "read", reference], capture_output=True, text=True, check=False
            )
        except FileNotFoundError as error:
            raise RenderError(
                f"1Password CLI {op_bin!r} not found: install it, or point {OP_BIN_ENV} at it"
            ) from error
        if result.returncode != 0:
            raise RenderError(f"cannot read {reference}\n  op said: {result.stderr.strip()}")
        return result.stdout.removesuffix("\n")

    return read


# ── the host ────────────────────────────────────────────────────────────────


class SshHost:
    """officepi over ssh. Content travels on stdin, never in argv."""

    def __init__(self, host: str) -> None:
        self.host = host

    def _ssh(self, command: str, stdin: str | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["ssh", "-o", "BatchMode=yes", self.host, command],
            input=stdin, capture_output=True, text=True, check=False,
        )

    def _fail(self, action: str, result: subprocess.CompletedProcess) -> RenderError:
        return RenderError(
            f"cannot {action} ~/{REMOTE_ENV_PATH} on {self.host} "
            f"(exit {result.returncode}): {result.stderr.strip()}"
        )

    def read_env(self) -> str | None:
        result = self._ssh(READ_COMMAND)
        if result.returncode == MISSING_FILE_STATUS:
            return None
        if result.returncode != 0:
            raise self._fail("read", result)
        return result.stdout

    def write_env(self, content: str) -> None:
        result = self._ssh(WRITE_COMMAND, stdin=content)
        if result.returncode != 0:
            raise self._fail("write", result)

    def read_back(self) -> tuple[str, str]:
        result = self._ssh(READ_BACK_COMMAND)
        if result.returncode != 0:
            raise self._fail("read back", result)
        mode, _, content = result.stdout.partition("\n")
        return mode, content


# ── the report ──────────────────────────────────────────────────────────────


def _parse(text: str) -> dict[str, str | None]:
    """The values as the collectors see them: python-dotenv is what they use."""
    return dotenv_values(stream=io.StringIO(text))


def describe_changes(
    current: str | None, rendered: str, secrets: frozenset[str]
) -> tuple[list[str], list[str]]:
    """One line per key, plus the keys the host has and the render would drop.

    A secret's value is never shown, only whether it changed. A dropped key's
    value is never shown either: it could be a secret nobody declared.
    """
    old = _parse(current or "")
    new = _parse(rendered)
    width = max((len(key) for key in {*old, *new}), default=0)
    lines = []
    for key, value in new.items():
        secret = key in secrets
        if key not in old:
            status = "secret, added" if secret else f"added: {value!r}"
        elif old[key] == value:
            status = "secret, unchanged" if secret else "unchanged"
        else:
            status = "secret, CHANGED" if secret else f"{old[key]!r} -> {value!r}"
        lines.append(f"  {key:<{width}}  {status}")
    dropped = [key for key in old if key not in new]
    for key in dropped:
        lines.append(f"  {key:<{width}}  DROPPED: the host has it, the template does not")
    return lines, dropped


# ── main ────────────────────────────────────────────────────────────────────


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--host", default=DEFAULT_HOST, help=f"default: {DEFAULT_HOST}")
    parser.add_argument(
        "--dry-run", action="store_true", help="render and compare, ship nothing"
    )
    parser.add_argument(
        "--allow-drop", action="append", default=[], metavar="KEY",
        help="let the render remove KEY from the host's .env (repeatable)",
    )
    return parser.parse_args(argv)


def main(
    argv: Sequence[str] | None = None,
    *,
    read_secret: ReadSecret | None = None,
    host: Host | None = None,
    template_text: str | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    out = stdout or sys.stdout
    err = stderr or sys.stderr
    args = _parse_args(argv)
    target_name = f"{args.host}:~/{REMOTE_ENV_PATH}"
    try:
        template = TEMPLATE_PATH.read_text() if template_text is None else template_text
        reader = read_secret or op_reader(os.environ.get(OP_BIN_ENV, DEFAULT_OP_BIN))
        print("==> rendering from 1Password (approve the prompt if op asks)", file=out)
        rendered = render(template, reader)

        target = host or SshHost(args.host)
        print(f"==> comparing with {target_name}", file=out)
        current = target.read_env()
        report, dropped = describe_changes(current, rendered, secret_keys(template))
        print("\n".join(report), file=out)

        refused = sorted(set(dropped) - set(args.allow_drop))
        if refused:
            raise RenderError(
                f"refusing to ship: this would DROP {', '.join(refused)} from {target_name}. "
                "Add it to the template (a secret as an op:// reference), or pass "
                "--allow-drop KEY if it is meant to go."
            )
        if current == rendered:
            print(f"==> {target_name} already matches the render; nothing shipped", file=out)
            return 0
        if args.dry_run:
            print("==> dry run: nothing shipped", file=out)
            return 0

        print(f"==> shipping to {target_name}", file=out)
        target.write_env(rendered)
        mode, content = target.read_back()
        if content != rendered:
            raise RenderError(f"{target_name} does not hold what was shipped; check it by hand")
        if mode != EXPECTED_MODE:
            raise RenderError(f"{target_name} is {mode}, want {EXPECTED_MODE} (owner-only)")
        print(f"==> verified: {target_name} matches the render, mode {mode}", file=out)
        return 0
    except RenderError as error:
        print(f"ERROR: {error}", file=err)
        return 1


if __name__ == "__main__":
    sys.exit(main())
