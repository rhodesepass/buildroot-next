#include <assert.h>
#include "../pgm-uopbridge.c"

struct MiniChlinkFunctions MCF;
static uint8_t last[8];
static int calls, mode, setup_calls, released;
int DefaultSetupInterface(void *dev) { (void)dev; setup_calls++; return 0; }
int libusb_init(libusb_context **ctx) { *ctx = (void *)1; return 0; }
libusb_device_handle *libusb_open_device_with_vid_pid(libusb_context *ctx, uint16_t vid, uint16_t pid)
{ assert(ctx && vid == 0x1209 && pid == 0xd1c3); return (void *)2; }
int libusb_claim_interface(libusb_device_handle *h, int i) { assert(h && i == 2); return 0; }
int libusb_release_interface(libusb_device_handle *h, int i) { assert(h && i == 2); released++; return 0; }
void libusb_close(libusb_device_handle *h) { assert(h); }
void libusb_exit(libusb_context *ctx) { assert(ctx); }
const char *libusb_error_name(int e) { (void)e; return "mock"; }
int libusb_bulk_transfer(libusb_device_handle *h, unsigned char ep, unsigned char *data, int len, int *n, unsigned int timeout)
{
    assert(h && len == 8 && timeout == 1000);
    calls++;
    if (mode == 1) { *n = 0; return LIBUSB_ERROR_TIMEOUT; }
    if (mode == 4) { *n = 4; return 0; }
    *n = 8;
    if (ep == 3) { memcpy(last, data, 8); assert(last[0] == 0x55); return 0; }
    assert(ep == 0x83);
    memcpy(data, last, 8);
    data[0] = 0xaa;
    data[3] = mode == 3 ? 2 : 0;
    if (mode == 2) data[2]++;
    if (last[1] == 0) { data[4] = 1; data[5] = 0; data[6] = 1; data[7] = 0; }
    if (last[1] == 1) { data[4] = 0x78; data[5] = 0x56; data[6] = 0x34; data[7] = 0x12; }
    return 0;
}
int main(void)
{
    struct UopBridge *dev = TryInit_UopBridge();
    uint32_t value = 0;
    int before;
    assert(dev && !MCF.Control3v3 && !MCF.Control5v);
    assert(!MCF.SetupInterface(dev) && setup_calls == 1 && last[1] == 3);
    assert(!MCF.WriteReg32(dev, 0x7f, 0x89abcdef));
    assert(last[3] == 0x7f && last[4] == 0xef && last[7] == 0x89);
    assert(!MCF.ReadReg32(dev, 0x11, &value) && value == 0x12345678);
    before = calls;
    assert(MCF.ReadReg32(dev, 128, &value) < 0 && calls == before);
    assert(MCF.ReadReg32(dev, 1, NULL) < 0 && calls == before);
    assert(!MCF.VendorCommand(dev, "reset") && last[1] == 4 && last[4] == 0);
    assert(MCF.Unbrick(dev) < 0);
    mode = 3;
    assert(MCF.ReadReg32(dev, 1, &value) == -102 && !dev->failed);
    mode = 0;
    assert(!MCF.Exit(dev) && last[1] == 5 && released == 1);
    for (int failure = 1; failure <= 4; failure++) {
        if (failure == 3) continue;
        mode = 0;
        dev = TryInit_UopBridge();
        assert(dev);
        mode = failure;
        assert(MCF.ReadReg32(dev, 1, &value) < 0 && dev->failed);
        before = calls;
        assert(MCF.WriteReg32(dev, 1, 0) < 0 && calls == before);
        assert(MCF.FlushLLCommands(dev) < 0);
        MCF.Exit(dev);
        assert(calls == before);
    }
    puts("uopbridge transport tests passed");
}
