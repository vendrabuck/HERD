# FRRouting node for the emulated-gear test lab (docs/NOS_LAB.md): the
# Layer 3 / Cisco-dialect target, driven over SSH-to-vtysh with netmiko's
# cisco_ios device type. This exact Dockerfile was built and verified live
# on 2026-09-10; do not "simplify" the group memberships or the vtysh.conf
# touch below, both are load-bearing (see the comment on the RUN line).
#
# Pinned 2026-09-12 (issue #783) to the digest that built the running
# nos-test-frr container (FRRouting 8.4_git per `vtysh -c 'show version'`).
# No frrouting/frr version tag (v8.4.0, v8.4.1, ...) matches this digest:
# upstream `latest` tracks a rolling git snapshot with no corresponding
# release tag, so this is a digest-only reference (no tag at all) rather
# than a floating `:latest`. To bump: pull the new `latest`,
# `docker image inspect frrouting/frr:latest --format
# '{{index .RepoDigests 0}}'` for the digest, rebuild, re-verify vtysh
# output and driver wording still match live, then update the digest here.
FROM frrouting/frr@sha256:990e83490108b686fd6df3b1cafa6bdbb2714acb00eedb9a89693946f46f45ce

# netadmin MUST be a member of BOTH frr and frrvty, and /etc/frr/vtysh.conf
# MUST exist, or vtysh fails on login with "failed to connect to any
# daemons" even though sshd and the FRR daemons are both healthy. Do not
# strip either group or the vtysh.conf touch.
#
# openssh pinned 2026-09-12 (issue #783) to the version present in the
# running nos-test-frr container (`apk info -v openssh` inside it), on
# Alpine 3.16.2 (then 9.0_p1-r5).
#
# Moved 2026-11-06 from 9.0_p1-r5 to 9.0_p1-r6: Alpine 3.16's repository
# dropped r5, so every fresh build failed with "openssh-9.0_p1-r6: breaks:
# world[openssh=9.0_p1-r5]" (an unpinned install on this base image now
# resolves to 9.0_p1-r6).
#
# To bump: rebuild without the pin first to see what version
# `apk add --no-cache openssh` resolves to on the then-current base image,
# then pin that exact string.
#
# Daemon log files (issue #1837): zebra and staticd each write their own log to
# a file under /var/log/frr, so the reason a daemon exits is on record. A
# nightly run lost zebra one second after boot and nothing said why. The files
# are named on each daemon's command line (`--log file:<path>`, appended to
# zebra_options and staticd_options in /etc/frr/daemons, which frrcommon.sh
# passes to every start and every watchfrr restart), NOT through an frr.conf:
# - frrcommon.sh starts every daemon with `-d`, and a daemon in that mode points
#   its stdout and stderr at /dev/null, so `log stdout` would record nothing;
# - an /etc/frr/frr.conf would switch every `write memory` to the integrated
#   config and change what a save prints, which the frr_mgmt driver and its
#   live tests read.
# A daemon opens its command-line log file at startup while it still runs as
# root, before it drops to the frr user, and appends to it across restarts.
# The base image has no /var/log/frr, so it is created here and given to frr,
# as the image does for /var/run/frr. The two grep checks fail the build if a
# new base image renames either options line and the sed calls match nothing.
# make _collect-nos-lab-diagnostics collects both files.
RUN apk add --no-cache openssh=9.0_p1-r6 \
 && ssh-keygen -A \
 && adduser -D -s /usr/bin/vtysh netadmin \
 && echo "netadmin:netadmin" | chpasswd \
 && addgroup netadmin frr \
 && addgroup netadmin frrvty \
 && touch /etc/frr/vtysh.conf \
 && chown frr:frr /etc/frr/vtysh.conf \
 && sed -i 's/^#\?PasswordAuthentication.*/PasswordAuthentication yes/' /etc/ssh/sshd_config \
 && sed -i 's/^staticd=.*/staticd=yes/' /etc/frr/daemons \
 && sed -i 's/^zebra=.*/zebra=yes/' /etc/frr/daemons \
 && mkdir -p /var/log/frr \
 && chown frr:frr /var/log/frr \
 && sed -i 's|^zebra_options="\(.*\)"$|zebra_options="\1 --log file:/var/log/frr/zebra.log"|' /etc/frr/daemons \
 && sed -i 's|^staticd_options="\(.*\)"$|staticd_options="\1 --log file:/var/log/frr/staticd.log"|' /etc/frr/daemons \
 && grep -qx 'zebra_options=".* --log file:/var/log/frr/zebra.log"' /etc/frr/daemons \
 && grep -qx 'staticd_options=".* --log file:/var/log/frr/staticd.log"' /etc/frr/daemons

COPY start.sh /usr/local/bin/start.sh
RUN chmod +x /usr/local/bin/start.sh
ENTRYPOINT ["/usr/local/bin/start.sh"]
