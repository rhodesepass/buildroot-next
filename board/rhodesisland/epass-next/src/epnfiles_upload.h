/* epnfiles is single threaded. Keep each upload on the destination mount,
 * including when several bind mounts have the same st_dev. */
#pragma once

#include <sys/random.h>
#include <sys/inotify.h>
#include <poll.h>

#define UPLOAD_DIR ".epass-upload"
#define UPLOAD_PREFIX UPLOAD_DIR "-"
#ifndef UPLOAD_TIMEOUT
#define UPLOAD_TIMEOUT 120
#endif

struct upload {
    char *path;
    char part[sizeof("part-") + 16];
    int stage, file, parent, mount;
    char *target;
    int original, events;
    struct stat before;
    int64_t updated;
    bool cancelling;
};
/* One mount with stuck cancellations must not consume every upload slot.
 * Bound both the live work and the extra space for verified retries. */
enum { MAX_UPLOADS = 16 };
static struct upload uploads[2 * MAX_UPLOADS];
static bool staging_enabled;

static int64_t monotonic_ms(void)
{
    struct timespec now;
    clock_gettime(CLOCK_MONOTONIC, &now);
    return (int64_t)now.tv_sec * 1000 + now.tv_nsec / 1000000;
}

static bool hex_suffix(const char *name, const char *prefix, size_t minimum)
{
    size_t n = strlen(prefix);
    if (strncmp(name, prefix, n)) return false;
    size_t len = strlen(name + n);
    return len >= minimum && len <= 16 && strspn(name + n, "0123456789abcdef") == len;
}

static bool upload_path(const char *path)
{
    const char *slash = strrchr(path, '/');
    return staging_enabled && slash && hex_suffix(slash + 1, UPLOAD_PREFIX, 1);
}

static int mount_id(int fd)
{
    char path[64], line[128];
    snprintf(path, sizeof(path), "/proc/self/fdinfo/%d", fd);
    FILE *file = fopen(path, "re");
    if (!file) return -1;
    int id = -1;
    while (fgets(line, sizeof(line), file))
        if (sscanf(line, "mnt_id: %d", &id) == 1) break;
    fclose(file);
    return id;
}

static bool matches_fd(const struct stat *a, int fd)
{
    struct stat b;
    return !fstat(fd, &b) && a->st_dev == b.st_dev && a->st_ino == b.st_ino;
}

static bool same_directory(int a, int b)
{
    struct stat st;
    int id = mount_id(a);
    return id >= 0 && id == mount_id(b) && !fstat(a, &st) && matches_fd(&st, b);
}

static int open_stage(int root, bool create)
{
    if (create && mkdirat(root, UPLOAD_DIR, 0700) && errno != EEXIST) return -1;
    int fd = openat(root, UPLOAD_DIR, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
    if (fd < 0) return -1;
    int id = mount_id(root);
    if (id < 0 || mount_id(fd) != id) {
        close(fd);
        errno = EXDEV;
        return -1;
    }
    return fd;
}

static void recover_uploads(int root)
{
    int fd = open_stage(root, false);
    if (fd < 0) return;
    DIR *dir = fdopendir(fd);
    if (!dir) { close(fd); return; }
    struct dirent *entry;
    while ((entry = readdir(dir))) {
        const char *name = entry->d_name;
        struct stat st;
        if (!hex_suffix(name, "part-", 16) ||
            fstatat(fd, name, &st, AT_SYMLINK_NOFOLLOW) || !S_ISREG(st.st_mode)) continue;
        bool active = false;
        for (size_t i = 0; i < sizeof(uploads) / sizeof(*uploads); ++i)
            if (uploads[i].path && matches_fd(&st, uploads[i].file)) active = true;
        if (!active) unlinkat(fd, name, 0);
    }
    closedir(dir);
}

/* Refresh the list periodically for removable media. Look up the parent by
 * descriptor on creation, never by longest path prefix or device number. */
#ifdef EPASS_TEST_VOLUME
static int volume_root(int parent)
{
    char root_path[PATH_MAX], link[64], directory[PATH_MAX];
    if (!realpath(EPASS_TEST_VOLUME, root_path)) return -1;
    snprintf(link, sizeof(link), "/proc/self/fd/%d", parent);
    ssize_t len = readlink(link, directory, sizeof(directory) - 1);
    if (len < 0) return -1;
    directory[len] = 0;
    size_t n = strlen(root_path);
    if (strncmp(root_path, directory, n) || (directory[n] && directory[n] != '/')) {
        errno = EXDEV;
        return -1;
    }
    return open(root_path, O_RDONLY | O_DIRECTORY | O_CLOEXEC);
}

static void scan_volumes(void)
{
    int fd = open(EPASS_TEST_VOLUME, O_RDONLY | O_DIRECTORY | O_CLOEXEC);
    if (fd >= 0) { recover_uploads(fd); close(fd); }
}
#else
static void decode_mount_path(char *path)
{
    char *out = path;
    while (*path) {
        if (*path == '\\' && strspn(path + 1, "01234567") >= 3) {
            *out++ = (char)((path[1] - '0') * 64 + (path[2] - '0') * 8 + path[3] - '0');
            path += 4;
        } else *out++ = *path++;
    }
    *out = 0;
}

static int find_volume(int wanted)
{
    static int known[128];
    static size_t known_count;
    int current[128];
    size_t count = 0;
    FILE *mounts = fopen("/proc/self/mountinfo", "re");
    if (!mounts) return -1;
    char *line = NULL;
    size_t capacity = 0;
    int result = -1;
    while (getline(&line, &capacity, mounts) >= 0) {
        int id, pos = 0;
        if (sscanf(line, "%d %*s %*s %*s %n", &id, &pos) != 1 || !pos) continue;
        char *path = line + pos, *end = strchr(path, ' ');
        if (!end || strncmp(end + 1, "rw,", 3)) continue;
        if (wanted >= 0) {
            if (id != wanted) continue;
        } else {
            if (count == sizeof(current) / sizeof(*current)) continue;
            current[count++] = id;
            size_t i = 0;
            while (i < known_count && known[i] != id) ++i;
            if (i < known_count) continue;
        }
        *end = 0;
        decode_mount_path(path);
        int root = open(path, O_RDONLY | O_DIRECTORY | O_CLOEXEC | O_NOFOLLOW);
        if (root < 0) continue;
        if (mount_id(root) == id) {
            if (wanted >= 0) { result = root; break; }
            recover_uploads(root);
        }
        close(root);
    }
    if (wanted < 0 && !ferror(mounts)) {
        memcpy(known, current, count * sizeof(*known));
        known_count = count;
    }
    free(line);
    fclose(mounts);
    if (result < 0) errno = EXDEV;
    return result;
}

static int volume_root(int parent)
{
    int id = mount_id(parent);
    return id < 0 ? -1 : find_volume(id);
}

static void scan_volumes(void) { find_volume(-1); }
#endif

static bool is_stage_directory(int dir)
{
    if (!staging_enabled) return false;
    int root = volume_root(dir);
    if (root < 0) return false;
    int stage = same_directory(root, dir) ? open_stage(root, false) : -1;
    bool match = stage >= 0;
    if (match) close(stage);
    close(root);
    return match;
}

static struct upload *lookup_upload(const char *path)
{
    for (size_t i = 0; i < sizeof(uploads) / sizeof(*uploads); ++i) {
        struct upload *u = &uploads[i];
        if (u->path && !strcmp(u->path, path)) return u;
    }
    return NULL;
}

static int check_upload(struct upload *u)
{
    struct stat st;
    if (fstatat(u->stage, u->part, &st, AT_SYMLINK_NOFOLLOW))
        return errno == ENOENT ? ESTALE : errno;
    struct stat held;
    if (fstat(u->file, &held)) return errno;
    if (!S_ISREG(st.st_mode) || st.st_dev != held.st_dev || st.st_ino != held.st_ino) return ESTALE;
    return 0;
}

static void release_destination(struct upload *u)
{
    if (u->parent >= 0) close(u->parent);
    if (u->original >= 0) close(u->original);
    if (u->events >= 0) close(u->events);
    u->parent = u->original = u->events = -1;
}

static void release_upload(struct upload *u)
{
    close(u->file);
    close(u->stage);
    release_destination(u);
    free(u->target);
    free(u->path);
    u->path = NULL;
}

static int cancel_upload(struct upload *u)
{
    int error = check_upload(u);
    if (!error && unlinkat(u->stage, u->part, 0)) error = errno;
    if (error && error != ESTALE && error != ENOENT) {
        /* Only stage and file are needed for an identity-checked retry.
         * The retained descriptors keep this mount ID from being recycled. */
        release_destination(u);
        u->cancelling = true;
        u->updated = monotonic_ms();
        return error;
    }
    release_upload(u);
    return error;
}

static void expire_uploads(bool all)
{
    int64_t now = monotonic_ms();
    for (size_t i = 0; i < sizeof(uploads) / sizeof(*uploads); ++i) {
        struct upload *u = &uploads[i];
        if (u->path && (all || now - u->updated >= (u->cancelling ? 1 : UPLOAD_TIMEOUT) * 1000))
            cancel_upload(u);
    }
}

static int create_upload(const char *path, int dir, const char *name)
{
    struct stat existing;
    if (lookup_upload(path) || !fstatat(dir, name, &existing, AT_SYMLINK_NOFOLLOW)) return EEXIST;
    if (errno != ENOENT) return errno;
    int id = mount_id(dir);
    if (id < 0) return EIO;
    struct upload *u = NULL;
    size_t active = 0, local = 0;
    for (size_t i = 0; i < sizeof(uploads) / sizeof(*uploads); ++i) {
        if (!uploads[i].path) {
            if (!u) u = &uploads[i];
            continue;
        }
        if (!uploads[i].cancelling) ++active;
        if (uploads[i].mount == id) ++local;
    }
    if (!u || active >= MAX_UPLOADS) return ENOSPC;
    if (local >= MAX_UPLOADS) return EBUSY;
    int parent = fcntl(dir, F_DUPFD_CLOEXEC, 0);
    if (parent < 0) return errno;
    int root = volume_root(parent);
    int stage = root < 0 ? -1 : open_stage(root, true);
    int error = errno;
    if (root >= 0) close(root);
    if (stage < 0) { close(parent); return error; }
    char *key = strdup(path);
    if (!key) { close(parent); close(stage); return ENOMEM; }
    for (int i = 0; i < 8; ++i) {
        unsigned long long random;
        ssize_t n = getrandom(&random, sizeof(random), 0);
        if (n < 0 && errno == EINTR) { --i; continue; }
        if (n != sizeof(random)) { error = n < 0 ? errno : EIO; break; }
        snprintf(u->part, sizeof(u->part), "part-%016llx", random);
        int fd = openat(stage, u->part, O_RDWR | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0600);
        if (fd >= 0) {
            u->path = key;
            u->cancelling = false;
            u->target = NULL;
            u->original = u->events = -1;
            u->parent = parent;
            u->mount = id;
            u->stage = stage;
            u->file = fd;
            u->updated = monotonic_ms();
            return 0;
        }
        error = errno;
        if (error != EEXIST) break;
    }
    free(key);
    close(parent);
    close(stage);
    return error;
}

static int check_destination(struct upload *u, const char *target, int dir)
{
    const char *name = strrchr(target, '/');
    size_t prefix = (size_t)(strrchr(u->path, '/') - u->path) + 1;
    if (!name || !name[1] || (size_t)(name - target) + 1 != prefix ||
        memcmp(u->path, target, prefix) || lookup_upload(target)) return EINVAL;
    return same_directory(u->parent, dir) ? check_upload(u) : ESTALE;
}

static int commit_upload(struct upload *u, const char *target, int dir)
{
    int error = check_destination(u, target, dir);
    if (!error && renameat(u->stage, u->part, dir, strrchr(target, '/') + 1)) error = errno;
    if (!error) release_upload(u);
    return error;
}

/* Keep the original inode alive, even across a same-name replacement or
 * transport switch. A one-shot watch catches writes that restore both length
 * and timestamps, without re-reading a multi-GB file in one EFS request. */
static int watch_upload_file(int fd)
{
    char path[64];
    snprintf(path, sizeof(path), "/proc/self/fd/%d", fd);
    int events = inotify_init1(IN_NONBLOCK | IN_CLOEXEC);
    if (events < 0) return -1;
    if (inotify_add_watch(events, path, IN_ONESHOT | IN_MODIFY | IN_ATTRIB |
                           IN_CLOSE_WRITE | IN_DELETE_SELF) < 0) {
        int error = errno;
        close(events);
        errno = error;
        return -1;
    }
    return events;
}

static bool upload_unchanged(int events)
{
    struct pollfd fd = {.fd = events, .events = POLLIN};
    return poll(&fd, 1, 0) == 0;
}

static int bind_upload(struct upload *u, const char *target, int dir)
{
    int error = check_destination(u, target, dir);
    if (error) return error;
    if (upload_path(target)) return EINVAL;
    u->target = strdup(target);
    if (!u->target) return ENOMEM;
    const char *name = strrchr(target, '/') + 1;
    u->original = openat(dir, name, O_PATH | O_NOFOLLOW | O_CLOEXEC);
    if (u->original < 0) return errno == ENOENT ? 0 : errno;
    if (fstat(u->original, &u->before)) return errno;
    if (!S_ISREG(u->before.st_mode)) return EPERM;
    u->events = watch_upload_file(u->original);
    if (u->events < 0) return errno;
    return 0;
}

static bool matches_original(struct upload *u, int dir, const char *name, bool moved)
{
    const struct stat *a = &u->before;
    struct stat b;
    if (fstatat(dir, name, &b, AT_SYMLINK_NOFOLLOW)) return false;
    /* Moving the file can itself change ctime. */
    return a->st_dev == b.st_dev && a->st_ino == b.st_ino && a->st_mode == b.st_mode &&
           a->st_size == b.st_size && a->st_mtim.tv_sec == b.st_mtim.tv_sec &&
           a->st_mtim.tv_nsec == b.st_mtim.tv_nsec &&
           (moved || (a->st_ctim.tv_sec == b.st_ctim.tv_sec && a->st_ctim.tv_nsec == b.st_ctim.tv_nsec)) &&
           upload_unchanged(u->events);
}

static int commit_bound_upload(struct upload *u, int dir)
{
    int error = check_destination(u, u->target, dir);
    if (error) return error;
    const char *name = strrchr(u->target, '/') + 1;
    char saved[sizeof(u->part)];
    if (u->original >= 0) {
        if (!matches_original(u, dir, name, false)) return ESTALE;
        /* Linux cannot condition rename on an inode. Claim the actual entry
         * first, then verify it before publishing any new data. Recovery must
         * never unlink the previous file as an abandoned part-* on restart. */
        const char *suffix = strrchr(u->path, '-') + 1;
        snprintf(saved, sizeof(saved), "save-%s", suffix);
        if (renameat2(dir, name, u->stage, saved, RENAME_NOREPLACE))
            return errno == ENOENT ? ESTALE : errno;
        if (!matches_original(u, u->stage, saved, true)) error = ESTALE;
    }
    if (!error && renameat2(u->stage, u->part, dir, name, RENAME_NOREPLACE))
        error = errno == EEXIST ? ESTALE : errno;
    if (error) {
        /* A second writer may have won the name. Preserve both files. */
        if (u->original >= 0 && renameat2(u->stage, saved, dir, name, RENAME_NOREPLACE))
            return EUCLEAN;
        return error;
    }
    /* A writer may still hold its own descriptor on the old inode. Never
     * reap it if it changed while the new name was being published. */
    if (u->original >= 0 && (!matches_original(u, u->stage, saved, true) ||
                             unlinkat(u->stage, saved, 0))) error = EUCLEAN;
    release_upload(u);
    return error;
}
