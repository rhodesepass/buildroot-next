################################################################################
#
# srgnboot
#
################################################################################

SRGNBOOT_VERSION = cc8f53ea8579e46dbec59553b3585b65be08d82f
SRGNBOOT_SITE = ssh://git@github.com/rhodesepass/srgnboot.git
SRGNBOOT_SITE_METHOD = git
SRGNBOOT_OVERRIDE_SRCDIR_RSYNC_EXCLUSIONS = --exclude='/build/' --exclude='__pycache__/'
SRGNBOOT_DEPENDENCIES = toolchain host-python3 host-dtc libzlib ch32-touch-firmware uopbridge
SRGNBOOT_INSTALL_TARGET = NO
SRGNBOOT_INSTALL_IMAGES = YES

define SRGNBOOT_BUILD_CMDS
	$(TARGET_MAKE_ENV) $(MAKE) -C $(@D) CROSS_COMPILE="$(TARGET_CROSS)" \
		IMAGES_DIR="$(BINARIES_DIR)" HOST_DIR="$(HOST_DIR)" PYTHON="$(HOST_DIR)/bin/python3" \
		BRIDGE_IMAGE="$(BINARIES_DIR)/uopbridge/bridge-srgncity.bin" \
		ZLIB_DIR="$(LIBZLIB_DIR)" LIBFDT_DIR="$(HOST_DTC_DIR)/libfdt"
	$(TARGET_CC) -march=rv64imac_zicsr_zifencei -mabi=lp64 -mcmodel=medany -Os \
		-ffreestanding -fno-builtin -fno-stack-protector -fno-pic -ffunction-sections \
		-fdata-sections -nostdlib -static -no-pie -Wl,--no-relax,--gc-sections,--build-id=none \
		-DSRGNBOOT_PACKED -I$(@D) -I$(@D)/boot-common -T$(@D)/boot-common/recovery/link.ld \
		$(SRGNBOOT_PKGDIR)/erase-nand.S $(SRGNBOOT_PKGDIR)/erase-nand.c \
		$(@D)/nand.c $(@D)/boot-common/recovery/runtime.c -o $(@D)/build/erase-nand.elf
	$(TARGET_OBJCOPY) -O binary $(@D)/build/erase-nand.elf $(@D)/build/erase-nand.bin
endef

define SRGNBOOT_INSTALL_IMAGES_CMDS
	$(INSTALL) -D -m 0644 $(@D)/build/srgnboot.bin $(BINARIES_DIR)/srgnboot.bin
	$(INSTALL) -D -m 0644 $(@D)/build/erase-nand.bin $(BINARIES_DIR)/erase-nand.bin
endef

$(eval $(generic-package))

# Refresh the embedded payloads even when only those packages were rebuilt.
ifeq ($(BR2_PACKAGE_SRGNBOOT),y)
.SECONDEXPANSION:
$(SRGNBOOT_TARGET_BUILD): $$(UOPBRIDGE_TARGET_INSTALL_IMAGES) $$(CH32_TOUCH_FIRMWARE_TARGET_INSTALL_IMAGES)
endif
