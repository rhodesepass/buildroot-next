/* Exercise V4L2 error handling without opening any video node. */
#include <stdlib.h>
#include <assert.h>
#include <errno.h>
static unsigned char frames[3][18432];
static int mode(void) { return atoi(getenv("FAULT")); }
static int check_open(const char *p, int flags, ...)
{
    if (strcmp(p, "dump.raw")) return 333;
    if (mode() == 8) { errno = EACCES; return -1; }
    return open("dump.raw", flags, 0600);
}
static int check_ioctl(int fd, unsigned long op, void *x)
{
    assert(fd == 333);
    if (op == VIDIOC_QUERYCAP) {
        struct v4l2_capability *v = x;
        memset(v, 0, sizeof(*v));
        strcpy((char *)v->card, "sun8i-rotate");
        strcpy((char *)v->driver, "test");
    }
    if (op == VIDIOC_ENUM_FMT) return -1;
    if (op == VIDIOC_S_FMT || op == VIDIOC_TRY_FMT) {
        if (mode() == 1) { errno = EBUSY; return -1; }
        struct v4l2_pix_format *p = &((struct v4l2_format *)x)->fmt.pix;
        p->bytesperline = p->width;
        p->sizeimage = p->height * p->width * 3/2;
        if (mode() == 6 && op == VIDIOC_TRY_FMT) p->pixelformat = V4L2_PIX_FMT_YUYV;
    }
    if (op == VIDIOC_QUERYBUF) {
        struct v4l2_buffer *b = x;
        b->length = sizeof frames[0];
        b->m.offset = V4L2_TYPE_IS_OUTPUT(b->type) ? 0 : 1 + b->index;
    }
    if (op == VIDIOC_DQBUF) {
        struct v4l2_buffer *b = x;
        b->index = 0;
        if (mode() == 2) memset(frames[1], 128, sizeof frames[1]);
        else memcpy(frames[1], frames[0], sizeof frames[0]);
        if (mode() == 5) b->flags |= V4L2_BUF_FLAG_ERROR;
    }
    return 0;
}
static ssize_t check_write(int fd, const void *d, size_t size)
{
    if (mode() == 3) return write(fd, d, 7);
    if (mode() == 4) { errno = ENOSPC; return -1; }
    return write(fd, d, size);
}
static int check_close(int fd)
{
    if (fd == 333) return 0;
    int result = close(fd);
    if (mode() == 7) { errno = EIO; return -1; }
    return result;
}
#define open check_open
#define close check_close
#define write check_write
#define ioctl check_ioctl
#define poll(a,b,c) 1
#define mmap(a,b,c,d,e,i) frames[(i)]
