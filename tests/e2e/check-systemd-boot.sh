#!/usr/bin/env bash
#
# Checks that the systemd images boot with systemd as PID 1 under the
# container settings in compose.yaml (writable-cgroups, no --privileged),
# can start and stop units in their own cgroups, and shut down cleanly.
#
# Usage: tests/e2e/check-systemd-boot.sh [os...]   (default: all images/*)

set -euo pipefail

cd -- "$(dirname -- "$0")" >/dev/null

project="e2e-systemd-check-$$"
failures=0

log()  { printf '==> %s\n' "$*"; }
ok()   { printf '    OK   %s\n' "$*"; }
fail() { printf '    FAIL %s\n' "$*"; failures=$((failures + 1)); }

# Pin the compose file and project directory so environment settings like
# COMPOSE_FILE or COMPOSE_PROJECT_NAME can't make compose load something else.
compose() { docker compose -f "$PWD/compose.yaml" --project-directory "$PWD" -p "$project" "$@"; }

# --- Host preconditions -----------------------------------------------------

log "Host preconditions"

engine="$(docker version --format '{{.Server.Version}}')"
if [ "$(printf '%s\n28.0.0\n' "$engine" | sort -V | head -1)" = "28.0.0" ]; then
	ok "Docker Engine $engine >= 28.0.0"
else
	fail "Docker Engine $engine < 28.0.0 (writable-cgroups unsupported)"
	exit 1
fi

ok "$(docker compose version)"

cgroup="$(docker info --format '{{.CgroupVersion}}')"
if [ "$cgroup" = "2" ]; then
	ok "cgroup v$cgroup"
else
	fail "cgroup v$cgroup (need v2)"
	exit 1
fi

if env | grep -q '^COMPOSE_'; then
	log "COMPOSE_* variables in the environment:"
	env | grep '^COMPOSE_' | sed 's/^/    | /'
fi

# --- Per OS checks ----------------------------------------------------------

check_os() {
	local os="$1"
	local cid state pid1 probe_cgroup exit_code started elapsed

	# The systemd host service builds and runs images/$E2E_OS.
	export E2E_OS="$os"
	local svc=graylog

	log "$os: build and start"
	if ! compose up -d --build "$svc"; then
		fail "docker compose up failed"
		return 1
	fi

	cid="$(compose ps -a -q "$svc")"
	if [ -z "$cid" ]; then
		fail "no container found for service $svc"
		return 1
	fi

	if [ "$(docker inspect -f '{{.State.Running}}' "$cid")" != "true" ]; then
		fail "container exited: $(docker inspect -f 'exit code {{.State.ExitCode}}' "$cid")"
		docker logs --tail 30 "$cid" 2>&1 | sed 's/^/    | /'
		return 1
	fi

	pid1="$(compose exec -T "$svc" cat /proc/1/comm)"
	if [ "$pid1" = "systemd" ]; then
		ok "PID 1 is systemd"
	else
		fail "PID 1 is '$pid1'"
	fi

	state="$(compose exec -T "$svc" timeout 60 systemctl is-system-running --wait || true)"
	if [ "$state" = "running" ]; then
		ok "system state: running"
	else
		fail "system state: ${state:-timeout}"
		compose exec -T "$svc" systemctl --failed --no-pager || true
	fi

	# Start a transient service to verify systemd can create sub-cgroups.
	compose exec -T "$svc" systemd-run --unit=e2e-probe --quiet sleep 300
	if compose exec -T "$svc" systemctl is-active --quiet e2e-probe.service; then
		ok "transient unit e2e-probe.service active"
	else
		fail "transient unit e2e-probe.service not active"
	fi

	# shellcheck disable=SC2016 # expanded inside the container
	probe_cgroup="$(compose exec -T "$svc" sh -c \
		'cat /proc/$(systemctl show -p MainPID --value e2e-probe.service)/cgroup')"
	if [[ "$probe_cgroup" == *"/system.slice/e2e-probe.service"* ]]; then
		ok "unit runs in its own cgroup ($probe_cgroup)"
	else
		fail "unexpected unit cgroup: $probe_cgroup"
	fi

	if compose exec -T "$svc" systemctl stop e2e-probe.service \
		&& ! compose exec -T "$svc" systemctl is-active --quiet e2e-probe.service; then
		ok "transient unit stopped"
	else
		fail "transient unit did not stop"
	fi

	log "$os: graceful shutdown"
	started="$(date +%s)"
	compose stop "$svc"
	elapsed=$(( $(date +%s) - started ))
	exit_code="$(docker inspect -f '{{.State.ExitCode}}' "$cid")"
	if [ "$elapsed" -lt 25 ]; then
		ok "stopped in ${elapsed}s, exit code $exit_code"
	else
		fail "stop took ${elapsed}s (likely SIGKILL after grace period), exit code $exit_code"
	fi

	compose logs --no-color --tail 15 "$svc" | sed 's/^/    | /'
}

cleanup() {
	E2E_OS=none compose down -v --remove-orphans >/dev/null 2>&1 || true
}
trap cleanup EXIT

oses=("$@")
if [ ${#oses[@]} -eq 0 ]; then
	for dir in images/*/; do
		oses+=("$(basename "$dir")")
	done
fi

for os in "${oses[@]}"; do
	check_os "$os" || log "$os: aborted"
done

echo
if [ "$failures" -eq 0 ]; then
	log "All checks passed"
else
	log "$failures check(s) failed"
	exit 1
fi
