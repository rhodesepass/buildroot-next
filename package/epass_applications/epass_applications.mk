################################################################################
#
# epass_applications
#
################################################################################

# Pin the eprv branch. F1C uses master in the same repository.
EPASS_APPLICATIONS_VERSION = 25e20a0333821955d432424404554729a1c088f7
EPASS_APPLICATIONS_SITE = $(call github,rhodesepass,epass-applications,$(EPASS_APPLICATIONS_VERSION))
EPASS_APPLICATIONS_DEPENDENCIES = \
	dosfstools \
	e2fsprogs \
	epass-fonts \
	freetype \
	libdrm \
	libpng \
	lvgl \
	srgnvdec
EPASS_APPLICATIONS_CONF_OPTS = \
	-DBUILD_SHARED_LIBS=OFF \
	-DEPASS_PLATFORM=d1s \
	--fresh

define EPASS_APPLICATIONS_INSTALL_TARGET_CMDS
	DESTDIR=$(TARGET_DIR) $(BR2_CMAKE) \
		--install $(@D) \
		--prefix /app \
		--component applications
endef

$(eval $(cmake-package))
