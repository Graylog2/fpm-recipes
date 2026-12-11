# OS Package End-to-End Test Suite — Design

End-to-end tests for the `deb`/`rpm` packages built from this repository,
covering fresh installs, upgrades, package switches and removal. Tests run
in Docker containers with systemd as PID 1 instead of VMs, orchestrated with
Docker Compose.

## Scope (v1)

**Packages under test:** `graylog-server`, `graylog-enterprise`,
`graylog-datanode`. `graylog-repository` gets an install-only check.
Sidecar, sidecar-repository and illuminate are out of scope for now.

**OS matrix:** Ubuntu 22.04, Ubuntu 24.04, Debian 12, Alma 9 — amd64 only.
The matrix lives in `matrix.yml` so adding an OS (Alma 8/10, Debian 13, …) is
a one-line change. arm64 is deferred (needs arm runners; QEMU is too slow).

**Upgrade paths:**

- latest release of the *previous* line (from the public repo) → build
- latest release of the *same* line (from the public repo) → build
- `graylog-server` → `graylog-enterprise` switch

"Latest in line" is resolved from the public repo at runtime; a matrix entry
lists lines (e.g. `upgrade_from: ["7.2", "7.3"]`) and may pin an explicit
version. If a line has no release yet (e.g. building an alpha), the scenario
is **skipped with a visible reason**, not failed.

**Not in v1:** multi-hop upgrades, pre-release revision chains, enterprise →
server, arm64, a VM lane.

## Assertion tiers

1. **Package level** — install/upgrade/remove exit 0; users and groups exist;
   data/log directories `0750`; `server.conf`/`datanode.conf` end up
   `root:<service group> 0640` (also when user-modified); node-id is created
   and kept on upgrade; user edits to conffiles survive upgrades;
   `.dpkg-dist`/`.rpmnew` appear as expected; `.dpkg-old`/`.rpmsave` backups
   lose world access; remove keeps data, purge (deb) removes data, node-id,
   user and group. Exception: purging `graylog-datanode` keeps its data
   directory (OpenSearch indices, owned by the deleted user's UID); this is
   the package's long-standing behaviour.
2. **Service level** — `systemctl enable --now` works, unit reaches `active`,
   `GET /api/system/lbstatus` returns `ALIVE`, no errors in the journal.
3. **Data continuity** — create one GELF input, ingest one message before the
   upgrade, find both after the upgrade.

## Configuration of Graylog in tests

Tests configure Graylog by **editing `/etc/graylog/server/server.conf`**
(`password_secret`, `root_password_sha2`, `mongodb_uri`,
`elasticsearch_hosts`, `selfsigned_startup`), exactly like customers do. This
doubles as the test for the modified-conffile upgrade path. Test-only knobs
(e.g. heap size) go into a systemd drop-in
(`/etc/systemd/system/<unit>.service.d/e2e.conf`) so the package's own
conffiles stay as customers have them.

The data node cell uses `selfsigned_startup = true` on the server, so no
preflight automation is needed.

## Topology

One `compose.yaml` with profiles. One systemd "host" container per package
under test, plus backing services. The `graylog` host has no profile and is
always started; the profile selects its search backend, and with it the cell:

| Cell              | Profile      | Containers                                              |
|-------------------|--------------|---------------------------------------------------------|
| server/enterprise | `opensearch` | `graylog` (systemd) + `mongodb` + `opensearch`          |
| datanode          | `datanode`   | `graylog` (systemd) + `datanode` (systemd) + `mongodb`  |

A scenario names its backend (`open_cell(..., "opensearch" | "datanode", ...)`);
the harness sets `COMPOSE_PROFILES` and asks `docker compose config` which
services that starts. Services labelled `e2e.systemd-host` are the systemd
hosts it waits for and collects journals from. MongoDB belongs to both
profiles, so without a profile only the `graylog` host starts; single-container
scenarios like S10 can build on that.

MongoDB and OpenSearch versions are pinned per Graylog line in `matrix.yml`
(newest supported). They are not varied — backend compatibility is tested in
Graylog's own CI. OpenSearch runs single-node with the security plugin
disabled.

In the datanode cell, upgrades follow the documented order: server first,
then data node, both on the same release.

### Lifecycle

- Fresh Compose project per scenario:
  `docker compose -p e2e-<os>-<scenario>-<rand> up --wait`, `down -v` at the
  end, driven by a pytest fixture.
- `--keep` skips teardown on failure for debugging.
- Always collected as artifacts: `journalctl`, `/var/log/graylog-*`,
  apt/dnf logs.

## Images

- **Debian/Ubuntu:** own thin Dockerfiles in `images/<os>/` — official base
  image + `systemd systemd-sysv`, mask `getty.target`, `console-getty`,
  udev, logind, `systemd-remount-fs`, `systemd-firstboot`, debug/hugepage
  mounts; `STOPSIGNAL SIGRTMIN+3`; `CMD ["/lib/systemd/systemd"]`.
- **Alma:** `FROM almalinux/9-init` + `STOPSIGNAL SIGRTMIN+3`.

No third-party systemd images (geerlingguy, jrei): we control exactly what is
preinstalled, so missing package dependencies (`uuid-runtime`, `adduser`, …)
are caught. Exception: the ubuntu2404 image preinstalls `apparmor`, as real
hosts have it, so the AppArmor profile deployment of `graylog-enterprise`
(deb only) is exercised.

The images are rebuilt once per test session.

### Container privileges

Requires **Docker Engine ≥ 28** and a **cgroup v2** host. Systemd containers
run with:

```yaml
cgroup: private
security_opt: [writable-cgroups=true]
stop_signal: SIGRTMIN+3
stop_grace_period: 30s
tmpfs: [/run, /run/lock, /tmp]
environment: { container: docker }
```

No `--privileged`, no `cgroup: host`.

All compose invocations pin the file and project directory
(`docker compose -f <suite>/compose.yaml --project-directory <suite>`), so a
`COMPOSE_FILE` / `COMPOSE_PROJECT_NAME` in the developer's environment can't
redirect them to another project. The suite checks the engine version,
cgroup version and `vm.max_map_count >= 262144` (needed by OpenSearch and the
data node) up front and fails with a clear message.

## Package sources

- **Package under test:** `target/` output of `scripts/build-pkg` (path via
  env var / CLI option), mounted read-only and installed with
  `apt install ./pkg.deb` / `dnf install ./pkg.rpm` so dependencies resolve.
  `target/` keeps older builds, so with several files for one package the
  one with the version `recipes/data.yml` builds is used; anything else
  ambiguous is an error.
- **"From" versions:** install the `graylog-X.Y-repository` package from
  packages.graylog2.org, then `apt install graylog-server=<ver>` /
  `dnf install graylog-server-<ver>`. `<ver>` is the newest version in the
  line's repository that is older than the build (a line's repository may
  already publish the version being built); the scenario is skipped only if
  no older version exists. On deb, `ca-certificates` is installed before the
  repository package (the documented wget path has it, minimal images don't),
  followed by `apt-get update`.
- **Upgrade:** as documented
  ([Upgrade Graylog](https://go2docs.graylog.org/current/upgrading_graylog/upgrading_graylog.html)):
  stop the service, install the new package, start the service; the server
  before the data node. A single data node gets the documented "restart
  upgrade", not the rolling upgrade in the web interface (three or more data
  nodes only). deb upgrades run with `--force-confdef --force-confold`, so the
  modified conffile is kept; rpm keeps `%config(noreplace)` files and writes
  `.rpmnew`.

## Server → enterprise switch

Test the documented customer procedure; absent documentation:
deb `apt install graylog-enterprise`, rpm `dnf swap graylog-server
graylog-enterprise`. Must survive: modified `server.conf`, node-id,
`/var/lib/graylog-server` (journal), enabled state of
`graylog-server.service`. Run once same-version (build → build) and once
cross-version (older server from repo → enterprise build).

## Scenario catalogue (per OS)

| #   | Scenario                                                                 | Cell              | Tiers |
|-----|--------------------------------------------------------------------------|-------------------|-------|
| S1  | Fresh install `graylog-server` → start → remove → purge (deb)            | server+OpenSearch | 1–3   |
| S2  | Same as S1 for `graylog-enterprise`                                      | server+OpenSearch | 1–3   |
| S3  | Fresh install datanode cell → remove/purge data node                     | server+datanode   | 1–3   |
| S4  | Upgrade server: previous line → build                                    | server+OpenSearch | 1–3   |
| S5  | Upgrade server: same line → build (skip if no release)                   | server+OpenSearch | 1–3   |
| S6  | S4/S5 for enterprise                                                     | server+OpenSearch | 1–3   |
| S7  | Upgrade datanode cell, previous and same line                            | server+datanode   | 1–3   |
| S8  | Switch server → enterprise, both from build                              | server+OpenSearch | 1–3   |
| S9  | Switch older server from repo → enterprise build                         | server+OpenSearch | 1–3   |
| S10 | Install `graylog-repository` from build; `apt update`/`dnf makecache` if the line's repo exists, else file checks only | single container | 1 |
| N1  | Install → upgrade → remove server, enterprise, data node without systemd | plain container   | 1     |

**N1** runs in two variants: plain official images (`systemctl` typically
absent) and our systemd images with `CMD sleep infinity` (`systemctl` present
but systemd not PID 1). The test detects and labels which case applies.

## Layout and tooling

```
tests/e2e/
  DESIGN.md
  pyproject.toml, uv.lock   # uv-managed, scoped to the suite
  typings/                  # type stubs for testinfra
  matrix.yml
  compose.yaml
  check-systemd-boot.sh     # verifies a host can run the systemd images
  images/<os>/Dockerfile
  harness/                  # cell (compose), packages, graylog API, preflight
  conftest.py
  scenarios/test_s<N>_*.py
```

pytest + pytest-testinfra (Docker backend). Entrypoint:

```
uv run --project tests/e2e pytest tests/e2e --os ubuntu2404 --pkg-dir target/
```

Options: `--os` (env `E2E_OS`), `--pkg-dir` (env `E2E_PKG_DIR`, default
`target/`), `--keep` (keep containers of failed scenarios),
`--artifacts-dir` (default `tests/e2e/artifacts/`). A scenario is a test
class marked `incremental`; its methods are ordered steps against one
class-scoped cell. Steps marked `action` change the system (install, start,
upgrade, remove); a failed action xfails the remaining steps, a skipped one
skips them. Inspection steps don't block, so one run reports every
regression. Scenarios whose
package isn't in `--pkg-dir` are skipped.

Scenarios run sequentially, one cell at a time, to keep the harness simple
(no pytest-xdist). A server cell needs roughly 4 GB RAM.

The suite's Python code is fully typed and formatted with ruff. Before
committing, run:

```
uv run --directory tests/e2e ruff format
uv run --directory tests/e2e ruff check
uv run --directory tests/e2e mypy
```

mypy runs in strict mode. testinfra ships no type information, so the parts
of it the suite uses are declared in `typings/testinfra/`; extend those stubs
when a test needs another testinfra module or attribute.

## CI (GitHub Actions)

- **Triggers:** PRs touching `recipes/**`, `tests/e2e/**`,
  `scripts/build-pkg`; `workflow_dispatch` with optional input for prebuilt
  packages (e.g. from Jenkins); nightly on release branches (upgrade-from
  versions change without commits here).
- **Build jobs:** per package × target, `scripts/build-pkg -C` inside the
  `ghcr.io/graylog2/fpm-recipes-builder-*` images; upload artifacts. Cache
  `target/downloads` keyed on the `data.yml` sha256 values.
- **Test jobs:** one per OS on `ubuntu-24.04` runners; scenarios run
  sequentially (~40 min per OS with the full catalogue).

Jenkins remains the release build system.

## Known gaps (accepted for Docker)

- **AppArmor:** profile loading fails in containers (hidden by `|| true`); we
  only assert the profile file is installed at the right path with `0644`.
- **`vm.max_map_count`:** host sysctl; only the data node's post-install hint
  is observable.
- **SELinux enforcing (Alma), kernel behaviour, reboots.**

A VM lane is only added if one of these causes real problems.

## Open risks / first steps

1. ~~**`writable-cgroups=true` is unverified**~~ — **verified** on
   2026-12-07 with Docker Engine 29.10.1 / Compose v5.8.1 (cgroup v2):
   Debian 12 and Alma 9 boot to `running`, transient units get their own
   cgroup, and containers stop cleanly with exit code 0.
   `check-systemd-boot.sh` re-runs these checks on any host.
2. **S8 deb likely fails:** `graylog-enterprise` declares
   `Conflicts: graylog-server` but no `Replaces: graylog-server`, while both
   ship `/etc/graylog/server/server.conf` and `log4j2.xml`. Fix in a
   separate PR if confirmed.
3. **Jenkins agent** Docker version and cgroup mode are unknown — only
   relevant if Jenkins ever runs the suite.
4. **Ubuntu 26.04 hosts** need Docker ≥ 29.10.1 (AppArmor signal bug,
   moby#54099).
