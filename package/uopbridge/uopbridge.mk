################################################################################
#
# uopbridge
#
################################################################################

UOPBRIDGE_VERSION = 1
UOPBRIDGE_SITE = $(UOPBRIDGE_PKGDIR)/src
UOPBRIDGE_SITE_METHOD = local
UOPBRIDGE_DEPENDENCIES = toolchain host-python3
UOPBRIDGE_INSTALL_TARGET = NO
UOPBRIDGE_INSTALL_IMAGES = YES

define UOPBRIDGE_BUILD_CMDS
	$(TARGET_MAKE_ENV) $(MAKE) -C $(@D) CROSS_COMPILE="$(TARGET_CROSS)" \
		PYTHON="$(HOST_DIR)/bin/python3" all recovery
endef

define UOPBRIDGE_INSTALL_IMAGES_CMDS
	$(INSTALL) -D -m 0644 $(@D)/bridge-n0.5.bin \
		$(BINARIES_DIR)/uopbridge/bridge-n0.5.bin
	$(INSTALL) -D -m 0644 $(@D)/build-recovery/d1s-recovery-spl.bin \
		$(BINARIES_DIR)/uopbridge/d1s-recovery-spl.bin
endef

$(eval $(generic-package))
