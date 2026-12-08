# Internet time for the demo boards.
#
# meta-networking's ntp.conf has only the board's own clock (127.127.1.0), so ntpd reports the
# clock as synchronized but never corrects it: a board flashed with an image months old keeps that
# date. HTTPS then fails (certificates "not yet valid"), and with it ara-demos-update, which gets
# the demo updates from GitHub. "restrict source" is needed because the default restrict lines
# have "nopeer", which would stop ntpd from adding the pool's servers. ntpd runs with -g, so it
# steps a clock that is far off once it has heard from the pool.
do_install:append() {
    cat >> ${D}${sysconfdir}/ntp.conf <<'EOF'

# internet time (added by meta-ara-demos; the local clock above is only a fallback)
pool pool.ntp.org iburst
# let the pool servers in: "nopeer" in the default restrict lines would block them
restrict source notrap nomodify noquery
EOF
}
