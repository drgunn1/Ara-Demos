# Qt's Wayland client and Weston 15 can loop forever updating the mouse cursor (both at 100 % CPU,
# the Qt app frozen and its memory growing) once the pointer has been over a widget with a
# non-arrow cursor: the Demo Agent froze this way. See the patch for the details.
FILESEXTRAPATHS:prepend := "${THISDIR}/${BPN}:"
SRC_URI += "file://0001-wayland-cursor-no-update-loop-on-leave-enter.patch"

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
