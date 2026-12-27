#define _DEFAULT_SOURCE
#define _POSIX_C_SOURCE 200809L
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/file.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>
#include <zlib.h>

#include "epass_pass_inbox.h"

#ifndef BMC_SYSFS
#define BMC_SYSFS "/sys/class/power_supply/epass-bmc/"
#endif
#ifndef BMC_MTD_TABLE
#define BMC_MTD_TABLE "/proc/mtd"
#endif
#ifndef BMC_MTD_PREFIX
#define BMC_MTD_PREFIX "/dev/mtd"
#endif
#ifndef EPASS_TIME_STATE
#define EPASS_TIME_STATE "/run/epass-time"
#endif
#ifndef EPASS_BLE_LOCK
#define EPASS_BLE_LOCK "/run/epble.lock"
#endif
#ifndef EPASS_PASS_DIR
#define EPASS_PASS_DIR "/root/.epass/streetpass"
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

static int publish_clock(int valid, int automatic, int offset)
{
    char tmp[] = EPASS_TIME_STATE ".XXXXXX";
    int fd = mkstemp(tmp);
    if (fd < 0) return -1;
    int n = dprintf(fd, "%d %d %d\n", valid, automatic, offset);
    int closed = close(fd);
    if (n >= 0 && !closed && !rename(tmp, EPASS_TIME_STATE)) return 0;
    unlink(tmp);
    return -1;
}

static int sync_clock(void)
{
    int lock = open(EPASS_TIME_STATE ".lock", O_CREAT | O_CLOEXEC | O_RDWR, 0600);
    if (lock < 0 || flock(lock, LOCK_EX | LOCK_NB)) return 1;
    uint32_t applied = 0;
    int current_valid = -1, current_auto = -1, current_offset = 480;
    for (;;) {
        FILE *input = fopen(BMC_SYSFS "time_status", "r");
        int valid, automatic, offset;
        uint32_t revision;
        int64_t epoch;
        int fields = 0;
        if (input) {
            fields = fscanf(input, "%d %d %d %" SCNu32 " %" SCNd64,
                            &valid, &automatic, &offset, &revision, &epoch);
            fclose(input);
        }
        int usable = 0, zone = current_offset;
        if (fields == 5 && (valid == 0 || valid == 1) && (automatic == 0 || automatic == 1) &&
            offset >= -720 && offset <= 840) {
            if (valid && revision && epoch >= INT64_C(1577836800) - 840 * 60 &&
                epoch < INT64_C(4102444800) + 720 * 60) {
                struct timespec value = {.tv_sec = epoch};
                if (revision == applied || !clock_settime(CLOCK_REALTIME, &value)) {
                    usable = 1;
                    zone = offset;
                    applied = revision;
                }
            }
        } else {
            automatic = -1;
        }
        if (!usable) applied = 0;
        if (current_valid != usable || current_auto != automatic || current_offset != zone) {
            if (publish_clock(usable, automatic, zone)) {
                /* Never leave a stale success visible if the replacement failed. */
                unlink(EPASS_TIME_STATE);
                current_valid = -1;
            } else {
                current_valid = usable;
                current_auto = automatic;
                current_offset = zone;
            }
        }
        sleep(1);
    }
}

static int child_ok(pid_t child);

static int reboot_fel(void)
{
    /* Keep a previous request's watchdog from cancelling a later request. */
    int lock = open("/run/epass-fel.lock", O_CREAT | O_CLOEXEC | O_WRONLY, 0600);
    if (lock < 0 || flock(lock, LOCK_EX | LOCK_NB)) {
        perror("FEL lock");
        return 1;
    }
    sync();
    if (set_attribute("reboot_fel", "1")) return 1;
    pid_t child = fork();
    if (child < 0) { perror("fork"); set_attribute("reboot_fel", "0"); return 1; }
    if (!child) {
        if (setsid() < 0) goto cancel;
        int sink = open("/dev/null", O_RDWR);
        if (sink < 0) goto cancel;
        for (int descriptor = 0; descriptor < 3; ++descriptor)
            if (dup2(sink, descriptor) < 0) goto cancel;
        if (sink > 2) close(sink);
        sleep(1);
        pid_t reboot = fork();
        if (!reboot) {
            execl("/sbin/reboot", "reboot", (char *)NULL);
            _exit(127);
        }
        /* A successful BusyBox exit only confirms that init was notified. */
        if (reboot > 0 && child_ok(reboot)) sleep(30);
cancel:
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
    if (strcmp(name, "opensbi") && strcmp(name, "boot") && strcmp(name, "rootfs")) {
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

static int ble_exchange_locked(const char *command, char *reply, size_t cap)
{
    int lock = open(EPASS_BLE_LOCK, O_CREAT | O_CLOEXEC | O_RDWR, 0600);
    if (lock < 0) { perror(EPASS_BLE_LOCK); return -1; }
    while (flock(lock, LOCK_EX) < 0) {
        if (errno != EINTR) { perror("flock"); close(lock); return -1; }
    }
    int rc = -1;
    if (!set_attribute("ble_request", command)) {
        FILE *input = fopen(BMC_SYSFS "ble_request", "r");
        if (!input) {
            perror("BMC ble_request");
        } else {
            size_t length = fread(reply, 1, cap - 1, input);
            int failed = ferror(input);
            fclose(input);
            if (!failed) {
                reply[length] = '\0';
                rc = (int)length;
            }
        }
    }
    flock(lock, LOCK_UN);
    close(lock);
    return rc;
}

static int ble_request(const char *command)
{
    char buffer[2048];
    int n = ble_exchange_locked(command, buffer, sizeof(buffer));
    if (n < 0) return 1;
    return (n == 0 || !write_all(STDOUT_FILENO, buffer, (size_t)n)) ? 0 : 1;
}

static size_t sanitize_utf8(const char *in, size_t max_bytes, char *out)
{
    size_t pos = 0, out_len = 0;
    size_t in_len = strlen(in);
    while (pos < in_len) {
        unsigned char c = (unsigned char)in[pos];
        size_t need = 0;
        if (c >= 0x20 && c < 0x7f) need = 1;
        else if (c >= 0xc2 && c <= 0xdf) need = 2;
        else if (c >= 0xe0 && c <= 0xef) need = 3;
        else if (c >= 0xf0 && c <= 0xf4) need = 4;
        else { ++pos; continue; }
        if (pos + need > in_len) break;
        int ok = 1;
        for (size_t k = 1; k < need; ++k) {
            unsigned char cc = (unsigned char)in[pos + k];
            if ((cc & 0xc0) != 0x80) { ok = 0; break; }
        }
        if (!ok) { ++pos; continue; }
        if (out_len + need > max_bytes) break;
        memcpy(out + out_len, in + pos, need);
        out_len += need;
        pos += need;
    }
    out[out_len] = '\0';
    return out_len;
}

static void ensure_pass_dir(void)
{
    (void)mkdir("/root/.epass", 0700);
    (void)mkdir(EPASS_PASS_DIR, 0700);
}

static int load_or_create_peer_id(uint8_t id[8])
{
    ensure_pass_dir();
    const char *path = EPASS_PASS_DIR "/peer_id";
    FILE *f = fopen(path, "r");
    char hex[32] = {0};
    if (f && fgets(hex, sizeof(hex), f)) {
        fclose(f);
        if (strlen(hex) >= 16) {
            uint64_t v = 0;
            int valid = 1;
            for (int i = 0; i < 16; ++i) {
                char c = hex[i];
                unsigned d;
                if (c >= '0' && c <= '9') d = (unsigned)(c - '0');
                else if (c >= 'a' && c <= 'f') d = (unsigned)(c - 'a' + 10);
                else if (c >= 'A' && c <= 'F') d = (unsigned)(c - 'A' + 10);
                else { valid = 0; break; }
                v = (v << 4) | d;
            }
            if (valid && v != 0) {
                for (int i = 7; i >= 0; --i) id[7 - i] = (uint8_t)((v >> (i * 8)) & 0xffu);
                return 0;
            }
        }
    } else if (f) {
        fclose(f);
    }

    int urnd = open("/dev/urandom", O_RDONLY | O_CLOEXEC);
    if (urnd < 0 || read(urnd, id, 8) != 8) {
        if (urnd >= 0) close(urnd);
        return -1;
    }
    close(urnd);
    if (!id[0] && !id[1] && !id[2] && !id[3]) id[0] = 0x52;
    f = fopen(path, "w");
    if (f) {
        for (int i = 0; i < 8; ++i) fprintf(f, "%02x", id[i]);
        fputc('\n', f);
        fclose(f);
    }
    return 0;
}

static void build_default_4color_badge(unsigned style, uint16_t pal[4], uint8_t px[256])
{
    /* Built-in Rhodes Island / Penguin / Rhine / Abyssal 4-color 32x32 pixel emblems */
    static const uint16_t palettes[4][4] = {
        {0x0842, 0x1b73, 0x36ff, 0xffff}, /* Rhodes cyan */
        {0x1082, 0xa145, 0xfd20, 0xffff}, /* Contingency orange */
        {0x0861, 0x2444, 0x77e8, 0xffff}, /* Rhine green */
        {0x0823, 0x3190, 0xf9b3, 0xffff}, /* Penguin magenta */
    };
    memcpy(pal, palettes[style & 3u], sizeof(palettes[0]));
    memset(px, 0, 256);
    for (int y = 0; y < 32; ++y) {
        for (int x = 0; x < 32; ++x) {
            int dx = (x < 16) ? (15 - x) : (x - 16);
            int dy = (y < 16) ? (15 - y) : (y - 16);
            unsigned c = 0;
            if (x == 1 || x == 30 || y == 1 || y == 30) c = 1;
            else if (dx + dy == 12 || dx + dy == 11) c = 2;
            else if (dx + dy < 11) {
                if (((style & 1u) && (dx <= 2 || dy <= 2)) ||
                    (!(style & 1u) && (dx + dy <= 5)))
                    c = 3;
                else
                    c = 1;
            }
            px[(y * 32 + x) >> 2] |= (uint8_t)((c & 3u) << ((3 - (x & 3)) * 2));
        }
    }
}

static int pass_set_card(const char *name_in, const char *bio_in, const char *style_str)
{
    char name[49], bio[154];
    size_t nlen = sanitize_utf8(name_in, 48, name);
    size_t blen = sanitize_utf8(bio_in ? bio_in : "", 153, bio);
    if (!nlen) { fprintf(stderr, "昵称不能为空\n"); return 1; }

    uint8_t peer_id[8];
    if (load_or_create_peer_id(peer_id) != 0) { perror("peer_id"); return 1; }

    unsigned style = style_str ? (unsigned)strtoul(style_str, NULL, 10) : 0;
    uint16_t pal[4];
    uint8_t px[256];
    build_default_4color_badge(style, pal, px);

    uint8_t raw_body[468];
    size_t raw_len = 0;
    raw_body[raw_len++] = 0x01; /* 32x32 4-color */
    raw_body[raw_len++] = (uint8_t)nlen;
    raw_body[raw_len++] = (uint8_t)blen;
    memcpy(raw_body + raw_len, name, nlen); raw_len += nlen;
    memcpy(raw_body + raw_len, bio, blen);  raw_len += blen;
    for (int i = 0; i < 4; ++i) {
        raw_body[raw_len++] = (uint8_t)(pal[i] & 0xffu);
        raw_body[raw_len++] = (uint8_t)(pal[i] >> 8);
    }
    memcpy(raw_body + raw_len, px, 256); raw_len += 256;

    uint8_t def_body[512];
    z_stream zs;
    memset(&zs, 0, sizeof(zs));
    uint8_t flags = 0;
    const uint8_t *body = raw_body;
    size_t body_len = raw_len;
    if (deflateInit2(&zs, Z_BEST_COMPRESSION, Z_DEFLATED, -15, 8, Z_DEFAULT_STRATEGY) == Z_OK) {
        zs.next_in = raw_body;
        zs.avail_in = (uInt)raw_len;
        zs.next_out = def_body;
        zs.avail_out = sizeof(def_body);
        if (deflate(&zs, Z_FINISH) == Z_STREAM_END && zs.total_out < raw_len) {
            flags = 0x02; /* BMC_PASS_FLAG_DEFLATE */
            body = def_body;
            body_len = zs.total_out;
        }
        deflateEnd(&zs);
    }

    uint8_t frame[480];
    frame[0] = 0x02;
    frame[1] = flags;
    memcpy(frame + 2, peer_id, 8);
    memcpy(frame + 10, body, body_len);
    size_t flen = 10 + body_len + 2;
    uint16_t crc = pass_crc16(frame, flen - 2);
    frame[flen - 2] = (uint8_t)(crc & 0xffu);
    frame[flen - 1] = (uint8_t)(crc >> 8);

    char cmd[200], reply[1024];
    for (size_t off = 0; off < flen; ) {
        size_t chunk = flen - off > 60 ? 60 : (flen - off);
        char hex[128];
        for (size_t i = 0; i < chunk; ++i)
            snprintf(hex + i * 2, 3, "%02x", frame[off + i]);
        snprintf(cmd, sizeof(cmd), "ble-pass-put %zu %s", off, hex);
        if (ble_exchange_locked(cmd, reply, sizeof(reply)) < 0) return 1;
        off += chunk;
    }
    snprintf(cmd, sizeof(cmd), "ble-pass-commit %zu", flen);
    int n = ble_exchange_locked(cmd, reply, sizeof(reply));
    if (n < 0) return 1;
    return write_all(STDOUT_FILENO, reply, (size_t)n) ? 1 : 0;
}

static int b64_dec_val(char c)
{
    if (c >= 'A' && c <= 'Z') return c - 'A';
    if (c >= 'a' && c <= 'z') return c - 'a' + 26;
    if (c >= '0' && c <= '9') return c - '0' + 52;
    if (c == '+') return 62;
    if (c == '/') return 63;
    return -1;
}

static size_t b64_decode_str(const char *s, size_t slen, uint8_t *out, size_t cap)
{
    if (!slen || (slen & 3u)) return 0;
    size_t o = 0;
    for (size_t i = 0; i < slen; i += 4u) {
        int a = b64_dec_val(s[i]), b = b64_dec_val(s[i + 1]);
        int c = s[i + 2] == '=' ? -2 : b64_dec_val(s[i + 2]);
        int d = s[i + 3] == '=' ? -2 : b64_dec_val(s[i + 3]);
        if (a < 0 || b < 0 || c == -1 || d == -1 ||
            (c == -2 && d != -2) || ((c == -2 || d == -2) && i + 4u != slen))
            return 0;
        uint32_t v = ((uint32_t)a << 18) | ((uint32_t)b << 12) |
                     ((uint32_t)(c > 0 ? c : 0) << 6) | (uint32_t)(d > 0 ? d : 0);
        if (o >= cap) return 0;
        out[o++] = (uint8_t)(v >> 16);
        if (c != -2) { if (o >= cap) return 0; out[o++] = (uint8_t)(v >> 8); }
        if (d != -2) { if (o >= cap) return 0; out[o++] = (uint8_t)v; }
    }
    return o;
}

static void json_escape(FILE *f, const char *s)
{
    fputc('"', f);
    for (const unsigned char *p = (const unsigned char *)s; *p; ++p) {
        if (*p == '"' || *p == '\\') { fputc('\\', f); fputc(*p, f); }
        else if (*p >= 0x20) fputc(*p, f);
    }
    fputc('"', f);
}

/* A reply can be lost after the rename but before the BMC sees the ACK.
 * Both the UI snapshot and CLI deltas use these numeric fields. */
static bool inbox_already_saved(FILE *out, const char *pid, uint32_t seq, uint32_t ts, unsigned count)
{
    char key[48], line[2048];
    snprintf(key, sizeof(key), "\"peer_id\":\"%s\"", pid);
    while (fgets(line, sizeof(line), out)) {
        if (!strstr(line, key)) continue;
        const char *s = strstr(line, "\"last_seq\":");
        const char *t = strstr(line, "\"ts\":");
        const char *n = strstr(line, "\"last_count\":");
        if (!n) n = strstr(line, "\"count\":");
        if (s && t && n && strtoul(strchr(s, ':') + 1, NULL, 10) == seq &&
            (!ts || strtoul(strchr(t, ':') + 1, NULL, 10) == ts) &&
            strtoul(strchr(n, ':') + 1, NULL, 10) >= count)
            return true;
    }
    return false;
}

static enum pass_result append_inbox(FILE *out, uint32_t seq, uint32_t ts,
                                     unsigned count, unsigned span_m, int rssi, unsigned awake,
                                     const uint8_t *frame, size_t flen)
{
    uint8_t body[468];
    enum pass_result result = pass_decode_body(frame, flen, body);
    if (result != PASS_OK) return result;
    uint8_t icon_kind = body[0], nlen = body[1], blen = body[2];

    char raw_name[49], raw_bio[241], name[49], bio[241];
    memcpy(raw_name, body + 3, nlen); raw_name[nlen] = '\0';
    memcpy(raw_bio, body + 3 + nlen, blen); raw_bio[blen] = '\0';
    sanitize_utf8(raw_name, 48, name);
    sanitize_utf8(raw_bio, 240, bio);
    if (!name[0]) return PASS_INVALID_BODY;

    char pid[17];
    for (int i = 0; i < 8; ++i) snprintf(pid + i * 2, 3, "%02x", frame[2 + i]);
    if (fseek(out, 0, SEEK_SET)) return PASS_RETRY;
    if (inbox_already_saved(out, pid, seq, ts, count)) return PASS_OK;
    if (ferror(out) || fseek(out, 0, SEEK_END)) return PASS_RETRY;
    const uint8_t *icon = body + 3 + nlen + blen;
    if (!ts) ts = (uint32_t)time(NULL);

    fprintf(out, "{\"peer_id\":\"%s\",\"name\":", pid);
    json_escape(out, name);
    fprintf(out, ",\"bio\":");
    json_escape(out, bio);
    fprintf(out, ",\"ts\":%u,\"count\":%u,\"span_m\":%u,\"rssi\":%d,\"awake\":%u,\"icon_kind\":%u",
            ts, count, span_m, rssi, awake, (unsigned)icon_kind);
    fprintf(out, ",\"delta\":true,\"last_seq\":%u,\"unread\":%u", seq, count);
    if (icon_kind == 1) {
        fprintf(out, ",\"palette\":[%u,%u,%u,%u],\"pixels\":\"",
                (unsigned)(icon[0] | (icon[1] << 8)),
                (unsigned)(icon[2] | (icon[3] << 8)),
                (unsigned)(icon[4] | (icon[5] << 8)),
                (unsigned)(icon[6] | (icon[7] << 8)));
        for (size_t i = 0; i < 256; ++i) fprintf(out, "%02x", icon[8 + i]);
        fputc('"', out);
    } else {
        fprintf(out, ",\"preset_id\":%u", (unsigned)(icon[0] | (icon[1] << 8)));
    }
    fprintf(out, "}\n");
    return ferror(out) ? PASS_RETRY : PASS_OK;
}

/* Stage a whole pop reply. No prefix is visible if any later item needs
 * retry, and no ACK can refer to a partially written delta. */
static int save_pass_batch(const char *p, int dir, uint32_t *ack)
{
    const char *tmp = EPASS_PASS_DIR "/inbox.jsonl.tmp";
    const char *path = EPASS_PASS_DIR "/inbox.jsonl";
    FILE *out = fopen(tmp, "w+");
    if (!out) return -1;
    FILE *in = fopen(path, "r");
    bool ok = in || errno == ENOENT;
    if (in) {
        char buf[4096];
        size_t n;
        while ((n = fread(buf, 1, sizeof(buf), in))) {
            if (fwrite(buf, 1, n, out) != n) { ok = false; break; }
        }
        if (ferror(in)) ok = false;
        if (fclose(in)) ok = false;
    }

    int saved = 0;
    uint32_t next = *ack;
    while (ok) {
        unsigned long seq, ts;
        unsigned count, span_m, awake;
        int rssi, offset = 0;
        // Match this item from its first byte. Searching forward for b64
        // could accidentally pair this sequence with the following frame.
        if (sscanf(p, "{\"seq\":%lu,\"ts\":%lu,\"count\":%u,\"span_m\":%u,\"rssi\":%d,\"awake\":%u,\"b64\":\"%n",
                   &seq, &ts, &count, &span_m, &rssi, &awake, &offset) != 6 ||
            !offset || seq <= next || seq > UINT32_MAX || ts > UINT32_MAX) {
            ok = false;
            break;
        }
        p += offset;
        const char *end = strchr(p, '"');
        if (!end || end[1] != '}') { ok = false; break; }
        uint8_t frame[480];
        size_t len = b64_decode_str(p, (size_t)(end - p), frame, sizeof(frame));
        enum pass_result result = append_inbox(out, seq, ts, count, span_m, rssi, awake, frame, len);
        if (result == PASS_OK) ++saved;
        else if (result != PASS_INVALID_BODY || !pass_quarantine(dir, seq, ts, frame, len)) {
            ok = false;
            break;
        }
        next = (uint32_t)seq;
        p = end + 2;
        if (!strncmp(p, "]}", 2)) break;
        if (*p++ != ',') { ok = false; break; }
    }
    if (!pass_publish(out, ok, "inbox.jsonl.tmp", "inbox.jsonl", dir)) return -1;
    *ack = next;
    return saved;
}

static int pass_sync(void)
{
    ensure_pass_dir();
    int dir = pass_lock_store(EPASS_PASS_DIR);
    if (dir < 0) return 1;
    uint32_t ack = 0;
    unsigned synced = 0;
    char cmd[64], reply[2048];
    int rc = 1;
    for (unsigned round = 0; round < 512; ++round) {
        snprintf(cmd, sizeof(cmd), "ble-pass-pop %u", ack);
        if (ble_exchange_locked(cmd, reply, sizeof(reply)) <= 0) break;
        const char *p = strstr(reply, "\"items\":[");
        if (!p) break;
        p += 9;
        if (!strncmp(p, "]}", 2)) { rc = 0; break; }
        int saved = save_pass_batch(p, dir, &ack);
        if (saved < 0) break;
        synced += (unsigned)saved;
    }
    close(dir);
    if (!rc) printf("{\"synced\":%u}\n", synced);
    return rc;
}

int main(int argc, char **argv)
{
    if (argc == 2 && !strcmp(argv[1], "wifi-status")) return wifi_status();
    if (argc == 2 && !strcmp(argv[1], "time-sync")) return sync_clock();
    if (argc == 2 && !strcmp(argv[1], "fel")) return reboot_fel();
    if (argc == 2 && !strcmp(argv[1], "pass-status")) return ble_request("ble-pass-status");
    if (argc == 2 && !strcmp(argv[1], "pass-sync")) return pass_sync();
    if (argc == 4 && !strcmp(argv[1], "pass-enable") && !strcmp(argv[2], "on") && !strcmp(argv[3], "--confirm"))
        return ble_request("ble-pass-enable on confirm");
    if (argc == 3 && (!strcmp(argv[1], "pass-mode") || !strcmp(argv[1], "pass-enable"))) {
        char cmd[64];
        snprintf(cmd, sizeof(cmd), "ble-%s %s", argv[1], argv[2]);
        return ble_request(cmd);
    }
    if ((argc == 4 || argc == 5) && !strcmp(argv[1], "pass-set"))
        return pass_set_card(argv[2], argv[3], argc == 5 ? argv[4] : "0");
    if (argc == 3 && !strcmp(argv[1], "control")) return set_attribute("bmc_control", argv[2]);
    if (argc == 3 && !strcmp(argv[1], "ble")) return ble_request(argv[2]);
    if (argc == 4 && !strcmp(argv[1], "hash")) return hash_partition(argv[2], argv[3]);
    fprintf(stderr, "用法：epnbmc wifi-status | time-sync | pass-status | pass-enable on [--confirm] | pass-enable off | pass-mode auto|awake | pass-set NAME BIO [STYLE] | pass-sync | control COMMAND | ble COMMAND | fel | hash PARTITION LENGTH\n");
    return 2;
}
