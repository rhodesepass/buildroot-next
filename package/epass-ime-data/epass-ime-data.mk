################################################################################
#
# epass-ime-data
#
################################################################################

EPASS_IME_DATA_VERSION = 615f87326eb3a03bc529c1e0c63b2f6bd30fa456
EPASS_IME_DATA_SITE = $(call github,rime,rime-pinyin-simp,$(EPASS_IME_DATA_VERSION))
EPASS_IME_DATA_LICENSE = Apache-2.0
EPASS_IME_DATA_LICENSE_FILES = LICENSE AUTHORS
EPASS_IME_DATA_DEPENDENCIES = epass-fonts host-python-fonttools

define EPASS_IME_DATA_BUILD_CMDS
	$(HOST_DIR)/bin/python3 $(EPASS_IME_DATA_PKGDIR)/compile.py \
		$(@D)/pinyin_simp.dict.yaml $(EPASS_IME_DATA_PKGDIR)/arknights.tsv \
		"$(TARGET_DIR)$$(sed -n 's/^font_body=//p' $(STAGING_DIR)/usr/lib/pkgconfig/epass-fonts.pc)" $(@D)/words.bin
endef

define EPASS_IME_DATA_INSTALL_TARGET_CMDS
	$(INSTALL) -D -m 0644 $(@D)/words.bin $(TARGET_DIR)/usr/share/epass-ime/words.bin
	$(INSTALL) -m 0644 $(@D)/LICENSE $(@D)/AUTHORS $(EPASS_IME_DATA_PKGDIR)/NOTICE \
		$(TARGET_DIR)/usr/share/epass-ime/
endef

$(eval $(generic-package))

# The IME dictionary is filtered against the actual installed body font.
ifeq ($(BR2_PACKAGE_EPASS_IME_DATA),y)
$(EPASS_IME_DATA_TARGET_BUILD): $(EPASS_FONTS_TARGET_INSTALL_TARGET)
endif
