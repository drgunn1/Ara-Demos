# Qt's Wayland client and Weston 15 can loop forever updating the mouse cursor (both at 100 % CPU,
# the Qt app frozen and its memory growing) once the pointer has been over a widget with a
# non-arrow cursor: the Demo Agent froze this way. See the patch for the details.
# And after boot the mouse pointer was invisible over the Demo Agent's fullscreen window: Weston
# 15 gave it a wl_pointer.enter with serial 0, which Qt took for no enter (see 0002).
FILESEXTRAPATHS:prepend := "${THISDIR}/${BPN}:"
SRC_URI += "file://0001-wayland-cursor-no-update-loop-on-leave-enter.patch \
            file://0002-wayland-cursor-set-after-enter-with-serial-0.patch \
           "
# Newer than the r0 in the flashed images, so boards take this qtbase from the update feed
# (scripts/publish-feed.py publishes it; future-demo-agent needs it). Raise it with each change.
PR = "r1"

# Installing qtbase on a running board (an update, or dpkg -i) runs ldconfig, which points
# libEGL/libGLESv2/libgbm back at Mesa: GL apps started afterwards (the games, the Qt demos) then
# render in software (llvmpipe) on the CPU. mali-imx.service sets the Mali links again, as
# future-fun does after installing the games.
pkg_postinst:${PN}:append() {
if [ -z "$D" ] && command -v systemctl >/dev/null 2>&1 \
        && systemctl -q is-enabled mali-imx.service 2>/dev/null; then
    systemctl restart mali-imx.service || true
fi
}
