/* The test driver rewrites every device, mount and lock path to a relative
 * fixture, including the paths passed to the real formatting programs. */
#define _GNU_SOURCE
#include <assert.h>
#include "sd_format.c"

static const char *scenario;
static uint64_t slot = 101;
static int mounted;

static bool test(const char *s)
{
    return !strcmp(scenario,s);
}

int boot_source_probe(boot_source_probe_t *probe, char *why, size_t size)
{
    (void)why;
    (void)size;
    *probe=(boot_source_probe_t){.source=test("p4") ? BOOT_SOURCE_SD : BOOT_SOURCE_NAND};
    return 0;
}

int __real_access(const char *,int);
int __wrap_access(const char *path, int mode)
{
    if (path[0]=='/') { errno=ENOENT; return -1; }
    return __real_access(path,mode);
}

int __real_stat(const char *,struct stat *);
int __wrap_stat(const char *path,struct stat *st)
{
    assert(!strncmp(path,"card",4));
    if (__real_stat(path,st)) return -1;
    assert(S_ISREG(st->st_mode));
    st->st_mode=S_IFBLK;
    return 0;
}

/* musl uses int, glibc uses unsigned long. RISC-V sign-extends int
 * requests with bit 31 set, including BLKGETDISKSEQ and BLKGETSIZE64. */
#ifdef __GLIBC__
typedef unsigned long request_t;
#else
typedef int request_t;
#endif
__typeof__(ioctl) __wrap_ioctl;
int __wrap_ioctl(int fd,request_t request,...)
{
    uint32_t op=(uint32_t)request;
    struct stat st;
    assert(!fstat(fd,&st) && S_ISREG(st.st_mode));
    if (op==BLKRRPART) { assert(slot==101); return 0; }
    va_list ap;
    va_start(ap,request);
    if (op==BLKGETDISKSEQ) *va_arg(ap,uint64_t *)=slot;
    else if (op==BLKGETSIZE64) *va_arg(ap,uint64_t *)=test("small") ? 1048576 : 134217728;
    else { assert(op==BLKSSZGET); *va_arg(ap,int *)=512; }
    va_end(ap);
    return 0;
}

int __wrap_mount(const char *src,const char *dest,const char *type,unsigned long flags,
                 const void *options)
{
    (void)options;
    assert(!strcmp(dest,SD_MOUNTPOINT) && slot==101);
    if (flags & MS_REMOUNT) {
        assert(mounted==1 && !(flags & MS_RDONLY));
        mounted=2;
    } else {
        assert(src && type && (flags & MS_RDONLY));
        mounted=1;
        if (test("mount-swap")) slot=102;
    }
    return 0;
}

int __wrap_umount2(const char *dest,int flags)
{
    (void)flags;
    assert(!strcmp(dest,SD_MOUNTPOINT));
    mounted=0;
    return 0;
}

int __real_execv(const char *,char *const[]);
int __wrap_execv(const char *path,char *const argv[])
{
    bool fdisk=!strcmp(path,"./fdisk");
    assert(fdisk || !strcmp(path,"./mkfs.vfat"));
    assert(!strcmp(argv[1],"--epass-diskseq=101"));
    int i=0;
    while (argv[i+1]) i++;
    /* The formatter may receive a descriptor path for the same fixture. */
    const char *target=fdisk ? "card" : test("p4") ? "cardp4" : "cardp1";
    struct stat expected,actual;
    assert(!__real_stat(target,&expected) && !__real_stat(argv[i],&actual));
    assert(expected.st_dev==actual.st_dev && expected.st_ino==actual.st_ino);
    assert(!access(SD_FORMAT_GUARD,F_OK));
    bool changed=test(fdisk ? "open-fdisk" : "open-mkfs");
    assert(!setenv("SEQUENCE",changed ? "102" : "101",1));
    assert(!setenv("LD_PRELOAD",getenv("FIXTURE"),1));
    return __real_execv(path,argv);
}

int main(int argc,char **argv)
{
    assert(argc==2);
    scenario=argv[1];
    sd_format_t f;
    sd_format_init(&f);
    assert(!setenv("PATH",".",1));
    if (test("unknown")) slot=0;
    int rc=sd_format_preflight(&f);
    if (test("small") || test("unknown")) { assert(rc==-1); return 0; }
    assert(!rc && f.diskseq==101);
    if (test("confirm-swap")) slot=102;
    int lock=open(SD_MOUNT_LOCK,O_CREAT|O_RDWR,0600);
    assert(lock>=0);
    if (test("lock")) assert(!flock(lock,LOCK_EX));
    rc=sd_format_start(&f);
    if (test("lock") || test("confirm-swap")) {
        assert(rc==-1 && !f.destructive && access(SD_FORMAT_GUARD,F_OK));
    } else {
        assert(!rc && flock(lock,LOCK_EX|LOCK_NB)<0 && errno==EWOULDBLOCK);
        while (!sd_format_finished(&f)) {
            if (test("after-fdisk") && f.phase==SD_FORMAT_PARTITIONING) slot=102;
            if (test("wait-swap") && f.phase==SD_FORMAT_WAITING_PARTITION) slot=102;
            if (test("after-mkfs") && f.phase==SD_FORMAT_CREATING_FILESYSTEM) slot=102;
            sd_format_poll(&f);
            usleep(5000);
        }
    }
    sd_format_release_hotplug();
    assert(!flock(lock,LOCK_EX|LOCK_NB) && access(SD_FORMAT_GUARD,F_OK));
    close(lock);
    if (test("normal") || test("p4")) assert(f.phase==SD_FORMAT_COMPLETE && mounted==2);
    else assert(f.phase==SD_FORMAT_FAILED && !mounted);
    return 0;
}
