"""S1: fresh install of graylog-server/graylog-enterprise, start, remove, purge.

It runs for the graylog-server and the graylog-enterprise build from
--pkg-dir. After the install, the service must not be enabled
or running, and the user and group, the 0750 data and log directories, the
restricted server.conf (root:graylog 0640), the node-id and the unit settings
(user, group, UMask) are checked. graylog-enterprise deploys an AppArmor
profile where AppArmor 4 is present (deb), graylog-server doesn't.

server.conf is then edited as customers do, the service is enabled and
started, and a GELF message is ingested and found. The files the running
service creates must not be world-accessible, and the server log must have
no unexpected errors.

Removal keeps the data, node-id, user and the modified server.conf (RPM
renames it to .rpmsave) and disables the service on RPM only; deb keeps it
enabled until the purge, so a replacing package finds it enabled (see S5).
Purge (deb) removes data, logs, node-id, server.conf, user, group and the
enabled state.

The steps run in order against one cell (graylog + mongodb + opensearch).
"""

from collections.abc import Iterator
from typing import TypedDict

import pytest
from testinfra.host import Host

from harness import graylog
from harness.cell import Cell
from harness.matrix import OsConfig
from harness.packages import PackageFile, PackageManager, run
from harness.scenario import open_cell
from harness.server import (
    APPARMOR_ABI,
    APPARMOR_PROFILE,
    CONF,
    DATA_DIR,
    ENABLED_LINK,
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


class State(TypedDict, total=False):
    """Values shared between the steps of one scenario run."""

    install_output: str
    node_id: str
    apparmor_profile_deployed: bool
    api: graylog.Api
    input_id: str
    marker: str


@pytest.fixture(scope="class")
def cell(request: pytest.FixtureRequest, package_file: PackageFile) -> Iterator[Cell]:
    yield from open_cell(request, f"s1-{package_file.name}", "opensearch", package_file.line)


@pytest.fixture(scope="class")
def host(cell: Cell) -> Host:
    return cell.host("graylog")


@pytest.fixture(scope="class")
def state(package: str) -> State:
    """One per scenario run (per package)."""
    return State()


@pytest.mark.incremental
@pytest.mark.parametrize("package", ["graylog-server", "graylog-enterprise"], scope="class")
class TestFreshInstall:
    @pytest.mark.action
    def test_install(self, pm: PackageManager, package_file: PackageFile, state: State) -> None:
        result = pm.install(package_file.container_path)
        state["install_output"] = result.stdout + result.stderr
        assert pm.installed_version(package_file.name) == package_file.version

    def test_service_not_started_automatically(self, host: Host, state: State) -> None:
        service = host.service(UNIT)
        assert not service.is_enabled
        assert not service.is_running
        assert "does NOT start automatically" in state["install_output"]

    def test_user_and_group(self, host: Host, os_config: OsConfig) -> None:
        user = host.user(USER)
        assert user.exists
        assert user.group == GROUP
        assert user.home == DATA_DIR
        assert user.shell == ("/bin/false" if os_config.family == "deb" else "/sbin/nologin")
        assert user.uid < 1000, "must be a system user"
        assert host.group(GROUP).exists

    def test_data_and_log_directories(self, host: Host) -> None:
        assert_mode(host, DATA_DIR, 0o750, USER, GROUP)
        assert_mode(host, LOG_DIR, 0o750, USER, GROUP)

    def test_config_file_restricted(self, host: Host) -> None:
        assert_mode(host, CONF, 0o640, "root", GROUP)

    def test_node_id_created(self, host: Host, state: State) -> None:
        node_id = host.file(NODE_ID).content_string.strip()
        assert UUID_RE.match(node_id), f"unexpected node-id {node_id!r}"
        state["node_id"] = node_id

    def test_unit_settings(self, host: Host) -> None:
        props = unit_properties(host, "User", "Group", "UMask")
        assert props == {"User": USER, "Group": GROUP, "UMask": "0027"}

    def test_apparmor_profile(self, host: Host, package: str, state: State) -> None:
        if not host.file(APPARMOR_ABI).exists:
            pytest.skip(f"{APPARMOR_ABI} missing, the profile is only deployed with AppArmor 4")
        if package != "graylog-enterprise":
            # Only graylog-enterprise ships the headless shell the profile is for.
            assert not host.file(APPARMOR_PROFILE).exists, f"{package} must not deploy {APPARMOR_PROFILE}"
            return
        assert_mode(host, APPARMOR_PROFILE, 0o644, "root", "root")
        state["apparmor_profile_deployed"] = True

    @pytest.mark.action
    def test_configure_and_start(self, cell: Cell, host: Host, state: State) -> None:
        graylog.configure_server(cell, elasticsearch_hosts="http://opensearch:9200")
        # The edit is in place, the restricted permissions must be unchanged.
        assert_mode(host, CONF, 0o640, "root", GROUP)

        run(host, f"systemctl enable --now {UNIT}")
        state["api"] = wait_for_api(cell, host)

    def test_service_running_as_service_user(self, host: Host) -> None:
        service = host.service(UNIT)
        assert service.is_enabled
        assert service.is_running
        pid = run(host, f"systemctl show -p MainPID --value {UNIT}").stdout.strip()
        assert host.file(f"/proc/{pid}").user == USER

    @pytest.mark.action
    def test_ingest_message(self, cell: Cell, state: State) -> None:
        api = state["api"]
        state["input_id"] = api.create_gelf_tcp_input()
        state["marker"] = marker = graylog.new_marker()
        address, port = cell.port("graylog", graylog.GELF_PORT)
        graylog.send_gelf_tcp(address, port, "e2e_marker", marker)
        api.find_message("e2e_marker", marker)

    def test_service_files_not_world_accessible(self, host: Host) -> None:
        # Files created by the running service (journal, server.log) must
        # follow the unit's UMask=0027.
        assert host.file(f"{DATA_DIR}/journal").is_directory
        assert host.file(f"{LOG_DIR}/server.log").is_file
        found = run(host, f"find {DATA_DIR} {LOG_DIR} -perm /o=rwx").stdout.strip()
        assert found == "", f"world-accessible files:\n{found}"

    def test_no_errors_in_server_log(self, host: Host) -> None:
        errors = unexpected_errors(host.file(f"{LOG_DIR}/server.log").content_string)
        assert errors == [], f"{len(errors)} unexpected ERROR entries in server.log:\n" + "\n".join(errors)

    @pytest.mark.action
    def test_remove(
        self, pm: PackageManager, host: Host, package_file: PackageFile, os_config: OsConfig, state: State
    ) -> None:
        pm.remove(package_file.name)
        assert pm.installed_version(package_file.name) is None
        assert not host.service(UNIT).is_running

        # Data, node-id and the service user survive a removal.
        assert host.file(f"{DATA_DIR}/journal").is_directory
        assert host.file(NODE_ID).content_string.strip() == state.get("node_id"), "node-id changed"
        assert host.user(USER).exists

        # The modified config survives too (RPM renames it to .rpmsave).
        conf = CONF if os_config.family == "deb" else f"{CONF}.rpmsave"
        assert "opensearch:9200" in host.file(conf).content_string
        assert_not_world_accessible(host, conf)

        # The deployed AppArmor profile is removed with the package (deb).
        if state.get("apparmor_profile_deployed") and os_config.family == "deb":
            assert not host.file(APPARMOR_PROFILE).exists, f"{APPARMOR_PROFILE} left behind"

        # RPM disables the service on removal. deb keeps it enabled until
        # the purge, so a replacing graylog-server/graylog-enterprise
        # package finds it enabled (see S5).
        if os_config.family == "rpm":
            assert not host.file(ENABLED_LINK).exists, f"{UNIT} still enabled after removal"

    @pytest.mark.action
    def test_purge(self, pm: PackageManager, host: Host, package_file: PackageFile, os_config: OsConfig) -> None:
        if os_config.family != "deb":
            pytest.skip("RPM has no purge")
        pm.purge(package_file.name)
        for path in (DATA_DIR, LOG_DIR, NODE_ID, CONF):
            assert not host.file(path).exists, f"{path} still exists after purge"
        assert not host.user(USER).exists
        assert not host.group(GROUP).exists
        assert not host.file(ENABLED_LINK).exists, f"{UNIT} still enabled after purge"
