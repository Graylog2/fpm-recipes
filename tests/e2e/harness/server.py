"""Shared expectations for graylog-server/graylog-enterprise scenarios."""

import re
from collections.abc import Callable, Iterable
from datetime import datetime

from testinfra.host import Host

from . import graylog
from .cell import Cell
from .packages import run

USER = GROUP = "graylog"
DATA_DIR = "/var/lib/graylog-server"
LOG_DIR = "/var/log/graylog-server"
CONF = graylog.SERVER_CONF
NODE_ID = "/etc/graylog/server/node-id"
UNIT = "graylog-server"
APPARMOR_ABI = "/etc/apparmor.d/abi/4.0"
APPARMOR_PROFILE = "/etc/apparmor.d/graylog-headless-shell"
# The link "systemctl enable" creates (WantedBy=multi-user.target).
ENABLED_LINK = f"/etc/systemd/system/multi-user.target.wants/{UNIT}.service"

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
    re.compile(
        r"\[IndexFieldTypePollerPeriodical\] Uncaught exception in Periodical\n"
        r"(.*\n)*Caused by: .*all shards failed"
    ),
]


def log_entries(text: str) -> list[str]:
    """Splits a server.log into entries (first line plus continuation lines)."""
    entries: list[str] = []
    for line in text.splitlines():
        if ENTRY_START_RE.match(line) or not entries:
            entries.append(line)
        else:
            entries[-1] += "\n" + line
    return entries


def entry_time(entry: str) -> datetime | None:
    """The timestamp of a log entry (UTC, timezone-aware), if it has one."""
    if not ENTRY_START_RE.match(entry):
        return None
    try:
        return datetime.fromisoformat(entry.split(" ", 1)[0])
    except ValueError:
        return None


def summarize(entry: str) -> str:
    """First line and "Caused by" lines of a log entry."""
    first, *rest = entry.splitlines()
    return "\n".join([first, *(f"    {line}" for line in rest if line.startswith("Caused by:"))])


def _level(entry: str) -> str | None:
    match = ENTRY_START_RE.match(entry)
    return match.group(1) if match else None


def error_entries(log_text: str, allowed: Iterable[re.Pattern[str]] = ALLOWED_ERRORS) -> list[str]:
    """ERROR/FATAL entries in a log that aren't allowed, with their stack traces.

    Works for server.log and datanode.log, which share the entry format.
    """
    allowed = list(allowed)
    return [
        e for e in log_entries(log_text) if _level(e) in ("ERROR", "FATAL") and not any(a.search(e) for a in allowed)
    ]


def unexpected_errors(log_text: str, allowed: Iterable[re.Pattern[str]] = ALLOWED_ERRORS) -> list[str]:
    """Summaries of the entries error_entries() returns."""
    return [summarize(e) for e in error_entries(log_text, allowed)]


def assert_mode(host: Host, path: str, mode: int, user: str, group: str) -> None:
    f = host.file(path)
    assert f.exists, f"{path} does not exist"
    actual = (oct(f.mode), f.user, f.group)
    assert actual == (oct(mode), user, group), f"{path}: got {actual}, want {(oct(mode), user, group)}"


def assert_not_world_accessible(host: Host, path: str) -> None:
    f = host.file(path)
    assert f.exists, f"{path} does not exist"
    assert not f.mode & 0o007, f"{path} is world-accessible ({oct(f.mode)})"


def unit_properties(host: Host, *names: str, unit: str = UNIT) -> dict[str, str]:
    args = " ".join(f"-p {n}" for n in names)
    out = run(host, f"systemctl show {args} {unit}").stdout
    return dict(line.split("=", 1) for line in out.splitlines() if "=" in line)


def wait_for_api(
    cell: Cell, host: Host, timeout: float = 300, extra_diagnostics: Callable[[], str] | None = None
) -> graylog.Api:
    """Waits until the server API is ALIVE; fails early if the unit crashes.

    `extra_diagnostics` adds text to the error on failure, e.g. from a host
    the server depends on.
    """

    def diagnostics() -> str:
        text = graylog.unit_diagnostics(host, UNIT, f"{LOG_DIR}/server.log")
        return f"{text}\n{extra_diagnostics()}" if extra_diagnostics else text

    api = graylog.Api(cell.url("graylog", graylog.API_PORT))
    api.wait_alive(timeout=timeout, check=lambda: graylog.check_unit_healthy(host, UNIT), diagnostics=diagnostics)
    return api
