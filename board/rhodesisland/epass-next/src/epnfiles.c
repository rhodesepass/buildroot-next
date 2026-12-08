#define _DEFAULT_SOURCE
#define _POSIX_C_SOURCE 200809L
#define _FILE_OFFSET_BITS 64
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/file.h>
#include <sys/stat.h>
#include <sys/statvfs.h>
#include <sys/utsname.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

#define FRAME 1948
#define HEADER 32
#define DATA (FRAME - HEADER)
#define ENVELOPE 8
#define MAGIC 0x31534645u
#define BMC_SYSFS "/sys/class/power_supply/epass-bmc/"
#ifndef EPASSCTL_PATH
#define EPASSCTL_PATH "/usr/bin/epassctl"
#endif
#ifndef EPASS_APP_PATH
#define EPASS_APP_PATH "/root/app_360"
#endif

enum { FS_STAT = 1, FS_READ, FS_WRITE, FS_LIST, FS_MKDIR, FS_REMOVE, FS_RENAME, FS_TRUNCATE,
       FS_DEVINFO, FS_RELOAD_ASSETS };
static volatile sig_atomic_t stopped;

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

static bool sd_mounted(void)
{
    FILE *file = fopen("/proc/self/mountinfo", "r");
    if (!file) return false;
    char line[2048], mount[256], source[256];
    bool mounted = false;
    while (fgets(line, sizeof(line), file)) {
        char *sep = strstr(line, " - ");
        if (sep && sscanf(line, "%*s %*s %*s %*s %255s", mount) == 1 &&
            !strcmp(mount, "/sd") && sscanf(sep + 3, "%*s %255s", source) == 1 &&
            !strncmp(source, "/dev/mmcblk", 11)) { mounted = true; break; }
    }
    fclose(file);
    return mounted;
}

static int json_string(uint8_t *out, size_t *used, const char *value)
{
    if (*used >= DATA) return EMSGSIZE;
    out[(*used)++] = '"';
    for (const unsigned char *p = (const unsigned char *)value; *p; ++p) {
        char escaped[7];
        size_t n = 1;
        escaped[0] = *p;
        if (*p == '"' || *p == '\\') { escaped[0] = '\\'; escaped[1] = *p; n = 2; }
        else if (*p < 32) { snprintf(escaped, sizeof(escaped), "\\u%04x", *p); n = 6; }
        if (n > DATA - *used) return EMSGSIZE;
        memcpy(out + *used, escaped, n); *used += n;
    }
    if (*used >= DATA) return EMSGSIZE;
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
    const char *keys[] = {"model", "kernel", "rootfs", "app", "panel", "sd_mounted",
        "nand_total_bytes", "nand_free_bytes", "sd_total_bytes", "sd_free_bytes"};
    char model[128], rootfs[768], app[256], panel[128], numbers[4][32];
    struct utsname system;
    struct statvfs fs;
    bool sd = sd_mounted();
    if (read_text("/proc/device-tree/model", model, sizeof(model)) ||
        read_text("/proc/device-tree/panel/compatible", panel, sizeof(panel)) ||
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
    if (sd && !statvfs("/sd", &fs)) {
        sizes[2] = (uint64_t)fs.f_blocks * fs.f_frsize;
        sizes[3] = (uint64_t)fs.f_bavail * fs.f_frsize;
    }
    for (unsigned i = 0; i < 4; ++i) snprintf(numbers[i], sizeof(numbers[i]), "%llu", (unsigned long long)sizes[i]);
    const char *values[] = {model, uname(&system) ? "" : system.release, rootfs, app, panel,
        sd ? "1" : "0", numbers[0], numbers[1], numbers[2], numbers[3]};
    size_t used = 0;
    out[used++] = '{';
    for (unsigned i = 0; i < sizeof(keys) / sizeof(keys[0]); ++i) {
        if (used >= DATA) return EMSGSIZE;
        if (i) out[used++] = ',';
        int err = json_string(out, &used, keys[i]);
        if (err || used >= DATA) return EMSGSIZE;
        out[used++] = ':';
        if ((err = json_string(out, &used, values[i]))) return err;
    }
    if (used >= DATA) return EMSGSIZE;
    out[used++] = '}';
    *length = used;
    return 0;
}

static int reload_assets(void)
{
    char *const argv[] = {"epassctl", "prts", "reload_assets", NULL};
    return fixed_command(EPASSCTL_PATH, argv, NULL, 0);
}

static int directory(const char *path, uint64_t offset, uint32_t limit, uint8_t *out,
                     size_t *length, uint64_t *next)
{
    DIR *dir = opendir(path);
    if (!dir) return errno;
    uint64_t index = 0;
    int error = 0;
    *length = 0;
    *next = offset;
    for (;;) {
        errno = 0;
        struct dirent *entry = readdir(dir);
        if (!entry) { error = errno; break; }
        if (!strcmp(entry->d_name, ".") || !strcmp(entry->d_name, "..")) continue;
        if (index++ < offset) continue;
        size_t n = strlen(entry->d_name);
        if (n + 2 > limit - *length) {
            if (!*length) error = EMSGSIZE;
            break;
        }
        out[*length] = n;
        out[*length + 1] = n >> 8;
        memcpy(out + *length + 2, entry->d_name, n);
        *length += n + 2;
        *next = index;
    }
    closedir(dir);
    return error;
}

static size_t execute(const uint8_t *input, size_t length, uint8_t *out)
{
    memset(out, 0, FRAME);
    put32(out, MAGIC);
    out[4] = 1;
    if (length < HEADER) { put32(out + 12, EINVAL); return HEADER; }
    memcpy(out + 6, input + 6, 6);
    uint32_t path_length = get32(input + 28), count = get32(input + 24);
    uint64_t offset = get64(input + 16), next = offset;
    unsigned op = input[6] | (unsigned)input[7] << 8;
    int error = EINVAL;
    size_t result_length = 0;
    uint32_t result_count = 0;
    if (length > FRAME || get32(input) != MAGIC || input[4] != 1 || input[5] ||
        !get32(input + 8) || get32(input + 12) || !path_length || path_length > DATA ||
        path_length > length - HEADER || memchr(input + HEADER, 0, path_length) ||
        offset > INT64_MAX) goto done;
    char path[DATA + 1], target[DATA + 1];
    memcpy(path, input + HEADER, path_length);
    path[path_length] = 0;
    const uint8_t *data = input + HEADER + path_length;
    size_t data_length = length - HEADER - path_length;
    if (op == FS_WRITE || op == FS_RENAME) {
        if (count != data_length) goto done;
    } else if (data_length) goto done;
    if (op == FS_READ || op == FS_LIST) {
        if (!count || count > DATA) goto done;
    } else if (op != FS_WRITE && op != FS_RENAME && count) goto done;
    error = 0;
    int fd;
    struct stat status;
    switch (op) {
    case FS_DEVINFO:
    case FS_RELOAD_ASSETS:
        if (strcmp(path, "/") || offset) { error = EINVAL; break; }
        if (op == FS_DEVINFO) {
            error = device_info(out + HEADER, &result_length);
            if (!error) result_count = result_length;
            else result_length = 0;
        } else error = reload_assets();
        break;
    case FS_STAT:
        if (lstat(path, &status)) { error = errno; break; }
        put64(out + HEADER, status.st_size);
        put64(out + HEADER + 8, status.st_mtime);
        put32(out + HEADER + 16, status.st_mode);
        result_length = result_count = 20;
        break;
    case FS_READ:
        fd = open(path, O_RDONLY | O_CLOEXEC | O_NONBLOCK);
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
    case FS_TRUNCATE:
        if (op == FS_WRITE && count > INT64_MAX - offset) { error = EFBIG; break; }
        fd = open(path, O_WRONLY | O_CREAT | O_CLOEXEC | O_NONBLOCK, 0666);
        if (fd < 0) { error = errno; break; }
        if (fstat(fd, &status)) error = errno;
        else if (!S_ISREG(status.st_mode)) error = EINVAL;
        else if (op == FS_TRUNCATE) {
            if (ftruncate(fd, (off_t)offset)) error = errno;
        } else {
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
        if (close(fd) && !error) error = errno;
        break;
    case FS_LIST:
        error = directory(path, offset, count, out + HEADER, &result_length, &next);
        result_count = result_length;
        break;
    case FS_MKDIR:
        if (mkdir(path, 0777)) error = errno;
        break;
    case FS_REMOVE:
        if (remove(path)) error = errno;
        break;
    case FS_RENAME:
        if (!data_length || memchr(data, 0, data_length)) { error = EINVAL; break; }
        memcpy(target, data, data_length);
        target[data_length] = 0;
        if (rename(path, target)) error = errno;
        break;
    default:
        error = ENOSYS;
    }
done:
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

int main(int argc, char **argv)
{
    bool stdio_mode = argc == 2 && !strcmp(argv[1], "--stdio");
    if (argc != 1 && !stdio_mode) { fprintf(stderr, "用法：epnfiles [--stdio]\n"); return 2; }
    signal(SIGINT, stop); signal(SIGTERM, stop); signal(SIGPIPE, SIG_IGN);
    int singleton = -1;
    if (!stdio_mode) {
        singleton = open("/var/run/epnfiles.lock", O_CREAT | O_RDWR | O_CLOEXEC, 0600);
        if (singleton < 0 || flock(singleton, LOCK_EX | LOCK_NB)) { perror("epnfiles lock"); return 1; }
    }
    uint8_t input[FRAME + ENVELOPE], cached_input[FRAME + ENVELOPE];
    uint8_t output[FRAME + ENVELOPE], prefix[4];
    size_t cached_length = 0, output_length = 0;
    unsigned failures = 0;
    unsigned active_polls = 0;
    while (!stopped) {
        ssize_t n;
        if (stdio_mode) {
            if (exact_read(0, prefix, 4)) break;
            n = get32(prefix);
            if (n < ENVELOPE || n > (ssize_t)sizeof(input) || exact_read(0, input, n)) return 1;
        } else {
            int fd = open(BMC_SYSFS "file_request", O_RDONLY | O_CLOEXEC);
            n = fd < 0 ? -1 : read(fd, input, sizeof(input));
            int saved = errno;
            if (fd >= 0) close(fd);
            if (n < 0) {
                if (!(failures++ % 100)) { errno = saved; perror("epnfiles poll"); }
                struct timespec delay = {.tv_nsec = 100000000}; nanosleep(&delay, NULL); continue;
            }
            failures = 0;
            if (!n) {
                struct timespec delay = {.tv_nsec = active_polls ? 1000000 : 20000000};
                if (active_polls) --active_polls;
                nanosleep(&delay, NULL);
                continue;
            }
        }
        if (n < ENVELOPE) continue;
        active_polls = 16;
        /* A lost SPI ACK must resend the result without repeating a rename or delete. */
        if (cached_length < ENVELOPE || memcmp(input, cached_input, ENVELOPE)) {
            memcpy(output, input, ENVELOPE);
            output_length = ENVELOPE + execute(input + ENVELOPE, n - ENVELOPE, output + ENVELOPE);
            memcpy(cached_input, input, n);
            cached_length = n;
        } else if ((size_t)n != cached_length || memcmp(input, cached_input, n)) {
            fprintf(stderr, "epnfiles: 同一事务收到不同内容\n");
            return 1;
        }
        if (stdio_mode) {
            put32(prefix, output_length);
            if (exact_write(1, prefix, 4) || exact_write(1, output, output_length)) return 1;
        } else {
            int fd = open(BMC_SYSFS "file_response", O_WRONLY | O_CLOEXEC);
            ssize_t written = fd < 0 ? -1 : write(fd, output, output_length);
            if (written != (ssize_t)output_length) perror("epnfiles reply");
            if (fd >= 0) close(fd);
        }
    }
    if (singleton >= 0) close(singleton);
    return 0;
}
