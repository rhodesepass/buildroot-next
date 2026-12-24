################################################################################
#
# epass-bmc-firmware
#
################################################################################

EPASS_BMC_FIRMWARE_VERSION = 6e872cc29bd896ed7c9e08dba2514d789bbf60b6
EPASS_BMC_FIRMWARE_SITE = ssh://git@github.com/rhodesepass/bmc_fw.git
EPASS_BMC_FIRMWARE_SITE_METHOD = git
EPASS_BMC_FIRMWARE_LICENSE = Proprietary
EPASS_BMC_FIRMWARE_REDISTRIBUTE = NO
EPASS_BMC_FIRMWARE_DEPENDENCIES = host-esp-idf srgnboot uopbridge ch32-touch-firmware
EPASS_BMC_FIRMWARE_INSTALL_TARGET = NO
EPASS_BMC_FIRMWARE_INSTALL_IMAGES = YES

# The post-image script needs the same selection, including command-line overrides.
export EPASS_BMC_FIRMWARE_OVERRIDE_SRCDIR
EPASS_BMC_FIRMWARE_SOURCE_ARGS = $(if $(EPASS_BMC_FIRMWARE_OVERRIDE_SRCDIR),\
	--override-source "$(EPASS_BMC_FIRMWARE_OVERRIDE_SRCDIR)",\
	--revision $(EPASS_BMC_FIRMWARE_DL_VERSION) --source-url $(EPASS_BMC_FIRMWARE_SITE))

define EPASS_BMC_FIRMWARE_BUILD_CMDS
	$(HOST_DIR)/bin/python3 $(EPASS_BMC_FIRMWARE_PKGDIR)/build.py build \
		--source $(@D) --sdk $(HOST_DIR)/opt/esp-idf \
		$(EPASS_BMC_FIRMWARE_SOURCE_ARGS) \
		--cmake $(BR2_CMAKE) --ninja $(HOST_DIR)/bin/ninja \
		--uopbridge-image "$(BINARIES_DIR)/uopbridge/d1s-recovery-spl.bin" \
		--srgnboot-image "$(BINARIES_DIR)/srgnboot.bin" \
		--jobs $(PARALLEL_JOBS)
endef

define EPASS_BMC_FIRMWARE_INSTALL_IMAGES_CMDS
	$(HOST_DIR)/bin/python3 $(EPASS_BMC_FIRMWARE_PKGDIR)/build.py install \
		--source $(@D) --images $(BINARIES_DIR) \
		$(EPASS_BMC_FIRMWARE_SOURCE_ARGS) \
		--sdk-lock $(EPASS_BMC_FIRMWARE_PKGDIR)/../esp-idf/esp-idf.hash
endef

$(eval $(generic-package))

# A build-order dependency alone does not invalidate a previously embedded SPL.
# srgnboot and uopbridge are defined later in the package include order.
ifeq ($(BR2_PACKAGE_EPASS_BMC_FIRMWARE),y)
.SECONDEXPANSION:
$(EPASS_BMC_FIRMWARE_TARGET_BUILD): $$(UOPBRIDGE_TARGET_INSTALL_IMAGES) \
	$$(SRGNBOOT_TARGET_INSTALL_IMAGES) $$(CH32_TOUCH_FIRMWARE_TARGET_INSTALL_IMAGES)
endif
