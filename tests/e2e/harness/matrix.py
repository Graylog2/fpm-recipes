"""Access to matrix.yml."""

from dataclasses import dataclass
from typing import Any

import yaml

from . import SUITE_DIR


@dataclass(frozen=True)
class OsConfig:
    name: str
    family: str  # "deb" or "rpm"


@dataclass(frozen=True)
class UpgradeFrom:
    line: str
    version: str | None = None  # None: latest release of the line

    @property
    def id(self) -> str:
        return f"from-{self.line}" + (f"-{self.version}" if self.version else "")


@dataclass(frozen=True)
class LineConfig:
    line: str
    mongodb: str
    opensearch: str
    upgrade_from: tuple[UpgradeFrom, ...]


def _load() -> dict[str, Any]:
    with open(SUITE_DIR / "matrix.yml") as f:
        data: dict[str, Any] = yaml.safe_load(f)
    return data


def os_config(name: str) -> OsConfig:
    oses = _load()["os"]
    if name not in oses:
        raise ValueError(f"Unknown OS {name!r}, known: {', '.join(sorted(oses))}")
    return OsConfig(name=name, family=oses[name]["family"])


def line_config(line: str) -> LineConfig:
    lines = _load()["lines"]
    if line not in lines:
        raise ValueError(f"Graylog line {line!r} missing in matrix.yml, known: {', '.join(sorted(lines))}")
    entry = lines[line]
    return LineConfig(
        line=line,
        mongodb=str(entry["mongodb"]),
        opensearch=str(entry["opensearch"]),
        upgrade_from=tuple(_upgrade_from(e) for e in entry.get("upgrade_from", ())),
    )


def _upgrade_from(entry: object) -> UpgradeFrom:
    """`"7.2"` means the latest 7.2 release, `{"7.2": "7.2.1-1"}` pins one."""
    if isinstance(entry, dict):
        ((line, version),) = entry.items()
        return UpgradeFrom(line=str(line), version=str(version))
    return UpgradeFrom(line=str(entry))
