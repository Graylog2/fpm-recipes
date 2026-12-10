"""Shared expectations for graylog-datanode scenarios."""

import re

from testinfra.host import Host

from . import graylog, server
from .cell import Cell, wait_until
from .packages import run

SERVICE = "datanode"  # the systemd host in compose.yaml
USER = GROUP = "graylog-datanode"
DATA_DIR = "/var/lib/graylog-datanode"
LOG_DIR = "/var/log/graylog-datanode"
LOG_FILE = f"{LOG_DIR}/datanode.log"
CONF = "/etc/graylog/datanode/datanode.conf"
NODE_ID = "/etc/graylog/datanode/node-id"
UNIT = "graylog-datanode"
# Created by the package for the managed OpenSearch.
OPENSEARCH_DIRS = (
    f"{DATA_DIR}/opensearch",
    f"{DATA_DIR}/opensearch/config",
    f"{DATA_DIR}/opensearch/data",
    f"{LOG_DIR}/opensearch",
)

# Errors in datanode.log that are expected in the test environment and
# unrelated to packaging. Matched against the whole entry like the server's.
ALLOWED_ERRORS: list[re.Pattern[str]] = []


def configure_datanode(cell: Cell, password_secret: str, **options: str) -> dict[str, str]:
    """Edits datanode.conf in place with the settings needed to join the server.

    `password_secret` must be the server's.
    """
    settings = {"password_secret": password_secret, "mongodb_uri": graylog.MONGODB_URI, **options}
    graylog.edit_config(cell, SERVICE, CONF, settings)
    return settings


def wait_available(api: graylog.Api, host: Host, timeout: float = 300) -> dict[str, object]:
    """Waits until the server reports a data node as AVAILABLE and returns it.

    Fails early if the data node unit crashes.
    """

    def available() -> dict[str, object]:
        graylog.check_unit_healthy(host, UNIT)
        nodes = api.datanodes()
        for node in nodes:
            if node.get("datanode_status") == "AVAILABLE":
                return node
        # Raising makes the states show up in the timeout error.
        raise RuntimeError(f"data nodes: {[(n.get('hostname'), n.get('datanode_status')) for n in nodes]}")

    try:
        return wait_until(available, timeout, interval=3, message="data node AVAILABLE", fatal=(graylog.ServiceFailed,))
    except (TimeoutError, graylog.ServiceFailed) as e:
        raise type(e)(f"{e}\n{graylog.unit_diagnostics(host, UNIT, LOG_FILE)}") from None


def error_diagnostics(host: Host, limit: int = 3, lines: int = 15) -> str:
    """The first unexpected ERROR entries of datanode.log, shortened, for error messages.

    The data node keeps running when its OpenSearch fails, so the cause is
    only in the log, often far above its tail.
    """
    log = host.file(LOG_FILE)
    if not log.exists:
        return f"--- {LOG_FILE} errors ---\n(missing)"
    errors = server.error_entries(log.content_string, ALLOWED_ERRORS)
    shown = ["\n".join(e.splitlines()[:lines]) for e in errors[:limit]]
    more = [f"... {len(errors) - limit} more"] if len(errors) > limit else []
    return "\n".join([f"--- {LOG_FILE} errors ---", *(shown or ["(none)"]), *more])


def unit_processes(host: Host) -> list[str]:
    """PIDs in the unit's cgroup: the data node and the OpenSearch it manages."""
    cgroup = run(host, f"systemctl show -p ControlGroup --value {UNIT}").stdout.strip()
    assert cgroup, f"{UNIT} has no cgroup"
    return host.file(f"/sys/fs/cgroup{cgroup}/cgroup.procs").content_string.split()
