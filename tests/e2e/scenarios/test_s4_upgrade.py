"""S4-S6: upgrade graylog-server/graylog-enterprise from a published release.

For every line in the matrix's `upgrade_from`, the newest release of that line
that is older than the package under test is installed from the public
repository (via the graylog-<line>-repository package, as documented),
configured, started and fed a message. Then the package under test is
installed over it, the service is restarted and the result is checked.

The steps run in order against one cell (graylog + mongodb + opensearch).
"""

from collections.abc import Iterator
from pathlib import Path
from typing import TypedDict

import pytest
from testinfra.host import Host

from harness import graylog, matrix
from harness.cell import Cell
from harness.matrix import OsConfig, UpgradeFrom
from harness.packages import PackageFile, PackageManager, find_package, newest_older_version, run
from harness.repository import download_repository_package
from harness.scenario import open_cell
from harness.server import (
    CONF,
    DATA_DIR,
    GROUP,
    LOG_DIR,
    NODE_ID,
    UNIT,
    USER,
    UUID_RE,
    assert_mode,
    assert_not_world_accessible,
    unexpected_errors,
    unit_properties,
    wait_for_api,
)

PACKAGES = ["graylog-server", "graylog-enterprise"]
CONFFILE_COPY_SUFFIXES = (".dpkg-dist", ".dpkg-old", ".dpkg-bak", ".dpkg-new", ".rpmnew", ".rpmsave", ".rpmorig")


class State(TypedDict, total=False):
    """Values shared between the steps of one scenario run."""

    previous_version: str
    password_secret: str
    api: graylog.Api
    input_id: str
    marker: str
    node_id: str


def pytest_generate_tests(metafunc: pytest.Metafunc) -> None:
    """One scenario per package and `upgrade_from` entry of its Graylog line."""
    if metafunc.cls is not TestUpgrade:
        return
    config = metafunc.config
    os_name = config.getoption("--os")
    pkg_dir = Path(config.getoption("--pkg-dir"))
    params: list[tuple[str, UpgradeFrom | None]] = []
    ids: list[str] = []
    for package in PACKAGES:
        # Without a package file the scenario is skipped by the package_file
        # fixture. Configuration errors (unknown OS or line, several package
        # files) are left to the fixtures too, so they fail this scenario
        # only instead of aborting the collection of the whole session.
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
    metafunc.parametrize(["package", "upgrade_from"], params, ids=ids, scope="class")


@pytest.fixture(scope="class")
def cell(request: pytest.FixtureRequest, package_file: PackageFile, upgrade_from: UpgradeFrom | None) -> Iterator[Cell]:
    # Raises the configuration error that pytest_generate_tests left for later.
    matrix.line_config(package_file.line)
    assert upgrade_from is not None
    yield from open_cell(
        request, f"s4-{package_file.name}-{upgrade_from.id}", ["graylog", "mongodb", "opensearch"], package_file.line
    )


@pytest.fixture(scope="class")
def host(cell: Cell) -> Host:
    return cell.host("graylog")


@pytest.fixture(scope="class")
def state(package: str, upgrade_from: UpgradeFrom) -> State:
    """One per scenario run."""
    return State()


@pytest.fixture(scope="session")
def repo_package_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("repository-packages")


@pytest.mark.incremental
class TestUpgrade:
    @pytest.mark.action
    def test_install_repository(
        self,
        cell: Cell,
        pm: PackageManager,
        os_config: OsConfig,
        package: str,
        upgrade_from: UpgradeFrom,
        repo_package_dir: Path,
    ) -> None:
        path = download_repository_package(upgrade_from.line, os_config.family, repo_package_dir)
        if path is None:
            pytest.skip(f"no repository package for Graylog {upgrade_from.line}")
        pm.install_https_prerequisites()
        pm.install(cell.copy_to("graylog", path))
        pm.refresh()
        # Distinguishes a broken repository setup from "nothing older to upgrade from".
        assert pm.available_versions(package), f"the Graylog {upgrade_from.line} repository offers no {package} package"

    @pytest.mark.action
    def test_install_previous_release(
        self, pm: PackageManager, package_file: PackageFile, upgrade_from: UpgradeFrom, state: State
    ) -> None:
        name, built = package_file.name, package_file.version
        version = upgrade_from.version or newest_older_version(pm, name, built)
        if version is None:
            pytest.skip(f"no {name} release older than {built} in the {upgrade_from.line} repository")
        if not pm.version_lt(version, built):
            pytest.skip(f"pinned {name} {version} is not older than {built}")
        pm.install_version(name, version)
        assert pm.installed_version(name) == version
        state["previous_version"] = version

    @pytest.mark.action
    def test_configure_and_start(self, cell: Cell, host: Host, state: State) -> None:
        settings = graylog.configure_server(cell, elasticsearch_hosts="http://opensearch:9200")
        state["password_secret"] = settings["password_secret"]
        run(host, f"systemctl enable --now {UNIT}")
        state["api"] = wait_for_api(cell, host)

    @pytest.mark.action
    def test_ingest_message(self, cell: Cell, state: State) -> None:
        api = state["api"]
        state["input_id"] = api.create_gelf_tcp_input()
        state["marker"] = marker = graylog.new_marker()
        address, port = cell.port("graylog", graylog.GELF_PORT)
        graylog.send_gelf_tcp(address, port, "e2e_marker", marker)
        api.find_message("e2e_marker", marker)

    def test_record_node_id(self, host: Host, state: State) -> None:
        node_id = host.file(NODE_ID).content_string.strip()
        assert UUID_RE.match(node_id), f"unexpected node-id {node_id!r}"
        state["node_id"] = node_id

    @pytest.mark.action
    def test_upgrade(self, pm: PackageManager, package_file: PackageFile) -> None:
        pm.upgrade_from_file(package_file.container_path)
        assert pm.installed_version(package_file.name) == package_file.version

    @pytest.mark.action
    def test_restart(self, cell: Cell, host: Host, state: State) -> None:
        # The packages don't restart the service on upgrade; admins do.
        run(host, f"systemctl restart {UNIT}")
        state["api"] = wait_for_api(cell, host)

    def test_modified_config_kept_and_restricted(self, host: Host, state: State) -> None:
        assert state["password_secret"] in host.file(CONF).content_string, "config edits were lost"
        assert_mode(host, CONF, 0o640, "root", GROUP)

    def test_conffile_copies_not_world_accessible(self, host: Host) -> None:
        for suffix in CONFFILE_COPY_SUFFIXES:
            if host.file(CONF + suffix).exists:
                assert_not_world_accessible(host, CONF + suffix)

    def test_data_and_log_directories(self, host: Host) -> None:
        assert_mode(host, DATA_DIR, 0o750, USER, GROUP)
        assert_mode(host, LOG_DIR, 0o750, USER, GROUP)

    def test_node_id_kept(self, host: Host, state: State) -> None:
        assert host.file(NODE_ID).content_string.strip() == state.get("node_id")

    def test_service_enabled_and_settings(self, host: Host) -> None:
        service = host.service(UNIT)
        assert service.is_enabled
        assert service.is_running
        assert unit_properties(host, "User", "Group", "UMask") == {"User": USER, "Group": GROUP, "UMask": "0027"}

    def test_data_survived(self, state: State) -> None:
        api = state["api"]
        assert api.input_exists(state["input_id"]), "GELF input is gone"
        api.find_message("e2e_marker", state["marker"], timeout=60)

    def test_ingest_after_upgrade(self, cell: Cell, state: State) -> None:
        api = state["api"]
        # The input is relaunched after the restart. Wait for it in Graylog:
        # a successful connect to the published port proves nothing, because
        # docker-proxy accepts it even while nothing listens in the container.
        api.wait_input_running(state["input_id"], 60)
        marker = graylog.new_marker()
        address, port = cell.port("graylog", graylog.GELF_PORT)
        graylog.send_gelf_tcp(address, port, "e2e_marker", marker)
        api.find_message("e2e_marker", marker)

    def test_no_errors_in_server_log(self, host: Host) -> None:
        errors = unexpected_errors(host.file(f"{LOG_DIR}/server.log").content_string)
        assert errors == [], f"{len(errors)} unexpected ERROR entries in server.log:\n" + "\n".join(errors)
