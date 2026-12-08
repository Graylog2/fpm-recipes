"""Shared expectations for graylog-server/graylog-enterprise scenarios."""

import re

from . import graylog
from .packages import run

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
    # graylog-enterprise repairs a built-in role on its first start after an
    # upgrade (seen from 7.2.3-2 and 7.3.0-2.alpha.1 to 7.3.0-3.alpha.2).
    re.compile(r"\[RoleServiceImpl\] Invalid role '[^']+', fixing it\."),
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


def unexpected_errors(log_text):
    """Summaries of ERROR/FATAL entries in a server.log that aren't allowed."""
    return [summarize(e) for e in log_entries(log_text)
            if ENTRY_START_RE.match(e) and ENTRY_START_RE.match(e).group(1) in ("ERROR", "FATAL")
            and not any(a.search(e) for a in ALLOWED_ERRORS)]


def assert_mode(host, path, mode, user, group):
    f = host.file(path)
    assert f.exists, f"{path} does not exist"
    actual = (oct(f.mode), f.user, f.group)
    assert actual == (oct(mode), user, group), f"{path}: got {actual}, want {(oct(mode), user, group)}"


def assert_not_world_accessible(host, path):
    f = host.file(path)
    assert f.exists, f"{path} does not exist"
    assert not f.mode & 0o007, f"{path} is world-accessible ({oct(f.mode)})"


def unit_properties(host, *names):
    args = " ".join(f"-p {n}" for n in names)
    out = run(host, f"systemctl show {args} {UNIT}").stdout
    return dict(line.split("=", 1) for line in out.splitlines() if "=" in line)


def wait_for_api(cell, host):
    """Waits until the server API is ALIVE; fails early if the unit crashes."""
    api = graylog.Api(cell.url("graylog", graylog.API_PORT))
    api.wait_alive(
        check=lambda: graylog.check_unit_healthy(host, UNIT),
        diagnostics=lambda: graylog.unit_diagnostics(host, UNIT, f"{LOG_DIR}/server.log"),
    )
    return api
