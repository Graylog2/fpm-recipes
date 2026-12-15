# OS package end-to-end tests

End-to-end tests for the `deb` and `rpm` packages built from this
repository. They cover fresh installs, upgrades, the switch from server to
enterprise, and removal. The tests run in Docker containers with systemd as
PID 1 instead of VMs. Docker Compose starts the containers.
One scenario installs packages without systemd running, as image builds do.

## Requirements

- Docker Engine 28 or newer with Compose v2, on a host with cgroup v2.
  Ubuntu 26.04 hosts need Docker 29.10.1 or newer because of the AppArmor
  signal bug moby#54099.
- A `vm.max_map_count` of at least 262144 for OpenSearch and the data node.
- [uv](https://docs.astral.sh/uv/). The suite is its own uv project.
- About 4 GB of RAM per server cell.

## Running

Build the packages to test with `scripts/build-pkg`. Then run the suite with
pytest from the suite's uv project:

```
uv run --project tests/e2e pytest tests/e2e --os debian12 --pkg-dir target
```

`pytest --help` lists the suite's options under "OS package end-to-end
tests". They select the OS and the package directory, keep failed cells and
set the log directory. To run one scenario, pass its file instead of
`tests/e2e`.

The suite skips scenarios whose package isn't in the package directory. The
directory can hold older builds. With several files for one package, the
suite uses the one with the version that `recipes/data.yml` builds. Any other
ambiguity is an error.

The suite saves each cell's journal, Graylog logs and package manager logs
in the artifacts directory. It can keep a failed cell running for
debugging. The output then shows how to enter and remove the cell.

To test snapshot builds instead of local builds, `harness/snapshots.py`
downloads server, enterprise and data node from the newest snapshot build of
the line. Its `--help` describes the options.

## What is tested

The suite tests the packages `graylog-server`, `graylog-enterprise`,
`graylog-datanode` and `graylog-repository`.

`matrix.yml` defines the OSes, the Graylog lines and the upgrade paths.
`images/` has one image per OS. The suite only tests amd64.

Upgrades start from the newest release of each `upgrade_from` line that is
older than the build. The suite installs that release from the public
repository. A line's repository can already publish the version being
built, so the release has to be older than the build. If there is no older
release, the suite skips the scenario and reports why.

The suite doesn't test upgrades over several releases, chains of
pre-release revisions, the switch from enterprise to server, or VMs.

### Scenarios

The scenarios are in `scenarios/`, one file per scenario group. The
docstring of each file describes its steps and expectations.

### Assertion tiers

1. **Package level.** The tests check files, permissions, users, conffiles
   and the node-id after install, upgrade, remove and purge.
2. **Service level.** The service starts as its user, its API is up and its
   log has no unexpected errors. `harness/server.py` and
   `harness/datanode.py` list the errors that are unrelated to packaging.
3. **Data continuity.** A message ingested before an upgrade or switch is
   still found after it.

## How it works

### Cells

A scenario runs against a cell. A cell is a fresh Compose project from
`compose.yaml`, which the suite removes at the end. It has one systemd host
container per package under test, plus backing services. The `graylog` host
always starts. The Compose profile that a scenario picks adds the search
backend:

| Cell              | Systemd hosts          | Other containers        |
|-------------------|------------------------|-------------------------|
| server/enterprise | `graylog`              | `mongodb`, `opensearch` |
| data node         | `graylog`, `datanode`  | `mongodb`               |
| repository        | `graylog`              |                         |
| no systemd        | `graylog`, no systemd  |                         |

In the no systemd cell, the `graylog` host then runs `sleep infinity`
instead of systemd, like an image build.

`matrix.yml` pins the MongoDB and OpenSearch versions per Graylog line to
the newest supported versions. The suite doesn't vary them, because
Graylog's own CI tests backend compatibility.

The suite always passes the compose file and project directory and drops
`COMPOSE_*` variables. Settings like `COMPOSE_FILE` in the developer's
environment therefore can't point it at another project.

### Images

The images come from one Dockerfile per OS in `images/`, built on the
official OS images. The suite uses no third-party systemd images. It
controls what is preinstalled, so the tests catch missing package
dependencies such as `uuid-runtime` and `adduser`. The one exception is
`apparmor` in the ubuntu2404 image, because real Ubuntu 24.04 hosts have it.
The tests then cover the AppArmor profile that the `graylog-enterprise` deb
package deploys. The suite rebuilds the images once per test session.

`compose.yaml` has the container settings for the systemd hosts. They need
neither `--privileged` nor `cgroup: host`. A private cgroup with
`writable-cgroups=true` is enough for systemd. `/tmp` is mounted `exec` like
on real hosts, because the data node's OpenSearch tools load a JNI library
from it.

### Configuring Graylog

The tests configure Graylog by editing `server.conf`, as customers do. This
also tests the upgrade path with a modified conffile. Test-only settings,
such as the heap size, go into a systemd drop-in, so the package's conffiles
stay as customers have them. The server provisions the data node's
certificates itself with self-signed startup, so the tests need no
preflight.

### Package sources and upgrades

The suite installs the package under test from the package directory with
the OS package manager, so its dependencies resolve.

It installs the releases to upgrade from out of the public repository,
after the line's `graylog-<line>-repository` package, as the docs describe.
On deb, it installs `ca-certificates` first. The documented download path
has it, but minimal images don't.

Upgrades follow
[Upgrade Graylog](https://go2docs.graylog.org/current/upgrading_graylog/upgrading_graylog.html).
The suite stops the service, installs the new package and starts the
service. It upgrades the server before the data node, both to the same
release. A single data node gets the documented restart upgrade. The rolling
upgrade in the web interface needs three or more data nodes. The packages
don't restart the service themselves. deb upgrades keep the modified
conffile. rpm upgrades keep it too and write the new one as `.rpmnew`.

## Writing scenarios

A scenario is a test class marked `incremental`. Its methods are ordered
steps against one class-scoped cell. Steps marked `action` change the
system, for example by installing, starting, upgrading or removing a
package. When an action fails, the remaining steps xfail. When an action is
skipped, the remaining steps are skipped too. Other steps only inspect the
system and don't block later steps, so one run reports every regression.
Start a new scenario from S1, S2 or S3.

Scenarios run one at a time, one cell at a time. The suite doesn't use
pytest-xdist.

The code is typed and checked by mypy in strict mode, and ruff formats it.
The CI lint job runs both. testinfra has no type information, so
`typings/testinfra/` declares the parts of it the suite uses. Extend those
stubs when a test needs another testinfra module or attribute.

```
tests/e2e/
  pyproject.toml, uv.lock   # uv project, scoped to the suite
  matrix.yml                # OSes, backend versions, upgrade_from lines
  compose.yaml              # cells
  compose.no-systemd.yaml   # cell without systemd
  images/<os>/Dockerfile    # systemd images
  conftest.py               # options, fixtures, incremental steps
  harness/                  # cells and their lifecycle, matrix.yml access,
                            # package managers, Graylog API, preflight,
                            # repository and snapshot packages
  scenarios/                # one file per scenario group
  typings/                  # type stubs for testinfra
```

## Known gaps

Running in Docker instead of VMs leaves these gaps. We accept them and only
add VM-based tests if one of them causes a real problem.

- Loading the AppArmor profile fails in containers, and the package scripts
  hide the failure with `|| true`. The tests only check the profile file's
  path and its `0644` mode.
- `vm.max_map_count` is a host setting. The tests can only check the data
  node's post-install hint about it.
- SELinux in enforcing mode on Alma, kernel behaviour and reboots aren't
  tested.
