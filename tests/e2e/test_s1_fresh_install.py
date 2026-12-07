"""S1/S2: fresh install of graylog-server/graylog-enterprise, start, remove, purge.

The steps run in order against one cell (graylog + mongodb + opensearch).
"""

import re

import pytest

from harness import graylog
from harness.scenario import open_cell
from harness.packages import run

USER = GROUP = "graylog"
DATA_DIR = "/var/lib/graylog-server"
LOG_DIR = "/var/log/graylog-server"
CONF = graylog.SERVER_CONF
NODE_ID = "/etc/graylog/server/node-id"
UNIT = "graylog-server"
APPARMOR_ABI = "/etc/apparmor.d/abi/4.0"
APPARMOR_PROFILE = "/etc/apparmor.d/graylog-headless-shell"

UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
# Log entries from the packaged log4j2.xml start with
# "<timestamp> <LEVEL> [Logger] message"; stack traces follow on extra lines.
ENTRY_START_RE = re.compile(r"^\S+ (TRACE|DEBUG|INFO|WARN|ERROR|FATAL) ")
# Errors that are expected in the test environment and unrelated to packaging.
# Each pattern is matched against the whole entry including its stack trace.
ALLOWED_ERRORS = [
    # graylog-enterprise runs without a license.
    re.compile(r"\[(AuditLogger|MongoAuditLogPeriodical)\] .*no valid license"),
    # Graylog startup race: the field type poller (1s interval) queries an
    # index set whose first index is still being allocated. Seen with
    # graylog-server and graylog-enterprise 7.3.0-alpha.2.
    re.compile(r"\[IndexFieldTypePollerPeriodical\] Uncaught exception in Periodical\n"
               r"(.*\n)*Caused by: .*all shards failed"),
]


def log_entries(text):
    """Splits a server.log into entries (first line plus continuation lines)."""
    entries = []
    for line in text.splitlines():
        if ENTRY_START_RE.match(line) or not entries:
            entries.append(line)
        else:
            entries[-1] += "\n" + line
    return entries


def summarize(entry):
    """First line and "Caused by" lines of a log entry."""
    lines = entry.splitlines()
    return "\n".join([lines[0], *(f"    {l}" for l in lines[1:] if l.startswith("Caused by:"))])


@pytest.fixture(scope="class")
def cell(request, package_file):
    yield from open_cell(request, f"s1-{package_file.name}",
                         ["graylog", "mongodb", "opensearch"], package_file.line)


@pytest.fixture(scope="class")
def host(cell):
    return cell.host("graylog")


@pytest.fixture(scope="class")
def state(package):
    """Values shared between the steps of one scenario run (per package)."""
    return {}


def assert_mode(host, path, mode, user, group):
    f = host.file(path)
    assert f.exists, f"{path} does not exist"
    actual = (oct(f.mode), f.user, f.group)
    assert actual == (oct(mode), user, group), f"{path}: got {actual}, want {(oct(mode), user, group)}"


@pytest.mark.incremental
@pytest.mark.parametrize("package", ["graylog-server", "graylog-enterprise"], scope="class")
class TestFreshInstall:

    @pytest.mark.action
    def test_install(self, pm, package_file, state):
        result = pm.install(package_file.container_path)
        state["install_output"] = result.stdout + result.stderr
        assert pm.installed_version(package_file.name) == package_file.version

    def test_service_not_started_automatically(self, host, state):
        service = host.service(UNIT)
        assert not service.is_enabled
        assert not service.is_running
        assert "does NOT start automatically" in state["install_output"]

    def test_user_and_group(self, host, os_config):
        user = host.user(USER)
        assert user.exists
        assert user.group == GROUP
        assert user.home == DATA_DIR
        assert user.shell == ("/bin/false" if os_config.family == "deb" else "/sbin/nologin")
        assert user.uid < 1000, "must be a system user"
        assert host.group(GROUP).exists

    def test_data_and_log_directories(self, host):
        assert_mode(host, DATA_DIR, 0o750, USER, GROUP)
        assert_mode(host, LOG_DIR, 0o750, USER, GROUP)

    def test_config_file_restricted(self, host):
        assert_mode(host, CONF, 0o640, "root", GROUP)

    def test_node_id_created(self, host, state):
        node_id = host.file(NODE_ID).content_string.strip()
        assert UUID_RE.match(node_id), f"unexpected node-id {node_id!r}"
        state["node_id"] = node_id

    def test_unit_settings(self, host):
        props = run(host, f"systemctl show -p User -p Group -p UMask {UNIT}").stdout.split()
        assert sorted(props) == ["Group=graylog", "UMask=0027", "User=graylog"]

    def test_apparmor_profile(self, host):
        if not host.file(APPARMOR_ABI).exists:
            pytest.skip(f"{APPARMOR_ABI} missing, the profile is only deployed with AppArmor 4")
        assert_mode(host, APPARMOR_PROFILE, 0o644, "root", "root")

    @pytest.mark.action
    def test_configure_and_start(self, cell, host, state):
        graylog.configure_server(cell, elasticsearch_hosts="http://opensearch:9200")
        # The edit is in place, the restricted permissions must be unchanged.
        assert_mode(host, CONF, 0o640, "root", GROUP)

        run(host, f"systemctl enable --now {UNIT}")
        state["api"] = api = graylog.Api(cell.url("graylog", graylog.API_PORT))
        api.wait_alive(
            check=lambda: graylog.check_unit_healthy(host, UNIT),
            diagnostics=lambda: graylog.unit_diagnostics(host, UNIT, f"{LOG_DIR}/server.log"),
        )

    def test_service_running_as_service_user(self, host):
        service = host.service(UNIT)
        assert service.is_enabled
        assert service.is_running
        pid = run(host, f"systemctl show -p MainPID --value {UNIT}").stdout.strip()
        assert host.file(f"/proc/{pid}").user == USER

    @pytest.mark.action
    def test_ingest_message(self, cell, state):
        api = state["api"]
        state["input_id"] = api.create_gelf_tcp_input()
        state["marker"] = marker = graylog.new_marker()
        address, port = cell.port("graylog", graylog.GELF_PORT)
        graylog.send_gelf_tcp(address, port, "e2e_marker", marker)
        api.find_message("e2e_marker", marker)

    def test_service_files_not_world_accessible(self, host):
        # Files created by the running service (journal, server.log) must
        # follow the unit's UMask=0027.
        assert host.file(f"{DATA_DIR}/journal").is_directory
        assert host.file(f"{LOG_DIR}/server.log").is_file
        found = run(host, f"find {DATA_DIR} {LOG_DIR} -perm /o=rwx").stdout.strip()
        assert found == "", f"world-accessible files:\n{found}"

    def test_no_errors_in_server_log(self, host):
        log = host.file(f"{LOG_DIR}/server.log").content_string
        errors = [summarize(e) for e in log_entries(log)
                  if ENTRY_START_RE.match(e).group(1) in ("ERROR", "FATAL")
                  and not any(a.search(e) for a in ALLOWED_ERRORS)]
        assert errors == [], f"{len(errors)} unexpected ERROR entries in server.log:\n" + "\n".join(errors)

    @pytest.mark.action
    def test_remove(self, pm, host, package_file, os_config, state):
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
        assert not host.file(conf).mode & 0o007, f"{conf} is world-accessible"

    @pytest.mark.action
    def test_purge(self, pm, host, package_file, os_config):
        if os_config.family != "deb":
            pytest.skip("RPM has no purge")
        pm.purge(package_file.name)
        for path in (DATA_DIR, LOG_DIR, NODE_ID, CONF):
            assert not host.file(path).exists, f"{path} still exists after purge"
        assert not host.user(USER).exists
        assert not host.group(GROUP).exists
