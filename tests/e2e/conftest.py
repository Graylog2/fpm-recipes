"""Shared fixtures and hooks for the OS package end-to-end tests. See DESIGN.md."""

import os
from collections.abc import Generator
from pathlib import Path
from typing import Literal

import pytest

from harness import SUITE_DIR, matrix, preflight
from harness.cell import Cell, build_images
from harness.packages import PackageFile, PackageManager, find_package

REPO_DIR = SUITE_DIR.parent.parent


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("e2e", "OS package end-to-end tests")
    group.addoption("--os", default=os.environ.get("E2E_OS"), help="OS to test on, see matrix.yml (env: E2E_OS)")
    group.addoption(
        "--pkg-dir",
        default=os.environ.get("E2E_PKG_DIR", str(REPO_DIR / "target")),
        help="Directory with the packages under test (env: E2E_PKG_DIR, default: target/)",
    )
    group.addoption("--keep", action="store_true", help="Don't tear down the containers of failed scenarios")
    group.addoption(
        "--artifacts-dir", default=str(SUITE_DIR / "artifacts"), help="Where logs of each scenario are stored"
    )


# --- Scenario steps ---------------------------------------------------------
#
# A scenario is a test class marked "incremental". Its test methods are steps
# that run in order against one class-scoped cell. Steps marked "action"
# change the system (install, start, upgrade, remove, ...). When an action
# fails, the remaining steps are xfailed because they depend on it; when an
# action skips (e.g. no release to upgrade from), they are skipped too.
# Other steps only inspect the system, so their failures don't block later
# steps and one run reports all regressions.

ScenarioKey = tuple[str, tuple[int, ...]]

_blocked: dict[ScenarioKey, tuple[Literal["xfail", "skip"], str]] = {}  # key -> (kind, reason)


def _scenario_key(item: pytest.Function) -> ScenarioKey:
    indices = tuple(item.callspec.indices.values()) if hasattr(item, "callspec") else ()
    return str(item.cls), indices


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(
    item: pytest.Item, call: pytest.CallInfo[None]
) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    report = yield
    if not isinstance(item, pytest.Function) or "incremental" not in item.keywords:
        return report
    step = item.originalname or item.name
    if report.failed:
        cell = item.funcargs.get("cell")
        if isinstance(cell, Cell):
            cell.failed = True
        # A failing fixture setup blocks the rest like a failed action.
        if "action" in item.keywords or report.when == "setup":
            _blocked.setdefault(_scenario_key(item), ("xfail", f"previous action failed: {step}"))
    elif report.skipped and "action" in item.keywords and call.when == "call":
        reason = str(call.excinfo.value) if call.excinfo else "skipped"
        _blocked.setdefault(_scenario_key(item), ("skip", f"{step} skipped: {reason}"))
    return report


def pytest_runtest_setup(item: pytest.Item) -> None:
    if isinstance(item, pytest.Function) and "incremental" in item.keywords:
        blocked = _blocked.get(_scenario_key(item))
        if blocked is not None:
            kind, reason = blocked
            if kind == "xfail":
                pytest.xfail(reason)
            pytest.skip(reason)


# --- Fixtures ---------------------------------------------------------------


@pytest.fixture(scope="session")
def os_config(pytestconfig: pytest.Config) -> matrix.OsConfig:
    name = pytestconfig.getoption("--os")
    if not name:
        pytest.exit("No OS selected, use --os <name> or E2E_OS (see matrix.yml)", returncode=4)
    return matrix.os_config(name)


@pytest.fixture(scope="session")
def pkg_dir(pytestconfig: pytest.Config) -> Path:
    path = Path(pytestconfig.getoption("--pkg-dir")).resolve()
    if not path.is_dir():
        pytest.exit(f"Package directory {path} does not exist", returncode=4)
    return path


@pytest.fixture(scope="session")
def host_ready(os_config: matrix.OsConfig) -> None:
    found = preflight.problems()
    if found:
        pytest.exit("Host requirements not met:\n  - " + "\n  - ".join(found), returncode=4)
    build_images(os_config.name)


@pytest.fixture(scope="session")
def repo_package_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Where downloaded graylog-<line>-repository packages are cached."""
    return tmp_path_factory.mktemp("repository-packages")


@pytest.fixture(scope="class")
def package_file(os_config: matrix.OsConfig, pkg_dir: Path, package: str) -> PackageFile:
    """The package file under test for the class parameter `package`."""
    found = find_package(pkg_dir, os_config.family, package)
    if found is None:
        pytest.skip(f"No {package} {os_config.family} package in {pkg_dir}")
    return found


@pytest.fixture(scope="class")
def pm(cell: Cell, os_config: matrix.OsConfig) -> PackageManager:
    """The package manager of the "graylog" host."""
    manager = PackageManager.for_family(os_config.family, cell.host("graylog"))
    cell.pm_logs = manager.log_files()
    return manager
