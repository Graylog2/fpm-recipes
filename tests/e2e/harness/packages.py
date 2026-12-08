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

    # Unattended upgrades keep a modified conffile, like most automation does.
    KEEP_CONFFILES = "-o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold"

    def install_https_prerequisites(self):
        # What a customer following the docs has (via wget/curl), but the
        # minimal images don't.
        self.install("ca-certificates")

    def refresh(self):
        """Fetches the package lists, e.g. after adding a repository."""
        return run(self.host, "apt-get update -q")

    def install_version(self, name, version):
        return self.install(f"{name}={version}")

    def upgrade_from_file(self, path):
        run(self.host, "apt-get update -q")
        return run(self.host, f"apt-get install -y -q {self.KEEP_CONFFILES} {path} </dev/null")

    def available_versions(self, name):
        """All versions of `name` in the configured repositories."""
        out = self.host.run(f"apt-cache madison {name}").stdout
        return sorted({cols[1].strip() for cols in (l.split("|") for l in out.splitlines()) if len(cols) >= 2})

    def version_lt(self, a, b):
        return self.host.run(f"dpkg --compare-versions '{a}' lt '{b}'").rc == 0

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

    def install_https_prerequisites(self):
        pass  # ca-certificates are part of the base image

    def refresh(self):
        return run(self.host, "dnf makecache -q")

    def install_version(self, name, version):
        return self.install(f"{name}-{version}")

    def upgrade_from_file(self, path):
        # Modified %config(noreplace) files are kept, the new one is .rpmnew.
        return self.install(path)

    def available_versions(self, name):
        out = self.host.run(f"dnf repoquery -q --showduplicates --qf '%{{version}}-%{{release}}' {name}").stdout
        return sorted({l.strip() for l in out.splitlines() if l.strip()})

    def version_lt(self, a, b):
        out = run(self.host, f"""rpm --eval '%{{lua: print(rpm.vercmp("{a}", "{b}"))}}'""").stdout
        return out.strip() == "-1"

    # No "-q": it also hides the output of the package scriptlets.
    def install(self, *targets):
        return run(self.host, f"dnf install -y {' '.join(targets)}")

    def remove(self, name):
        return run(self.host, f"dnf remove -y {name}")

    def purge(self, name):
        raise NotImplementedError("RPM has no purge")

    def installed_version(self, name):
        result = self.host.run(f"rpm -q --qf '%{{VERSION}}-%{{RELEASE}}' {name}")
        return result.stdout if result.rc == 0 else None

    def log_files(self):
        return ["/var/log/dnf.log", "/var/log/dnf.rpm.log"]


def newest_older_version(pm, name, than):
    """The newest version of `name` in the repositories that is older than `than`."""
    newest = None
    for version in pm.available_versions(name):
        if pm.version_lt(version, than) and (newest is None or pm.version_lt(newest, version)):
            newest = version
    return newest
