################################################################################
#
# uopbridge
#
################################################################################

UOPBRIDGE_VERSION = 64807164496839c1263a4cc8f351760c706ccb9f
UOPBRIDGE_SITE = ssh://git@github.com/rhodesepass/uopbridge.git
UOPBRIDGE_SITE_METHOD = git
UOPBRIDGE_OVERRIDE_SRCDIR_RSYNC_EXCLUSIONS = --exclude='/build-*/' \
	--exclude='/host/build/' --exclude='__pycache__/' \
	--exclude='/diagnostics/' --exclude='/analysis/' --exclude='/spi_probe/' \
	--exclude='/.agents/' --exclude='/.codex/' \
	--exclude='*.o' --exclude='*.elf' --exclude='*.bin' --exclude='*.map' --exclude='/test-*'
UOPBRIDGE_DEPENDENCIES = toolchain host-python3
UOPBRIDGE_INSTALL_TARGET = NO
UOPBRIDGE_INSTALL_IMAGES = YES

define UOPBRIDGE_BUILD_CMDS
	$(TARGET_MAKE_ENV) $(MAKE) -C $(@D) CROSS_COMPILE="$(TARGET_CROSS)" \
		PYTHON="$(HOST_DIR)/bin/python3" \
		BOOT_COMMON="$(SRGNBOOT_DIR)/boot-common" all \
		$$(grep -q BRIDGE_IMAGE "$(SRGNBOOT_DIR)/Makefile" || echo recovery)
endef

define UOPBRIDGE_INSTALL_IMAGES_CMDS
	$(INSTALL) -D -m 0644 $(@D)/bridge-srgncity.bin \
		$(BINARIES_DIR)/uopbridge/bridge-srgncity.bin
	if grep -q BRIDGE_IMAGE "$(SRGNBOOT_DIR)/Makefile"; then \
		rm -f "$(BINARIES_DIR)/uopbridge/d1s-recovery-spl.bin"; \
	else \
		$(INSTALL) -D -m 0644 $(@D)/build-recovery/d1s-recovery-spl.bin \
			$(BINARIES_DIR)/uopbridge/d1s-recovery-spl.bin; \
	fi
endef

$(eval $(generic-package))

# Only boot-common sources are needed here. Depending on the complete
# srgnboot package would create a cycle with its embedded rescue bridge.
ifeq ($(BR2_PACKAGE_UOPBRIDGE),y)
$(UOPBRIDGE_TARGET_BUILD): $(if $(SRGNBOOT_OVERRIDE_SRCDIR),$(SRGNBOOT_TARGET_RSYNC),$(SRGNBOOT_TARGET_PATCH))
endif
