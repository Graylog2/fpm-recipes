"""The public Graylog package repository (packages.graylog2.org)."""

from pathlib import Path

import pytest
import requests

from .cell import Cell
from .matrix import UpgradeFrom
from .packages import PackageFile, PackageManager, newest_older_version

REPO_PACKAGE_URL = "https://packages.graylog2.org/repo/packages/graylog-{line}-repository_latest.{family}"


def download_repository_package(line: str, family: str, dest_dir: str | Path) -> Path | None:
    """Downloads the graylog-<line>-repository package, as the docs instruct.

    Returns the local path, or None if there is no repository for the line.
    """
    url = REPO_PACKAGE_URL.format(line=line, family=family)
    dest = Path(dest_dir) / Path(url).name
    if dest.exists():
        return dest
    resp = requests.get(url, timeout=60)
    if resp.status_code in (403, 404):
        return None
    resp.raise_for_status()
    dest.write_bytes(resp.content)
    return dest


def install_repository(cell: Cell, service: str, pm: PackageManager, path: Path) -> None:
    """Installs a downloaded repository package on a host and fetches the package lists."""
    pm.install_https_prerequisites()
    pm.install(cell.copy_to(service, path))
    pm.refresh()


def previous_release(pm: PackageManager, package_file: PackageFile, upgrade_from: UpgradeFrom) -> str:
    """The release of the package to upgrade from: pinned, or the newest older one.

    Skips the step if the repository has no release older than the build.
    """
    name, built = package_file.name, package_file.version
    version = upgrade_from.version or newest_older_version(pm, name, built)
    if version is None:
        pytest.skip(f"no {name} release older than {built} in the {upgrade_from.line} repository")
    if not pm.version_lt(version, built):
        pytest.skip(f"pinned {name} {version} is not older than {built}")
    return version
