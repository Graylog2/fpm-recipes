"""S4-S6: upgrade graylog-server/graylog-enterprise from a published release.

For every line in the matrix's `upgrade_from`, the newest release of that line
that is older than the package under test is installed from the public
repository (via the graylog-<line>-repository package, as documented),
configured, started and fed a message. Then the package under test is
installed over it, the service is restarted and the result is checked.

The steps run in order against one cell (graylog + mongodb + opensearch).
"""

from pathlib import Path

import pytest

from harness import graylog, matrix
from harness.cell import wait_until
from harness.packages import find_package, newest_older_version, run
from harness.repository import download_repository_package
from harness.scenario import open_cell
from harness.server import (
    CONF, DATA_DIR, GROUP, LOG_DIR, NODE_ID, UNIT, USER, UUID_RE,
    assert_mode, assert_not_world_accessible, unexpected_errors, unit_properties, wait_for_api,
)

PACKAGES = ["graylog-server", "graylog-enterprise"]
CONFFILE_COPY_SUFFIXES = (".dpkg-dist", ".dpkg-old", ".dpkg-bak", ".dpkg-new",
                          ".rpmnew", ".rpmsave", ".rpmorig")


def pytest_generate_tests(metafunc):
    """One scenario per package and `upgrade_from` entry of its Graylog line."""
    if metafunc.cls is not TestUpgrade:
        return
    config = metafunc.config
    os_name = config.getoption("--os")
    pkg_dir = Path(config.getoption("--pkg-dir"))
    params, ids = [], []
    for package in PACKAGES:
        found = None
        if os_name and pkg_dir.is_dir():
            found = find_package(pkg_dir, matrix.os_config(os_name).family, package)
        # Without a package file the scenario is skipped by the package_file fixture.
        sources = matrix.line_config(found.line).upgrade_from if found else (None,)
        for source in sources:
            params.append((package, source))
            ids.append(f"{package}-{source.id if source else 'no-package'}")
    metafunc.parametrize(["package", "upgrade_from"], params, ids=ids, scope="class")


@pytest.fixture(scope="class")
def cell(request, package_file, upgrade_from):
    yield from open_cell(request, f"s4-{package_file.name}-{upgrade_from.id}",
                         ["graylog", "mongodb", "opensearch"], package_file.line)


@pytest.fixture(scope="class")
def host(cell):
    return cell.host("graylog")


@pytest.fixture(scope="class")
def state(package, upgrade_from):
    """Values shared between the steps of one scenario run."""
    return {}


@pytest.fixture(scope="session")
def repo_package_dir(tmp_path_factory):
    return tmp_path_factory.mktemp("repository-packages")


@pytest.mark.incremental
class TestUpgrade:

    @pytest.mark.action
    def test_install_repository(self, cell, pm, os_config, package, upgrade_from, repo_package_dir):
        path = download_repository_package(upgrade_from.line, os_config.family, repo_package_dir)
        if path is None:
            pytest.skip(f"no repository package for Graylog {upgrade_from.line}")
        pm.install_https_prerequisites()
        pm.install(cell.copy_to("graylog", path))
        pm.refresh()
        # Distinguishes a broken repository setup from "nothing older to upgrade from".
        assert pm.available_versions(package), \
            f"the Graylog {upgrade_from.line} repository offers no {package} package"

    @pytest.mark.action
    def test_install_previous_release(self, pm, package_file, upgrade_from, state):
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
    def test_configure_and_start(self, cell, host, state):
        settings = graylog.configure_server(cell, elasticsearch_hosts="http://opensearch:9200")
        state["password_secret"] = settings["password_secret"]
        run(host, f"systemctl enable --now {UNIT}")
        state["api"] = wait_for_api(cell, host)

    @pytest.mark.action
    def test_ingest_message(self, cell, state):
        api = state["api"]
        state["input_id"] = api.create_gelf_tcp_input()
        state["marker"] = marker = graylog.new_marker()
        address, port = cell.port("graylog", graylog.GELF_PORT)
        graylog.send_gelf_tcp(address, port, "e2e_marker", marker)
        api.find_message("e2e_marker", marker)

    def test_record_node_id(self, host, state):
        node_id = host.file(NODE_ID).content_string.strip()
        assert UUID_RE.match(node_id), f"unexpected node-id {node_id!r}"
        state["node_id"] = node_id

    @pytest.mark.action
    def test_upgrade(self, pm, package_file):
        pm.upgrade_from_file(package_file.container_path)
        assert pm.installed_version(package_file.name) == package_file.version

    @pytest.mark.action
    def test_restart(self, cell, host, state):
        # The packages don't restart the service on upgrade; admins do.
        run(host, f"systemctl restart {UNIT}")
        state["api"] = wait_for_api(cell, host)

    def test_modified_config_kept_and_restricted(self, host, state):
        assert state["password_secret"] in host.file(CONF).content_string, "config edits were lost"
        assert_mode(host, CONF, 0o640, "root", GROUP)

    def test_conffile_copies_not_world_accessible(self, host):
        for suffix in CONFFILE_COPY_SUFFIXES:
            if host.file(CONF + suffix).exists:
                assert_not_world_accessible(host, CONF + suffix)

    def test_data_and_log_directories(self, host):
        assert_mode(host, DATA_DIR, 0o750, USER, GROUP)
        assert_mode(host, LOG_DIR, 0o750, USER, GROUP)

    def test_node_id_kept(self, host, state):
        assert host.file(NODE_ID).content_string.strip() == state.get("node_id")

    def test_service_enabled_and_settings(self, host):
        service = host.service(UNIT)
        assert service.is_enabled
        assert service.is_running
        assert unit_properties(host, "User", "Group", "UMask") == {
            "User": USER, "Group": GROUP, "UMask": "0027"}

    def test_data_survived(self, state):
        api = state["api"]
        assert api.input_exists(state["input_id"]), "GELF input is gone"
        api.find_message("e2e_marker", state["marker"], timeout=60)

    def test_ingest_after_upgrade(self, cell, state):
        marker = graylog.new_marker()
        address, port = cell.port("graylog", graylog.GELF_PORT)
        # The input is relaunched after the restart; retry until it accepts.
        wait_until(lambda: graylog.send_gelf_tcp(address, port, "e2e_marker", marker) or True,
                           60, message="GELF input accepting connections")
        state["api"].find_message("e2e_marker", marker)

    def test_no_errors_in_server_log(self, host):
        errors = unexpected_errors(host.file(f"{LOG_DIR}/server.log").content_string)
        assert errors == [], f"{len(errors)} unexpected ERROR entries in server.log:\n" + "\n".join(errors)
