#define _GNU_SOURCE
#define _POSIX_C_SOURCE 200809L
#define _FILE_OFFSET_BITS 64
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/file.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <sys/un.h>
#include <sys/stat.h>
#include <sys/statvfs.h>
#include <sys/sysmacros.h>
#include <sys/utsname.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>
#include "epnfiles_upload.h"
#include "epnfiles_dispimg.h"
#ifdef EPASS_OPERATOR_CATALOG
#include <epass_operator_client.h>
#endif

#define FRAME 12288
#define HEADER 32
#define DATA (FRAME - HEADER)
#define INFO_DATA (1948 - HEADER)
#define ENVELOPE 8
#define MAGIC 0x31534645u
#define BMC_FILES_DEVICE "/dev/epass-bmc-files"
#ifndef EPASS_ASSETS_PATH
#define EPASS_ASSETS_PATH "/assets"
#endif
#ifndef EPASSCTL_PATH
#define EPASSCTL_PATH "/usr/bin/epassctl"
#endif
#ifndef EPASS_CATALOG_PATH
#define EPASS_CATALOG_PATH "/run/epass-packages/catalog.json"
#endif
#ifndef EPASS_APP_PATH
#define EPASS_APP_PATH "/run/epass-packages/live/drm_app/app_720"
#endif

enum { FS_STAT = 1, FS_READ, FS_WRITE, FS_LIST, FS_MKDIR, FS_REMOVE, FS_RENAME, FS_TRUNCATE,
       FS_DEVINFO, FS_RELOAD_ASSETS, FS_CREATE_EXCL, FS_OPERATOR_CATALOG = 12, FS_OPERATOR_THUMBNAIL = 13,
       FS_MATERIAL_CAPACITY = 14, FS_OPERATOR_MANAGE = 15, FS_POWER = 16, FS_PACKAGE_MANAGE = 17,
       FS_WIFI_DISPLAY = 18, FS_SETTINGS = 19, FS_BIND_UPLOAD = 20,
       FS_COMMIT_UPLOAD = 21, FS_CANCEL_UPLOAD = 22 };
#ifndef MENU_SOCKET
#define MENU_SOCKET "/tmp/epass_drm_app.sock"
#endif

static int menu_settings(const uint8_t *change, size_t length, uint8_t *values)
{
    if (length && length != 2) return EINVAL;
    uint8_t request[6] = {23, 0, 0, 0, 255, 0}, reply[12];
    if (length) memcpy(request + 4, change, 2);
    struct sockaddr_un address = {.sun_family = AF_UNIX, .sun_path = MENU_SOCKET};
    struct timeval timeout = {.tv_sec = 2};
    int fd = socket(AF_UNIX, SOCK_SEQPACKET | SOCK_CLOEXEC, 0);
    if (fd < 0) return errno;
    int error = 0;
    if (setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof(timeout)) ||
        setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &timeout, sizeof(timeout)) ||
        connect(fd, (struct sockaddr *)&address, sizeof(address)) ||
        send(fd, request, sizeof(request), MSG_NOSIGNAL) != sizeof(request)) {
        error = errno ? errno : EIO;
    } else {
        ssize_t n = recv(fd, reply, sizeof(reply), MSG_TRUNC);
        if (n < 0) error = errno;
        else if (n != sizeof(reply) || memcmp(reply, "\0\0\0\0", 4)) error = EIO;
        else memcpy(values, reply + 4, 8);
    }
    close(fd);
    return error;
}
static volatile sig_atomic_t stopped;
static bool stdio_mode;

static uint32_t get32(const uint8_t *p)
{
    return (uint32_t)p[0] | (uint32_t)p[1] << 8 | (uint32_t)p[2] << 16 | (uint32_t)p[3] << 24;
}

static uint64_t get64(const uint8_t *p) { return get32(p) | (uint64_t)get32(p + 4) << 32; }
static void put32(uint8_t *p, uint32_t value)
{
    for (unsigned i = 0; i < 4; ++i) p[i] = value >> (i * 8);
}
static void put64(uint8_t *p, uint64_t value) { put32(p, value); put32(p + 4, value >> 32); }

static int read_text(const char *path, char *value, size_t capacity)
{
    value[0] = 0;
    FILE *file = fopen(path, "r");
    if (!file) return 0;
    size_t n = fread(value, 1, capacity - 1, file);
    value[n] = 0;
    bool overflow = fgetc(file) != EOF;
    fclose(file);
    return overflow ? EMSGSIZE : 0;
}

/* /sd remains a directory on the writable root after lazy unmount. Check
 * the mount of the open descriptor, never just the spelling of the path or
 * the presence of another (possibly hidden) mount at the same location. */
static int check_sd(int fd, int *verified)
{
    struct stat st;
    if (fstat(fd, &st)) return errno;
    int wanted = mount_id(fd);
    if (wanted < 0) return EIO;
    /* Only reuse an ID while the first descriptor is still pinned, within
     * one request. An ID can be recycled after the last reference closes. */
    if (verified && *verified == wanted) return 0;
    FILE *file = fopen("/proc/self/mountinfo", "re");
    if (!file) return errno;
    char line[2048], mount[256], source[256], type[32];
    int error = ENODEV;
    while (fgets(line, sizeof(line), file)) {
        int id;
        unsigned major_id, minor_id;
        char *sep = strstr(line, " - ");
        if (sep && sscanf(line, "%d %*s %u:%u %*s %255s", &id, &major_id, &minor_id, mount) == 4 &&
            id == wanted && st.st_dev == makedev(major_id, minor_id) && !strcmp(mount, "/sd") &&
            sscanf(sep + 3, "%31s %255s", type, source) == 2 && !strcmp(type, "vfat") &&
            !strncmp(source, "/dev/mmcblk", 11)) {
            if (verified) *verified = wanted;
            error = 0;
            break;
        }
    }
    if (ferror(file)) error = EIO;
    fclose(file);
    return error;
}

static int open_sd(int *verified)
{
    int fd = open("/sd", O_RDONLY | O_DIRECTORY | O_CLOEXEC | O_NOFOLLOW);
    if (fd < 0) {
        if (errno == ENOENT || errno == ENOTDIR) errno = ENODEV;
        return -1;
    }
    int error = check_sd(fd, verified);
    if (!error) return fd;
    close(fd);
    errno = error;
    return -1;
}

struct file_ref {
    int dir;
    int sd_mount;
    const char *name;
    bool dispimg;
};

static bool sd_path(const char *path)
{
    /* Treat //sd and /./sd like /sd even if a leftover symlink under the
     * uncovered mount point resolves to a different system directory. */
    for (;;) {
        while (*path == '/') ++path;
        if (path[0] != '.' || path[1] != '/') break;
        ++path;
    }
    return !strncmp(path, "sd", 2) && (!path[2] || path[2] == '/');
}

static int fd_path(int fd, char *out)
{
    char link[64];
    snprintf(link, sizeof(link), "/proc/self/fd/%d", fd);
    ssize_t n = readlink(link, out, PATH_MAX);
    if (n < 0) return errno;
    if (n == PATH_MAX) return ENAMETOOLONG;
    out[n] = 0;
    return 0;
}

/* Keep the checked parent alive through the *at operation. This also pins
 * both sides of a rename and the parent used to allocate upload staging. */
static int resolve_file(const char *path, bool mutate, struct file_ref *ref)
{
    const char *end = path + strlen(path);
    while (end > path && end[-1] == '/') --end;
    const char *leaf = end;
    while (leaf > path && leaf[-1] != '/') --leaf;
    if (strstr(path, "/../") || !strncmp(path, "../", 3) ||
        (end - leaf == 2 && !strncmp(leaf, "..", 2))) return EINVAL;
    ref->name = end == path ? "." : leaf;
    if (mutate && !strcmp(ref->name, ".")) return EINVAL;
    char parent[PATH_MAX], actual[PATH_MAX];
    size_t n = (size_t)(leaf - path);
    memcpy(parent, path, n);
    parent[n] = 0;
    ref->dir = open(end == path ? "/" : n ? parent : ".", O_PATH | O_DIRECTORY | O_CLOEXEC);
    if (ref->dir < 0) {
        int error = errno;
        if (sd_path(path)) {
            int sd = open_sd(NULL);
            if (sd < 0) return errno;
            close(sd);
        }
        return error;
    }
    int error = fd_path(ref->dir, actual);
    if (error) return error;
    ref->dispimg = dispimg_parent(actual);
    if (!strcmp(actual, "/") && end - leaf == 2 && !strncmp(leaf, "sd", 2)) {
        close(ref->dir);
        ref->dir = open_sd(&ref->sd_mount);
        if (ref->dir < 0) return errno;
        ref->name = ".";
        return mutate ? EBUSY : 0;
    }
    return sd_path(path) || sd_path(actual) ? check_sd(ref->dir, &ref->sd_mount) : 0;
}

/* A symlink outside /sd may itself name the uncovered directory or a file
 * below it. Validate the descriptor after following it, before any read. */
static int open_read(const struct file_ref *ref, int flags)
{
    int fd = openat(ref->dir, ref->name, O_RDONLY | O_CLOEXEC | flags);
    if (fd < 0) return -1;
    char actual[PATH_MAX];
    int error;
    if (ref->sd_mount > 0) {
        error = mount_id(fd) == ref->sd_mount ? 0 : ESTALE;
    } else {
        error = fd_path(fd, actual);
        if (!error && sd_path(actual)) error = check_sd(fd, NULL);
    }
    if (!error) return fd;
    close(fd);
    errno = error;
    return -1;
}

static int json_string(uint8_t *out, size_t *used, const char *value)
{
    if (*used >= INFO_DATA) return EMSGSIZE;
    out[(*used)++] = '"';
    for (const unsigned char *p = (const unsigned char *)value; *p; ++p) {
        char escaped[7];
        size_t n = 1;
        escaped[0] = *p;
        if (*p == '"' || *p == '\\') { escaped[0] = '\\'; escaped[1] = *p; n = 2; }
        else if (*p < 32) { snprintf(escaped, sizeof(escaped), "\\u%04x", *p); n = 6; }
        if (n > INFO_DATA - *used) return EMSGSIZE;
        memcpy(out + *used, escaped, n); *used += n;
    }
    if (*used >= INFO_DATA) return EMSGSIZE;
    out[(*used)++] = '"';
    return 0;
}

static int fixed_command(const char *path, char *const argv[], char *output, size_t capacity)
{
    int channel[2] = {-1, -1};
    if (output && pipe(channel)) return errno;
    pid_t pid = fork();
    if (pid < 0) {
        int error = errno;
        if (output) { close(channel[0]); close(channel[1]); }
        return error;
    }
    if (!pid) {
        int null = open("/dev/null", O_RDWR);
        if (null < 0) _exit(126);
        dup2(null, STDIN_FILENO); dup2(null, STDERR_FILENO);
        dup2(output ? channel[1] : null, STDOUT_FILENO);
        if (output) { close(channel[0]); close(channel[1]); }
        if (null > STDERR_FILENO) close(null);
        execv(path, argv);
        _exit(errno == ENOENT ? 127 : 126);
    }
    size_t used = 0;
    if (output) {
        output[0] = 0;
        close(channel[1]);
        fcntl(channel[0], F_SETFL, O_NONBLOCK);
    }
    int status, error = 0;
    bool exited = false;
    for (unsigned i = 0;; ++i) {
        if (output) for (;;) {
            char scratch[256];
            ssize_t n = read(channel[0], scratch, sizeof(scratch));
            if (n < 0 && errno == EINTR) continue;
            if (n <= 0) break;
            if ((size_t)n >= capacity - used) { error = EMSGSIZE; break; }
            memcpy(output + used, scratch, n); used += n; output[used] = 0;
        }
        if (error || exited) break;
        pid_t result = waitpid(pid, &status, WNOHANG);
        if (result == pid) { exited = true; continue; }
        if (result < 0 && errno != EINTR) { error = errno; break; }
        if (i >= 300) { error = ETIMEDOUT; break; }
        struct timespec delay = {.tv_nsec = 10000000};
        nanosleep(&delay, NULL);
    }
    if (!exited) {
        kill(pid, SIGKILL);
        while (waitpid(pid, &status, 0) < 0 && errno == EINTR) {}
    }
    if (output) close(channel[0]);
    if (error) return error;
    if (WIFEXITED(status) && WEXITSTATUS(status) == 127) return ENOENT;
    return WIFEXITED(status) && !WEXITSTATUS(status) ? 0 : EIO;
}

static int device_info(uint8_t *out, size_t *length)
{
    const char *keys[] = {"model", "kernel", "rootfs", "app", "platform", "arch", "sd_mounted",
        "nand_total_bytes", "nand_free_bytes", "sd_total_bytes", "sd_free_bytes"};
    char model[128], rootfs[768], app[256], platform[64], numbers[4][32];
    struct utsname system = {0};
    struct statvfs fs;
    bool sd = false;
    if (read_text("/proc/device-tree/model", model, sizeof(model)) ||
        read_text("/proc/device-tree/srgn,platform", platform, sizeof(platform)) ||
        read_text("/etc/os-release", rootfs, sizeof(rootfs))) return EMSGSIZE;
    char *const version_argv[] = {EPASS_APP_PATH, "version", NULL};
    int app_error = fixed_command(EPASS_APP_PATH, version_argv, app, sizeof(app));
    if (app_error == EMSGSIZE) return app_error;
    if (app_error) app[0] = 0;
    size_t app_length = strlen(app);
    while (app_length && (app[app_length - 1] == '\n' || app[app_length - 1] == '\r' ||
                         app[app_length - 1] == ' ' || app[app_length - 1] == '\t')) app[--app_length] = 0;
    uint64_t sizes[4] = {0};
    if (!statvfs("/", &fs)) {
        sizes[0] = (uint64_t)fs.f_blocks * fs.f_frsize;
        sizes[1] = (uint64_t)fs.f_bavail * fs.f_frsize;
    }
    int card = open_sd(NULL);
    if (card >= 0 && !fstatvfs(card, &fs)) {
        sd = true;
        sizes[2] = (uint64_t)fs.f_blocks * fs.f_frsize;
        sizes[3] = (uint64_t)fs.f_bavail * fs.f_frsize;
    }
    if (card >= 0) close(card);
    for (unsigned i = 0; i < 4; ++i) snprintf(numbers[i], sizeof(numbers[i]), "%llu", (unsigned long long)sizes[i]);
    const char *values[] = {model, uname(&system) ? "" : system.release, rootfs, app, platform, system.machine,
        sd ? "1" : "0", numbers[0], numbers[1], numbers[2], numbers[3]};
    size_t used = 0;
    out[used++] = '{';
    for (unsigned i = 0; i < sizeof(keys) / sizeof(keys[0]); ++i) {
        if (used >= INFO_DATA) return EMSGSIZE;
        if (i) out[used++] = ',';
        int err = json_string(out, &used, keys[i]);
        if (err || used >= INFO_DATA) return EMSGSIZE;
        out[used++] = ':';
        if ((err = json_string(out, &used, values[i]))) return err;
    }
    if (used >= INFO_DATA) return EMSGSIZE;
    out[used++] = '}';
    *length = used;
    return 0;
}

static int reload_assets(void)
{
    char *const argv[] = {"epassctl", "prts", "reload_assets", NULL};
    return fixed_command(EPASSCTL_PATH, argv, NULL, 0);
}

static int storage_space(int fd, char *json, size_t capacity)
{
    uint64_t available, block;
    int error = volume_capacity(fd, &available, &block);
    if (error) return error;
    int n = snprintf(json, capacity, "{\"availableBytes\":%llu,\"blockBytes\":%llu}",
                     (unsigned long long)available, (unsigned long long)block);
    return n < 0 || (size_t)n >= capacity ? EMSGSIZE : 0;
}

static int material_capacity(uint8_t *out, size_t *length)
{
    char nand[96], sd[96] = "null";
    int fd = open(EPASS_ASSETS_PATH, O_RDONLY | O_DIRECTORY | O_CLOEXEC);
    if (fd < 0) return errno;
    int error = storage_space(fd, nand, sizeof(nand));
    close(fd);
    if (error) return error;
    fd = open_sd(NULL);
    if (fd >= 0) {
        error = storage_space(fd, sd, sizeof(sd));
        close(fd);
        if (error) return error;
    } else if (errno != ENODEV) return errno;
    int n = snprintf((char *)out, INFO_DATA, "{\"nand\":%s,\"sd\":%s}", nand, sd);
    if (n < 0 || (size_t)n >= INFO_DATA) return EMSGSIZE;
    *length = (size_t)n;
    return 0;
}

/* The low word is the visible ordinal. A marked high word binds it to the
 * same mounted directory and the same ordered names, even on coarse FAT
 * timestamps. The cursor is opaque to clients and always fits an int64_t. */
static uint32_t page_hash(uint32_t hash, const void *data, size_t length)
{
    const uint8_t *p = data;
    while (length--) hash = (hash ^ *p++) * 16777619u;
    return hash;
}

static int directory(const struct file_ref *ref, uint64_t offset, uint32_t limit, uint8_t *out,
                     size_t *length, uint64_t *next)
{
    *length = 0;
    *next = offset;
    uint32_t skip = (uint32_t)offset;
    if (offset && (offset >> 62 != 1 || !skip)) return ESTALE;
    int fd = open_read(ref, O_DIRECTORY);
    if (fd < 0) return errno;
    DIR *dir = fdopendir(fd);
    if (!dir) { int err = errno; close(fd); return err; }
    struct stat before, after;
    int mount = mount_id(fd);
    int error = mount < 0 ? EIO : fstat(fd, &before) ? errno : 0;
    if (error) { closedir(dir); return error; }
    uint32_t version = page_hash(2166136261u, &mount, sizeof(mount));
    version = page_hash(version, &before.st_dev, sizeof(before.st_dev));
    version = page_hash(version, &before.st_ino, sizeof(before.st_ino));
    uint32_t index = 0, end = skip;
    bool full = false;
    for (;;) {
        errno = 0;
        struct dirent *entry = readdir(dir);
        if (!entry) { error = errno; break; }
        if (!strcmp(entry->d_name, ".") || !strcmp(entry->d_name, "..")) continue;
        if (!strcmp(entry->d_name, UPLOAD_DIR) && is_stage_directory(dirfd(dir))) continue;
        size_t n = strlen(entry->d_name);
        version = page_hash(version, entry->d_name, n + 1);
        if (index == UINT32_MAX) { error = EOVERFLOW; break; }
        if (++index <= skip || full) continue;
        if (n + 2 > limit - *length) { full = true; continue; }
        out[*length] = n;
        out[*length + 1] = n >> 8;
        memcpy(out + *length + 2, entry->d_name, n);
        *length += n + 2;
        end = index;
    }
    version = 0x40000000u | (version & 0x3fffffffu);
    if (!error) {
        if (fstat(fd, &after)) error = errno;
        else if (before.st_mtim.tv_sec != after.st_mtim.tv_sec ||
                 before.st_mtim.tv_nsec != after.st_mtim.tv_nsec ||
                 before.st_ctim.tv_sec != after.st_ctim.tv_sec ||
                 before.st_ctim.tv_nsec != after.st_ctim.tv_nsec ||
                 skip > index || (offset && (uint32_t)(offset >> 32) != version)) error = ESTALE;
        else if (full && !*length) error = EMSGSIZE;
    }
    closedir(dir);
    if (error) *length = 0;
    else if (*length) *next = ((uint64_t)version << 32) | end;
    return error;
}

static size_t execute(const uint8_t *input, size_t length, uint8_t *out)
{
    memset(out, 0, HEADER);
    put32(out, MAGIC);
    out[4] = 1;
    if (length < HEADER) { put32(out + 12, EINVAL); return HEADER; }
    memcpy(out + 6, input + 6, 6);
    uint32_t path_length = get32(input + 28), count = get32(input + 24);
    uint64_t offset = get64(input + 16), next = offset;
    unsigned op = input[6] | (unsigned)input[7] << 8;
    struct file_ref src = {.dir = -1}, dst = {.dir = -1};
    int error = EINVAL;
    size_t result_length = 0;
    uint32_t result_count = 0;
    if (length > FRAME || get32(input) != MAGIC || input[4] != 1 || input[5] ||
        !get32(input + 8) || get32(input + 12) || !path_length || path_length > DATA ||
        path_length > length - HEADER || memchr(input + HEADER, 0, path_length) ||
        offset > INT64_MAX) goto done;
    static char path[PATH_MAX], target[PATH_MAX];
    if (path_length >= sizeof(path)) { error = ENAMETOOLONG; goto done; }
    memcpy(path, input + HEADER, path_length);
    path[path_length] = 0;
    const uint8_t *data = input + HEADER + path_length;
    size_t data_length = length - HEADER - path_length;
    if (op == FS_WRITE || op == FS_RENAME || op == FS_BIND_UPLOAD ||
        op == FS_OPERATOR_MANAGE || op == FS_PACKAGE_MANAGE || op == FS_SETTINGS) {
        if (count != data_length) goto done;
    } else if (data_length) goto done;
    if (op == FS_READ || op == FS_LIST) {
        if (!count || count > DATA) goto done;
    } else if (count && !data_length) goto done;
    error = 0;
    int fd;
    struct stat status;
    bool staged = upload_path(path);
    if (staged) expire_uploads(false);
    struct upload *upload = staged ? lookup_upload(path) : NULL;
    if (upload && upload->cancelling && op != FS_CANCEL_UPLOAD && op != FS_REMOVE) {
        error = ENOENT;
        goto done;
    }
    bool file_op = (op >= FS_STAT && op <= FS_TRUNCATE) || op == FS_CREATE_EXCL || op == FS_BIND_UPLOAD;
    bool reading = op == FS_STAT || op == FS_LIST || op == FS_READ;
    if (file_op && !(upload && op == FS_REMOVE)) {
        error = resolve_file(path, !reading, &src);
        if (error) goto done;
    }
    if (upload && (op == FS_STAT || op == FS_READ || op == FS_WRITE || op == FS_TRUNCATE)) {
        if (!same_directory(upload->parent, src.dir)) { error = ESTALE; goto done; }
        error = check_upload(upload);
        if (error) goto done;
        upload->updated = monotonic_ms();
    }
    switch (op) {
    case FS_SETTINGS:
        if (strcmp(path, "/") || offset) { error = EINVAL; break; }
        error = menu_settings(data, data_length, out + HEADER);
        if (!error) result_count = result_length = 8;
        break;
#ifdef EPASS_OPERATOR_CATALOG
    case FS_PACKAGE_MANAGE:
    case FS_OPERATOR_MANAGE:
        if (strcmp(path, "/") || offset || !data_length || data_length >= INFO_DATA ||
            memchr(data, 0, data_length)) { error=EINVAL; break; }
        memcpy(target, data, data_length);
        target[data_length]=0;
        error=epass_operator_query(op == FS_PACKAGE_MANAGE ? 3 : 2,target,(char *)out+HEADER,INFO_DATA);
        if (!error) result_count=result_length=strlen((char *)out+HEADER);
        break;
    case FS_OPERATOR_CATALOG:
    case FS_OPERATOR_THUMBNAIL:
        if (offset) { error = EINVAL; break; }
        error = epass_operator_query(op == FS_OPERATOR_THUMBNAIL, path, (char *)out + HEADER, INFO_DATA);
        if (!error) result_count = result_length = strlen((char *)out + HEADER);
        break;
#endif
    case FS_WIFI_DISPLAY: {
        /* Older receivers must refuse the handoff before the menu exits. */
        char *epoch = path + sizeof("/managed/") - 1;
        if (stdio_mode || offset || path_length != 17 || strncmp(path, "/managed/", 9) ||
            strspn(epoch, "0123456789abcdef") != 8 || !strcmp(epoch, "00000000")) {
            error = EINVAL;
            break;
        }
        char *prepare[] = {"epass-remote-disp", "--prepare-wifi", epoch, NULL};
        error = fixed_command("/usr/bin/epass-remote-disp", prepare, NULL, 0);
        if (!error) {
            char *const argv[] = {"epassctl", "app", "exit", "6", NULL};
            error = fixed_command(EPASSCTL_PATH, argv, NULL, 0);
            if (error) {
                prepare[1] = "--cancel-wifi";
                fixed_command("/usr/bin/epass-remote-disp", prepare, NULL, 0);
            }
        }
        break;
    }
    case FS_POWER:
        if (strcmp(path,"/poweroff") || offset || stdio_mode) { error=EINVAL; break; }
        break;
    case FS_DEVINFO:
    case FS_RELOAD_ASSETS:
        if (strcmp(path, "/") || offset) { error = EINVAL; break; }
        if (op == FS_DEVINFO) {
            error = device_info(out + HEADER, &result_length);
            if (!error) result_count = result_length;
            else result_length = 0;
        } else error = reload_assets();
        break;
    case FS_MATERIAL_CAPACITY:
        if (strcmp(path, "/") || offset) { error = EINVAL; break; }
        error = material_capacity(out + HEADER, &result_length);
        if (!error) result_count = result_length;
        break;
    case FS_BIND_UPLOAD:
        if (!staged || offset || !data_length || data_length >= sizeof(target) ||
            memchr(data, 0, data_length)) { error = EINVAL; break; }
        memcpy(target, data, data_length);
        target[data_length] = 0;
        dst.sd_mount = src.sd_mount;
        error = resolve_file(target, true, &dst);
        if (error) break;
        if (src.dispimg && (error = dispimg_space(src.dir, 1))) break;
        error = create_upload(path, src.dir, src.name);
        if (error) break;
        upload = lookup_upload(path);
        if (src.dispimg && (error = dispimg_space(src.dir, 0))) {
            cancel_upload(upload);
            break;
        }
        error = bind_upload(upload, target, dst.dir);
        if (error) { cancel_upload(upload); break; }
        if (upload->original < 0) break;
        status = upload->before;
        goto stat_reply;
    case FS_COMMIT_UPLOAD:
    case FS_CANCEL_UPLOAD:
        if (offset) { error = EINVAL; break; }
        if (!upload || !upload->target) { error = ENOENT; break; }
        if (op == FS_CANCEL_UPLOAD) { error = cancel_upload(upload); break; }
        error = resolve_file(upload->target, true, &dst);
        if (error) break;
        if (dst.dispimg && (error = dispimg_space(dst.dir, 0))) {
            cancel_upload(upload);
            break;
        }
        error = commit_bound_upload(upload, dst.dir);
        break;
    case FS_STAT:
        if (upload ? fstat(upload->file, &status) : fstatat(src.dir, src.name, &status, AT_SYMLINK_NOFOLLOW)) { error = errno; break; }
        /* Wireless readers require a regular file and its exact size.
         * Only the manager's public alias represents a catalog snapshot. */
        if (S_ISLNK(status.st_mode) && !strcmp(path, EPASS_CATALOG_PATH)) {
            static const char snapshot[] = "live/catalog.json";
            char link[sizeof(snapshot)];
            ssize_t n = readlinkat(src.dir, src.name, link, sizeof(link));
            if (n < 0) { error = errno; break; }
            if (n == (ssize_t)sizeof(snapshot) - 1 && !memcmp(link, snapshot, n)) {
                int live = openat(src.dir, "live", O_PATH | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
                if (live < 0) { error = errno; break; }
                if (fstatat(live, "catalog.json", &status, AT_SYMLINK_NOFOLLOW)) error = errno;
                close(live);
                if (error) break;
            }
        }
stat_reply:
        put64(out + HEADER, status.st_size);
        put64(out + HEADER + 8, status.st_mtime);
        put32(out + HEADER + 16, status.st_mode);
        result_length = result_count = 20;
        break;
    case FS_READ:
        fd = upload ? fcntl(upload->file, F_DUPFD_CLOEXEC, 0) :
                      open_read(&src, O_NONBLOCK);
        if (fd < 0) { error = errno; break; }
        if (fstat(fd, &status)) error = errno;
        else if (!S_ISREG(status.st_mode)) error = EINVAL;
        else {
            ssize_t n;
            do { n = pread(fd, out + HEADER, count, (off_t)offset); } while (n < 0 && errno == EINTR);
            if (n < 0) error = errno;
            else { result_length = result_count = n; next += n; }
        }
        close(fd);
        break;
    case FS_WRITE:
    case FS_TRUNCATE: {
        if (op == FS_WRITE && count > INT64_MAX - offset) { error = EFBIG; break; }
        /* A delayed block must not recreate an expired or cancelled upload. */
        if (staged && !upload) { error = ENOENT; break; }
        /* Reject an oversized direct write before O_CREAT leaves an empty image. */
        if (!upload && src.dispimg && fstatat(src.dir, src.name, &status, AT_SYMLINK_NOFOLLOW) &&
            errno == ENOENT && (error = dispimg_space(src.dir, offset + count))) break;
        fd = upload ? fcntl(upload->file, F_DUPFD_CLOEXEC, 0) :
                      openat(src.dir, src.name, O_WRONLY | O_CREAT | O_CLOEXEC | O_NONBLOCK | O_NOFOLLOW, 0666);
        if (fd < 0) { error = errno; break; }
        if (fstat(fd, &status)) error = errno;
        else if (!S_ISREG(status.st_mode)) error = EINVAL;
        /* Shrinking a file must remain possible on a full volume. */
        bool check_space = !error && src.dispimg && (op == FS_WRITE || offset > (uint64_t)status.st_size);
        if (check_space) error = dispimg_growth(fd, status.st_size, offset, offset + count);
        if (!error && op == FS_TRUNCATE) {
            if (ftruncate(fd, (off_t)offset)) error = errno;
        } else if (!error) {
            while (result_count < count) {
                ssize_t n = pwrite(fd, data + result_count, count - result_count,
                                   (off_t)(offset + result_count));
                if (n < 0 && errno == EINTR) continue;
                if (n <= 0) { error = n < 0 ? errno : EIO; break; }
                result_count += n;
            }
            next += result_count;
        }
        if (!error && fdatasync(fd)) error = errno;
        if (!error && check_space) error = dispimg_space(fd, 0);
        if (close(fd) && !error) error = errno;
        if (error && upload && src.dispimg) cancel_upload(upload);
        break;
    }
    case FS_LIST:
        error = directory(&src, offset, count, out + HEADER, &result_length, &next);
        result_count = result_length;
        break;
    case FS_MKDIR:
        if (upload) error = EEXIST;
        else if (mkdirat(src.dir, src.name, 0777)) error = errno;
        break;
    case FS_CREATE_EXCL:
        if (offset) { error = EINVAL; break; }
        if (src.dispimg && (error = dispimg_space(src.dir, 1))) break;
        if (staged) {
            error = create_upload(path, src.dir, src.name);
            if (!error && src.dispimg && (error = dispimg_space(src.dir, 0)))
                cancel_upload(lookup_upload(path));
            break;
        }
        fd = openat(src.dir, src.name, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0600);
        if (fd < 0) error = errno;
        else close(fd);
        break;
    case FS_REMOVE:
        if (upload && upload->target) error = EPERM;
        else if (upload) error = cancel_upload(upload);
        else if (unlinkat(src.dir, src.name, 0) &&
                 (errno != EISDIR || unlinkat(src.dir, src.name, AT_REMOVEDIR))) error = errno;
        break;
    case FS_RENAME:
        if (upload && upload->target) { error = EPERM; break; }
        if (!data_length || memchr(data, 0, data_length)) { error = EINVAL; break; }
        if (data_length >= sizeof(target)) { error = ENAMETOOLONG; break; }
        memcpy(target, data, data_length);
        target[data_length] = 0;
        dst.sd_mount = src.sd_mount;
        error = resolve_file(target, true, &dst);
        if (error) break;
        if (dst.dispimg && (error = dispimg_space(dst.dir, 0))) {
            if (upload && src.dispimg && same_directory(upload->parent, dst.dir))
                cancel_upload(upload);
            break;
        }
        if (upload) error = commit_upload(upload, target, dst.dir);
        else if (lookup_upload(target)) error = EEXIST;
        else if (renameat(src.dir, src.name, dst.dir, dst.name)) error = errno;
        break;
    default:
        error = ENOSYS;
    }
done:
    if (src.dir >= 0) close(src.dir);
    if (dst.dir >= 0) close(dst.dir);
    put32(out + 12, error);
    put64(out + 16, next);
    put32(out + 24, result_count);
    return HEADER + result_length;
}

static void stop(int signal_number) { (void)signal_number; stopped = 1; }

static int exact_read(int fd, void *buffer, size_t length)
{
    uint8_t *p = buffer;
    while (length) {
        ssize_t n = read(fd, p, length);
        if (n < 0 && errno == EINTR && !stopped) continue;
        if (n <= 0) return -1;
        p += n; length -= n;
    }
    return 0;
}

static int exact_write(int fd, const void *buffer, size_t length)
{
    const uint8_t *p = buffer;
    while (length) {
        ssize_t n = write(fd, p, length);
        if (n < 0 && errno == EINTR && !stopped) continue;
        if (n <= 0) return -1;
        p += n; length -= n;
    }
    return 0;
}

static void close_channel(int *channel)
{
    if (*channel >= 0) close(*channel);
    *channel = -1;
}

static void wait_after_error(int error)
{
    bool retry = error == EBADMSG || error == EPROTO || error == ESTALE ||
                 error == EAGAIN || error == EINTR;
    struct timespec delay = {.tv_nsec = retry ? 200000 : 100000000};
    nanosleep(&delay, NULL);
}

int main(int argc, char **argv)
{
    stdio_mode = argc == 2 && !strcmp(argv[1], "--stdio");
    if (argc != 1 && !stdio_mode) { fprintf(stderr, "用法：epnfiles [--stdio]\n"); return 2; }
    signal(SIGINT, stop); signal(SIGTERM, stop); signal(SIGPIPE, SIG_IGN);
    int singleton = -1;
    if (!stdio_mode) {
        singleton = open("/var/run/epnfiles.lock", O_CREAT | O_RDWR | O_CLOEXEC, 0600);
        if (singleton < 0 || flock(singleton, LOCK_EX | LOCK_NB)) { perror("epnfiles lock"); return 1; }
    }
    static uint8_t input[FRAME + ENVELOPE], cached_input[FRAME + ENVELOPE];
    static uint8_t output[FRAME + ENVELOPE];
    uint8_t prefix[4];
    size_t cached_length = 0, output_length = 0;
    unsigned failures = 0;
    enum { fast_polls = 32, network_polls = 64 };
    unsigned active_polls = 0;
    int channel = -1;
    int64_t next_scan = 0;
#ifdef EPASS_TEST_VOLUME
    staging_enabled = true;
    scan_volumes();
#endif
    while (!stopped) {
        ssize_t n;
        if (stdio_mode) {
            if (exact_read(0, prefix, 4)) break;
            n = get32(prefix);
            if (n < ENVELOPE || n > (ssize_t)sizeof(input) || exact_read(0, input, n)) return 1;
        } else {
            if (channel < 0)
                channel = open(BMC_FILES_DEVICE, O_RDWR | O_CLOEXEC);
            int64_t now = monotonic_ms();
            if (channel >= 0 && now >= next_scan) {
                staging_enabled = true;
                expire_uploads(false);
                scan_volumes();
                next_scan = now + 10000;
            }
            n = channel < 0 ? -1 : read(channel, input, sizeof(input));
            if (n < 0) {
                int error = errno;
                if (!(failures++ % 100)) perror("epnfiles poll");
                close_channel(&channel);
                active_polls = 0;
                wait_after_error(error);
                continue;
            }
            failures = 0;
            if (!n) {
                /* Wi-Fi can leave milliseconds between blocks in the same transfer. */
                struct timespec delay = {.tv_nsec = 20000000};
                if (active_polls > network_polls) delay.tv_nsec = 80000;
                else if (active_polls) delay.tv_nsec = 1000000;
                if (active_polls) --active_polls;
                nanosleep(&delay, NULL);
                continue;
            }
        }
        if (n < ENVELOPE) continue;
        /* A lost SPI ACK must resend the result without repeating a rename or delete. */
        uint8_t rejected[ENVELOPE + HEADER];
        uint8_t *reply = output;
        if (cached_length < ENVELOPE || memcmp(input, cached_input, ENVELOPE)) {
            memcpy(output, input, ENVELOPE);
            output_length = ENVELOPE + execute(input + ENVELOPE, n - ENVELOPE, output + ENVELOPE);
            memcpy(cached_input, input, n);
            cached_length = n;
        } else if ((size_t)n != cached_length || memcmp(input, cached_input, n)) {
            /* Reject only this request. Keep the original reply for a genuine retry. */
            reply = rejected;
            memcpy(reply, input, ENVELOPE);
            memset(reply + ENVELOPE, 0, HEADER);
            put32(reply + ENVELOPE, MAGIC);
            reply[ENVELOPE + 4] = 1;
            if (n >= ENVELOPE + HEADER) {
                memcpy(reply + ENVELOPE + 6, input + ENVELOPE + 6, 6);
                memcpy(reply + ENVELOPE + 16, input + ENVELOPE + 16, 8);
            }
            put32(reply + ENVELOPE + 12, EPROTO);
        }
        size_t reply_length = reply == rejected ? sizeof(rejected) : output_length;
        if (stdio_mode) {
            put32(prefix, reply_length);
            if (exact_write(1, prefix, 4) || exact_write(1, reply, reply_length)) return 1;
        } else {
            ssize_t written = write(channel, reply, reply_length);
            if (written < 0 && errno == EMSGSIZE && reply_length > 1948 + ENVELOPE) {
                put32(output + ENVELOPE + 12, EMSGSIZE);
                put64(output + ENVELOPE + 16, get64(input + ENVELOPE + 16));
                put32(output + ENVELOPE + 24, 0);
                reply_length = output_length = ENVELOPE + HEADER;
                written = write(channel, reply, reply_length);
            }
            if (written != (ssize_t)reply_length) {
                if (written >= 0) errno = EIO;
                int error = errno;
                perror("epnfiles reply");
                close_channel(&channel);
                wait_after_error(error);
            } else if (get32(reply + ENVELOPE + 12) == 0 &&
                       reply[ENVELOPE + 6] == FS_POWER && reply[ENVELOPE + 7] == 0) {
                /* The SPI controller needs a poll to deliver the completed EFS reply to BLE. */
                sleep(1);
                kill(1, SIGUSR2);
            }
            active_polls = fast_polls + network_polls;
        }
    }
    expire_uploads(true);
    close_channel(&channel);
    if (singleton >= 0) close(singleton);
    return 0;
}
