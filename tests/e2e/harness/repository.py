"""The public Graylog package repository (packages.graylog2.org)."""

from pathlib import Path

import requests

REPO_PACKAGE_URL = "https://packages.graylog2.org/repo/packages/graylog-{line}-repository_latest.{family}"


def download_repository_package(line: str, family: str, dest_dir: str | Path) -> Path | None:
    """Downloads the graylog-<line>-repository package, as the docs instruct.

    Returns the local path, or None if there is no repository for the line.
    """
    url = REPO_PACKAGE_URL.format(line=line, family=family)
    dest = Path(dest_dir) / Path(url).name
    if dest.exists():
        return dest
    resp = requests.get(url, timeout=60)
    if resp.status_code in (403, 404):
        return None
    resp.raise_for_status()
    dest.write_bytes(resp.content)
    return dest
