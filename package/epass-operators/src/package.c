#define _GNU_SOURCE
#define _FILE_OFFSET_BITS 64
#include "operators.h"
#include <ctype.h>
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <sys/file.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

#ifndef STATX_MNT_ID_UNIQUE
#define STATX_MNT_ID_UNIQUE 0x4000U
#endif

#define ACTIVE ".batch.json"
#define PREFIX ".epass-operators-"
#define MAX_FILES 8192
#define MANIFEST_LIMIT (2 * 1024 * 1024)
#ifndef LEASE_SECONDS
#define LEASE_SECONDS 20
#endif

static const char *field(json_t *o, const char *k)
{
    const char *s = json_string_value(json_object_get(o, k));
    return s ? s : "";
}

static bool hexid(const char *s, size_t len)
{
    return strlen(s) == len && strspn(s, "0123456789abcdef") == len;
}

static bool asset_uuid(const char *s)
{
    if (strlen(s) != 36) return false;
    for (unsigned i = 0; i < 36; i++) {
        if (i == 8 || i == 13 || i == 18 || i == 23) {
            if (s[i] != '-') return false;
        } else if (!isxdigit((unsigned char)s[i])) return false;
    }
    return true;
}

static long long now(void)
{
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return ts.tv_sec;
}

static int storage(const char *s, bool *sd)
{
    *sd = !strcmp(s, "sd");
    if (!*sd && strcmp(s, "nand")) return EINVAL;
    return *sd && !sd_mounted() ? ENODEV : 0;
}

static int json_at(int dir, const char *name, json_t **out)
{
    int fd = open_source(dir, name);
    if (fd < 0) return errno;
    struct stat st;
    int err = fstat(fd, &st) ? errno : !S_ISREG(st.st_mode) || st.st_size > MANIFEST_LIMIT ? EFBIG : 0;
    if (!err && !(*out = json_loadfd(fd, JSON_REJECT_DUPLICATES, NULL))) err = EBADMSG;
    close(fd);
    return err;
}

static int erase_at(int base, const char *name)
{
    int dir = openat(base, name, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
    if (dir < 0) {
        if (errno == ENOENT) return 0;
        if (errno != ENOTDIR && errno != ELOOP) return errno;
        return unlinkat(base, name, 0) ? errno : 0;
    }
    DIR *d = fdopendir(dir);
    if (!d) { int err = errno; close(dir); return err; }
    int err = 0;
    for (;;) {
        errno = 0;
        struct dirent *e = readdir(d);
        if (!e) { err = errno; break; }
        if (!strcmp(e->d_name, ".") || !strcmp(e->d_name, "..")) continue;
        err = erase_at(dir, e->d_name);
        if (err) break;
    }
    closedir(d);
    if (!err && unlinkat(base, name, AT_REMOVEDIR)) err = errno;
    return err;
}

static int validate_payload(int stage, int data, const char *uuid);

/* The backup is always inside its own staging directory and on the same mount. */
static int clean_stage(int root, const char *stage)
{
    int dir = openat(root, stage, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
    if (dir < 0) return errno == ENOENT ? 0 : errno;
    int err = 0;
    struct stat st;
    if (!fstatat(dir, ".original", &st, AT_SYMLINK_NOFOLLOW)) {
        json_t *target = NULL;
        err = json_at(dir, ".target", &target);
        const char *name = field(target, "name");
        if (!err && (!S_ISDIR(st.st_mode) || !component(name) || *name == '.')) err = EBADMSG;
        if (!err && fstatat(root, name, &st, AT_SYMLINK_NOFOLLOW)) {
            if (errno != ENOENT || renameat(dir, ".original", root, name)) err = errno;
        } else if (!err) {
            /* An interrupted rename or another writer may leave a different
             * directory here. Only a complete replacement retires the backup. */
            int data = openat(root, name, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
            if (data < 0) err = errno;
            else {
                err = validate_payload(dir, data, field(target, "uuid"));
                close(data);
            }
        }
        if (!err && fsync(root) && errno != EINVAL) err = errno;
        json_decref(target);
    } else if (errno != ENOENT) err = errno;
    close(dir);
    return err ? err : erase_at(root, stage);
}

int recover_stages(bool sd)
{
    DIR *d = opendir(asset_root(sd));
    if (!d) return errno == ENOENT ? 0 : errno;
    int err = 0;
    struct dirent *e;
    while (!err && (e = readdir(d))) {
        if (!strncmp(e->d_name, PREFIX, sizeof(PREFIX)-1) && hexid(e->d_name+sizeof(PREFIX)-1, 32))
            err = clean_stage(dirfd(d), e->d_name);
        else if (!strncmp(e->d_name,".epass-operator-delete-",23) && strlen(e->d_name+23)==6) {
            int temp=openat(dirfd(d),e->d_name,O_DIRECTORY|O_NOFOLLOW|O_RDONLY|O_CLOEXEC);
            if (temp<0) continue;
            struct stat st;
            bool owned=!fstatat(temp,".target",&st,AT_SYMLINK_NOFOLLOW) && S_ISREG(st.st_mode);
            bool deleted=!fstatat(temp,".deleted",&st,AT_SYMLINK_NOFOLLOW);
            close(temp);
            if (owned) err=deleted ? erase_at(dirfd(d),e->d_name) : clean_stage(dirfd(d),e->d_name);
        }
    }
    closedir(d);
    return err;
}

static void stage_name(json_t *batch, char name[64])
{
    snprintf(name, 64, PREFIX "%.32s", field(batch, "batch"));
}

/* A single batch may include several prepare/commit pairs. Neither st_dev
 * nor the mountinfo number is a lifetime identity when a card is reinserted. */
static json_int_t mount_identity(int fd)
{
    struct statx sx;
    if (statx(fd, "", AT_EMPTY_PATH, STATX_MNT_ID_UNIQUE, &sx) ||
        !(sx.stx_mask & STATX_MNT_ID_UNIQUE)) return 0;
    return (json_int_t)sx.stx_mnt_id;
}

static int bind_sd(json_t *batch)
{
    /* begin has no storage parameter. An absent or unidentified SD must not
     * block NAND operations, but cannot become a target later in this batch. */
    if (!sd_mounted()) return 0;
    int fd = open(asset_root(true), O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
    if (fd < 0) return 0;
    struct stat st;
    json_int_t mount = mount_identity(fd);
    int err = 0;
    if (mount && !fstat(fd, &st) && sd_mounted()) {
        json_t *pin = json_pack("{s:I,s:I,s:I}", "mount", mount, "device", (json_int_t)st.st_dev,
                                "inode", (json_int_t)st.st_ino);
        if (!pin || json_object_set_new(batch, "sdRoot", pin)) err = ENOMEM;
    }
    close(fd);
    return err;
}

static bool same_sd(json_t *batch, int root, const struct stat *st)
{
    json_t *pin = json_object_get(batch, "sdRoot");
    json_int_t mount = json_integer_value(json_object_get(pin, "mount"));
    return mount > 0 && mount == mount_identity(root) &&
           (json_int_t)st->st_dev == json_integer_value(json_object_get(pin, "device")) &&
           (json_int_t)st->st_ino == json_integer_value(json_object_get(pin, "inode"));
}

static int current_root(json_t *batch, json_t **item, int *root, bool *sd)
{
    *item = json_object_get(batch, "current");
    if (!json_is_object(*item)) return ENOENT;
    int err = storage(field(*item, "storage"), sd);
    if (err) return err;
    *root = open(asset_root(*sd), O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
    if (*root < 0) return errno;
    struct stat st;
    if (fstat(*root, &st)) err = errno;
    else if ((*sd && !same_sd(batch, *root, &st)) ||
             (json_int_t)st.st_dev != json_integer_value(json_object_get(*item, "device")) ||
             (json_int_t)st.st_ino != json_integer_value(json_object_get(*item, "inode"))) err = ESTALE;
    if (err) close(*root);
    return err;
}

static int drop_current(json_t *batch)
{
    if (!json_object_get(batch, "current")) return 0;
    json_t *item;
    int root;
    bool sd;
    int err = current_root(batch, &item, &root, &sd);
    if (!err) {
        char name[64];
        stage_name(batch, name);
        err = clean_stage(root, name);
        close(root);
    }
    if (err == ENODEV || err == ESTALE) err = 0;
    if (!err) json_object_del(batch, "current");
    return err;
}

static int persist(json_t *batch)
{
    json_object_set_new(batch, "until", json_integer(now() + LEASE_SECONDS));
    return write_json(ACTIVE, batch);
}

static int publish_changes(json_t *batch)
{
    json_t *changes = json_object_get(batch, "changes");
    if (!json_array_size(changes)) return 0;
    json_t *index = read_index();
    if (!index) return errno;
    json_t *items = json_object_get(index, "items");
    size_t i;
    json_t *change;
    int err = 0;
    json_array_foreach(changes, i, change) {
        const char *store = field(change, "storage"), *name = field(change, "dirName");
        for (size_t j = json_array_size(items); j--;) {
            json_t *entry = json_array_get(items, j);
            if (!strcmp(field(entry, "storage"), store) && !strcmp(field(entry, "dirName"), name))
                json_array_remove(items, j);
        }
        bool sd;
        err = storage(store, &sd);
        if (err == ENODEV) { err = 0; continue; }
        if (err) break;
        int root = open(asset_root(sd), O_RDONLY | O_DIRECTORY | O_CLOEXEC);
        if (root < 0) { err = errno; break; }
        int dir = openat(root, name, O_DIRECTORY | O_NOFOLLOW | O_RDONLY | O_CLOEXEC);
        int why = errno;
        close(root);
        if (dir < 0) {
            if (why == ENOENT) continue;
            err = why; break;
        }
        json_t *record = entry_record(dir, name, sd);
        why = errno;
        close(dir);
        if (!record) { err = why; break; }
        if (json_array_append_new(items, record)) { err = ENOMEM; break; }
    }
    if (!err) err = publish_index(index);
    json_decref(index);
    return err;
}

static int finish_batch(json_t *batch)
{
    int err = drop_current(batch);
    if (!err) err = publish_changes(batch);
    if (!err && unlink(ACTIVE) && errno != ENOENT) err = errno;
    return err;
}

static int mark_changed(json_t *batch, const char *store, const char *name)
{
    json_t *changes = json_object_get(batch, "changes"), *entry;
    size_t i;
    json_array_foreach(changes, i, entry)
        if (!strcmp(field(entry, "storage"), store) && !strcmp(field(entry, "dirName"), name)) return 0;
    return json_array_append_new(changes, json_pack("{s:s,s:s}", "storage", store, "dirName", name)) ? ENOMEM : 0;
}

static int find_target(json_t *batch, bool sd, const char *uuid, char name[NAME_MAX+1], bool *exists)
{
    json_t *index = read_index();
    if (!index) return errno;
    const char *store = sd ? "sd" : "nand";
    size_t i;
    json_t *entry;
    int err = 0;
    strcpy(name, uuid);
    *exists = false;
    json_array_foreach(json_object_get(index, "items"), i, entry) {
        if (strcmp(field(entry, "storage"), store) || strcmp(field(entry, "uuid"), uuid)) continue;
        const char *dirname = field(entry, "dirName");
        if (*exists || !component(dirname) || dirname[0]=='.') { err = EEXIST; break; }
        strcpy(name, dirname); *exists = true;
    }
    json_array_foreach(json_object_get(batch, "changes"), i, entry)
        if (!strcmp(field(entry, "storage"), store) && !strcmp(field(entry, "dirName"), name)) err = EALREADY;
    json_decref(index);
    return err;
}

static int prepare(json_t *batch, json_t *req, json_t **reply)
{
    const char *store = field(req, "storage"), *uuid = field(req, "uuid");
    if (!asset_uuid(uuid)) return EINVAL;
    bool sd, exists = false;
    int err = storage(store, &sd);
    if (err) return err;
    char target[NAME_MAX+1], stage[64], path[PATH_MAX], manifest[PATH_MAX];
    int root = open(asset_root(sd), O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
    if (root < 0) return errno;
    struct stat st, dest;
    if (fstat(root,&st)) { err=errno; goto done; }
    if (sd && !same_sd(batch, root, &st)) { err=ESTALE; goto done; }
    if ((err = find_target(batch, sd, uuid, target, &exists)) || (err = drop_current(batch))) goto done;
    if (!fstatat(root,target,&dest,AT_SYMLINK_NOFOLLOW)) {
        if (!exists || !S_ISDIR(dest.st_mode)) { err=EEXIST; goto done; }
    } else if (errno != ENOENT || exists) { err=errno; goto done; }
    stage_name(batch,stage);
    if (mkdirat(root,stage,0700)) { err=errno; goto done; }
    int dir = openat(root,stage,O_RDONLY|O_DIRECTORY|O_NOFOLLOW|O_CLOEXEC);
    if (dir<0) { err=errno; goto cleanup; }
    if (mkdirat(dir,"data",0700)) err=errno;
    close(dir);
    if (err) goto cleanup;
    json_t *current = json_pack("{s:s,s:s,s:s,s:b,s:I,s:I}", "storage",store,"uuid",uuid,
        "dirName",target,"exists",(int)exists,"device",(json_int_t)st.st_dev,"inode",(json_int_t)st.st_ino);
    if (!current) { err=ENOMEM; goto cleanup; }
    json_object_set_new(batch,"current",current);
    if ((err=persist(batch))) goto cleanup;
    const char *prefix = sd ? "/sd/assets" : "/assets";
    snprintf(path,sizeof(path),"%s/%s/data",prefix,stage);
    snprintf(manifest,sizeof(manifest),"%s/%s/manifest.json",prefix,stage);
    *reply=json_pack("{s:s,s:s}","stage",path,"manifest",manifest);
    if (!*reply) err=ENOMEM;
    goto done;
cleanup:
    erase_at(root,stage);
done:
    close(root);
    return err;
}

static int walk(int dir, const char *prefix, json_t *files, json_t *seen, unsigned depth)
{
    if (depth > 32) return ELOOP;
    int copy = dup(dir);
    if (copy < 0) return errno;
    DIR *stream = fdopendir(copy);
    if (!stream) { int err=errno; close(copy); return err; }
    int err = 0;
    struct dirent *e;
    while (!err) {
        errno=0;
        if (!(e=readdir(stream))) { err=errno; break; }
        if (!strcmp(e->d_name,".") || !strcmp(e->d_name,"..")) continue;
        if (!component(e->d_name)) { err=EINVAL; break; }
        char path[PATH_MAX];
        if (snprintf(path,sizeof(path),"%s%s%s",prefix,*prefix?"/":"",e->d_name)>=(int)sizeof(path)) { err=ENAMETOOLONG; break; }
        int fd=openat(dir,e->d_name,O_RDONLY|O_NOFOLLOW|O_NONBLOCK|O_CLOEXEC);
        if (fd<0) { err=errno; break; }
        struct stat st;
        if (fstat(fd,&st)) err=errno;
        else if (S_ISDIR(st.st_mode)) err=walk(fd,path,files,seen,depth+1);
        else if (!S_ISREG(st.st_mode)) err=EINVAL;
        else {
            json_t *row=seen ? json_object_get(seen,path) : NULL;
            if (seen && (!row || json_integer_value(json_object_get(row,"size"))!=st.st_size)) err=EBADMSG;
            if (!err && !seen && json_array_size(files)>=MAX_FILES) err=EFBIG;
            char hex[65];
            if (!err) err=hash_stream(fd,hex,SIZE_MAX);
            if (!err && seen && strcmp(hex,field(row,"sha256"))) err=EBADMSG;
            if (!err && seen) json_object_del(seen,path);
            if (!err && !seen && json_array_append_new(files,json_pack("{s:s,s:I,s:s}",
                "path",path,"size",(json_int_t)st.st_size,"sha256",hex))) err=ENOMEM;
        }
        close(fd);
    }
    closedir(stream);
    return err;
}

static int validate_manifest(int dir, json_t *manifest)
{
    json_t *files=json_object_get(manifest,"files"), *seen=json_object();
    if (!seen) return ENOMEM;
    int err=0;
    if (!json_is_array(files) || !json_array_size(files) || json_array_size(files)>MAX_FILES) err=EINVAL;
    size_t i;
    json_t *row;
    json_array_foreach(files,i,row) {
        const char *p=field(row,"path");
        if (err || !*p || json_object_get(seen,p) || !hexid(field(row,"sha256"),64) ||
            !json_is_integer(json_object_get(row,"size")) || json_integer_value(json_object_get(row,"size"))<0) { err=EINVAL; break; }
        if (json_object_set(seen,p,row)) { err=ENOMEM; break; }
    }
    if (!err && !json_object_get(seen,"epconfig.json")) err=EBADMSG;
    if (!err) err=walk(dir,"",NULL,seen,0);
    if (!err && json_object_size(seen)) err=EBADMSG;
    json_decref(seen);
    return err;
}

static int validate_payload(int stage, int data, const char *uuid)
{
    if (!asset_uuid(uuid)) return EBADMSG;
    json_t *manifest=NULL, *cfg=NULL;
    int err=json_at(stage,"manifest.json",&manifest);
    if (!err) err=validate_manifest(data,manifest);
    if (!err && !(cfg=config(data))) err=errno;
    if (!err && strcmp(field(cfg,"uuid"),uuid)) err=EBADMSG;
    if (!err) {
        int loop=open_source(data,field(json_object_get(cfg,"loop"),"file"));
        if (loop<0) err=errno;
        else {
            struct stat st;
            if (fstat(loop,&st)) err=errno;
            else if (!S_ISREG(st.st_mode) || !st.st_size) err=EBADMSG;
            close(loop);
        }
    }
    json_decref(cfg); json_decref(manifest);
    return err;
}

static int commit(json_t *batch)
{
    json_t *item;
    bool sd;
    int root;
    int err=current_root(batch,&item,&root,&sd);
    if (err) return err;
    char stage[64], target_file[PATH_MAX];
    stage_name(batch,stage);
    const char *name=field(item,"dirName"), *uuid=field(item,"uuid");
    int dir=openat(root,stage,O_RDONLY|O_DIRECTORY|O_NOFOLLOW|O_CLOEXEC);
    if (dir<0) { err=errno; close(root); return err; }
    int data=openat(dir,"data",O_RDONLY|O_DIRECTORY|O_NOFOLLOW|O_CLOEXEC);
    err=data<0 ? errno : validate_payload(dir,data,uuid);
    if (!err) {
        /* Keep the metadata on the pinned directory even across lazy unmount. */
        snprintf(target_file,sizeof(target_file),"/proc/self/fd/%d/.target",dir);
        json_t *target=json_pack("{s:s,s:s}","name",name,"uuid",uuid);
        err=target ? write_json(target_file,target) : ENOMEM;
        json_decref(target);
    }
    if (!err) err=mark_changed(batch,field(item,"storage"),name);
    if (!err) err=persist(batch);
    bool moved=false, exists=json_is_true(json_object_get(item,"exists"));
    if (!err && exists) {
        if (renameat(root,name,dir,".original")) err=errno;
        else moved=true;
    }
    if (!err && !exists) {
        struct stat st;
        if (!fstatat(root,name,&st,AT_SYMLINK_NOFOLLOW)) err=EEXIST;
        else if (errno!=ENOENT) err=errno;
    }
    if (!err && renameat(dir,"data",root,name)) err=errno;
    if (err && moved && renameat(dir,".original",root,name)) err=errno;
    if (!err) {
        if (fsync(root) && errno!=EINVAL) err=errno;
        if (!err) err=drop_current(batch);
        if (!err) err=persist(batch);
    }
    if (data>=0) close(data);
    close(dir); close(root);
    return err;
}

static int export_pack(json_t *req, json_t **reply)
{
    bool sd;
    int err=storage(field(req,"storage"),&sd);
    const char *name=field(req,"dirName");
    if (err || !component(name) || name[0]=='.') return err ? err : EINVAL;
    int root=open(asset_root(sd),O_RDONLY|O_DIRECTORY|O_CLOEXEC);
    if (root<0) return errno;
    int dir=openat(root,name,O_RDONLY|O_DIRECTORY|O_NOFOLLOW|O_CLOEXEC);
    err=dir<0 ? errno : 0;
    close(root);
    if (err) return err;
    json_t *cfg=config(dir);
    if (!cfg) { err=errno; close(dir); return err; }
    json_decref(cfg);
    json_t *manifest=json_pack("{s:[]}","files");
    if (!manifest) { close(dir); return ENOMEM; }
    err=walk(dir,"",json_object_get(manifest,"files"),NULL,0);
    close(dir);
    if (!err) err=write_json(".export.tmp",manifest);
    json_decref(manifest);
    char hex[65], dest[96], path[PATH_MAX];
    if (!err) {
        int fd=open(".export.tmp",O_RDONLY|O_CLOEXEC);
        if (fd<0) err=errno;
        else { err=hash_stream(fd,hex,MANIFEST_LIMIT); close(fd); }
    }
    if (!err) {
        snprintf(dest,sizeof(dest),"pack-%s.json",hex);
        if (rename(".export.tmp",dest)) err=errno;
        else {
            snprintf(path,sizeof(path),"%s/%s",OPERATOR_CACHE,dest);
            *reply=json_pack("{s:s}","manifest",path);
            if (!*reply) err=ENOMEM;
        }
    }
    unlink(".export.tmp");
    return err;
}

static int remove_pack(json_t *req)
{
    const char *store=field(req,"storage"), *name=field(req,"dirName");
    const char *uuid=field(req,"uuid");
    bool sd;
    int err=storage(store,&sd);
    if (err || !component(name) || name[0]=='.') return err ? err : EINVAL;
    json_t *idx=read_index();
    if (!idx) return errno;
    json_t *items=json_object_get(idx,"items"), *entry;
    size_t i;
    bool found=false;
    json_array_foreach(items,i,entry) {
        if (!strcmp(field(entry,"storage"),store) && !strcmp(field(entry,"dirName"),name)) {
            if (*uuid && strcasecmp(field(entry,"uuid"),uuid)) {
                json_decref(idx);
                return ESTALE;
            }
            json_array_remove(items,i);
            found=true; break;
        }
    }
    if (!found) { json_decref(idx); return ENOENT; }
    int root=open(asset_root(sd),O_RDONLY|O_DIRECTORY|O_CLOEXEC);
    if (root<0) { err=errno; json_decref(idx); return err; }
    char path[PATH_MAX];
    snprintf(path,sizeof(path),"%s/.epass-operator-delete-XXXXXX",asset_root(sd));
    if (!mkdtemp(path)) { err=errno; close(root); json_decref(idx); return err; }
    const char *trash=strrchr(path,'/')+1;
    int temp=openat(root,trash,O_DIRECTORY|O_RDONLY|O_NOFOLLOW|O_CLOEXEC);
    if (temp<0) err=errno;
    else {
        int owner=openat(temp,".target",O_CREAT|O_EXCL|O_WRONLY|O_CLOEXEC,0600);
        if (owner<0) err=errno;
        else {
            json_t *target=json_pack("{s:s}","name",name);
            if (!target || json_dumpfd(target,owner,JSON_COMPACT) || fsync(owner)) err=EIO;
            json_decref(target); close(owner);
        }
        if (!err && renameat(root,name,temp,".original")) err=errno;
    }
    if (!err) {
        err=publish_index(idx);
        if (err) {
            if (renameat(temp,".original",root,name)) err=errno;
        } else {
            int marker=openat(temp,".deleted",O_CREAT|O_WRONLY|O_CLOEXEC,0600);
            if (marker>=0) close(marker);
            int cleanup=erase_at(temp,".original");
            if (cleanup) fprintf(stderr,"operator delete cleanup: %s\n",strerror(cleanup));
        }
    }
    if (temp>=0) {
        struct stat st;
        if (fstatat(temp,".original",&st,AT_SYMLINK_NOFOLLOW) && errno==ENOENT) {
            unlinkat(temp,".target",0); unlinkat(temp,".deleted",0);
        }
        close(temp);
    }
    unlinkat(root,trash,AT_REMOVEDIR);
    close(root); json_decref(idx);
    return err;
}

static int active_batch(json_t **batch)
{
    *batch=NULL;
    if (access(ACTIVE,F_OK)) return errno==ENOENT ? 0 : errno;
    *batch=json_load_file(ACTIVE,JSON_REJECT_DUPLICATES,NULL);
    if (!*batch) return EBADMSG;
    json_int_t until=json_integer_value(json_object_get(*batch,"until"));
    json_t *lease=json_load_file(".lease",0,NULL);
    if (lease && !strcmp(field(lease,"batch"),field(*batch,"batch"))) {
        json_int_t new_until=json_integer_value(json_object_get(lease,"until"));
        if (new_until>until) until=new_until;
    }
    json_decref(lease);
    if (now() >= until) {
        int err=finish_batch(*batch);
        json_decref(*batch); *batch=NULL;
        return err;
    }
    return 0;
}

int package_rescan(const char *scope, bool hotplug)
{
    json_t *batch=NULL;
    int err=active_batch(&batch);
    if (!err && batch && hotplug) {
        json_t *current=json_object_get(batch,"current"), *changes=json_object_get(batch,"changes");
        /* sdchange invalidates the original SD target even between items.
         * A repeated begin for the same batch must not silently rebind it. */
        json_object_del(batch, "sdRoot");
        if (!strcmp(field(current,"storage"),"sd")) json_object_del(batch,"current");
        for (size_t i=json_array_size(changes);i--;) {
            if (!strcmp(field(json_array_get(changes,i),"storage"),"sd")) json_array_remove(changes,i);
        }
        err=persist(batch);
    } else if (!err && batch) err=EBUSY;
    json_decref(batch);
    if (!err && hotplug && sd_mounted()) err=recover_stages(true);
    return err ? err : rescan_index(scope);
}

static int execute(json_t *req,json_t **reply)
{
    const char *action=field(req,"action"), *id=field(req,"batch");
    if (!strcmp(action,"keep")) {
        if (!hexid(id,32)) return EINVAL;
        /* A commit on slow SD can hold the writer lock longer than an SPI control request. */
        json_t *batch=json_load_file(ACTIVE,0,NULL);
        int err=!batch || strcmp(field(batch,"batch"),id) ? ESTALE : 0;
        json_decref(batch);
        if (!err) {
            json_t *lease=json_pack("{s:s,s:I}","batch",id,"until",(json_int_t)(now()+LEASE_SECONDS));
            err=lease ? write_json(".lease",lease) : ENOMEM;
            json_decref(lease);
        }
        return err;
    }
    int lock=take_lock();
    if (lock<0) return errno;
    json_t *batch=NULL;
    int err=active_batch(&batch);
    if (err) goto done;
    if (!strcmp(action,"rescan")) err=package_rescan(field(req,"storage"),false);
    else if (!strcmp(action,"export")) err=export_pack(req,reply);
    else if (!strcmp(action,"delete")) err=batch ? EBUSY : remove_pack(req);
    else if (!hexid(id,32)) err=EINVAL;
    else if (batch && strcmp(field(batch,"batch"),id)) err=EBUSY;
    else if (!strcmp(action,"begin")) {
        if (!batch) {
            batch=json_pack("{s:s,s:[]}","batch",id,"changes");
            err=batch ? bind_sd(batch) : ENOMEM;
        }
        if (!err) err=persist(batch);
    } else if (!batch) err=!strcmp(action,"end") ? 0 : ESTALE;
    else if (!strcmp(action,"prepare")) err=prepare(batch,req,reply);
    else if (!strcmp(action,"end")) err=finish_batch(batch);
    else if (!strcmp(action,"commit")) err=commit(batch);
    else err=EINVAL;
done:
    json_decref(batch); close(lock);
    return err;
}

static int read_job(const char *path,json_t **result)
{
    if (access(path,F_OK)) return errno;
    json_t *job=json_load_file(path,JSON_REJECT_DUPLICATES,NULL);
    if (!job) return EBADMSG;
    if (json_is_true(json_object_get(job,"pending"))) {
        pid_t pid=(pid_t)json_integer_value(json_object_get(job,"pid"));
        if (pid>0 && kill(pid,0) && errno==ESRCH) {
            json_object_set_new(job,"pending",json_false());
            json_object_set_new(job,"error",json_integer(EIO));
        }
    }
    *result=job;
    return 0;
}

static int async_job(json_t *req,json_t **reply)
{
    const char *id=field(req,"job"), *action=field(req,"action");
    if (!hexid(id,32)) return EINVAL;
    char path[64];
    snprintf(path,sizeof(path),".job-%s",id);
    if (!strcmp(action,"poll")) {
        int err=read_job(path,reply);
        if (!err) { json_object_del(*reply,"request"); json_object_del(*reply,"pid"); }
        return err;
    }
    if (strcmp(action,"commit") && strcmp(action,"export")) return EINVAL;
    int lock=open(".jobs.lock",O_CREAT|O_CLOEXEC|O_RDWR,0600);
    if (lock<0) return errno;
    if (flock(lock,LOCK_EX)) { int err=errno; close(lock); return err; }
    json_t *state=NULL;
    int err=read_job(path,&state);
    if (!err) {
        if (!json_equal(req,json_object_get(state,"request"))) err=EEXIST;
    } else if (err==ENOENT) {
        err=0;
        DIR *d=opendir(".");
        if (!d) { err=errno; goto done; }
        struct dirent *e;
        unsigned running=0;
        while ((e=readdir(d))) {
            if (strncmp(e->d_name,".job-",5)) continue;
            json_t *j=NULL;
            if (read_job(e->d_name,&j)) continue;
            if (json_is_true(json_object_get(j,"pending"))) running++;
            else if (now()-json_integer_value(json_object_get(j,"at"))>300) unlink(e->d_name);
            json_decref(j);
        }
        closedir(d);
        if (running>=2) { err=EBUSY; goto done; }
        int gate[2];
        if (pipe(gate)) { err=errno; goto done; }
        pid_t pid=fork();
        if (!pid) {
            close(lock); close(gate[1]);
            int null=open("/dev/null",O_RDWR);
            if (null>=0) { dup2(null,0); dup2(null,1); dup2(null,2); if (null>2) close(null); }
            char go;
            if (read(gate[0],&go,1)!=1) _exit(1);
            close(gate[0]);
            (void)setsid();
            json_t *result=NULL;
            int status=execute(req,&result);
            if (!result) result=json_object();
            json_t *finished=json_pack("{s:b,s:i,s:o,s:O,s:I}","pending",0,"error",status,"result",result,
                                       "request",req,"at",(json_int_t)now());
            _exit(finished && !write_json(path,finished) ? 0 : 1);
        }
        close(gate[0]);
        if (pid<0) err=errno;
        else {
            state=json_pack("{s:b,s:i,s:O,s:I}","pending",1,"pid",(int)pid,"request",req,"at",(json_int_t)now());
            err=state ? write_json(path,state) : ENOMEM;
            if (!err && write(gate[1],"x",1)!=1) err=EIO;
        }
        close(gate[1]);
    }
done:
    json_decref(state); close(lock);
    if (!err && !(*reply=json_pack("{s:s}","job",id))) return ENOMEM;
    return err;
}

int package_command(const char *request)
{
    json_t *req=json_loads(request,JSON_REJECT_DUPLICATES,NULL), *reply=NULL;
    if (!json_is_object(req)) { json_decref(req); return EINVAL; }
    int err=json_object_get(req,"job") || !strcmp(field(req,"action"),"poll") ?
            async_job(req,&reply) : execute(req,&reply);
    if (!err) {
        if (!reply) reply=json_object();
        if (!reply || json_dumpf(reply,stdout,JSON_COMPACT)) err=EIO;
    }
    json_decref(reply); json_decref(req);
    return err;
}

int package_watch(void)
{
    int guard=open(".watch.lock",O_CREAT|O_WRONLY|O_CLOEXEC,0600);
    if (guard<0) return errno;
    if (flock(guard,LOCK_EX|LOCK_NB)) { close(guard); return EBUSY; }
    for (;;) {
        sleep(2);
        if (access(ACTIVE,F_OK)) continue;
        int lock=take_lock();
        if (lock<0) return errno;
        json_t *batch=NULL;
        int err=active_batch(&batch);
        json_decref(batch); close(lock);
        if (err) fprintf(stderr,"operator disconnect cleanup: %s\n",strerror(err));
    }
}
