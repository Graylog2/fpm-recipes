"""N1: install, upgrade and remove graylog-server/graylog-datanode without systemd running.

Image builds (Dockerfile, Packer/mkosi chroots) install packages while
systemd isn't PID 1. The cell's "graylog" host keeps its systemd image, so
`systemctl` is present, but runs `sleep infinity` instead of systemd
(compose.no-systemd.yaml): the case where an unguarded `systemctl` call in
the package scripts fails. Package level only (tier 1), nothing is started.
graylog-enterprise isn't tested, it uses the server's scripts.

Per package, one scenario installs the build fresh and one upgrades to it
from the newest release of each `upgrade_from` line that is older than the
build. Then the user and group, the 0750 data and log directories, the
restricted config file, the node-id (kept on upgrade) and the unit file are
checked, and the package must not have enabled the service. The service is
enabled with `systemctl enable`, as image builds do; it works without
systemd running. Removal keeps the node-id and user and disables the
service on RPM; purge (deb) removes what S1 and S2 expect and the enabled
state.

Only on debian12 and alma9, one OS per package family.
"""

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import TypedDict

import pytest
from testinfra.host import Host

from harness import datanode, server
from harness.cell import Cell
from harness.matrix import OsConfig, UpgradeFrom
from harness.packages import PackageFile, PackageManager, run
from harness.repository import download_repository_package, install_repository, previous_release
from harness.scenario import open_cell, upgrade_parameters
from harness.server import UUID_RE, assert_mode

PACKAGES = ["graylog-server", "graylog-datanode"]
OSES = ("debian12", "alma9")


@dataclass(frozen=True)
class Layout:
    """What a package installs, for the checks shared by both packages."""

    unit: str
    user: str  # the group has the same name
    data_dir: str
    log_dir: str
    conf: str
    node_id: str
    enabled_link: str
    purged: tuple[str, ...]  # paths a deb purge deletes

    @property
    def unit_file(self) -> str:
        return f"/usr/lib/systemd/system/{self.unit}.service"


LAYOUTS = {
    "graylog-server": Layout(
        unit=server.UNIT,
        user=server.USER,
        data_dir=server.DATA_DIR,
        log_dir=server.LOG_DIR,
        conf=server.CONF,
        node_id=server.NODE_ID,
        enabled_link=server.ENABLED_LINK,
        purged=(server.DATA_DIR, server.LOG_DIR, server.NODE_ID, server.CONF),
    ),
    "graylog-datanode": Layout(
        unit=datanode.UNIT,
        user=datanode.USER,
        data_dir=datanode.DATA_DIR,
        log_dir=datanode.LOG_DIR,
        conf=datanode.CONF,
        node_id=datanode.NODE_ID,
        enabled_link=datanode.ENABLED_LINK,
        # The data node keeps its data directory on purge (see S2).
        purged=(datanode.LOG_DIR, datanode.NODE_ID, datanode.CONF),
    ),
}


class State(TypedDict, total=False):
    """Values shared between the steps of one scenario run."""

    previous_node_id: str
    node_id: str


def pytest_generate_tests(metafunc: pytest.Metafunc) -> None:
    """Per package a fresh install (upgrade_from None) and one upgrade per `upgrade_from` entry."""
    if metafunc.cls is not TestNoSystemd:
        return
    params: list[tuple[str, UpgradeFrom | None]] = []
    ids: list[str] = []
    for package in PACKAGES:
        params.append((package, None))
        ids.append(f"{package}-fresh")
        upgrades, upgrade_ids = upgrade_parameters(metafunc.config, [package])
        for param, param_id in zip(upgrades, upgrade_ids, strict=True):
            # Without a package file there is no upgrade entry; the fresh
            # install's package_file fixture reports the skip.
            if param[1] is not None:
                params.append(param)
                ids.append(param_id)
    metafunc.parametrize(["package", "upgrade_from"], params, ids=ids, scope="class")


@pytest.fixture(scope="class")
def cell(
    request: pytest.FixtureRequest, os_config: OsConfig, package_file: PackageFile, upgrade_from: UpgradeFrom | None
) -> Iterator[Cell]:
    if os_config.name not in OSES:
        pytest.skip(f"N1 only runs on {', '.join(OSES)}")
    source = upgrade_from.id if upgrade_from else "fresh"
    yield from open_cell(request, f"n1-{package_file.name}-{source}", None, package_file.line, systemd=False)


@pytest.fixture(scope="class")
def host(cell: Cell) -> Host:
    return cell.host("graylog")


@pytest.fixture(scope="class")
def layout(package: str) -> Layout:
    return LAYOUTS[package]


@pytest.fixture(scope="class")
def state(package: str, upgrade_from: UpgradeFrom | None) -> State:
    """One per scenario run."""
    return State()


@pytest.mark.incremental
class TestNoSystemd:
    @pytest.mark.action
    def test_systemd_not_running(self, host: Host) -> None:
        # Otherwise the scenario doesn't test what it is for.
        assert host.exists("systemctl"), "systemctl missing: the scripts' calls wouldn't run at all"
        pid1 = host.file("/proc/1/comm").content_string.strip()
        assert pid1 != "systemd", "systemd is PID 1"
        # What sd_booted() and the systemctl calls check.
        assert not host.file("/run/systemd/system").exists, "/run/systemd/system exists"

    @pytest.mark.action
    def test_install_previous_release(
        self,
        cell: Cell,
        pm: PackageManager,
        host: Host,
        os_config: OsConfig,
        package_file: PackageFile,
        layout: Layout,
        upgrade_from: UpgradeFrom | None,
        repo_package_dir: Path,
        state: State,
    ) -> None:
        if upgrade_from is None:
            return  # fresh install of the build
        path = download_repository_package(upgrade_from.line, os_config.family, repo_package_dir)
        if path is None:
            pytest.skip(f"no repository package for Graylog {upgrade_from.line}")
        install_repository(cell, "graylog", pm, path)
        assert pm.available_versions(package_file.name), (
            f"the Graylog {upgrade_from.line} repository offers no {package_file.name} package"
        )
        version = previous_release(pm, package_file.name, package_file.version, upgrade_from)
        pm.install_version(package_file.name, version)
        assert pm.installed_version(package_file.name) == version
        state["previous_node_id"] = host.file(layout.node_id).content_string.strip()

    @pytest.mark.action
    def test_install_build(
        self, pm: PackageManager, package_file: PackageFile, upgrade_from: UpgradeFrom | None
    ) -> None:
        if upgrade_from is None:
            pm.install(package_file.container_path)
        else:
            pm.upgrade_from_file(package_file.container_path)
        assert pm.installed_version(package_file.name) == package_file.version

    def test_user_and_group(self, host: Host, layout: Layout) -> None:
        assert host.user(layout.user).exists
        assert host.group(layout.user).exists

    def test_data_and_log_directories(self, host: Host, layout: Layout) -> None:
        assert_mode(host, layout.data_dir, 0o750, layout.user, layout.user)
        assert_mode(host, layout.log_dir, 0o750, layout.user, layout.user)

    def test_config_file_restricted(self, host: Host, layout: Layout) -> None:
        assert_mode(host, layout.conf, 0o640, "root", layout.user)

    def test_node_id(self, host: Host, layout: Layout, state: State) -> None:
        node_id = host.file(layout.node_id).content_string.strip()
        assert UUID_RE.match(node_id), f"unexpected node-id {node_id!r}"
        if "previous_node_id" in state:
            assert node_id == state["previous_node_id"], "node-id changed by the upgrade"
        state["node_id"] = node_id

    def test_unit_file_installed(self, host: Host, layout: Layout) -> None:
        assert host.file(layout.unit_file).is_file, f"{layout.unit_file} missing"

    def test_service_not_enabled(self, host: Host, layout: Layout) -> None:
        assert not host.file(layout.enabled_link).exists, f"the package enabled {layout.unit}"

    @pytest.mark.action
    def test_enable(self, host: Host, layout: Layout) -> None:
        # Image builds enable the service while systemd isn't running.
        run(host, f"systemctl enable {layout.unit}")
        assert host.file(layout.enabled_link).is_symlink, f"{layout.enabled_link} missing"

    @pytest.mark.action
    def test_remove(
        self,
        pm: PackageManager,
        host: Host,
        package_file: PackageFile,
        os_config: OsConfig,
        layout: Layout,
        state: State,
    ) -> None:
        pm.remove(package_file.name)
        assert pm.installed_version(package_file.name) is None
        assert host.file(layout.node_id).content_string.strip() == state.get("node_id"), "node-id changed"
        assert host.user(layout.user).exists
        # As in S1: RPM disables the service on removal, deb on purge.
        if os_config.family == "rpm":
            assert not host.file(layout.enabled_link).exists, f"{layout.unit} still enabled after removal"

    @pytest.mark.action
    def test_purge(
        self, pm: PackageManager, host: Host, package_file: PackageFile, os_config: OsConfig, layout: Layout
    ) -> None:
        if os_config.family != "deb":
            pytest.skip("RPM has no purge")
        pm.purge(package_file.name)
        for path in layout.purged:
            assert not host.file(path).exists, f"{path} still exists after purge"
        assert not host.user(layout.user).exists
        assert not host.group(layout.user).exists
        assert not host.file(layout.enabled_link).exists, f"{layout.unit} still enabled after purge"
