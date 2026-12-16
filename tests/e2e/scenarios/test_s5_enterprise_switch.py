"""S5: switch an installation from graylog-server to graylog-enterprise.

It starts from the graylog-server build in --pkg-dir (same version) and from
the newest graylog-server release of each `upgrade_from` line that is older
than the graylog-enterprise build, installed from the public repository.
The server is configured, started and fed a message, then switched to the
graylog-enterprise build like an upgrade (stop the service, replace the
package, start the service):

- deb: `apt-get install ./graylog-enterprise.deb`, which removes the
  conflicting graylog-server (the docs' Enterprise tab of the upgrade).
- rpm: `dnf swap graylog-server ./graylog-enterprise.rpm`. The docs only say
  `yum upgrade graylog-enterprise`, which can't replace graylog-server
  because graylog-enterprise doesn't obsolete it.

The modified server.conf, the node-id, /var/lib/graylog-server (journal) and
the enabled state of graylog-server.service must survive.

On deb, the switch leaves graylog-server in the "config-files" state (removed,
not purged). Admins clean such packages up with "apt purge", so the scenario
ends by purging it: that must not touch the enterprise installation.

Whether the service stays enabled and what the purge removes is decided by
the scripts of the replaced graylog-server. When it's a release, these
checks are expected to fail for releases from before the fix (XPASS after).
"""

from collections.abc import Iterator
from pathlib import Path
from typing import Literal, TypedDict

import pytest
from testinfra.host import Host

from harness import graylog, matrix
from harness.cell import Cell
from harness.matrix import OsConfig, UpgradeFrom
from harness.packages import CONFFILE_COPY_SUFFIXES, PackageFile, PackageManager, find_package, run
from harness.repository import download_repository_package, install_repository, previous_release
from harness.scenario import open_cell, upgrade_parameters
from harness.server import (
    APPARMOR_PROFILE,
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

PACKAGE = "graylog-enterprise"
SERVER_PACKAGE = "graylog-server"
PLUGIN_DIR = "/usr/share/graylog-server/plugin"
# Only in graylog-enterprise.
ENTERPRISE_PLUGIN_GLOB = f"{PLUGIN_DIR}/graylog-plugin-enterprise-[0-9]*.jar"

FROM_BUILD: Literal["build"] = "build"
Source = UpgradeFrom | Literal["build"]

# Released graylog-server packages disable the service when they're removed
# and delete the shared data, node-id and user when they're purged, even if
# graylog-enterprise replaced them. Fixed for packages that contain the fix.
OLD_SCRIPTS_REASON = (
    "the replaced graylog-server {version} is a release, its own remove/purge scripts decide this "
    "(packages before the fix disable the service and purge the shared data)"
)


class State(TypedDict, total=False):
    """Values shared between the steps of one scenario run."""

    server_version: str
    password_secret: str
    api: graylog.Api
    input_id: str
    marker: str
    node_id: str
    switch_output: str
    purge_output: str
    apparmor_profile_deployed: bool


def pytest_generate_tests(metafunc: pytest.Metafunc) -> None:
    """From the build, then from a release for each `upgrade_from` entry of the enterprise build's line."""
    if metafunc.cls is not TestEnterpriseSwitch:
        return
    params: list[tuple[str, Source]] = [(PACKAGE, FROM_BUILD)]
    ids = [f"{PACKAGE}-from-build"]
    for (package, source), id_ in zip(*upgrade_parameters(metafunc.config, [PACKAGE]), strict=True):
        # Without a package file there is no line; the build scenario skips then.
        if source is not None:
            params.append((package, source))
            ids.append(id_)
    metafunc.parametrize(["package", "source"], params, ids=ids, scope="class")


@pytest.fixture(scope="class")
def cell(request: pytest.FixtureRequest, package_file: PackageFile, source: Source) -> Iterator[Cell]:
    # Raises the configuration error that pytest_generate_tests left for later.
    matrix.line_config(package_file.line)
    source_id = "from-build" if source == FROM_BUILD else source.id
    yield from open_cell(request, f"s5-{package_file.name}-{source_id}", "opensearch", package_file.line)


@pytest.fixture(scope="class")
def host(cell: Cell) -> Host:
    return cell.host("graylog")


@pytest.fixture(scope="class")
def state(package: str, source: Source) -> State:
    """One per scenario run."""
    return State()


@pytest.mark.incremental
class TestEnterpriseSwitch:
    @pytest.mark.action
    def test_install_server(
        self,
        cell: Cell,
        pm: PackageManager,
        os_config: OsConfig,
        pkg_dir: Path,
        package_file: PackageFile,
        source: Source,
        repo_package_dir: Path,
        state: State,
    ) -> None:
        if source == FROM_BUILD:
            server_file = find_package(pkg_dir, os_config.family, SERVER_PACKAGE)
            if server_file is None:
                pytest.skip(f"No {SERVER_PACKAGE} {os_config.family} package in {pkg_dir} to switch from")
            pm.install(server_file.container_path)
            version = server_file.version
        else:
            path = download_repository_package(source.line, os_config.family, repo_package_dir)
            if path is None:
                pytest.skip(f"no repository package for Graylog {source.line}")
            install_repository(cell, "graylog", pm, path)
            assert pm.available_versions(SERVER_PACKAGE), f"the Graylog {source.line} repository offers no server"
            version = previous_release(pm, SERVER_PACKAGE, package_file.version, source)
            pm.install_version(SERVER_PACKAGE, version)
        assert pm.installed_version(SERVER_PACKAGE) == version
        state["server_version"] = version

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
    def test_switch(self, pm: PackageManager, host: Host, package_file: PackageFile, state: State) -> None:
        run(host, f"systemctl stop {UNIT}")
        result = pm.switch(SERVER_PACKAGE, package_file.container_path)
        state["switch_output"] = result.stdout + result.stderr
        assert pm.installed_version(PACKAGE) == package_file.version
        assert pm.installed_version(SERVER_PACKAGE) is None, f"{SERVER_PACKAGE} is still installed"

    def test_enterprise_plugins_installed(self, host: Host) -> None:
        found = run(host, f"ls {ENTERPRISE_PLUGIN_GLOB} 2>/dev/null || true").stdout.split()
        assert found, f"no enterprise plugin in {PLUGIN_DIR}"

    def test_record_apparmor_profile(self, host: Host, state: State) -> None:
        # Only graylog-enterprise (deb, AppArmor 4) deploys it; purging the
        # replaced graylog-server must keep it.
        state["apparmor_profile_deployed"] = host.file(APPARMOR_PROFILE).exists

    def test_service_still_enabled(self, host: Host, source: Source, state: State) -> None:
        # Admins enabled the service; switching the package must not undo that.
        if not host.service(UNIT).is_enabled and source != FROM_BUILD:
            pytest.xfail(OLD_SCRIPTS_REASON.format(version=state.get("server_version")))
        assert host.service(UNIT).is_enabled, f"{UNIT} was disabled by the switch:\n{state.get('switch_output', '')}"

    @pytest.mark.action
    def test_start(self, cell: Cell, host: Host, state: State) -> None:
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
        assert host.file(f"{DATA_DIR}/journal").is_directory, "the message journal is gone"

    def test_node_id_kept(self, host: Host, state: State) -> None:
        assert host.file(NODE_ID).content_string.strip() == state.get("node_id")

    def test_unit_settings(self, host: Host) -> None:
        assert host.service(UNIT).is_running
        assert unit_properties(host, "User", "Group", "UMask") == {"User": USER, "Group": GROUP, "UMask": "0027"}

    def test_data_survived(self, state: State) -> None:
        api = state["api"]
        assert api.input_exists(state["input_id"]), "GELF input is gone"
        api.find_message("e2e_marker", state["marker"], timeout=60)

    def test_ingest_after_switch(self, cell: Cell, state: State) -> None:
        api = state["api"]
        # See S3: a connect to the published port proves nothing.
        api.wait_input_running(state["input_id"], 60)
        marker = graylog.new_marker()
        address, port = cell.port("graylog", graylog.GELF_PORT)
        graylog.send_gelf_tcp(address, port, "e2e_marker", marker)
        api.find_message("e2e_marker", marker)

    def test_no_errors_in_server_log(self, host: Host) -> None:
        errors = unexpected_errors(host.file(f"{LOG_DIR}/server.log").content_string)
        assert errors == [], f"{len(errors)} unexpected ERROR entries in server.log:\n" + "\n".join(errors)

    @pytest.mark.action
    def test_purge_replaced_server(self, pm: PackageManager, os_config: OsConfig, state: State) -> None:
        if os_config.family != "deb":
            pytest.skip("RPM removes graylog-server completely, there is nothing left to purge")
        state["purge_output"] = pm.purge(SERVER_PACKAGE).stdout

    def test_enterprise_intact_after_purge(self, host: Host, source: Source, state: State) -> None:
        problems = []
        if not host.file(CONF).exists or state["password_secret"] not in host.file(CONF).content_string:
            problems.append(f"{CONF} is gone or lost its edits")
        if not host.file(NODE_ID).exists or host.file(NODE_ID).content_string.strip() != state.get("node_id"):
            problems.append(f"{NODE_ID} is gone or changed")
        for path in (DATA_DIR, LOG_DIR):
            if not host.file(path).is_directory:
                problems.append(f"{path} is gone")
        if not host.user(USER).exists:
            problems.append(f"user {USER} is gone")
        if not host.service(UNIT).is_running:
            problems.append(f"{UNIT} is no longer running")
        if not host.service(UNIT).is_enabled:
            problems.append(f"{UNIT} is no longer enabled")
        if state.get("apparmor_profile_deployed") and not host.file(APPARMOR_PROFILE).exists:
            problems.append(f"{APPARMOR_PROFILE} is gone")
        if problems and source != FROM_BUILD:
            pytest.xfail(OLD_SCRIPTS_REASON.format(version=state.get("server_version")) + ": " + "; ".join(problems))
        assert problems == [], "purging graylog-server broke graylog-enterprise:\n" + "\n".join(
            [*problems, "--- apt output ---", state.get("purge_output", "")]
        )
