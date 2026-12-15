"""Locating packages under test and driving the OS package manager."""

import re
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar

import yaml
from testinfra.backend.base import CommandResult
from testinfra.host import Host

# graylog-server_7.3.0-3.alpha.2_amd64.deb
_DEB_RE = re.compile(r"^(?P<name>[a-z0-9.+-]+)_(?P<version>[^_]+)_(?P<arch>[a-z0-9]+)\.deb$")
# graylog-server-7.3.0-3.alpha.2.x86_64.rpm
_RPM_RE = re.compile(r"^(?P<name>[a-z0-9.+-]+?)-(?P<version>\d[^-]*-[^-]+)\.(?P<arch>[a-z0-9_]+)\.rpm$")

CONTAINER_PKG_DIR = "/packages"

# Copies of a config file that dpkg and rpm create next to it on upgrades
# and removals.
CONFFILE_COPY_SUFFIXES = (".dpkg-dist", ".dpkg-old", ".dpkg-bak", ".dpkg-new", ".rpmnew", ".rpmsave", ".rpmorig")

DATA_FILE = Path(__file__).resolve().parents[3] / "recipes" / "data.yml"


@dataclass(frozen=True)
class PackageFile:
    name: str
    version: str  # "<upstream>-<revision>" as the package manager reports it
    path: Path

    @property
    def line(self) -> str:
        """The Graylog line, e.g. "7.3" for version "7.3.0-3.alpha.2"."""
        return ".".join(self.version.split(".")[:2])

    @property
    def container_path(self) -> str:
        return f"{CONTAINER_PKG_DIR}/{self.path.name}"


def _recipe_data() -> dict[str, Any] | None:
    try:
        with open(DATA_FILE) as f:
            data: dict[str, Any] = yaml.safe_load(f)
    except OSError:
        return None
    return data


def recipe_line() -> str | None:
    """The Graylog line recipes/data.yml builds, e.g. "7.3"."""
    data = _recipe_data()
    line = (data or {}).get("default", {}).get("version_major")
    return str(line) if line else None


def recipe_version(name: str) -> str | None:
    """The "<version>-<revision>" that recipes/data.yml currently builds for `name`.

    None if the data file or the keys are missing.
    """
    data = _recipe_data()
    if data is None:
        return None
    entry = {**data.get("default", {}), **(data.get(name) or {})}
    if "version" not in entry or "revision" not in entry:
        return None
    return f"{entry['version']}-{entry['revision']}"


def package_files(pkg_dir: str | Path, family: str) -> list[PackageFile]:
    """All package files of the family in `pkg_dir`, sorted by file name.

    Files not named like a package build (e.g. the repository package's
    "_latest" copies) are ignored.
    """
    pattern = _DEB_RE if family == "deb" else _RPM_RE
    found = []
    for path in sorted(Path(pkg_dir).glob(f"*.{family}")):
        m = pattern.match(path.name)
        if m:
            found.append(PackageFile(name=m["name"], version=m["version"], path=path))
    return found


def find_package(pkg_dir: str | Path, family: str, name: str) -> PackageFile | None:
    """Returns the package file for `name`, or None if there is none.

    scripts/build-pkg writes every build to target/, so the directory may hold
    older builds too. Then the one with the version recipes/data.yml builds is
    used; if there isn't exactly one, it's an error.
    """
    found = [f for f in package_files(pkg_dir, family) if f.name == name]
    if len(found) <= 1:
        return found[0] if found else None
    current = recipe_version(name)
    matching = [p for p in found if p.version == current]
    if len(matching) == 1:
        return matching[0]
    names = ", ".join(p.path.name for p in found)
    raise RuntimeError(
        f"More than one {name} package in {pkg_dir} ({names}) and {len(matching)} with the version "
        f"recipes/data.yml builds ({current}). Remove the others or use --pkg-dir with only the packages to test."
    )


class CommandFailed(AssertionError):
    pass


def run(host: Host, cmd: str) -> CommandResult:
    """Runs `cmd` on a testinfra host and fails with its full output if needed."""
    result = host.run(cmd)
    if result.rc != 0:
        raise CommandFailed(
            f"Command failed with exit code {result.rc}: {cmd}\n"
            f"--- stdout ---\n{result.stdout}\n--- stderr ---\n{result.stderr}"
        )
    return result


class PackageManager(ABC):
    """Package operations as a customer would run them."""

    family: ClassVar[str]

    def __init__(self, host: Host) -> None:
        self.host = host

    @staticmethod
    def for_family(family: str, host: Host) -> "PackageManager":
        managers: dict[str, type[PackageManager]] = {"deb": Apt, "rpm": Dnf}
        return managers[family](host)

    @abstractmethod
    def install_https_prerequisites(self) -> None: ...

    @abstractmethod
    def refresh(self) -> CommandResult:
        """Fetches the package lists, e.g. after adding a repository."""

    @abstractmethod
    def install_version(self, name: str, version: str) -> CommandResult: ...

    @abstractmethod
    def upgrade_from_file(self, path: str) -> CommandResult:
        """Upgrades from a package file, keeping modified config files."""

    @abstractmethod
    def switch(self, old: str, path: str) -> CommandResult:
        """Replaces the installed package `old` by the package file `path`.

        For packages that conflict with each other, like graylog-server and
        graylog-enterprise. Modified config files are kept.
        """

    @abstractmethod
    def available_versions(self, name: str) -> list[str]:
        """All versions of `name` in the configured repositories."""

    @abstractmethod
    def version_lt(self, a: str, b: str) -> bool: ...

    @abstractmethod
    def install(self, *targets: str) -> CommandResult: ...

    @abstractmethod
    def remove(self, name: str) -> CommandResult: ...

    @abstractmethod
    def purge(self, name: str) -> CommandResult: ...

    @abstractmethod
    def installed_version(self, name: str) -> str | None:
        """The installed version of `name`, or None if it isn't installed."""

    @abstractmethod
    def log_files(self) -> list[str]: ...


class Apt(PackageManager):
    family = "deb"

    # Unattended upgrades keep a modified conffile, like most automation does.
    KEEP_CONFFILES = "-o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold"

    def install_https_prerequisites(self) -> None:
        # What a customer following the docs has (via wget/curl), but the
        # minimal images don't.
        self.install("ca-certificates")

    def refresh(self) -> CommandResult:
        return run(self.host, "apt-get update -q")

    def install_version(self, name: str, version: str) -> CommandResult:
        return self.install(f"{name}={version}")

    def upgrade_from_file(self, path: str) -> CommandResult:
        run(self.host, "apt-get update -q")
        return run(self.host, f"apt-get install -y -q {self.KEEP_CONFFILES} {path} </dev/null")

    def switch(self, old: str, path: str) -> CommandResult:
        # apt removes the conflicting package itself (remove, not purge).
        return self.upgrade_from_file(path)

    def available_versions(self, name: str) -> list[str]:
        out = self.host.run(f"apt-cache madison {name}").stdout
        rows = (line.split("|") for line in out.splitlines())
        return sorted({cols[1].strip() for cols in rows if len(cols) >= 2})

    def version_lt(self, a: str, b: str) -> bool:
        return self.host.run(f"dpkg --compare-versions '{a}' lt '{b}'").rc == 0

    def install(self, *targets: str) -> CommandResult:
        run(self.host, "apt-get update -q")
        return run(self.host, f"apt-get install -y -q {' '.join(targets)} </dev/null")

    def remove(self, name: str) -> CommandResult:
        return run(self.host, f"apt-get remove -y -q {name} </dev/null")

    def purge(self, name: str) -> CommandResult:
        return run(self.host, f"apt-get purge -y -q {name} </dev/null")

    def installed_version(self, name: str) -> str | None:
        result = self.host.run(f"dpkg-query -W -f '${{db:Status-Status}} ${{Version}}' {name}")
        if result.rc != 0:
            return None
        status, _, version = result.stdout.partition(" ")
        return version if status == "installed" else None

    def log_files(self) -> list[str]:
        return ["/var/log/apt/term.log", "/var/log/apt/history.log", "/var/log/dpkg.log"]


class Dnf(PackageManager):
    family = "rpm"

    def install_https_prerequisites(self) -> None:
        pass  # ca-certificates are part of the base image

    def refresh(self) -> CommandResult:
        return run(self.host, "dnf makecache -q")

    def install_version(self, name: str, version: str) -> CommandResult:
        return self.install(f"{name}-{version}")

    def upgrade_from_file(self, path: str) -> CommandResult:
        # Modified %config(noreplace) files are kept, the new one is .rpmnew.
        return self.install(path)

    def switch(self, old: str, path: str) -> CommandResult:
        # One transaction; "dnf install" alone refuses because of the conflict.
        return run(self.host, f"dnf swap -y {old} {path}")

    def available_versions(self, name: str) -> list[str]:
        out = self.host.run(f"dnf repoquery -q --showduplicates --qf '%{{version}}-%{{release}}' {name}").stdout
        return sorted({line.strip() for line in out.splitlines() if line.strip()})

    def version_lt(self, a: str, b: str) -> bool:
        out = run(self.host, f"""rpm --eval '%{{lua: print(rpm.vercmp("{a}", "{b}"))}}'""").stdout
        return out.strip() == "-1"

    # No "-q": it also hides the output of the package scriptlets.
    def install(self, *targets: str) -> CommandResult:
        return run(self.host, f"dnf install -y {' '.join(targets)}")

    def remove(self, name: str) -> CommandResult:
        return run(self.host, f"dnf remove -y {name}")

    def purge(self, name: str) -> CommandResult:
        raise NotImplementedError("RPM has no purge")

    def installed_version(self, name: str) -> str | None:
        result = self.host.run(f"rpm -q --qf '%{{VERSION}}-%{{RELEASE}}' {name}")
        return result.stdout if result.rc == 0 else None

    def log_files(self) -> list[str]:
        return ["/var/log/dnf.log", "/var/log/dnf.rpm.log"]


def newest_older_version(pm: PackageManager, name: str, than: str) -> str | None:
    """The newest version of `name` in the repositories that is older than `than`."""
    newest: str | None = None
    for version in pm.available_versions(name):
        if pm.version_lt(version, than) and (newest is None or pm.version_lt(newest, version)):
            newest = version
    return newest
