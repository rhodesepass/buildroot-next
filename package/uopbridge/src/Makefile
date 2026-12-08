CROSS_COMPILE ?= $(abspath ../../../output/host/bin/riscv64-linux-)
CC = $(CROSS_COMPILE)gcc
OBJCOPY = $(CROSS_COMPILE)objcopy
SIZE = $(CROSS_COMPILE)size
PYTHON ?= python3
CFLAGS = -march=rv64imac_zicsr_zifencei -mabi=lp64 -mcmodel=medany -Os \
         -g -ffreestanding -fno-builtin -fno-stack-protector -fno-pic \
         -fno-unwind-tables -fno-asynchronous-unwind-tables \
         -ffunction-sections -fdata-sections -Wall -Wextra -Werror
LDFLAGS = -nostdlib -static -no-pie -Wl,-T,link.ld,--gc-sections,--build-id=none,-Map,bridge-n0.5.map

all: bridge-n0.5.bin
OBJECTS = start.o main.o usb.o debug.o swio.o ch32_flash.o
bridge-n0.5.elf: $(OBJECTS) link.ld
	$(CC) $(CFLAGS) $(LDFLAGS) -o $@ $(OBJECTS)
	$(SIZE) $@
bridge-n0.5.bin: bridge-n0.5.elf
	$(OBJCOPY) -O binary $< $@

RECOVERY_OUT ?= build-recovery
RECOVERY_DIR := $(abspath $(RECOVERY_OUT))
RECOVERY_SRCS = recovery/start.S recovery/main.c recovery/dram.c recovery/display.c recovery/assets.S
RECOVERY_BRIDGE_SRCS = start.S main.c usb.c debug.c swio.c ch32_flash.c
RECOVERY_LDFLAGS = -nostdlib -static -no-pie -Wl,--gc-sections,--build-id=none

recovery: $(RECOVERY_DIR)/d1s-recovery-spl.bin
$(RECOVERY_DIR):
	mkdir -p $@
$(RECOVERY_DIR)/epass-recovery-icon.bin: recovery/make_image.py | $(RECOVERY_DIR)
	$(PYTHON) $< icon $@
$(RECOVERY_DIR)/epass-recovery-bridge.elf: $(RECOVERY_BRIDGE_SRCS) platform.h usb.h debug.h swio.h ch32_flash.h link.ld Makefile | $(RECOVERY_DIR)
	$(CC) $(CPPFLAGS) $(CFLAGS) -DEPASS_RESCUE_DISPLAY $(RECOVERY_LDFLAGS) \
		-Wl,-T,link.ld,--defsym=bridge_address=0x41000000 -o $@ $(RECOVERY_BRIDGE_SRCS)
$(RECOVERY_DIR)/epass-recovery-bridge.bin: $(RECOVERY_DIR)/epass-recovery-bridge.elf
	$(OBJCOPY) -O binary $< $@
$(RECOVERY_DIR)/d1s-recovery.elf: $(RECOVERY_SRCS) recovery/platform.h recovery/dram.h recovery/panel.h recovery/link.ld Makefile \
		$(RECOVERY_DIR)/epass-recovery-icon.bin $(RECOVERY_DIR)/epass-recovery-bridge.bin
	$(CC) $(filter-out -Wall -Wextra -Werror,$(CFLAGS)) $(RECOVERY_LDFLAGS) -Wa,-I,$(RECOVERY_DIR) \
		-Wl,-T,recovery/link.ld,-Map,$(RECOVERY_DIR)/d1s-recovery.map -o $@ $(RECOVERY_SRCS)
$(RECOVERY_DIR)/d1s-recovery.raw: $(RECOVERY_DIR)/d1s-recovery.elf
	$(OBJCOPY) -O binary $< $@
$(RECOVERY_DIR)/d1s-recovery-spl.bin: $(RECOVERY_DIR)/d1s-recovery.raw recovery/make_image.py
	$(PYTHON) recovery/make_image.py spl $< $@

%.o: %.c platform.h usb.h debug.h swio.h ch32_flash.h
	$(CC) $(CPPFLAGS) $(CFLAGS) -c $< -o $@
start.o: start.S
	$(CC) $(CFLAGS) -c $< -o $@
clean:
	$(RM) $(OBJECTS) bridge-n0.5.elf bridge-n0.5.bin bridge-n0.5.map test-platform test-usb test-debug test-swio
	$(RM) $(addprefix $(RECOVERY_DIR)/,epass-recovery-icon.bin epass-recovery-bridge.elf epass-recovery-bridge.bin \
		d1s-recovery.elf d1s-recovery.map d1s-recovery.raw d1s-recovery-spl.bin)
test: test-platform test-usb test-debug test-swio
test-debug: test_debug.c debug.c debug.h swio.h usb.h ch32_flash.h
	$(HOSTCC) -std=c11 -O2 -Wall -Wextra -Werror test_debug.c debug.c -o test-debug
	./test-debug
test-swio: test_swio.c swio.c swio.h platform.h
	$(HOSTCC) -std=c11 -O2 -Wall -Wextra -Werror test_swio.c -o test-swio
	./test-swio
test-usb: test_usb.c usb.c usb.h
	$(HOSTCC) -std=c11 -O2 -Wall -Wextra -Werror test_usb.c -o test-usb
	./test-usb
test-platform: test_platform.c main.c platform.h usb.h
	$(HOSTCC) -std=c11 -O2 -Wall -Wextra -Werror test_platform.c -o test-platform
	./test-platform
HOSTCC ?= cc
.PHONY: all clean recovery test test-platform test-usb test-debug test-swio
