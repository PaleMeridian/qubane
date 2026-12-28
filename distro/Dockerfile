# Qubane's own small Linux for WSL: Docker, the root helper and the program. distro/build.sh turns it into one file.
FROM debian:trixie-slim
RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      systemd systemd-sysv libpam-systemd dbus docker.io docker-cli docker-buildx tini nftables iproute2 passt \
      sudo python3 ca-certificates e2fsprogs kmod procps mount \
 && rm -rf /var/lib/apt/lists/* /var/log/*.log /usr/share/doc/* /usr/share/man/*

RUN useradd -m -u 1000 -s /bin/bash -G docker qubane \
 && echo 'qubane ALL=(ALL) NOPASSWD: ALL' > /etc/sudoers.d/own-distro && chmod 440 /etc/sudoers.d/own-distro
COPY distro/wsl.conf distro/wsl-distribution.conf /etc/
COPY distro/qubane-net.service /etc/systemd/system/
# WSL does the network and /tmp itself. The rest isn't needed, and only makes starting slower.
RUN systemctl enable qubane-net.service docker.service \
 && systemctl mask systemd-resolved.service systemd-networkd.service systemd-tmpfiles-setup.service systemd-tmpfiles-clean.service systemd-tmpfiles-clean.timer \
      systemd-tmpfiles-setup-dev-early.service systemd-tmpfiles-setup-dev.service tmp.mount apt-daily.timer apt-daily-upgrade.timer getty.target console-getty.service \
 && systemctl set-default multi-user.target

COPY . /home/qubane/source
RUN chown -R qubane /home/qubane/source && cd /home/qubane/source && sudo -u qubane env QUBANE_DISTRO=1 bash install.sh && rm -rf /home/qubane/source \
 && rm -f /etc/machine-id /var/lib/dbus/machine-id && touch /etc/machine-id
