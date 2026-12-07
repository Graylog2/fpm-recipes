"""Locating packages under test and driving the OS package manager."""

import re
from dataclasses import dataclass
from pathlib import Path

# graylog-server_7.3.0-3.alpha.2_amd64.deb
_DEB_RE = re.compile(r"^(?P<name>[a-z0-9.+-]+)_(?P<version>[^_]+)_(?P<arch>[a-z0-9]+)\.deb$")
# graylog-server-7.3.0-3.alpha.2.x86_64.rpm
_RPM_RE = re.compile(r"^(?P<name>[a-z0-9.+-]+?)-(?P<version>\d[^-]*-[^-]+)\.(?P<arch>[a-z0-9_]+)\.rpm$")

CONTAINER_PKG_DIR = "/packages"


@dataclass(frozen=True)
class PackageFile:
    name: str
    version: str  # "<upstream>-<revision>" as the package manager reports it
    path: Path

    @property
    def line(self):
        """The Graylog line, e.g. "7.3" for version "7.3.0-3.alpha.2"."""
        return ".".join(self.version.split(".")[:2])

    @property
    def container_path(self):
        return f"{CONTAINER_PKG_DIR}/{self.path.name}"


def find_package(pkg_dir, family, name):
    """Returns the single package file for `name`, or None if there is none."""
    pattern = _DEB_RE if family == "deb" else _RPM_RE
    found = []
    for path in sorted(Path(pkg_dir).glob(f"*.{family}")):
        m = pattern.match(path.name)
        if m and m["name"] == name:
            found.append(PackageFile(name=name, version=m["version"], path=path))
    if len(found) > 1:
        names = ", ".join(p.path.name for p in found)
        raise RuntimeError(f"More than one {name} package in {pkg_dir}: {names}")
    return found[0] if found else None


class CommandFailed(AssertionError):
    pass


def run(host, cmd):
    """Runs `cmd` on a testinfra host and fails with its full output if needed."""
    result = host.run(cmd)
    if result.rc != 0:
        raise CommandFailed(
            f"Command failed with exit code {result.rc}: {cmd}\n"
            f"--- stdout ---\n{result.stdout}\n--- stderr ---\n{result.stderr}"
        )
    return result


class PackageManager:
    """Package operations as a customer would run them."""

    def __init__(self, host):
        self.host = host

    @staticmethod
    def for_family(family, host):
        return {"deb": Apt, "rpm": Dnf}[family](host)


class Apt(PackageManager):
    family = "deb"

    def install(self, *targets):
        run(self.host, "apt-get update -q")
        return run(self.host, f"apt-get install -y -q {' '.join(targets)} </dev/null")

    def remove(self, name):
        return run(self.host, f"apt-get remove -y -q {name} </dev/null")

    def purge(self, name):
        return run(self.host, f"apt-get purge -y -q {name} </dev/null")

    def installed_version(self, name):
        result = self.host.run(f"dpkg-query -W -f '${{db:Status-Status}} ${{Version}}' {name}")
        if result.rc != 0:
            return None
        status, _, version = result.stdout.partition(" ")
        return version if status == "installed" else None

    def log_files(self):
        return ["/var/log/apt/term.log", "/var/log/apt/history.log", "/var/log/dpkg.log"]


class Dnf(PackageManager):
    family = "rpm"

    def install(self, *targets):
        return run(self.host, f"dnf install -y -q {' '.join(targets)}")

    def remove(self, name):
        return run(self.host, f"dnf remove -y -q {name}")

    def purge(self, name):
        raise NotImplementedError("RPM has no purge")

    def installed_version(self, name):
        result = self.host.run(f"rpm -q --qf '%{{VERSION}}-%{{RELEASE}}' {name}")
        return result.stdout if result.rc == 0 else None

    def log_files(self):
        return ["/var/log/dnf.log", "/var/log/dnf.rpm.log"]
