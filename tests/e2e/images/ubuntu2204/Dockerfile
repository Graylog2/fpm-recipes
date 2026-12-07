FROM ubuntu:22.04

ENV container=docker \
    DEBIAN_FRONTEND=noninteractive

# Only systemd is added on purpose: missing runtime dependencies of the
# packages under test must surface as test failures.
RUN apt-get update \
 && apt-get install -y --no-install-recommends systemd systemd-sysv \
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
