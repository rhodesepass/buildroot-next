/* Keep libjpeg, compositing, file publication and cleanup in the production code. */
#include <assert.h>
static drmModeCrtc *panel(int *fd)
{
    static drmModeCrtc c;
    c.mode.hdisplay = c.mode.vdisplay = 8;
    *fd = 222;
    return &c;
}
static drmModePlaneRes *getplanes(int fd)
{
    static uint32_t id = 1;
    static drmModePlaneRes p = {.count_planes = 1, .planes = &id};
    return &p;
}
static int get_layer(int fd, int id, int c, struct layer *l)
{
    static unsigned pix[64] = {0x7f00ff};
    *l = (struct layer){.format = DRM_FORMAT_XRGB8888, .pitch = {32},
        .data = {(uint8_t *)pix}, .w = 8, .h = 8, .sw = 8<<16, .sh = 8<<16,
        .alpha = 65535, .dma = {223, -1}};
    return 1;
}
static int check_sync(int fd, unsigned long op, struct dma_buf_sync *s)
{
    assert(fd == 223 && s->flags == (DMA_BUF_SYNC_END | DMA_BUF_SYNC_READ));
    if (getenv("FAIL_SYNC")) { errno = EIO; return -1; }
    return 0;
}
static int check_rename(const char *a, const char *b)
{
    if (getenv("FAIL_RENAME")) { errno = EIO; return -1; }
    return rename(a, b);
}
#define drmSetClientCap(...) 0
#define drmModeGetPlaneResources getplanes
#define drmModeFreePlaneResources(x)
#define drmModeFreeCrtc(x)
#define close(x) ((void)0)
#define ioctl check_sync
#define rename check_rename
