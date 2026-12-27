#define _GNU_SOURCE
#include <err.h>
#include <errno.h>
#include <fcntl.h>
#include <glob.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <unistd.h>
#include <jpeglib.h>
#include <linux/dma-buf.h>
#include <xf86drm.h>
#include <xf86drmMode.h>
#include <drm_fourcc.h>

struct layer {
    uint32_t id, format, pitch[2], z;
    const uint8_t *data[2];
    uint32_t sx, sy, sw, sh;
    int x, y, w, h;
    unsigned alpha, encoding, full;
    int dma[2];
};

static uint32_t palette[256];
static char *temporary;

static void remove_partial(void)
{
    if (temporary) unlink(temporary);
}

static drmModeCrtc *panel(int *fd)
{
    glob_t paths = {0};
    if (glob("/sys/class/drm/card*-DSI-1", 0, NULL, &paths))
        errx(1, "DSI-1 connector not found");
    drmModeCrtc *active = NULL;
    for (size_t i = 0; i < paths.gl_pathc && !active; ++i) {
        unsigned card;
        char node[64];
        if (sscanf(strrchr(paths.gl_pathv[i], '/') + 1, "card%u-DSI-1", &card) != 1) continue;
        snprintf(node, sizeof(node), "/dev/dri/card%u", card);
        *fd = open(node, O_RDWR | O_CLOEXEC);
        if (*fd < 0) err(1, "%s", node);
        drmModeRes *res = drmModeGetResources(*fd);
        if (!res) err(1, "get DRM resources");
        for (int j = 0; j < res->count_connectors && !active; ++j) {
            drmModeConnector *c = drmModeGetConnectorCurrent(*fd, res->connectors[j]);
            if (!c) err(1, "get connector");
            if (c->connector_type == DRM_MODE_CONNECTOR_DSI && c->connector_type_id == 1 &&
                c->encoder_id && c->connection == DRM_MODE_CONNECTED) {
                drmModeEncoder *e = drmModeGetEncoder(*fd, c->encoder_id);
                if (!e) err(1, "get encoder");
                if (e->crtc_id) active = drmModeGetCrtc(*fd, e->crtc_id);
                if (active && !active->mode_valid) {
                    drmModeFreeCrtc(active);
                    active = NULL;
                }
                drmModeFreeEncoder(e);
            }
            drmModeFreeConnector(c);
        }
        drmModeFreeResources(res);
        if (!active) close(*fd);
    }
    globfree(&paths);
    if (!active) errx(1, "no active DSI-1 CRTC");
    return active;
}

static const uint8_t *map_component(int fd, drmModeFB2 *fb, int i, unsigned rows,
                                    unsigned row_bytes, int *dma)
{
    uint32_t handle = fb->handles[i];
    if (!handle) errx(1, "FB %u: GETFB2 returned no handle (run as root)", fb->fb_id);
    if (fb->pitches[i] < row_bytes) errx(1, "FB %u: invalid stride", fb->fb_id);
    size_t size = (size_t)fb->offsets[i] + (size_t)fb->pitches[i] * (rows - 1) + row_bytes;
    void *base = MAP_FAILED;
    if (drmPrimeHandleToFD(fd, handle, DRM_CLOEXEC, dma) == 0) {
        off_t bytes = lseek(*dma, 0, SEEK_END);
        if (bytes >= 0 && (uint64_t)bytes < size) errx(1, "FB %u: short DMA buffer", fb->fb_id);
        base = mmap(NULL, size, PROT_READ, MAP_SHARED, *dma, 0);
        if (base != MAP_FAILED) {
            struct dma_buf_sync sync = { .flags = DMA_BUF_SYNC_START | DMA_BUF_SYNC_READ };
            if (ioctl(*dma, DMA_BUF_IOCTL_SYNC, &sync) < 0) err(1, "begin DMA buffer read");
        } else {
            close(*dma);
            *dma = -1;
        }
    }
    if (base == MAP_FAILED) {
        uint64_t offset;
        if (drmModeMapDumbBuffer(fd, handle, &offset) == 0)
            base = mmap(NULL, size, PROT_READ, MAP_SHARED, fd, offset);
        if (base == MAP_FAILED) err(1, "map FB %u component %d", fb->fb_id, i);
    }
    return (uint8_t *)base + fb->offsets[i];
}

static int get_layer(int fd, uint32_t id, uint32_t crtc, struct layer *l)
{
    drmModeObjectProperties *props = drmModeObjectGetProperties(fd, id, DRM_MODE_OBJECT_PLANE);
    if (!props) err(1, "get plane %u", id);
    uint32_t fb_id = 0, crtc_id = 0;
    *l = (struct layer){.id = id, .alpha = 65535, .encoding = 1, .dma = {-1, -1}};
    for (uint32_t i = 0; i < props->count_props; ++i) {
        drmModePropertyRes *p = drmModeGetProperty(fd, props->props[i]);
        if (!p) err(1, "get plane property");
        const char *n = p->name;
        uint64_t v = props->prop_values[i];
        if (!strcmp(n, "FB_ID")) fb_id = v;
        else if (!strcmp(n, "CRTC_ID")) crtc_id = v;
        else if (!strcmp(n, "SRC_X")) l->sx = v;
        else if (!strcmp(n, "SRC_Y")) l->sy = v;
        else if (!strcmp(n, "SRC_W")) l->sw = v;
        else if (!strcmp(n, "SRC_H")) l->sh = v;
        else if (!strcmp(n, "CRTC_X")) l->x = (int32_t)v;
        else if (!strcmp(n, "CRTC_Y")) l->y = (int32_t)v;
        else if (!strcmp(n, "CRTC_W")) l->w = v;
        else if (!strcmp(n, "CRTC_H")) l->h = v;
        else if (!strcmp(n, "alpha")) l->alpha = v;
        else if (!strcmp(n, "zpos")) l->z = v;
        else if (!strcmp(n, "COLOR_ENCODING")) l->encoding = v;
        else if (!strcmp(n, "COLOR_RANGE")) l->full = v;
        drmModeFreeProperty(p);
    }
    drmModeFreeObjectProperties(props);
    if (crtc_id != crtc || !fb_id) return 0;
    drmModeFB2 *fb = drmModeGetFB2(fd, fb_id);
    if (!fb) err(1, "get FB %u", fb_id);
    if (l->w <= 0 || l->h <= 0 || !l->sw || !l->sh ||
        (uint64_t)l->sx + l->sw > (uint64_t)fb->width << 16 ||
        (uint64_t)l->sy + l->sh > (uint64_t)fb->height << 16)
        errx(1, "FB %u: invalid scanout geometry", fb_id);
    if ((fb->flags & DRM_MODE_FB_MODIFIERS) && fb->modifier != DRM_FORMAT_MOD_LINEAR)
        errx(1, "FB %u: non-linear buffer", fb_id);
    l->format = fb->pixel_format;
    unsigned bpp = 1;
    switch (l->format) {
    case DRM_FORMAT_RGB565: bpp = 2; break;
    case DRM_FORMAT_XRGB8888: case DRM_FORMAT_ARGB8888: bpp = 4; break;
    case DRM_FORMAT_C8: break;
    case DRM_FORMAT_NV12:
        if (l->encoding > 1 || l->full > 1) errx(1, "FB %u: unsupported colorimetry", fb_id);
        l->pitch[1] = fb->pitches[1];
        l->data[1] = map_component(fd, fb, 1, (fb->height + 1) / 2,
                                   (fb->width + 1) & ~1u, &l->dma[1]);
        break;
    default: errx(1, "FB %u: unsupported fourcc %.4s", fb_id, (char *)&l->format);
    }
    l->pitch[0] = fb->pitches[0];
    l->data[0] = map_component(fd, fb, 0, fb->height, fb->width * bpp, &l->dma[0]);
    for (int i = 0; i < 4; ++i) {
        if (!fb->handles[i]) continue;
        int j = 0;
        while (j < i && fb->handles[j] != fb->handles[i]) ++j;
        if (j == i) drmCloseBufferHandle(fd, fb->handles[i]);
    }
    drmModeFreeFB2(fb);
    return 1;
}

static int clip(int v)
{
    return v < 0 ? 0 : v > 255 ? 255 : v;
}

static uint32_t sample(const struct layer *l, unsigned x, unsigned y)
{
    const uint8_t *row = l->data[0] + (size_t)y * l->pitch[0];
    uint32_t pixel;
    switch (l->format) {
    case DRM_FORMAT_C8: return palette[row[x]];
    case DRM_FORMAT_RGB565: {
        uint16_t v;
        memcpy(&v, row + 2*x, sizeof(v));
        return 0xff000000u | (((v >> 11) * 255 / 31) << 16) |
               ((((v >> 5) & 63) * 255 / 63) << 8) | ((v & 31) * 255 / 31);
    }
    case DRM_FORMAT_ARGB8888: case DRM_FORMAT_XRGB8888:
        memcpy(&pixel, row + 4*x, sizeof(pixel));
        return l->format == DRM_FORMAT_XRGB8888 ? pixel | 0xff000000u : pixel;
    default: {
        const uint8_t *uv = l->data[1] + (size_t)(y / 2) * l->pitch[1] + (x & ~1u);
        int u = uv[0] - 128, v = uv[1] - 128;
        int yy = l->full ? row[x] * 256 : (row[x] - 16) * 298;
        /* BT.601/709 full and limited range matrices, scaled by 256. */
        static const int matrix[2][2][4] = {
            {{409,100,208,516}, {359,88,183,454}},
            {{459,55,136,541}, {403,48,120,475}}
        };
        const int *m = matrix[l->encoding][l->full];
        return 0xff000000u | (clip((yy + m[0]*v + 128) >> 8) << 16) |
               (clip((yy - m[1]*u - m[2]*v + 128) >> 8) << 8) |
               clip((yy + m[3]*u + 128) >> 8);
    }
    }
}

static int order(const void *a, const void *b)
{
    const struct layer *l = a, *r = b;
    if (l->z != r->z) return l->z < r->z ? -1 : 1;
    return (l->id > r->id) - (l->id < r->id);
}

static void composite_row(uint8_t *row, int width, int y, const struct layer *l)
{
    int64_t dy = (int64_t)y - l->y;
    if (dy < 0 || dy >= l->h || !l->alpha) return;
    unsigned sy = (l->sy + (2*(uint64_t)dy + 1)*l->sh / (2u*(uint64_t)l->h)) >> 16;
    int64_t right = (int64_t)l->x + l->w;
    int end = right < width ? right : width;
    for (int x = l->x < 0 ? 0 : l->x; x < end; ++x) {
        uint64_t dx = (int64_t)x - l->x;
        unsigned sx = (l->sx + (2*dx + 1)*l->sw / (2u*(uint64_t)l->w)) >> 16;
        uint32_t p = sample(l, sx, sy);
        unsigned a = ((p >> 24) * l->alpha + 32767) / 65535;
        uint8_t *dst = row + x*3;
        for (int c = 0; c < 3; ++c) {
            unsigned src = (p >> (16-8*c)) & 255;
            dst[c] = (src*a + dst[c]*(255-a) + 127) / 255;
        }
    }
}

static void save_jpeg(const char *output, unsigned width, unsigned height,
                      struct layer *layers, size_t count)
{
    if (asprintf(&temporary, "%s.XXXXXX", output) < 0) err(1, "temporary name");
    int fd = mkstemp(temporary);
    if (fd < 0) err(1, "%s", output);
    atexit(remove_partial);
    FILE *f = fdopen(fd, "wb");
    if (!f) err(1, "fdopen");
    struct jpeg_error_mgr error;
    struct jpeg_compress_struct jpeg = { .err = jpeg_std_error(&error) };
    jpeg_create_compress(&jpeg);
    jpeg_stdio_dest(&jpeg, f);
    jpeg.image_width = width;
    jpeg.image_height = height;
    jpeg.in_color_space = JCS_RGB;
    jpeg.input_components = 3;
    jpeg_set_defaults(&jpeg);
    jpeg_set_quality(&jpeg, 92, TRUE);
    jpeg_start_compress(&jpeg, TRUE);
    uint8_t *row = malloc(width * 3);
    if (!row) err(1, "scanline");
    qsort(layers, count, sizeof(*layers), order);
    while (jpeg.next_scanline < height) {
        memset(row, 0, width * 3);
        for (size_t i = 0; i < count; ++i)
            composite_row(row, width, jpeg.next_scanline, layers + i);
        jpeg_write_scanlines(&jpeg, &row, 1);
    }
    free(row);
    jpeg_finish_compress(&jpeg);
    jpeg_destroy_compress(&jpeg);
    if (fclose(f)) err(1, "%s", output);
}

int main(int argc, char **argv)
{
    if (argc != 2) errx(2, "usage: epass-screenshot OUTPUT.jpg");
    int fd = -1;
    drmModeCrtc *crtc = panel(&fd);
    if (drmSetClientCap(fd, DRM_CLIENT_CAP_ATOMIC, 1)) err(1, "enable atomic plane properties");
    drmModePlaneRes *planes = drmModeGetPlaneResources(fd);
    if (!planes) err(1, "enumerate DRM planes");
    struct layer *layers = calloc(planes->count_planes, sizeof(*layers));
    if (!layers) err(1, "layers");
    size_t count = 0;
    for (uint32_t i = 0; i < planes->count_planes; ++i)
        count += get_layer(fd, planes->planes[i], crtc->crtc_id, layers + count);
    if (!count) errx(1, "no active planes on DSI-1");
    for (size_t i = 0; i < count; ++i) {
        if (layers[i].format != DRM_FORMAT_C8) continue;
        const char *path = "/sys/devices/platform/soc/5100000.mixer/palette";
        FILE *f = fopen(path, "rb");
        if (!f) err(1, "%s", path);
        if (fread(palette, 1, sizeof(palette), f) != sizeof(palette)) errx(1, "short mixer palette");
        fclose(f);
        break;
    }
    save_jpeg(argv[1], crtc->mode.hdisplay, crtc->mode.vdisplay, layers, count);
    for (size_t i = 0; i < count; ++i) {
        for (int p = 0; p < 2; ++p) {
            if (layers[i].dma[p] < 0) continue;
            struct dma_buf_sync sync = { .flags = DMA_BUF_SYNC_END | DMA_BUF_SYNC_READ };
            if (ioctl(layers[i].dma[p], DMA_BUF_IOCTL_SYNC, &sync) < 0) err(1, "end DMA buffer read");
            close(layers[i].dma[p]);
        }
    }
    free(layers);
    drmModeFreePlaneResources(planes);
    drmModeFreeCrtc(crtc);
    close(fd);
    /* Only publish after every DMA read has completed successfully. */
    if (rename(temporary, argv[1])) err(1, "%s", argv[1]);
    free(temporary);
    temporary = NULL;
    return 0;
}
