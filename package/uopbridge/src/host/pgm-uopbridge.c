#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "libusb.h"
#include "minichlink.h"

extern struct MiniChlinkFunctions MCF;
extern int DefaultSetupInterface(void *dev);

struct UopBridge {
    struct InternalState *internal;
    libusb_context *usb;
    libusb_device_handle *handle;
    uint8_t sequence;
    int failed;
    int claimed;
};

static struct UopBridge *active_device;

static int uop_exchange(struct UopBridge *dev, uint8_t op, uint8_t reg,
                        uint32_t value, uint32_t *result)
{
    uint8_t request[8] = {0x55, op, dev->sequence++, reg,
                         value, value >> 8, value >> 16, value >> 24};
    uint8_t response[8];
    int transferred = 0;
    int rc;
    if (dev->failed) return -1;
    rc = libusb_bulk_transfer(dev->handle, 0x03, request, sizeof(request),
                             &transferred, 1000);
    if (rc || transferred != sizeof(request)) goto transport_error;
    transferred = 0;
    rc = libusb_bulk_transfer(dev->handle, 0x83, response, sizeof(response),
                             &transferred, 1000);
    if (rc || transferred != sizeof(response)) goto transport_error;
    if (response[0] != 0xaa || response[1] != op || response[2] != request[2]) {
        fprintf(stderr, "uopbridge: response mismatch; reconnect USB before retrying\n");
        dev->failed = 1;
        return -1;
    }
    if (response[3]) {
        static const char *errors[] = {"ok", "invalid request", "SWIO timeout", "not connected"};
        fprintf(stderr, "uopbridge: %s (status %u, op %u)\n",
                response[3] < 4 ? errors[response[3]] : "unknown status", response[3], op);
        return -(100 + response[3]);
    }
    if (result)
        *result = (uint32_t)response[4] | (uint32_t)response[5] << 8 |
                  (uint32_t)response[6] << 16 | (uint32_t)response[7] << 24;
    return 0;
transport_error:
    /* A timed-out IN may leave an old reply queued; never reuse this session. */
    dev->failed = 1;
    fprintf(stderr, "uopbridge: USB transfer failed (%s, %d bytes); reconnect USB before retrying\n",
            libusb_error_name(rc), transferred);
    return -1;
}

static int uop_read(void *dev, uint8_t reg, uint32_t *value)
{
    if (reg >= 128 || !value) return -1;
    return uop_exchange(dev, 1, reg, 0, value);
}

static int uop_write(void *dev, uint8_t reg, uint32_t value)
{
    if (reg >= 128) return -1;
    return uop_exchange(dev, 2, reg, value, NULL);
}

static int uop_flush(void *dev)
{
    return ((struct UopBridge *)dev)->failed ? -1 : 0;
}

static int uop_setup(void *dev)
{
    int rc = uop_exchange(dev, 3, 0, 0, NULL);
    return rc ? rc : DefaultSetupInterface(dev);
}

static int uop_unbrick(void *dev)
{
    (void)dev;
    fprintf(stderr, "uopbridge: power-cycle unbrick is unsupported (no target power control)\n");
    return -1;
}

static int uop_vendor(void *dev, const char *command)
{
    if (!strcmp(command, "reset")) return uop_exchange(dev, 4, 0, 0, NULL);
    fprintf(stderr, "uopbridge: supported vendor command: reset\n");
    return -1;
}

static int uop_exit(void *opaque)
{
    struct UopBridge *dev = opaque;
    int rc = 0;
    if (active_device == dev) active_device = NULL;
    if (dev->handle) {
        if (dev->claimed) {
            if (!dev->failed) rc = uop_exchange(dev, 5, 0, 0, NULL);
            libusb_release_interface(dev->handle, 2);
        }
        libusb_close(dev->handle);
    }
    if (dev->usb) libusb_exit(dev->usb);
    free(dev->internal);
    free(dev);
    return rc;
}

static void uop_cleanup(void)
{
    if (active_device) uop_exit(active_device);
}

void *TryInit_UopBridge(void)
{
    if (active_device) return NULL;
    struct UopBridge *dev = calloc(1, sizeof(*dev));
    uint32_t version = 0;
    int rc;
    if (!dev) return NULL;
    rc = libusb_init(&dev->usb);
    if (rc) goto fail;
    dev->handle = libusb_open_device_with_vid_pid(dev->usb, 0x1209, 0xd1c3);
    if (!dev->handle) {
        fprintf(stderr, "uopbridge: USB 1209:d1c3 not accessible; check cable and USB permissions\n");
        goto fail;
    }
    rc = libusb_claim_interface(dev->handle, 2);
    if (rc) {
        fprintf(stderr, "uopbridge: cannot claim interface 2: %s\n", libusb_error_name(rc));
        goto fail;
    }
    dev->claimed = 1;
    if (uop_exchange(dev, 0, 0, 0, &version)) goto fail;
    if (version != 0x00010001) {
        fprintf(stderr, "uopbridge: unsupported protocol version 0x%08x\n", version);
        goto fail;
    }
    if (atexit(uop_cleanup)) goto fail;
    active_device = dev;
    MCF.WriteReg32 = uop_write;
    MCF.ReadReg32 = uop_read;
    MCF.FlushLLCommands = uop_flush;
    MCF.SetupInterface = uop_setup;
    MCF.Exit = uop_exit;
    MCF.VendorCommand = uop_vendor;
    MCF.Unbrick = uop_unbrick;
    return dev;
fail:
    uop_exit(dev);
    return NULL;
}
