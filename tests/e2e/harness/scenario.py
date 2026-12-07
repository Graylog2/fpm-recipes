"""Lifecycle of the class-scoped cell used by a scenario."""

import re
from pathlib import Path

from . import SUITE_DIR, matrix
from .cell import Cell


def open_cell(request, name, services, line):
    """Generator for class-scoped cell fixtures: up, yield, artifacts, down."""
    config = request.config
    os_config = request.getfixturevalue("os_config")
    request.getfixturevalue("host_ready")

    safe_name = re.sub(r"[^a-z0-9-]+", "-", f"{os_config.name}-{name}".lower()).strip("-")
    cell = Cell(safe_name, os_config.name, request.getfixturevalue("pkg_dir"),
                matrix.line_config(line), services)
    cell.failed = False
    try:
        cell.up()
    except Exception:
        cell.failed = True
        _finish(cell, config)
        raise
    yield cell
    _finish(cell, config)


def _finish(cell, config):
    cell.collect_artifacts(Path(config.getoption("--artifacts-dir")) / cell.project,
                           extra_files=getattr(cell, "pm_logs", ()))
    if cell.failed and config.getoption("--keep"):
        compose = f"E2E_OS={cell.env['E2E_OS']} docker compose -f {SUITE_DIR}/compose.yaml -p {cell.project}"
        print(f"\n[e2e] Keeping failed cell. Inspect with:\n"
              f"  {compose} exec graylog bash\n"
              f"Remove with:\n"
              f"  {compose} down -v")
    else:
        cell.down()
