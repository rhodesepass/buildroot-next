################################################################################
#
# epass_applications
#
################################################################################

# Pin the eprv branch. F1C uses master in the same repository.
EPASS_APPLICATIONS_VERSION = 65f8bf72f3b23bb754f749cd1d2a7e37e6bfd188
EPASS_APPLICATIONS_SITE = $(call github,rhodesepass,epass-applications,$(EPASS_APPLICATIONS_VERSION))
EPASS_APPLICATIONS_DEPENDENCIES = \
	ca-certificates \
	epass-crypto \
	dosfstools \
	e2fsprogs \
	epass-fonts \
	epass-ime \
	epass-tools \
	freetype \
	jansson \
	jpeg \
	libdrm \
	libpng \
	lvgl \
	srgnvdec \
	tinyalsa
EPASS_APPLICATIONS_CONF_OPTS = \
	-DBUILD_SHARED_LIBS=OFF \
	-DEPASS_PLATFORM=d1s \
	-DEPNETWORK_TLS=ON \
	-DEPASS_REMOTE_DISPLAY_ENTRY=$(if $(BR2_PACKAGE_EPASS_REMOTE_DISP),ON,OFF) \
	--fresh

EPASS_APPLICATIONS_INSTALL_STAGING = YES

define EPASS_APPLICATIONS_INSTALL_STAGING_CMDS
	DESTDIR=$(STAGING_DIR) $(BR2_CMAKE) \
		--install $(@D) \
		--prefix /usr \
		--component app_common
endef

define EPASS_APPLICATIONS_INSTALL_TARGET_CMDS
	DESTDIR=$(TARGET_DIR) $(BR2_CMAKE) \
		--install $(@D) --prefix /usr --component epnetwork_service
	$(RM) -r $(TARGET_DIR)/app
	DESTDIR=$(TARGET_DIR) $(BR2_CMAKE) \
		--install $(@D) \
		--prefix /app \
		--component applications
endef

$(eval $(cmake-package))

# Font role paths are resolved during configuration.
ifeq ($(BR2_PACKAGE_EPASS_APPLICATIONS),y)
$(EPASS_APPLICATIONS_TARGET_CONFIGURE): $(EPASS_FONTS_TARGET_INSTALL_STAGING)
endif
