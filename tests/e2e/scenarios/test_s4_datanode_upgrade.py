"""S4: upgrade a data node cell (graylog-server + graylog-datanode) from a published release.

For every line in the matrix's `upgrade_from`, the newest releases of that
line that are older than the builds are installed from the public repository
on both hosts (via the graylog-<line>-repository package, as documented),
configured, started and fed a message. Then both are upgraded to the builds
in --pkg-dir as documented: the server first, then the data node, each by
stopping the service, installing the package and starting the service (the
packages don't start them). With a single data node the docs prescribe this
"restart upgrade" instead of the rolling upgrade in the web interface.

Docs: https://go2docs.graylog.org/current/upgrading_graylog/upgrading_graylog.html

The steps run in order against one cell with the "datanode" profile: the
"graylog" host runs graylog-server, the "datanode" host the data node.
"""

from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import TypedDict

import pytest
from testinfra.host import Host

from harness import datanode, graylog, matrix, server
from harness.cell import Cell
from harness.datanode import CONF, DATA_DIR, GROUP, LOG_DIR, LOG_FILE, NODE_ID, OPENSEARCH_DIRS, UNIT, USER
from harness.matrix import OsConfig, UpgradeFrom
from harness.packages import CONFFILE_COPY_SUFFIXES, PackageFile, PackageManager, find_package, run
from harness.repository import download_repository_package, install_repository, previous_release
from harness.scenario import open_cell, upgrade_parameters
from harness.server import UUID_RE, assert_mode, assert_not_world_accessible, unexpected_errors, unit_properties

PACKAGE = "graylog-datanode"
SERVER_PACKAGE = "graylog-server"


class State(TypedDict, total=False):
    """Values shared between the steps of one scenario run."""

    server_version: str
    datanode_version: str
    password_secret: str
    api: graylog.Api
    datanode: dict[str, object]
    input_id: str
    marker: str
    node_id: str
    datanode_downtime: tuple[datetime, datetime]


def pytest_generate_tests(metafunc: pytest.Metafunc) -> None:
    """One scenario per `upgrade_from` entry of the data node build's Graylog line."""
    if metafunc.cls is not TestDatanodeUpgrade:
        return
    params, ids = upgrade_parameters(metafunc.config, [PACKAGE])
    metafunc.parametrize(["package", "upgrade_from"], params, ids=ids, scope="class")


@pytest.fixture(scope="class")
def server_file(os_config: OsConfig, pkg_dir: Path) -> PackageFile:
    found = find_package(pkg_dir, os_config.family, SERVER_PACKAGE)
    if found is None:
        pytest.skip(f"No {SERVER_PACKAGE} {os_config.family} package in {pkg_dir} to run the data node with")
    return found


@pytest.fixture(scope="class")
def cell(
    request: pytest.FixtureRequest,
    package_file: PackageFile,
    server_file: PackageFile,
    upgrade_from: UpgradeFrom | None,
) -> Iterator[Cell]:
    # Raises the configuration error that pytest_generate_tests left for later.
    matrix.line_config(package_file.line)
    assert upgrade_from is not None
    yield from open_cell(request, f"s4-{package_file.name}-{upgrade_from.id}", "datanode", package_file.line)


@pytest.fixture(scope="class")
def host(cell: Cell) -> Host:
    """The data node host."""
    return cell.host(datanode.SERVICE)


@pytest.fixture(scope="class")
def server_host(cell: Cell) -> Host:
    return cell.host("graylog")


@pytest.fixture(scope="class")
def datanode_pm(cell: Cell, os_config: OsConfig) -> PackageManager:
    """The package manager of the data node host."""
    return PackageManager.for_family(os_config.family, cell.host(datanode.SERVICE))


@pytest.fixture(scope="class")
def state(package_file: PackageFile, server_file: PackageFile, upgrade_from: UpgradeFrom) -> State:
    """One per scenario run. Needs the packages, so every step skips without them."""
    return State()


@pytest.mark.incremental
class TestDatanodeUpgrade:
    @pytest.mark.action
    def test_install_repositories(
        self,
        cell: Cell,
        pm: PackageManager,
        datanode_pm: PackageManager,
        os_config: OsConfig,
        upgrade_from: UpgradeFrom,
        repo_package_dir: Path,
    ) -> None:
        path = download_repository_package(upgrade_from.line, os_config.family, repo_package_dir)
        if path is None:
            pytest.skip(f"no repository package for Graylog {upgrade_from.line}")
        install_repository(cell, "graylog", pm, path)
        install_repository(cell, datanode.SERVICE, datanode_pm, path)
        # Distinguishes a broken repository setup from "nothing older to upgrade from".
        for manager, name in ((pm, SERVER_PACKAGE), (datanode_pm, PACKAGE)):
            assert manager.available_versions(name), f"the Graylog {upgrade_from.line} repository offers no {name}"

    @pytest.mark.action
    def test_install_previous_releases(
        self,
        pm: PackageManager,
        datanode_pm: PackageManager,
        server_file: PackageFile,
        package_file: PackageFile,
        upgrade_from: UpgradeFrom,
        state: State,
    ) -> None:
        server_version = previous_release(pm, server_file.name, server_file.version, upgrade_from)
        datanode_version = previous_release(datanode_pm, package_file.name, package_file.version, upgrade_from)
        pm.install_version(SERVER_PACKAGE, server_version)
        datanode_pm.install_version(PACKAGE, datanode_version)
        assert pm.installed_version(SERVER_PACKAGE) == server_version
        assert datanode_pm.installed_version(PACKAGE) == datanode_version
        state["server_version"] = server_version
        state["datanode_version"] = datanode_version

    @pytest.mark.action
    def test_configure_and_start(self, cell: Cell, host: Host, server_host: Host, state: State) -> None:
        settings = graylog.configure_server(cell, selfsigned_startup="true")
        state["password_secret"] = settings["password_secret"]
        datanode.configure_datanode(cell, settings["password_secret"])

        # The documented order: data node first, then the server.
        run(host, f"systemctl enable --now {UNIT}")
        run(server_host, f"systemctl enable --now {server.UNIT}")
        api = server.wait_for_api(
            cell, server_host, timeout=600, extra_diagnostics=lambda: datanode.error_diagnostics(host)
        )
        state["api"] = api
        state["datanode"] = datanode.wait_available(api, host)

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
    def test_upgrade_server(
        self, cell: Cell, pm: PackageManager, host: Host, server_host: Host, server_file: PackageFile, state: State
    ) -> None:
        run(server_host, f"systemctl stop {server.UNIT}")
        pm.upgrade_from_file(server_file.container_path)
        assert pm.installed_version(SERVER_PACKAGE) == server_file.version
        run(server_host, f"systemctl start {server.UNIT}")
        api = server.wait_for_api(
            cell, server_host, timeout=600, extra_diagnostics=lambda: datanode.error_diagnostics(host)
        )
        state["api"] = api
        # The upgraded server must work with the data node that isn't upgraded yet.
        datanode.wait_available(api, host)

    @pytest.mark.action
    def test_upgrade_datanode(
        self, datanode_pm: PackageManager, host: Host, package_file: PackageFile, state: State
    ) -> None:
        stopping = datetime.now(UTC)
        run(host, f"systemctl stop {UNIT}")
        # The server keeps listing the status the stopped process reported.
        stopped = datetime.now(UTC)
        datanode_pm.upgrade_from_file(package_file.container_path)
        assert datanode_pm.installed_version(PACKAGE) == package_file.version
        run(host, f"systemctl start {UNIT}")
        state["datanode"] = datanode.wait_available(state["api"], host, since=stopped)
        # Until the data node is back, the server logs that it can't reach it.
        state["datanode_downtime"] = (stopping, datetime.now(UTC))

    def test_modified_config_kept_and_restricted(self, host: Host, state: State) -> None:
        assert state["password_secret"] in host.file(CONF).content_string, "config edits were lost"
        assert_mode(host, CONF, 0o640, "root", GROUP)

    def test_conffile_copies_not_world_accessible(self, host: Host) -> None:
        for suffix in CONFFILE_COPY_SUFFIXES:
            if host.file(CONF + suffix).exists:
                assert_not_world_accessible(host, CONF + suffix)

    def test_data_and_log_directories(self, host: Host) -> None:
        for path in (DATA_DIR, LOG_DIR, *OPENSEARCH_DIRS):
            assert_mode(host, path, 0o750, USER, GROUP)

    def test_node_id_kept(self, host: Host, state: State) -> None:
        assert host.file(NODE_ID).content_string.strip() == state.get("node_id")

    def test_registered_with_node_id(self, state: State) -> None:
        node = state["datanode"]
        assert node.get("node_id") == state.get("node_id"), f"the server knows the data node as {node}"

    def test_service_enabled_and_settings(self, host: Host) -> None:
        service = host.service(UNIT)
        assert service.is_enabled
        assert service.is_running
        props = unit_properties(host, "User", "Group", "UMask", unit=UNIT)
        assert props == {"User": USER, "Group": GROUP, "UMask": "0027"}

    def test_data_survived(self, state: State) -> None:
        api = state["api"]
        assert api.input_exists(state["input_id"]), "GELF input is gone"
        api.find_message("e2e_marker", state["marker"], timeout=60)

    def test_ingest_after_upgrade(self, cell: Cell, state: State) -> None:
        api = state["api"]
        # See S3: a connect to the published port proves nothing.
        api.wait_input_running(state["input_id"], 60)
        marker = graylog.new_marker()
        address, port = cell.port("graylog", graylog.GELF_PORT)
        graylog.send_gelf_tcp(address, port, "e2e_marker", marker)
        api.find_message("e2e_marker", marker)

    def test_no_errors_in_datanode_log(self, host: Host) -> None:
        errors = unexpected_errors(host.file(LOG_FILE).content_string, datanode.ALLOWED_ERRORS)
        assert errors == [], f"{len(errors)} unexpected ERROR entries in datanode.log:\n" + "\n".join(errors)

    def test_no_errors_in_server_log(self, server_host: Host, state: State) -> None:
        entries = server.error_entries(server_host.file(f"{server.LOG_DIR}/server.log").content_string)
        # The documented upgrade stops the data node.
        downtime = state.get("datanode_downtime")
        if downtime:
            entries = [e for e in entries if not datanode.unreachable_while_down(e, downtime)]
        errors = [server.summarize(e) for e in entries]
        assert errors == [], f"{len(errors)} unexpected ERROR entries in server.log:\n" + "\n".join(errors)
