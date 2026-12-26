################################################################################
#
# epass-remote-disp
#
################################################################################

EPASS_REMOTE_DISP_VERSION = 4bab67c800e7c7e71ca3aba57677c6506b805b7f
EPASS_REMOTE_DISP_SITE = ssh://git@github.com/rhodesepass/epass-remote-disp.git
EPASS_REMOTE_DISP_SITE_METHOD = git
EPASS_REMOTE_DISP_OVERRIDE_SRCDIR_RSYNC_EXCLUSIONS = --exclude=/android/
EPASS_REMOTE_DISP_DEPENDENCIES = epass_applications epass-ime epass-tools usb_aio_handler host-upx host-xorriso
EPASS_REMOTE_DISP_CONF_OPTS = \
	-DCAST_UPX=$(HOST_DIR)/bin/upx \
	-DCAST_XORRISO=$(HOST_DIR)/bin/xorriso

$(eval $(cmake-package))
