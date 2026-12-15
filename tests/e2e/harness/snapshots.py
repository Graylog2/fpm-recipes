"""Snapshot packages from the nightly builds API on downloads.graylog.org.

Run as a script from tests/e2e to download the newest snapshot build of a
line:

    uv run python -m harness.snapshots --family deb --dest DIR

The API has no line filter and lists the newest builds of
one artifact, oldest first. Server, enterprise and data node are taken from
the same build, the newest one that has all three.
"""

import argparse
import sys
from dataclasses import dataclass
from pathlib import Path

import requests

from .packages import recipe_line

API_URL = "https://downloads.graylog.org/nightly-builds"

# Package name -> artifact name prefix in the API ("<prefix>-<family>-x64").
ARTIFACTS = {
    "graylog-server": "graylog",
    "graylog-enterprise": "graylog-enterprise",
    "graylog-datanode": "graylog-datanode",
}

# How many of the newest builds per artifact to consider.
LIMIT = 20


@dataclass(frozen=True)
class Snapshot:
    version: str  # "7.3.0-SNAPSHOT-20261214103432", the same for all packages of a build
    filename: str
    url: str

    @property
    def timestamp(self) -> str:
        return self.version.rsplit("-", 1)[-1]


def list_snapshots(package: str, family: str, limit: int = LIMIT) -> list[Snapshot]:
    params: dict[str, str | int] = {"artifact": f"{ARTIFACTS[package]}-{family}-x64", "limit": limit}
    resp = requests.get(API_URL, params=params, timeout=60)
    resp.raise_for_status()
    return [
        Snapshot(
            version=a["version"],
            filename=a["filename"],
            # The API returns http URLs; https redirects to the same file.
            url=a["url"].replace("http://", "https://", 1),
        )
        for a in resp.json()["artifacts"]
    ]


def newest_build(family: str, line: str) -> dict[str, Snapshot]:
    """The packages of the newest build of `line` that has all of them."""
    by_package = {
        package: {s.version: s for s in list_snapshots(package, family) if s.version.startswith(f"{line}.")}
        for package in ARTIFACTS
    }
    common = set.intersection(*(set(builds) for builds in by_package.values()))
    if not common:
        found = {package: sorted(builds) for package, builds in by_package.items()}
        raise LookupError(f"no {line} snapshot build with all {family} packages among the newest {LIMIT}: {found}")
    version = max(common, key=lambda v: by_package["graylog-server"][v].timestamp)
    return {package: builds[version] for package, builds in by_package.items()}


def download(snapshot: Snapshot, dest: Path) -> Path:
    path = dest / snapshot.filename
    with requests.get(snapshot.url, stream=True, timeout=600) as resp:
        resp.raise_for_status()
        with open(path, "wb") as f:
            for chunk in resp.iter_content(chunk_size=1 << 20):
                f.write(chunk)
    return path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Download the newest snapshot packages of a Graylog line.")
    parser.add_argument("--family", required=True, choices=["deb", "rpm"])
    parser.add_argument("--dest", required=True, type=Path, help="Directory to download the packages to")
    parser.add_argument("--line", help="Graylog line, e.g. 7.3 (default: version_major in recipes/data.yml)")
    parser.add_argument("--dry-run", action="store_true", help="Only print what would be downloaded")
    args = parser.parse_args(argv)

    line = args.line or recipe_line()
    if not line:
        parser.error("no --line given and no version_major in recipes/data.yml")
    try:
        build = newest_build(args.family, line)
    except LookupError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    args.dest.mkdir(parents=True, exist_ok=True)
    for snapshot in build.values():
        print(f"{snapshot.version}: {snapshot.url}")
        if not args.dry_run:
            download(snapshot, args.dest)
    return 0


if __name__ == "__main__":
    sys.exit(main())
