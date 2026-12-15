"""A test cell: one Docker Compose project with systemd hosts and backends."""

import json
import os
import secrets
import subprocess
import sys
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any, Literal, TypeVar

import testinfra
from testinfra.host import Host

from . import SUITE_DIR
from .matrix import LineConfig

COMPOSE_FILE = SUITE_DIR / "compose.yaml"
# Runs the systemd hosts without systemd as PID 1, see the file.
NO_SYSTEMD_FILE = SUITE_DIR / "compose.no-systemd.yaml"

Backend = Literal["opensearch", "datanode"]
"""Search backend of a cell, i.e. the compose profile that is active.

None activates no profile: only the "graylog" host starts.
"""

SYSTEMD_HOST_LABEL = "e2e.systemd-host"

T = TypeVar("T")


class Cell:
    """Wraps `docker compose` for one isolated scenario environment.

    The compose file and project directory are always passed explicitly so a
    COMPOSE_FILE or similar in the environment can't redirect the commands.
    The backend selects the compose profile, and with it the services besides
    the "graylog" host: see compose.yaml. Without a backend only the
    "graylog" host starts. With `systemd=False` the hosts keep their systemd
    image but don't run systemd (see compose.no-systemd.yaml).
    """

    def __init__(
        self,
        name: str,
        os_name: str,
        pkg_dir: str | Path,
        line_config: LineConfig,
        backend: Backend | None,
        systemd: bool = True,
    ) -> None:
        self.project = f"e2e-{name}-{secrets.token_hex(3)}"
        self.backend = backend
        self.systemd = systemd
        self.compose_files = [COMPOSE_FILE] if systemd else [COMPOSE_FILE, NO_SYSTEMD_FILE]
        self.env = {
            # Drop COMPOSE_* settings of the caller (e.g. COMPOSE_FILE).
            **{k: v for k, v in os.environ.items() if not k.startswith("COMPOSE_")},
            "E2E_OS": os_name,
            "E2E_PKG_DIR": str(Path(pkg_dir).resolve()),
            "E2E_MONGODB_VERSION": line_config.mongodb,
            "E2E_OPENSEARCH_VERSION": line_config.opensearch,
            "COMPOSE_PROFILES": backend or "",
        }
        self._config: dict[str, dict[str, Any]] | None = None
        self._hosts: dict[str, Host] = {}
        # Set when a scenario step fails; --keep keeps failed cells.
        self.failed = False
        # Package manager logs to collect with the artifacts.
        self.pm_logs: list[str] = []

    def compose(
        self, *args: str, check: bool = True, capture: bool = False, timeout: float = 600
    ) -> subprocess.CompletedProcess[str]:
        cmd = [
            "docker",
            "compose",
            *(arg for path in self.compose_files for arg in ("-f", str(path))),
            "--project-directory",
            str(SUITE_DIR),
            "-p",
            self.project,
            *args,
        ]
        result = subprocess.run(
            cmd,
            env=self.env,
            text=True,
            timeout=timeout,
            stdout=subprocess.PIPE if capture else None,
            stderr=subprocess.PIPE if capture else None,
        )
        if check and result.returncode != 0:
            output = f"\n{result.stdout}{result.stderr}" if capture else ""
            raise RuntimeError(f"Command failed ({result.returncode}): {' '.join(cmd)}{output}")
        return result

    def up(self) -> None:
        # Starts the services without a profile plus those of the backend.
        self.compose("up", "-d", "--wait", "--wait-timeout", "300")
        if self.systemd:
            for service in self.systemd_services():
                self.wait_for_systemd(service)

    def down(self) -> None:
        self.compose("down", "-v", "--remove-orphans", check=False, capture=True)

    def services(self) -> dict[str, dict[str, Any]]:
        """Name and configuration of the services the active profile starts."""
        if self._config is None:
            out = self.compose("config", "--format", "json", capture=True, timeout=60).stdout
            self._config = json.loads(out)["services"]
        return self._config

    def systemd_services(self) -> list[str]:
        """The services that are systemd hosts (labelled in compose.yaml).

        They are the hosts the packages go on, also when systemd isn't running.
        """
        return sorted(
            name
            for name, config in self.services().items()
            if config.get("labels", {}).get(SYSTEMD_HOST_LABEL) == "true"
        )

    def container_id(self, service: str) -> str:
        cid = self.compose("ps", "-a", "-q", service, capture=True).stdout.strip()
        if not cid:
            raise RuntimeError(f"No container for service {service} in {self.project}")
        return cid

    def host(self, service: str) -> Host:
        """A testinfra host running commands as root inside the container."""
        if service not in self._hosts:
            self._hosts[service] = testinfra.get_host(f"docker://{self.container_id(service)}")
        return self._hosts[service]

    def wait_for_systemd(self, service: str, timeout: int = 120) -> None:
        result = self.host(service).run(f"timeout {timeout} systemctl is-system-running --wait")
        state = result.stdout.strip()
        if state != "running":
            failed = self.host(service).run("systemctl --failed --no-pager").stdout
            raise RuntimeError(f"systemd in {service} is {state or 'not ready'}:\n{failed}")

    def port(self, service: str, container_port: int) -> tuple[str, int]:
        """Returns (host, port) of a published container port."""
        out = self.compose("port", service, str(container_port), capture=True).stdout.strip()
        address, _, port = out.rpartition(":")
        return address, int(port)

    def url(self, service: str, container_port: int) -> str:
        address, port = self.port(service, container_port)
        return f"http://{address}:{port}"

    def read_file(self, service: str, path: str) -> str:
        return self._exec(service, ["cat", path]).stdout

    def write_file(self, service: str, path: str, content: str) -> None:
        """Overwrites `path` in place, so owner, group and mode are kept."""
        self._exec(service, ["sh", "-c", 'cat > "$1"', "sh", path], stdin=content)

    def copy_to(self, service: str, local_path: str | Path, container_dir: str = "/var/tmp") -> str:
        """Copies a file into the container and returns its path there.

        /tmp is a tmpfs in the systemd hosts, which `docker cp` can't write to.
        """
        target = f"{container_dir}/{Path(local_path).name}"
        subprocess.run(
            ["docker", "cp", str(local_path), f"{self.container_id(service)}:{target}"],
            check=True,
            capture_output=True,
            timeout=120,
        )
        return target

    def _exec(self, service: str, argv: list[str], stdin: str | None = None) -> subprocess.CompletedProcess[str]:
        cmd = ["docker", "exec", "-i", self.container_id(service), *argv]
        result = subprocess.run(cmd, input=stdin, text=True, capture_output=True, timeout=120)
        if result.returncode != 0:
            raise RuntimeError(f"Command failed ({result.returncode}): {' '.join(argv)}\n{result.stderr}")
        return result

    def collect_artifacts(self, dest: str | Path, extra_files: Iterable[str] = ()) -> None:
        """Saves logs of all services to `dest`. Never raises."""
        dest = Path(dest)
        dest.mkdir(parents=True, exist_ok=True)

        def save(name: str, func: Callable[[], str]) -> None:
            try:
                (dest / name).write_text(func())
            except Exception as e:  # noqa: BLE001 - diagnostics must not fail the test
                (dest / f"{name}.error").write_text(f"{type(e).__name__}: {e}\n")

        def output(service: str, cmd: str) -> Callable[[], str]:
            # Deferred so save() records a failing host lookup too.
            return lambda: self.host(service).run(cmd).stdout

        save(
            "compose.log", lambda: self.compose("logs", "--no-color", "--timestamps", capture=True, check=False).stdout
        )
        try:
            services = self.systemd_services()
        except Exception as e:  # noqa: BLE001 - e.g. an invalid compose file
            (dest / "services.error").write_text(f"{type(e).__name__}: {e}\n")
            services = []
        for service in services:
            if self.systemd:
                save(f"{service}.journal.log", output(service, "journalctl --no-pager -o short-iso"))
                save(f"{service}.units.txt", output(service, "systemctl list-units --all --no-pager"))
            try:
                cid = self.container_id(service)
            except Exception:  # noqa: BLE001 - container never came up
                continue
            for path in ("/var/log/graylog-server", "/var/log/graylog-datanode", *extra_files):
                target = dest / service / path.strip("/")
                target.parent.mkdir(parents=True, exist_ok=True)
                # Fails quietly for paths that don't exist in this scenario.
                subprocess.run(["docker", "cp", f"{cid}:{path}", str(target)], capture_output=True, check=False)


def build_images(os_name: str) -> None:
    """(Re)builds the systemd host image so Dockerfile changes always apply.

    "docker compose up" alone reuses an existing image with the same tag.
    """
    env = {k: v for k, v in os.environ.items() if not k.startswith("COMPOSE_")}
    env["E2E_OS"] = os_name
    subprocess.run(
        [
            "docker",
            "compose",
            "-f",
            str(COMPOSE_FILE),
            "--project-directory",
            str(SUITE_DIR),
            "-p",
            "e2e-build",
            "build",
            "graylog",
        ],
        env=env,
        check=True,
        timeout=1800,
    )


def wait_until(
    predicate: Callable[[], T],
    timeout: float,
    interval: float = 2.0,
    message: str = "condition",
    fatal: tuple[type[BaseException], ...] = (),
) -> T:
    """Polls `predicate` until it returns a truthy value and returns that value.

    Exceptions are retried until the deadline, except those in `fatal`.
    """
    deadline = time.monotonic() + timeout
    next_report = time.monotonic() + 30
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        if time.monotonic() >= next_report:
            remaining = int(deadline - time.monotonic())
            progress(f"still waiting for {message} ({remaining}s left; last error: {last_error})")
            next_report += 30
        try:
            value = predicate()
            if value:
                return value
        except fatal:
            raise
        except Exception as e:  # noqa: BLE001 - retried until the deadline
            last_error = e
        time.sleep(interval)
    detail = f" (last error: {last_error})" if last_error else ""
    raise TimeoutError(f"Timed out after {timeout}s waiting for {message}{detail}")


def progress(message: str) -> None:
    """Prints a progress line that is visible even while pytest captures output."""
    stderr = sys.__stderr__
    if stderr is None:  # no stderr at all, e.g. under pythonw
        return
    stderr.write(f"\n    [e2e] {message}")
    stderr.flush()
