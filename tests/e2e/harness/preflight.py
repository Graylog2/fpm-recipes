"""Host requirements, checked once before any scenario runs."""

import subprocess
from pathlib import Path

MIN_DOCKER = (28, 0, 0)
MIN_MAX_MAP_COUNT = 262144


def _docker(*args: str) -> str:
    return subprocess.run(["docker", *args], capture_output=True, text=True, check=True).stdout.strip()


def _version_tuple(version: str) -> tuple[int, ...]:
    parts: list[int] = []
    for part in version.split("-")[0].split(".")[:3]:
        parts.append(int(part) if part.isdigit() else 0)
    return tuple(parts + [0] * (3 - len(parts)))


def problems() -> list[str]:
    """Returns a list of unmet host requirements (empty if all are met)."""
    found = []

    try:
        engine = _docker("version", "--format", "{{.Server.Version}}")
    except (OSError, subprocess.CalledProcessError) as e:
        return [f"Docker is not usable: {e}"]

    if _version_tuple(engine) < MIN_DOCKER:
        found.append(
            f"Docker Engine {engine} is too old, need >= {'.'.join(map(str, MIN_DOCKER))} for writable-cgroups"
        )

    cgroup = _docker("info", "--format", "{{.CgroupVersion}}")
    if cgroup != "2":
        found.append(f"Docker host uses cgroup v{cgroup}, need v2")

    max_map_count = Path("/proc/sys/vm/max_map_count")
    if max_map_count.exists():
        value = int(max_map_count.read_text())
        if value < MIN_MAX_MAP_COUNT:
            found.append(
                f"vm.max_map_count is {value}, OpenSearch and the data node need >= "
                f"{MIN_MAX_MAP_COUNT} (sudo sysctl -w vm.max_map_count={MIN_MAX_MAP_COUNT})"
            )

    return found
