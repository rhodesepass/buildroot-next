################################################################################
#
# epass_drm_app
#
################################################################################

EPASS_DRM_APP_VERSION = ee8212f421651078d7d1785ec319628ac3000bed
EPASS_DRM_APP_SITE = $(call github,rhodesepass,drm_app_neo,$(EPASS_DRM_APP_VERSION))
# epass-fonts: 提供 pkg-config 'epass-fonts', app 构建期据此取共享字体目录,
# 不再自带字体 (字体由 epass-fonts 包装到 /usr/share/fonts/epass)。
EPASS_DRM_APP_DEPENDENCIES = epass_applications epass-ime freetype libdrm libpng libevdev epass-fonts epass-tools lvgl srgnvdec

# EPASS_PLATFORM 选 SoC 那套硬件粘合层: D1s 走 DE2 mixer 的 C8 palette 节点和
# stable 的 H.264 stateless uapi; 不传则是 f1c (DEBE palette + SDROT + 5.4 uapi),
# 那份在这块板子上既没有对应内核节点, 控制结构体布局也对不上。
EPASS_DRM_APP_CONF_OPTS = -DBUILD_SHARED_LIBS=OFF -DEPASS_PLATFORM=d1s --fresh \
	-DEPASS_SOURCE_REVISION=$(EPASS_DRM_APP_VERSION) \
	-DEPASS_RELEASE_VERSION=$(shell cat $(TOPDIR)/board/rhodesisland/epass-next/release-version) \
	-DEPASS_VERSION_SOURCE=$(if $(EPASS_DRM_APP_OVERRIDE_SRCDIR),$(EPASS_DRM_APP_OVERRIDE_SRCDIR),$(@D))

ifneq ($(EPASS_DRM_APP_DRAW_LINES),)
EPASS_DRM_APP_CONF_OPTS += -DEPASS_UI_DRAW_LINES=$(EPASS_DRM_APP_DRAW_LINES)
endif
ifneq ($(EPASS_DRM_APP_C8_CACHE_BITS),)
EPASS_DRM_APP_CONF_OPTS += -DEPASS_UI_C8_CACHE_BITS=$(EPASS_DRM_APP_C8_CACHE_BITS)
endif

define EPASS_DRM_APP_INSTALL_TARGET_CMDS
	$(RM) $(@D)/app_360 $(TARGET_DIR)/root/app_360
	$(INSTALL) -D -m 0755 $(@D)/app_720 $(TARGET_DIR)/root/app_720
	$(RM) -r $(TARGET_DIR)/root/res
	cp -a $(@D)/res $(TARGET_DIR)/root/
endef

$(eval $(cmake-package))

# Font role paths are resolved during configuration.
ifeq ($(BR2_PACKAGE_EPASS_DRM_APP),y)
$(EPASS_DRM_APP_TARGET_CONFIGURE): $(EPASS_FONTS_TARGET_INSTALL_STAGING)
endif
