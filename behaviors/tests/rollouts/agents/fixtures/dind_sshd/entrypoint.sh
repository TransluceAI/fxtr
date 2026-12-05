#!/bin/sh
# $AUTHORIZED_KEY is the only key accepted for root. The daemon listens only on its Unix socket,
# which clients reach through an SSH forward. Forwards to a socket path are governed by
# AllowTcpForwarding as well as AllowStreamLocalForwarding, and Alpine's config turns the former off.
set -eu
mkdir -p /root/.ssh
printf '%s\n' "$AUTHORIZED_KEY" > /root/.ssh/authorized_keys
chmod 700 /root/.ssh
chmod 600 /root/.ssh/authorized_keys
ssh-keygen -A
/usr/sbin/sshd -o PermitRootLogin=prohibit-password -o PasswordAuthentication=no \
    -o AllowTcpForwarding=local -o AllowStreamLocalForwarding=local -o MaxStartups=100:30:200
exec dind dockerd --host=unix:///var/run/docker.sock
