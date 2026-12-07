"""Access to matrix.yml."""

from dataclasses import dataclass

import yaml

from . import SUITE_DIR


@dataclass(frozen=True)
class OsConfig:
    name: str
    family: str  # "deb" or "rpm"


@dataclass(frozen=True)
class LineConfig:
    line: str
    mongodb: str
    opensearch: str
    upgrade_from: tuple


def _load():
    with open(SUITE_DIR / "matrix.yml") as f:
        return yaml.safe_load(f)


def os_config(name):
    oses = _load()["os"]
    if name not in oses:
        raise ValueError(f"Unknown OS {name!r}, known: {', '.join(sorted(oses))}")
    return OsConfig(name=name, family=oses[name]["family"])


def line_config(line):
    lines = _load()["lines"]
    if line not in lines:
        raise ValueError(f"Graylog line {line!r} missing in matrix.yml, known: {', '.join(sorted(lines))}")
    entry = lines[line]
    return LineConfig(
        line=line,
        mongodb=str(entry["mongodb"]),
        opensearch=str(entry["opensearch"]),
        upgrade_from=tuple(entry.get("upgrade_from", ())),
    )
