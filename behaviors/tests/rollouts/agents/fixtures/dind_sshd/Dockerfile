# A separate Docker daemon reached over SSH, for running the integration suites against a daemon
# that is not the driver's own (see daemon_target.py).
FROM docker:29-dind@sha256:7dcdfc4a20246236f558175182ccace1eb15a41bd3eb119dd2284f393498b7c1
# The base image ships an ssh client; upgrading it with the server keeps their shared package in
# step with the repository's current release.
RUN apk add --no-cache --upgrade openssh-server openssh-client-common openssh-client-default
COPY entrypoint.sh /usr/local/bin/dind-sshd-entrypoint
ENTRYPOINT ["dind-sshd-entrypoint"]
