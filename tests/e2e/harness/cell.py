"""A test cell: one Docker Compose project with systemd hosts and backends."""

import os
import secrets
import subprocess
import sys
import time
from pathlib import Path

import testinfra

from . import SUITE_DIR

COMPOSE_FILE = SUITE_DIR / "compose.yaml"


class Cell:
    """Wraps `docker compose` for one isolated scenario environment.

    The compose file and project directory are always passed explicitly so a
    COMPOSE_FILE or similar in the environment can't redirect the commands.
    """

    def __init__(self, name, os_name, pkg_dir, line_config, services):
        self.project = f"e2e-{name}-{secrets.token_hex(3)}"
        self.services = list(services)
        self.env = {
            # Drop COMPOSE_* settings of the caller (e.g. COMPOSE_FILE).
            **{k: v for k, v in os.environ.items() if not k.startswith("COMPOSE_")},
            "E2E_OS": os_name,
            "E2E_PKG_DIR": str(Path(pkg_dir).resolve()),
            "E2E_MONGODB_VERSION": line_config.mongodb,
            "E2E_OPENSEARCH_VERSION": line_config.opensearch,
            # Activates the profiles of the backends this cell uses.
            "COMPOSE_PROFILES": ",".join(self.services),
        }
        self._hosts = {}

    def compose(self, *args, check=True, capture=False, timeout=600):
        cmd = [
            "docker", "compose",
            "-f", str(COMPOSE_FILE),
            "--project-directory", str(SUITE_DIR),
            "-p", self.project,
            *args,
        ]
        result = subprocess.run(
            cmd, env=self.env, text=True, timeout=timeout,
            stdout=subprocess.PIPE if capture else None,
            stderr=subprocess.STDOUT if capture else None,
        )
        if check and result.returncode != 0:
            output = f"\n{result.stdout}" if capture else ""
            raise RuntimeError(f"Command failed ({result.returncode}): {' '.join(cmd)}{output}")
        return result

    def up(self):
        self.compose("up", "-d", "--wait", "--wait-timeout", "300", *self.services)
        for service in self.systemd_services():
            self.wait_for_systemd(service)

    def down(self):
        self.compose("down", "-v", "--remove-orphans", check=False, capture=True)

    def systemd_services(self):
        # Backends are plain containers, every other service is a systemd host.
        return [s for s in self.services if s not in ("mongodb", "opensearch")]

    def container_id(self, service):
        cid = self.compose("ps", "-a", "-q", service, capture=True).stdout.strip()
        if not cid:
            raise RuntimeError(f"No container for service {service} in {self.project}")
        return cid

    def host(self, service):
        """A testinfra host running commands as root inside the container."""
        if service not in self._hosts:
            self._hosts[service] = testinfra.get_host(f"docker://{self.container_id(service)}")
        return self._hosts[service]

    def wait_for_systemd(self, service, timeout=120):
        result = self.host(service).run(f"timeout {timeout} systemctl is-system-running --wait")
        state = result.stdout.strip()
        if state != "running":
            failed = self.host(service).run("systemctl --failed --no-pager").stdout
            raise RuntimeError(f"systemd in {service} is {state or 'not ready'}:\n{failed}")

    def port(self, service, container_port):
        """Returns (host, port) of a published container port."""
        out = self.compose("port", service, str(container_port), capture=True).stdout.strip()
        address, _, port = out.rpartition(":")
        return address, int(port)

    def url(self, service, container_port):
        address, port = self.port(service, container_port)
        return f"http://{address}:{port}"

    def read_file(self, service, path):
        return self._exec(service, ["cat", path]).stdout

    def write_file(self, service, path, content):
        """Overwrites `path` in place, so owner, group and mode are kept."""
        self._exec(service, ["sh", "-c", 'cat > "$1"', "sh", path], stdin=content)

    def copy_to(self, service, local_path, container_dir="/var/tmp"):
        """Copies a file into the container and returns its path there.

        /tmp is a tmpfs in the systemd hosts, which `docker cp` can't write to.
        """
        target = f"{container_dir}/{Path(local_path).name}"
        subprocess.run(["docker", "cp", str(local_path), f"{self.container_id(service)}:{target}"],
                       check=True, capture_output=True, timeout=120)
        return target

    def _exec(self, service, argv, stdin=None):
        cmd = ["docker", "exec", "-i", self.container_id(service), *argv]
        result = subprocess.run(cmd, input=stdin, text=True, capture_output=True, timeout=120)
        if result.returncode != 0:
            raise RuntimeError(f"Command failed ({result.returncode}): {' '.join(argv)}\n{result.stderr}")
        return result

    def collect_artifacts(self, dest, extra_files=()):
        """Saves logs of all services to `dest`. Never raises."""
        dest = Path(dest)
        dest.mkdir(parents=True, exist_ok=True)

        def save(name, func):
            try:
                (dest / name).write_text(func())
            except Exception as e:  # noqa: BLE001 - diagnostics must not fail the test
                (dest / f"{name}.error").write_text(f"{type(e).__name__}: {e}\n")

        save("compose.log", lambda: self.compose("logs", "--no-color", "--timestamps",
                                                 capture=True, check=False).stdout)
        for service in self.systemd_services():
            host = lambda s=service: self.host(s)
            save(f"{service}.journal.log",
                 lambda: host().run("journalctl --no-pager -o short-iso").stdout)
            save(f"{service}.units.txt",
                 lambda: host().run("systemctl list-units --all --no-pager").stdout)
            try:
                cid = self.container_id(service)
            except Exception:  # noqa: BLE001 - container never came up
                continue
            for path in ("/var/log/graylog-server", "/var/log/graylog-datanode", *extra_files):
                target = dest / service / path.strip("/")
                target.parent.mkdir(parents=True, exist_ok=True)
                # Fails quietly for paths that don't exist in this scenario.
                subprocess.run(["docker", "cp", f"{cid}:{path}", str(target)],
                               capture_output=True, check=False)


def build_images(os_name):
    """(Re)builds the systemd host image so Dockerfile changes always apply.

    "docker compose up" alone reuses an existing image with the same tag.
    """
    env = {k: v for k, v in os.environ.items() if not k.startswith("COMPOSE_")}
    env["E2E_OS"] = os_name
    subprocess.run(
        ["docker", "compose", "-f", str(COMPOSE_FILE), "--project-directory", str(SUITE_DIR),
         "-p", "e2e-build", "build", "graylog"],
        env=env, check=True, timeout=1800,
    )


def wait_until(predicate, timeout, interval=2.0, message="condition", fatal=()):
    """Polls `predicate` until it returns a truthy value and returns that value.

    Exceptions are retried until the deadline, except those in `fatal`.
    """
    deadline = time.monotonic() + timeout
    next_report = time.monotonic() + 30
    last_error = None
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


def progress(message):
    """Prints a progress line that is visible even while pytest captures output."""
    sys.__stderr__.write(f"\n    [e2e] {message}")
    sys.__stderr__.flush()
