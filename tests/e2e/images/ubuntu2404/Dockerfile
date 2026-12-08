FROM ubuntu:24.04

ENV container=docker \
    DEBIAN_FRONTEND=noninteractive

# Only systemd is added on purpose: missing runtime dependencies of the
# packages under test must surface as test failures. AppArmor is part of
# every real Ubuntu 24.04 server, and the packages deploy a profile when
# AppArmor 4 is present. (Loading it fails in a container; the packages
# tolerate that.)
RUN apt-get update \
 && apt-get install -y --no-install-recommends systemd systemd-sysv apparmor \
 && rm -rf /var/lib/apt/lists/* \
 && systemctl mask \
      getty.target \
      console-getty.service \
      systemd-udevd.service \
      systemd-udevd-control.socket \
      systemd-udevd-kernel.socket \
      systemd-logind.service \
      systemd-remount-fs.service \
      systemd-firstboot.service \
      sys-kernel-debug.mount \
      dev-hugepages.mount

STOPSIGNAL SIGRTMIN+3

CMD ["/lib/systemd/systemd"]
