#!/usr/bin/env python3
"""Print COPY sources that must exist in a Docker build context."""

import argparse
import json
import re
import shlex
import sys

_FLAG_RE = re.compile(r"^--([A-Za-z0-9_-]+)(?:=(\S+))?\s*")
_FLAGS_WITH_SEPARATE_VALUE = {"from", "chown", "chmod"}


def _logical_lines(handle):
    pending = ""
    for raw in handle:
        line = raw.rstrip("\r\n")
        stripped = line.strip()
        if not pending and (not stripped or stripped.startswith("#")):
            continue
        pending = f"{pending} {stripped}" if pending else stripped
        if pending.endswith("\\"):
            pending = pending[:-1].rstrip()
            continue
        yield pending
        pending = ""
    if pending:
        yield pending


def _strip_flags(rest):
    flags = []
    rest = rest.lstrip()
    while rest.startswith("--"):
        match = _FLAG_RE.match(rest)
        if match is None:
            raise ValueError("malformed COPY option")
        name = match.group(1)
        value = match.group(2)
        rest = rest[match.end() :]
        if value is None and name in _FLAGS_WITH_SEPARATE_VALUE:
            value, _, rest = rest.partition(" ")
            rest = rest.lstrip()
            if not value:
                raise ValueError(f"--{name} requires a value")
        flags.append((name, value))
    return flags, rest


def _parse_copy_arguments(rest):
    if rest.startswith("["):
        try:
            value = json.loads(rest)
        except json.JSONDecodeError as exc:
            raise ValueError(f"invalid JSON COPY arguments: {exc}") from exc
        if (
            not isinstance(value, list)
            or not value
            or not all(isinstance(item, str) for item in value)
        ):
            raise ValueError("JSON COPY arguments must be a non-empty list of strings")
        return value
    return shlex.split(rest, posix=True)


def copy_sources(handle):
    """Yield build-context sources from COPY instructions in a Dockerfile."""
    for line in _logical_lines(handle):
        parts = line.split(None, 1)
        if len(parts) != 2 or parts[0].upper() != "COPY":
            continue
        try:
            flags, rest = _strip_flags(parts[1])
            arguments = _parse_copy_arguments(rest)
        except ValueError as exc:
            raise ValueError(f"{line}: {exc}") from exc
        if any(name == "from" for name, _ in flags):
            continue
        if len(arguments) < 2:
            raise ValueError(
                f"{line}: COPY requires at least one source and one destination"
            )
        yield from arguments[:-1]


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("dockerfile")
    args = parser.parse_args(argv)

    try:
        with open(args.dockerfile, encoding="utf-8") as handle:
            for source in copy_sources(handle):
                print(source)
    except OSError as exc:
        print(f"{args.dockerfile}: {exc}", file=sys.stderr)
        return 2
    except ValueError as exc:
        print(f"{args.dockerfile}: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
