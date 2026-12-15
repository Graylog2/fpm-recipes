"""The public Graylog package repository and the graylog-<line>-repository package."""

import re
from pathlib import Path

import pytest
import requests

from .cell import Cell
from .matrix import UpgradeFrom
from .packages import PackageFile, PackageManager, find_package, newest_older_version, package_files

REPO_PACKAGE_URL = "https://packages.graylog2.org/repo/packages/graylog-{line}-repository_latest.{family}"

_REPO_PACKAGE_NAME_RE = re.compile(r"^graylog-(?P<line>\d+\.\d+)-repository$")

# Files of the graylog-<line>-repository package, by package family.
SOURCE_FILE = {"deb": "/etc/apt/sources.list.d/graylog.list", "rpm": "/etc/yum.repos.d/graylog.repo"}
KEY_FILE = {"deb": "/usr/share/keyrings/graylog-archive-keyring.gpg", "rpm": "/etc/pki/rpm-gpg/RPM-GPG-KEY-graylog"}


def repository_package_name(line: str) -> str:
    return f"graylog-{line}-repository"


def repository_line(name: str) -> str:
    """The Graylog line of a repository package, e.g. "7.3" for graylog-7.3-repository.

    Its version ("1-1") doesn't say, unlike the other packages' versions.
    """
    m = _REPO_PACKAGE_NAME_RE.match(name)
    if m is None:
        raise ValueError(f"{name} is not a graylog-<line>-repository package")
    return m["line"]


def find_repository_package(pkg_dir: str | Path, family: str) -> PackageFile | None:
    """The graylog-<line>-repository package file under test, or None if there is none.

    The line isn't known up front; packages of more than one line are an error.
    """
    names = {f.name for f in package_files(pkg_dir, family) if _REPO_PACKAGE_NAME_RE.match(f.name)}
    if len(names) > 1:
        raise RuntimeError(
            f"Repository packages of several lines in {pkg_dir} ({', '.join(sorted(names))}). "
            "Remove the others or use --pkg-dir with only the packages to test."
        )
    return find_package(pkg_dir, family, names.pop()) if names else None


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


def previous_release(pm: PackageManager, name: str, built: str, upgrade_from: UpgradeFrom) -> str:
    """The release of `name` to upgrade from: pinned, or the newest one older than `built`.

    `built` is the version of the package under test. Skips the step if the
    repository has no release older than that.
    """
    version = upgrade_from.version or newest_older_version(pm, name, built)
    if version is None:
        pytest.skip(f"no {name} release older than {built} in the {upgrade_from.line} repository")
    if not pm.version_lt(version, built):
        pytest.skip(f"pinned {name} {version} is not older than {built}")
    return version
