"""S2: fresh install of graylog-datanode with graylog-server, start, remove, purge.

The cell uses the "datanode" profile: the "graylog" host gets graylog-server,
the "datanode" host gets the data node under test, both from --pkg-dir. The
server runs with selfsigned_startup, so it provisions the data node's
certificates without the preflight UI.

After the install, the data node service must not be enabled or running, the
install output must mention vm.max_map_count, and the user and group, the
directories, the restricted datanode.conf, the node-id and the unit settings
are checked. After configuring and starting both hosts, the data node must
register with the server under its node-id, run as its service user, store
an ingested message and create no world-accessible files; neither log may
have unexpected errors.

Removal and purge only touch the data node. Removal keeps the data, node-id,
user and the modified datanode.conf (RPM renames it to .rpmsave). Purge
(deb) removes logs, node-id, datanode.conf, user and group, but keeps the
data directory (the OpenSearch indices, owned by the deleted user's UID):
the package's long-standing behaviour.
"""

from collections.abc import Iterator
from pathlib import Path
from typing import TypedDict

import pytest
from testinfra.host import Host

from harness import datanode, graylog, server
from harness.cell import Cell
from harness.datanode import CONF, DATA_DIR, GROUP, LOG_DIR, LOG_FILE, NODE_ID, OPENSEARCH_DIRS, UNIT, USER
from harness.matrix import OsConfig
from harness.packages import PackageFile, PackageManager, find_package, run
from harness.scenario import open_cell
from harness.server import UUID_RE, assert_mode, assert_not_world_accessible, unexpected_errors, unit_properties

SERVER_PACKAGE = "graylog-server"


class State(TypedDict, total=False):
    """Values shared between the steps of one scenario run."""

    install_output: str
    node_id: str
    password_secret: str
    api: graylog.Api
    datanode: dict[str, object]
    input_id: str
    marker: str


@pytest.fixture(scope="class")
def package() -> str:
    """The package under test, for the package_file fixture."""
    return "graylog-datanode"


@pytest.fixture(scope="class")
def server_file(os_config: OsConfig, pkg_dir: Path) -> PackageFile:
    found = find_package(pkg_dir, os_config.family, SERVER_PACKAGE)
    if found is None:
        pytest.skip(f"No {SERVER_PACKAGE} {os_config.family} package in {pkg_dir} to run the data node with")
    return found


@pytest.fixture(scope="class")
def cell(request: pytest.FixtureRequest, package_file: PackageFile, server_file: PackageFile) -> Iterator[Cell]:
    yield from open_cell(request, f"s2-{package_file.name}", "datanode", package_file.line)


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
def state(package_file: PackageFile, server_file: PackageFile) -> State:
    """One per scenario run. Needs the packages, so every step skips without them."""
    return State()


@pytest.mark.incremental
class TestDatanodeFreshInstall:
    @pytest.mark.action
    def test_install_server(self, pm: PackageManager, server_file: PackageFile) -> None:
        pm.install(server_file.container_path)
        assert pm.installed_version(server_file.name) == server_file.version

    @pytest.mark.action
    def test_install(self, datanode_pm: PackageManager, package_file: PackageFile, state: State) -> None:
        result = datanode_pm.install(package_file.container_path)
        state["install_output"] = result.stdout + result.stderr
        assert datanode_pm.installed_version(package_file.name) == package_file.version

    def test_service_not_started_automatically(self, host: Host, state: State) -> None:
        service = host.service(UNIT)
        assert not service.is_enabled
        assert not service.is_running
        assert "does NOT start automatically" in state["install_output"]

    def test_max_map_count_hint(self, state: State) -> None:
        # The sysctl itself belongs to the Docker host; only the hint is observable.
        assert "vm.max_map_count" in state["install_output"]

    def test_user_and_group(self, host: Host, os_config: OsConfig) -> None:
        user = host.user(USER)
        assert user.exists
        assert user.group == GROUP
        assert user.home == DATA_DIR
        assert user.shell == ("/bin/false" if os_config.family == "deb" else "/sbin/nologin")
        assert user.uid < 1000, "must be a system user"
        assert host.group(GROUP).exists

    def test_data_and_log_directories(self, host: Host) -> None:
        for path in (DATA_DIR, LOG_DIR, *OPENSEARCH_DIRS):
            assert_mode(host, path, 0o750, USER, GROUP)

    def test_config_file_restricted(self, host: Host) -> None:
        assert_mode(host, CONF, 0o640, "root", GROUP)

    def test_node_id_created(self, host: Host, state: State) -> None:
        node_id = host.file(NODE_ID).content_string.strip()
        assert UUID_RE.match(node_id), f"unexpected node-id {node_id!r}"
        state["node_id"] = node_id

    def test_unit_settings(self, host: Host) -> None:
        props = unit_properties(host, "User", "Group", "UMask", unit=UNIT)
        assert props == {"User": USER, "Group": GROUP, "UMask": "0027"}

    @pytest.mark.action
    def test_configure_and_start(self, cell: Cell, host: Host, server_host: Host, state: State) -> None:
        settings = graylog.configure_server(cell, selfsigned_startup="true")
        state["password_secret"] = settings["password_secret"]
        datanode.configure_datanode(cell, settings["password_secret"])
        # The edit is in place, the restricted permissions must be unchanged.
        assert_mode(host, CONF, 0o640, "root", GROUP)

        # The documented order: data node first, then the server.
        run(host, f"systemctl enable --now {UNIT}")
        run(server_host, f"systemctl enable --now {server.UNIT}")
        # The server only becomes ALIVE once it reaches the data node's
        # OpenSearch, which needs the certificates the server provisions.
        api = server.wait_for_api(
            cell, server_host, timeout=600, extra_diagnostics=lambda: datanode.error_diagnostics(host)
        )
        state["api"] = api
        state["datanode"] = datanode.wait_available(api, host)

    def test_registered_with_node_id(self, state: State) -> None:
        node = state["datanode"]
        assert node.get("node_id") == state.get("node_id"), f"the server knows the data node as {node}"
        assert node.get("hostname") == datanode.SERVICE

    def test_service_running_as_service_user(self, host: Host) -> None:
        service = host.service(UNIT)
        assert service.is_enabled
        assert service.is_running
        pids = datanode.unit_processes(host)
        assert len(pids) >= 2, f"expected the data node and OpenSearch processes, got PIDs {pids}"
        users = {pid: host.file(f"/proc/{pid}").user for pid in pids}
        assert set(users.values()) == {USER}, f"process owners: {users}"

    @pytest.mark.action
    def test_ingest_message(self, cell: Cell, state: State) -> None:
        api = state["api"]
        state["input_id"] = api.create_gelf_tcp_input()
        state["marker"] = marker = graylog.new_marker()
        address, port = cell.port("graylog", graylog.GELF_PORT)
        graylog.send_gelf_tcp(address, port, "e2e_marker", marker)
        api.find_message("e2e_marker", marker)

    def test_service_files_not_world_accessible(self, host: Host) -> None:
        # Files created by the data node and OpenSearch must follow the
        # unit's UMask=0027.
        assert host.file(LOG_FILE).is_file
        found = run(host, f"find {DATA_DIR} {LOG_DIR} -perm /o=rwx").stdout.strip()
        assert found == "", f"world-accessible files:\n{found}"

    def test_no_errors_in_datanode_log(self, host: Host) -> None:
        errors = unexpected_errors(host.file(LOG_FILE).content_string, datanode.ALLOWED_ERRORS)
        assert errors == [], f"{len(errors)} unexpected ERROR entries in datanode.log:\n" + "\n".join(errors)

    def test_no_errors_in_server_log(self, server_host: Host) -> None:
        errors = unexpected_errors(server_host.file(f"{server.LOG_DIR}/server.log").content_string)
        assert errors == [], f"{len(errors)} unexpected ERROR entries in server.log:\n" + "\n".join(errors)

    @pytest.mark.action
    def test_remove(
        self, datanode_pm: PackageManager, host: Host, package_file: PackageFile, os_config: OsConfig, state: State
    ) -> None:
        datanode_pm.remove(package_file.name)
        assert datanode_pm.installed_version(package_file.name) is None
        assert not host.service(UNIT).is_running

        # Data, node-id and the service user survive a removal.
        assert host.file(f"{DATA_DIR}/opensearch/data").is_directory
        assert host.file(NODE_ID).content_string.strip() == state.get("node_id"), "node-id changed"
        assert host.user(USER).exists

        # The modified config survives too (RPM renames it to .rpmsave).
        conf = CONF if os_config.family == "deb" else f"{CONF}.rpmsave"
        assert state["password_secret"] in host.file(conf).content_string
        assert_not_world_accessible(host, conf)

    @pytest.mark.action
    def test_purge(
        self, datanode_pm: PackageManager, host: Host, package_file: PackageFile, os_config: OsConfig
    ) -> None:
        if os_config.family != "deb":
            pytest.skip("RPM has no purge")
        datanode_pm.purge(package_file.name)
        for path in (LOG_DIR, NODE_ID, CONF):
            assert not host.file(path).exists, f"{path} still exists after purge"
        # Unlike the server, the data node keeps its data (the OpenSearch
        # indices) on purge, owned by the deleted user's UID.
        assert host.file(f"{DATA_DIR}/opensearch/data").is_directory, "data removed on purge"
        assert not host.user(USER).exists
        assert not host.group(GROUP).exists
