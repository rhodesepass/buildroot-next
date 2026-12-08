#define _DEFAULT_SOURCE
#define _POSIX_C_SOURCE 200809L
#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <unistd.h>

#ifndef BMC_SYSFS
#define BMC_SYSFS "/sys/class/power_supply/epass-bmc/"
#endif
#ifndef BMC_MTD_TABLE
#define BMC_MTD_TABLE "/proc/mtd"
#endif
#ifndef BMC_MTD_PREFIX
#define BMC_MTD_PREFIX "/dev/mtd"
#endif

static int write_all(int descriptor, const void *buffer, size_t length)
{
    const char *position = buffer;
    while (length) {
        ssize_t written = write(descriptor, position, length);
        if (written < 0 && errno == EINTR) continue;
        if (written <= 0) return -1;
        position += written;
        length -= written;
    }
    return 0;
}

static int set_attribute(const char *name, const char *value)
{
    char path[256];
    snprintf(path, sizeof(path), "%s%s", BMC_SYSFS, name);
    int descriptor = open(path, O_WRONLY | O_CLOEXEC);
    if (descriptor < 0) { perror(path); return 1; }
    int result = write_all(descriptor, value, strlen(value));
    if (result) perror(name);
    close(descriptor);
    return result ? 1 : 0;
}

static int wifi_status(void)
{
    FILE *input = fopen(BMC_SYSFS "wifi_status", "r");
    if (!input) { perror("BMC wifi_status"); return 1; }
    char buffer[2048];
    size_t length = fread(buffer, 1, sizeof(buffer), input);
    int failed = ferror(input) || !length;
    fclose(input);
    if (failed) { fprintf(stderr, "无法读取 BMC Wi-Fi 状态\n"); return 1; }
    return write_all(STDOUT_FILENO, buffer, length) ? 1 : 0;
}

static int reboot_fel(void)
{
    sync();
    if (set_attribute("reboot_fel", "1")) return 1;
    pid_t child = fork();
    if (child < 0) { perror("fork"); set_attribute("reboot_fel", "0"); return 1; }
    if (!child) {
        setsid();
        int sink = open("/dev/null", O_RDWR);
        if (sink < 0) _exit(1);
        for (int descriptor = 0; descriptor < 3; ++descriptor) dup2(sink, descriptor);
        if (sink > 2) close(sink);
        sleep(1);
        execl("/sbin/reboot", "reboot", (char *)NULL);
        set_attribute("reboot_fel", "0");
        _exit(1);
    }
    puts("已请求正常重启至 FEL；需由主机确认 FEL USB 枚举。");
    return 0;
}

static int child_ok(pid_t child)
{
    int status;
    while (waitpid(child, &status, 0) < 0) {
        if (errno != EINTR) return 0;
    }
    return WIFEXITED(status) && WEXITSTATUS(status) == 0;
}

static int hash_partition(const char *name, const char *size_text)
{
    if (strcmp(name, "boot0") && strcmp(name, "uboot") && strcmp(name, "boot") && strcmp(name, "rootfs")) {
        fprintf(stderr, "不支持的只读校验分区\n"); return 1;
    }
    char *end;
    errno = 0;
    unsigned long long length = strtoull(size_text, &end, 10);
    if (errno || !*size_text || *end || !length || length > UINT32_MAX) return 1;
    FILE *partitions = fopen(BMC_MTD_TABLE, "r");
    if (!partitions) { perror("/proc/mtd"); return 1; }
    char line[256], label[64], device[64] = {0};
    unsigned index, capacity, erase;
    while (fgets(line, sizeof(line), partitions)) {
        if (sscanf(line, "mtd%u: %x %x \"%63[^\"]\"", &index, &capacity, &erase, label) == 4 && !strcmp(label, name)) {
            if (length <= capacity) snprintf(device, sizeof(device), "%s%u", BMC_MTD_PREFIX, index);
            break;
        }
    }
    fclose(partitions);
    if (!device[0]) { fprintf(stderr, "分区不存在或镜像超过分区大小\n"); return 1; }
    int source[2], digest[2];
    if (pipe(source)) { perror("pipe"); return 1; }
    if (pipe(digest)) { close(source[0]); close(source[1]); return 1; }
    pid_t reader = fork();
    if (!reader) {
        dup2(source[1], STDOUT_FILENO);
        close(source[0]); close(source[1]); close(digest[0]); close(digest[1]);
        execlp("nanddump", "nanddump", "-q", "--omitoob", "--bb=skipbad", "--length", size_text, device, (char *)NULL);
        _exit(127);
    }
    if (reader < 0) {
        close(source[0]); close(source[1]); close(digest[0]); close(digest[1]); return 1;
    }
    pid_t hasher = fork();
    if (!hasher) {
        dup2(digest[0], STDIN_FILENO);
        close(source[0]); close(source[1]); close(digest[0]); close(digest[1]);
        execlp("sha256sum", "sha256sum", "-", (char *)NULL);
        _exit(127);
    }
    close(source[1]); close(digest[0]);
    if (hasher < 0) {
        close(source[0]); close(digest[1]); kill(reader, SIGTERM); child_ok(reader); return 1;
    }
    signal(SIGPIPE, SIG_IGN);
    unsigned long long total = 0;
    char buffer[4096];
    int failed = 0;
    for (;;) {
        ssize_t count = read(source[0], buffer, sizeof(buffer));
        if (count < 0 && errno == EINTR) continue;
        if (count <= 0) { if (count < 0) failed = 1; break; }
        total += (unsigned long long)count;
        if (total > length || write_all(digest[1], buffer, count)) { failed = 1; break; }
    }
    close(source[0]); close(digest[1]);
    int reader_ok = child_ok(reader);
    int hasher_ok = child_ok(hasher);
    if (failed || total != length || !reader_ok || !hasher_ok) {
        fprintf(stderr, "NAND 读取失败或长度不符：%llu/%llu\n", total, length); return 1;
    }
    return 0;
}

int main(int argc, char **argv)
{
    if (argc == 2 && !strcmp(argv[1], "wifi-status")) return wifi_status();
    if (argc == 2 && !strcmp(argv[1], "fel")) return reboot_fel();
    if (argc == 3 && !strcmp(argv[1], "control")) return set_attribute("bmc_control", argv[2]);
    if (argc == 4 && !strcmp(argv[1], "hash")) return hash_partition(argv[2], argv[3]);
    fprintf(stderr, "用法：epnbmc wifi-status | control 'wifi-ap|wifi-stop|wifi-sta HEX HEX' | fel | hash PARTITION LENGTH\n");
    return 2;
}
