# The i.MX95 JPEG decoder (mxc-jpeg) scrambles MJPEG from some UVC webcams, such as the
# Logitech C270, when decoded with v4l2jpegdec: the camera pads restart intervals with a
# stuffed 0xFF byte that the hardware decodes as data. See the patch.
FILESEXTRAPATHS:prepend := "${THISDIR}/${BPN}:"
SRC_URI += "file://0001-media-imx-jpeg-strip-FF00-padding-before-RST-markers.patch"

# Newer than the r0 in the flashed images, so boards take this kernel from the update feed
# (scripts/publish-feed.py publishes it; future-demo-agent needs it). Raise it with each change.
PR = "r1"
