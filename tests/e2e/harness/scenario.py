"""Lifecycle of the class-scoped cell used by a scenario."""

import re
from collections.abc import Iterator
from pathlib import Path

import pytest

from . import SUITE_DIR, matrix
from .cell import Backend, Cell


def open_cell(request: pytest.FixtureRequest, name: str, backend: Backend, line: str) -> Iterator[Cell]:
    """Generator for class-scoped cell fixtures: up, yield, artifacts, down."""
    config = request.config
    os_config: matrix.OsConfig = request.getfixturevalue("os_config")
    request.getfixturevalue("host_ready")

    safe_name = re.sub(r"[^a-z0-9-]+", "-", f"{os_config.name}-{name}".lower()).strip("-")
    pkg_dir: Path = request.getfixturevalue("pkg_dir")
    cell = Cell(safe_name, os_config.name, pkg_dir, matrix.line_config(line), backend)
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
        compose = (
            f"E2E_OS={cell.env['E2E_OS']} COMPOSE_PROFILES={cell.backend} "
            f"docker compose -f {SUITE_DIR}/compose.yaml -p {cell.project}"
        )
        try:
            hosts = cell.systemd_services()
        except Exception:  # noqa: BLE001 - only for the hint
            hosts = ["graylog"]
        inspect = "".join(f"  {compose} exec {service} bash\n" for service in hosts)
        print(f"\n[e2e] Keeping failed cell. Inspect with:\n{inspect}Remove with:\n  {compose} down -v")
    else:
        cell.down()
