"""Configuring and talking to a Graylog server installed from a package."""

import hashlib
import json
import re
import secrets
import socket
import uuid
from collections.abc import Callable, Mapping
from typing import Any

import requests
from testinfra.host import Host

from .cell import Cell, wait_until

SERVER_CONF = "/etc/graylog/server/server.conf"
API_PORT = 9000
GELF_PORT = 12201

MONGODB_URI = "mongodb://mongodb:27017/graylog"

ADMIN_USER = "admin"
ADMIN_PASSWORD = "e2e-admin-password"


def set_option(text: str, key: str, value: str) -> str:
    """Sets `key = value` in a Graylog config file.

    Replaces the first line that sets the key, commented out or not, and
    appends the option if there is none. This is what a person editing the
    file would do, so the conffile handling of the packages sees a realistic
    modification.
    """
    pattern = re.compile(rf"^[ \t]*#?[ \t]*{re.escape(key)}[ \t]*=.*$", re.MULTILINE)
    line = f"{key} = {value}"
    text, count = pattern.subn(lambda _: line, text, count=1)
    if count == 0:
        text = text.rstrip("\n") + f"\n{line}\n"
    return text


def edit_config(cell: Cell, service: str, path: str, settings: Mapping[str, str]) -> None:
    """Sets options in a Graylog config file, in place like an admin would."""
    text = cell.read_file(service, path)
    for key, value in settings.items():
        text = set_option(text, key, value)
    cell.write_file(service, path, text)


def configure_server(cell: Cell, service: str = "graylog", **options: str) -> dict[str, str]:
    """Edits server.conf in place with the settings needed to run the server."""
    settings = {
        "password_secret": secrets.token_urlsafe(72),
        "root_password_sha2": hashlib.sha256(ADMIN_PASSWORD.encode()).hexdigest(),
        "http_bind_address": f"0.0.0.0:{API_PORT}",
        "mongodb_uri": MONGODB_URI,
        **options,
    }
    edit_config(cell, service, SERVER_CONF, settings)
    return settings


class Api:
    def __init__(self, base_url: str) -> None:
        self.base_url = base_url.rstrip("/") + "/api"
        self.session = requests.Session()
        # Talk to the published port directly, never through HTTP_PROXY etc.
        self.session.trust_env = False
        self.session.auth = (ADMIN_USER, ADMIN_PASSWORD)
        self.session.headers.update({"X-Requested-By": "e2e-tests", "Accept": "application/json"})

    def get(self, path: str, **kwargs: Any) -> requests.Response:
        resp = self.session.get(self.base_url + path, timeout=30, **kwargs)
        resp.raise_for_status()
        return resp

    def post(self, path: str, body: object, **kwargs: Any) -> requests.Response:
        resp = self.session.post(self.base_url + path, json=body, timeout=30, **kwargs)
        resp.raise_for_status()
        return resp

    def put(self, path: str, **kwargs: Any) -> requests.Response:
        resp = self.session.put(self.base_url + path, timeout=30, **kwargs)
        resp.raise_for_status()
        return resp

    def wait_alive(
        self,
        timeout: float = 300,
        check: Callable[[], None] | None = None,
        diagnostics: Callable[[], str] | None = None,
    ) -> None:
        """Waits until lbstatus is ALIVE.

        `check` is called on every poll and should raise if waiting is
        pointless (e.g. the service keeps crashing). `diagnostics` returns
        text that is added to the error on failure.
        """

        def alive() -> bool:
            if check:
                check()
            # lbstatus is text/plain only; the session's JSON Accept header
            # would get "406 Not Acceptable".
            resp = self.session.get(self.base_url + "/system/lbstatus", timeout=5, headers={"Accept": "text/plain"})
            if resp.status_code == 200 and "ALIVE" in resp.text:
                return True
            # Raising makes the reason show up in the timeout error.
            raise RuntimeError(f"lbstatus: HTTP {resp.status_code} {resp.text.strip()[:200]!r}")

        try:
            wait_until(alive, timeout, interval=3, message="Graylog lbstatus ALIVE", fatal=(ServiceFailed,))
        except (TimeoutError, ServiceFailed) as e:
            if diagnostics:
                raise type(e)(f"{e}\n{diagnostics()}") from None
            raise

    def create_gelf_tcp_input(self) -> str:
        """Creates and starts a global GELF TCP input; returns its id."""
        body = {
            "title": "e2e GELF TCP",
            "type": "org.graylog2.inputs.gelf.tcp.GELFTCPInput",
            "global": True,
            "configuration": {
                "bind_address": "0.0.0.0",
                "port": GELF_PORT,
                "recv_buffer_size": 1048576,
                "number_worker_threads": 2,
                "tls_enable": False,
                "use_null_delimiter": True,
                "max_message_size": 2097152,
                "tcp_keepalive": False,
            },
        }
        input_id: str = self.post("/system/inputs", body).json()["id"]

        try:
            # Global inputs created via the API launch on their own. Starting
            # one explicitly as well launches it twice ("Address already in use").
            self.wait_input_running(input_id, 15, interval=1)
        except TimeoutError:
            # Only start it if it isn't on its way up (e.g. created in setup mode).
            if self.input_state(input_id) not in ("STARTING", "RUNNING"):
                self.put(f"/system/inputstates/{input_id}")
            self.wait_input_running(input_id, 60)
        return input_id

    def input_state(self, input_id: str) -> str | None:
        states: list[dict[str, str]] = self.get("/system/inputstates").json()["states"]
        return next((s["state"] for s in states if s["id"] == input_id), None)

    def wait_input_running(self, input_id: str, timeout: float, interval: float = 2.0) -> None:
        wait_until(
            lambda: self.input_state(input_id) == "RUNNING",
            timeout,
            interval=interval,
            message=f"input {input_id} RUNNING",
        )

    def datanodes(self) -> list[dict[str, Any]]:
        """The data nodes the server knows, with "node_id" and "datanode_status"."""
        nodes: list[dict[str, Any]] = self.get("/system/cluster/datanodes").json()["elements"]
        return nodes

    def input_exists(self, input_id: str) -> bool:
        resp = self.session.get(f"{self.base_url}/system/inputs/{input_id}", timeout=30)
        return resp.status_code == 200

    def find_message(self, field: str, value: str, timeout: float = 120) -> None:
        """Waits until a message with `field:value` is searchable."""
        body = {
            "query_string": {"type": "elasticsearch", "query_string": f'{field}:"{value}"'},
            "timerange": {"type": "relative", "range": 86400},
            "fields_in_order": ["timestamp", "source", "message", field],
        }

        def found() -> bool:
            resp = self.session.post(
                self.base_url + "/views/search/messages", json=body, headers={"Accept": "text/csv"}, timeout=30
            )
            resp.raise_for_status()
            return value in resp.text

        wait_until(found, timeout, interval=3, message=f"message with {field}={value}")


class ServiceFailed(AssertionError):
    pass


def check_unit_healthy(host: Host, unit: str, max_restarts: int = 1) -> None:
    """Raises ServiceFailed if `unit` has failed or keeps restarting."""
    out = host.run(f"systemctl show -p ActiveState -p SubState -p NRestarts {unit}").stdout
    props = dict(line.split("=", 1) for line in out.split())
    if props.get("ActiveState") == "failed" or int(props.get("NRestarts", 0)) > max_restarts:
        raise ServiceFailed(f"{unit} is not healthy: {props}")


def unit_diagnostics(host: Host, unit: str, log_file: str) -> str:
    """Status, journal and log tail of a unit, for error messages."""
    parts = []
    for title, cmd in (
        ("systemctl status", f"systemctl status --no-pager -n 0 {unit}"),
        ("journal", f"journalctl --no-pager -n 30 -u {unit}"),
        (log_file, f"tail -n 60 {log_file}"),
    ):
        result = host.run(cmd)
        parts.append(f"--- {title} ---\n{(result.stdout + result.stderr).rstrip()}")
    return "\n".join(parts)


def send_gelf_tcp(address: str, port: int, field: str, value: str) -> None:
    """Sends one GELF message with an additional field `_<field>`."""
    message = {
        "version": "1.1",
        "host": "e2e-tests",
        "short_message": f"e2e test message {value}",
        f"_{field}": value,
    }
    with socket.create_connection((address, port), timeout=10) as sock:
        sock.sendall(json.dumps(message).encode() + b"\0")


def new_marker() -> str:
    return uuid.uuid4().hex
