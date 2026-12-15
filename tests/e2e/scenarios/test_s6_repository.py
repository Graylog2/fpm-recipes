"""S6: the graylog-<line>-repository package from the build.

Only the "graylog" host starts (no backend). Two scenarios:

- Fresh install: the repository definition and key are installed with the
  right content and permissions, the package lists refresh with them, and
  remove/purge clean up.
- Line switch: installing the build over the published repository package of
  an older line (every other line in the matrix's `upgrade_from`), as
  customers do before upgrading Graylog, replaces it and points the package
  manager at the new line.

The package lists are only refreshed if the line's repository is published
(its repository package exists on packages.graylog2.org); before a line's
first release only the files are checked.

On deb, `ca-certificates` is installed before the repository package, as in
the other scenarios: the package uses an https source but doesn't depend on
it (known, accepted).
"""

import configparser
from collections.abc import Iterator
from pathlib import Path

import pytest
from testinfra.host import Host

from harness import matrix
from harness.cell import Cell
from harness.matrix import OsConfig
from harness.packages import CONFFILE_COPY_SUFFIXES, PackageFile, PackageManager, run
from harness.repository import (
    KEY_FILE,
    SOURCE_FILE,
    download_repository_package,
    find_repository_package,
    install_repository,
    repository_line,
    repository_package_name,
)
from harness.scenario import open_cell
from harness.server import assert_mode

PROBE_PACKAGE = "graylog-server"
"""A package every line's repository publishes, to check what the package manager sees."""


# --- Fixtures ---------------------------------------------------------------


@pytest.fixture(scope="module")
def repository_file(os_config: OsConfig, pkg_dir: Path) -> PackageFile:
    found = find_repository_package(pkg_dir, os_config.family)
    if found is None:
        pytest.skip(f"No graylog-<line>-repository {os_config.family} package in {pkg_dir}")
    return found


@pytest.fixture(scope="module")
def line(repository_file: PackageFile) -> str:
    return repository_line(repository_file.name)


@pytest.fixture(scope="module")
def published(os_config: OsConfig, line: str, repo_package_dir: Path) -> bool:
    """Whether the build's line has a published repository."""
    return download_repository_package(line, os_config.family, repo_package_dir) is not None


@pytest.fixture(scope="class")
def host(cell: Cell) -> Host:
    return cell.host("graylog")


# --- Checks shared by both scenarios ----------------------------------------


def assert_source_for_line(host: Host, family: str, line: str) -> None:
    """The repository definition points at `line` and is checked with the package's key."""
    source = SOURCE_FILE[family]
    assert_mode(host, source, 0o644, "root", "root")
    content = host.file(source).content_string
    if family == "deb":
        want = f"deb [signed-by={KEY_FILE[family]}] https://downloads.graylog.org/repo/debian/ stable {line}"
        assert content.splitlines() == [want], f"{source}:\n{content}"
        return
    parser = configparser.ConfigParser(interpolation=None)
    parser.read_string(content)
    assert parser.sections() == ["graylog"], f"{source}:\n{content}"
    repo = parser["graylog"]
    assert repo.get("baseurl") == f"https://downloads.graylog.org/repo/el/stable/{line}/$basearch/"
    assert repo.get("gpgcheck") == "1"
    assert repo.get("gpgkey") == f"file://{KEY_FILE[family]}"


def assert_lists_line(pm: PackageManager, line: str) -> None:
    """After a refresh, the package manager offers releases of `line` only."""
    pm.refresh()
    versions = pm.available_versions(PROBE_PACKAGE)
    assert versions, f"no {PROBE_PACKAGE} versions after adding the repository"
    other = [v for v in versions if not v.startswith(f"{line}.")]
    assert other == [], f"{PROBE_PACKAGE} versions not of line {line}: {other}"


# --- S6a: fresh install -----------------------------------------------------


@pytest.fixture(scope="class")
def cell(request: pytest.FixtureRequest, line: str) -> Iterator[Cell]:
    yield from open_cell(request, "s6-fresh", None, line)


@pytest.mark.incremental
class TestRepositoryFreshInstall:
    @pytest.mark.action
    def test_install(self, pm: PackageManager, repository_file: PackageFile) -> None:
        pm.install_https_prerequisites()
        pm.install(repository_file.container_path)
        assert pm.installed_version(repository_file.name) == repository_file.version

    def test_source_file(self, host: Host, os_config: OsConfig, line: str) -> None:
        assert_source_for_line(host, os_config.family, line)

    def test_key_file(self, host: Host, os_config: OsConfig) -> None:
        # Readable by everyone: apt verifies as the unprivileged _apt user.
        assert_mode(host, KEY_FILE[os_config.family], 0o644, "root", "root")

    def test_key_imports(self, host: Host, os_config: OsConfig) -> None:
        # deb: apt checks the key on refresh (signed-by), see below.
        if os_config.family != "rpm":
            pytest.skip("apt checks the keyring when refreshing")
        run(host, f"rpm --import {KEY_FILE['rpm']}")
        keys = run(host, "rpm -q gpg-pubkey --qf '%{SUMMARY}\\n'").stdout
        assert "graylog" in keys.lower(), f"imported keys:\n{keys}"

    def test_package_lists_refresh(self, pm: PackageManager, line: str, published: bool) -> None:
        if not published:
            pytest.skip(f"the {line} repository isn't published yet: file checks only")
        assert_lists_line(pm, line)

    @pytest.mark.action
    def test_remove(self, pm: PackageManager, host: Host, repository_file: PackageFile, os_config: OsConfig) -> None:
        pm.remove(repository_file.name)
        assert pm.installed_version(repository_file.name) is None
        assert not host.file(KEY_FILE[os_config.family]).exists, "key left behind"
        if os_config.family == "rpm":
            assert not host.file(SOURCE_FILE["rpm"]).exists, "repository definition left behind"

    def test_package_lists_refresh_after_removal(self, pm: PackageManager, line: str, published: bool) -> None:
        # deb keeps the source file (a conffile) until the purge, but the key
        # is gone: the refresh must still work.
        if not published:
            pytest.skip(f"the {line} repository isn't published yet")
        pm.refresh()

    @pytest.mark.action
    def test_purge(self, pm: PackageManager, host: Host, repository_file: PackageFile, os_config: OsConfig) -> None:
        if os_config.family != "deb":
            pytest.skip("RPM has no purge")
        pm.purge(repository_file.name)
        source = SOURCE_FILE["deb"]
        for path in (source, *(source + suffix for suffix in CONFFILE_COPY_SUFFIXES)):
            assert not host.file(path).exists, f"{path} still exists after purge"
        pm.refresh()


# --- S6b: switch from an older line's published repository package ----------


def pytest_generate_tests(metafunc: pytest.Metafunc) -> None:
    """One line switch per older line in the build line's `upgrade_from`.

    Configuration errors are left to the fixtures (see upgrade_parameters).
    """
    if metafunc.cls is not TestRepositoryLineSwitch:
        return
    lines: list[str | None] = [None]
    os_name = metafunc.config.getoption("--os")
    pkg_dir = Path(metafunc.config.getoption("--pkg-dir"))
    if os_name and pkg_dir.is_dir():
        try:
            found = find_repository_package(pkg_dir, matrix.os_config(os_name).family)
            if found:
                build_line = repository_line(found.name)
                older = [u.line for u in matrix.line_config(build_line).upgrade_from if u.line != build_line]
                lines = list(dict.fromkeys(older)) or [None]
        except (RuntimeError, ValueError):
            pass
    ids = [f"from-{line}" if line else "no-older-line" for line in lines]
    metafunc.parametrize("from_line", lines, ids=ids, scope="class")


@pytest.mark.incremental
class TestRepositoryLineSwitch:
    @pytest.fixture(scope="class")
    @classmethod
    def cell(cls, request: pytest.FixtureRequest, line: str, from_line: str | None) -> Iterator[Cell]:
        # Takes from_line so each switch gets its own cell.
        yield from open_cell(request, f"s6-switch-from-{from_line}", None, line)

    @pytest.mark.action
    def test_install_published(
        self, cell: Cell, pm: PackageManager, os_config: OsConfig, from_line: str | None, repo_package_dir: Path
    ) -> None:
        if from_line is None:
            pytest.skip("no older line in upgrade_from (or no repository package built)")
        path = download_repository_package(from_line, os_config.family, repo_package_dir)
        if path is None:
            pytest.skip(f"no published {from_line} repository package")
        install_repository(cell, "graylog", pm, path)
        assert pm.installed_version(repository_package_name(from_line)) is not None

    @pytest.mark.action
    def test_install_build(self, pm: PackageManager, repository_file: PackageFile, from_line: str) -> None:
        pm.install(repository_file.container_path)
        assert pm.installed_version(repository_file.name) == repository_file.version
        assert pm.installed_version(repository_package_name(from_line)) is None, "older line's package still installed"

    def test_source_file(self, host: Host, os_config: OsConfig, line: str) -> None:
        assert_source_for_line(host, os_config.family, line)
        source = SOURCE_FILE[os_config.family]
        copies = [source + s for s in CONFFILE_COPY_SUFFIXES if host.file(source + s).exists]
        assert copies == [], f"copies of the repository definition left: {copies}"

    def test_key_file(self, host: Host, os_config: OsConfig) -> None:
        assert_mode(host, KEY_FILE[os_config.family], 0o644, "root", "root")

    def test_package_lists_refresh(self, pm: PackageManager, line: str, published: bool) -> None:
        if not published:
            pytest.skip(f"the {line} repository isn't published yet: file checks only")
        assert_lists_line(pm, line)

    @pytest.mark.action
    def test_purge_replaced_package(
        self, pm: PackageManager, host: Host, os_config: OsConfig, line: str, from_line: str
    ) -> None:
        # apt removes the replaced package, which keeps it in the
        # "config-files" state. Purging it must not delete the files the
        # new package took over (compare S5).
        if os_config.family != "deb":
            pytest.skip("RPM has no purge")
        old = repository_package_name(from_line)
        status = host.run(f"dpkg-query -W -f '${{db:Status-Status}}' {old}").stdout
        if status != "config-files":
            pytest.skip(f"{old} is {status or 'gone'}, nothing to purge")
        pm.purge(old)
        assert_source_for_line(host, os_config.family, line)
        assert host.file(KEY_FILE["deb"]).exists, "key deleted by purging the replaced package"
