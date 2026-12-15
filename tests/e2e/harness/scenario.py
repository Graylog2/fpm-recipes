"""Lifecycle of the class-scoped cell used by a scenario."""

import re
from collections.abc import Iterator
from pathlib import Path

import pytest

from . import SUITE_DIR, matrix
from .cell import Backend, Cell
from .matrix import UpgradeFrom
from .packages import find_package


def open_cell(
    request: pytest.FixtureRequest, name: str, backend: Backend | None, line: str, systemd: bool = True
) -> Iterator[Cell]:
    """Generator for class-scoped cell fixtures: up, yield, artifacts, down.

    `systemd=False` starts the hosts without systemd as PID 1, see Cell.
    """
    config = request.config
    os_config: matrix.OsConfig = request.getfixturevalue("os_config")
    request.getfixturevalue("host_ready")

    safe_name = re.sub(r"[^a-z0-9-]+", "-", f"{os_config.name}-{name}".lower()).strip("-")
    pkg_dir: Path = request.getfixturevalue("pkg_dir")
    cell = Cell(safe_name, os_config.name, pkg_dir, matrix.line_config(line), backend, systemd)
    try:
        cell.up()
    except Exception:
        cell.failed = True
        _finish(cell, config)
        raise
    yield cell
    _finish(cell, config)


def _finish(cell: Cell, config: pytest.Config) -> None:
    cell.collect_artifacts(Path(config.getoption("--artifacts-dir")) / cell.project, extra_files=cell.pm_logs)
    if cell.failed and config.getoption("--keep"):
        profiles = cell.backend or "''"
        files = " ".join(f"-f {path}" for path in cell.compose_files)
        compose = (
            f"E2E_OS={cell.env['E2E_OS']} COMPOSE_PROFILES={profiles} "
            f"docker compose {files} --project-directory {SUITE_DIR} -p {cell.project}"
        )
        try:
            hosts = cell.systemd_services()
        except Exception:  # noqa: BLE001 - only for the hint
            hosts = ["graylog"]
        inspect = "".join(f"  {compose} exec {service} bash\n" for service in hosts)
        print(f"\n[e2e] Keeping failed cell. Inspect with:\n{inspect}Remove with:\n  {compose} down -v")
    else:
        cell.down()


def upgrade_parameters(
    config: pytest.Config, packages: list[str]
) -> tuple[list[tuple[str, UpgradeFrom | None]], list[str]]:
    """(package, upgrade_from) parameters and their ids for upgrade scenarios.

    One per package and `upgrade_from` entry of the Graylog line of its build.
    Without a package file the scenario is skipped by the package_file
    fixture. Configuration errors (unknown OS or line, several package files)
    are left to the fixtures too, so they fail that scenario only instead of
    aborting the collection of the whole session.
    """
    os_name = config.getoption("--os")
    pkg_dir = Path(config.getoption("--pkg-dir"))
    params: list[tuple[str, UpgradeFrom | None]] = []
    ids: list[str] = []
    for package in packages:
        sources: tuple[UpgradeFrom | None, ...] = (None,)
        if os_name and pkg_dir.is_dir():
            try:
                found = find_package(pkg_dir, matrix.os_config(os_name).family, package)
                if found:
                    sources = matrix.line_config(found.line).upgrade_from
            except (RuntimeError, ValueError):
                pass
        for source in sources:
            params.append((package, source))
            ids.append(f"{package}-{source.id if source else 'no-package'}")
    return params, ids
