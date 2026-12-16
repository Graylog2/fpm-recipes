"""S3: upgrade graylog-server/graylog-enterprise from a published release.

For every line in the matrix's `upgrade_from`, the newest release of that line
that is older than the package under test is installed from the public
repository (via the graylog-<line>-repository package, as documented),
configured, started and fed a message. Then it is upgraded to the package
under test as documented (stop the service, install, start) and the result is
checked: the modified server.conf is kept and stays restricted (deb upgrades
keep it with --force-confdef --force-confold, rpm keeps %config(noreplace)
files and writes .rpmnew), copies of conffiles aren't world-accessible, the
directories, node-id, enabled state and unit settings survive, the message
ingested before the upgrade is still found and a new one can be ingested.

graylog-server is upgraded from the previous line and from the same line
(skipped if it has no release older than the build), graylog-enterprise
the same way.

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
from harness.packages import CONFFILE_COPY_SUFFIXES, PackageFile, PackageManager, run
from harness.repository import download_repository_package, install_repository, previous_release
from harness.scenario import open_cell, upgrade_parameters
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
    params, ids = upgrade_parameters(metafunc.config, PACKAGES)
    metafunc.parametrize(["package", "upgrade_from"], params, ids=ids, scope="class")


@pytest.fixture(scope="class")
def cell(request: pytest.FixtureRequest, package_file: PackageFile, upgrade_from: UpgradeFrom | None) -> Iterator[Cell]:
    # Raises the configuration error that pytest_generate_tests left for later.
    matrix.line_config(package_file.line)
    assert upgrade_from is not None
    yield from open_cell(request, f"s3-{package_file.name}-{upgrade_from.id}", "opensearch", package_file.line)


@pytest.fixture(scope="class")
def host(cell: Cell) -> Host:
    return cell.host("graylog")


@pytest.fixture(scope="class")
def state(package: str, upgrade_from: UpgradeFrom) -> State:
    """One per scenario run."""
    return State()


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
        install_repository(cell, "graylog", pm, path)
        # Distinguishes a broken repository setup from "nothing older to upgrade from".
        assert pm.available_versions(package), f"the Graylog {upgrade_from.line} repository offers no {package} package"

    @pytest.mark.action
    def test_install_previous_release(
        self, pm: PackageManager, package_file: PackageFile, upgrade_from: UpgradeFrom, state: State
    ) -> None:
        version = previous_release(pm, package_file.name, package_file.version, upgrade_from)
        pm.install_version(package_file.name, version)
        assert pm.installed_version(package_file.name) == version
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
    def test_upgrade(self, pm: PackageManager, host: Host, package_file: PackageFile) -> None:
        # The documented procedure stops the service before the upgrade.
        run(host, f"systemctl stop {UNIT}")
        pm.upgrade_from_file(package_file.container_path)
        assert pm.installed_version(package_file.name) == package_file.version

    @pytest.mark.action
    def test_start(self, cell: Cell, host: Host, state: State) -> None:
        # The packages don't start the service on upgrade; admins do.
        run(host, f"systemctl start {UNIT}")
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
