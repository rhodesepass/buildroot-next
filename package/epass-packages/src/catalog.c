#define _GNU_SOURCE
#include "packages.h"
#include <dirent.h>
#include <sys/utsname.h>
#include <arpa/inet.h>
#include <mtd/mtd-user.h>
#include <sys/ioctl.h>
#include <sys/syscall.h>
#include <linux/fs.h>

static void read_line(const char *path, char *buf, size_t size)
{
    FILE *f = fopen(path, "r");
    if (!f) return;
    if (fgets(buf, size, f)) buf[strcspn(buf,"\r\n")] = 0;
    fclose(f);
}

const char *device_platform(void)
{
    static char platform[64];
    if (!*platform) read_line("/proc/device-tree/srgn,platform",platform,sizeof(platform));
    if (!*platform) {
        json_auto_t *rom=read_json(BUILTINS);
        snprintf(platform,sizeof(platform),"%s",str(rom,"platform"));
    }
    return platform;
}

bool valid_rom(json_t *rom)
{
    return json_integer_value(json_object_get(rom,"schema"))==3 &&
           json_integer_value(json_object_get(rom,"abi"))==ABI &&
           !strcmp(str(rom,"arch"),EPASS_ARCH) && *device_platform() &&
           !strcmp(str(rom,"platform"),device_platform()) && json_array_size(json_object_get(rom,"items"));
}

static void report_opensbi(json_t *fw)
{
    char digest[65] = "";
    read_line(RUN "/opensbi",digest,sizeof(digest));
    if (!*digest) {
        int fd=open("/dev/mtd1",O_RDONLY|O_CLOEXEC);
        struct mtd_info_user m;
        if (fd<0) return;
        uint32_t h[2] = {0};
        if (!ioctl(fd,MEMGETINFO,&m) && m.erasesize && m.size==(1u<<20)) {
            for (int64_t off=0; off<m.size; off+=m.erasesize) {
                if (ioctl(fd,MEMGETBADBLOCK,&off)) continue;
                if (pread(fd,h,sizeof(h),off)!=(ssize_t)sizeof(h)) h[0]=0;
                break;
            }
        }
        close(fd);
        if (ntohl(h[0])!=0xd00dfeed || ntohl(h[1])>m.size || ntohl(h[1])<40) return;
        char size[16], *out=NULL;
        snprintf(size,sizeof(size),"%u",ntohl(h[1]));
        if (run(&out,"/usr/bin/epnbmc","hash","opensbi",size) || !out) return;
        if (strspn(out,"0123456789abcdef")==64) {
            memcpy(digest,out,64);
            FILE *f=fopen(RUN "/opensbi","w");
            if (f) { fputs(digest,f); fclose(f); }
        }
        free(out);
    }
    if (strlen(digest)==64) put(fw,"opensbi",digest);
}

static void import_bootinfo(json_t *fw, FILE *f)
{
    char line[768];
    while (fgets(line,sizeof(line),f)) {
        char *v = strchr(line,'=');
        if (!v) continue;
        *v++ = 0;
        v[strcspn(v,"\r\n")] = 0;
        if (!strcmp(line,"srgnboot_version") ||
            !strcmp(line,"bmc_version") || !strcmp(line,"bmc_build") || !strcmp(line,"bmc_slot"))
            put(fw,line,v);
        if ((!strcmp(line,"bmc_slot_size") || !strcmp(line,"bmc_layout")) &&
            *v && strlen(v)<=8 && !v[strspn(v,"0123456789")])
            json_object_set_new(fw,line,json_integer(strtol(v,NULL,10)));
    }
}

static json_t *firmware(void)
{
    char line[768] = "", root[80] = "unknown";
    struct utsname uts;
    uname(&uts);
    read_line(BASE "/rootfs-id", root, sizeof(root));
    json_t *fw = json_pack("{s:s,s:s}", "rootfs",root,"linux",uts.release);
    char model[64]="";
    read_line("/proc/device-tree/model",model,sizeof(model));
    put(fw,"model",*model ? model : "ArkEPassNext");
    put(fw,"platform",device_platform());
    put(fw,"arch",EPASS_ARCH);
    report_opensbi(fw);
    FILE *f = fopen("/proc/device-tree/chosen/srgn,bootinfo","r");
    if (f) {
        import_bootinfo(fw,f);
        fclose(f);
    }
    f = fopen("/proc/device-tree/chosen/srgn,touch-version","rb");
    if (f) {
        uint32_t v[3];
        if (fread(v,sizeof(v),1,f)==1) {
            json_object_set_new(fw,"touchTarget",json_integer(ntohl(v[0])));
            json_object_set_new(fw,"touchVersion",json_integer(ntohl(v[1])));
            json_object_set_new(fw,"touchOK",json_boolean(!v[2]));
        }
        fclose(f);
    }
    line[0]=0;
    read_line("/sys/class/power_supply/epass-bmc/boot_ready",line,sizeof(line));
    json_object_set_new(fw,"ready",json_boolean(!strcmp(line,"1")));
    return fw;
}

static json_t *selection(json_t *row, json_t *builtin)
{
    char rootfs[80]="";
    read_line(BASE "/rootfs-id",rootfs,sizeof(rootfs));
    if (strlen(rootfs)!=64) return NULL;
    return json_pack("{s:s,s:s,s:s,s:s}","rootfs",rootfs,"rom",str(builtin,"version"),
                     "package",str(row,"package"),"version",str(row,"version"));
}

bool selected_override(json_t *row, json_t *builtin)
{
    char path[PATHBUF];
    snprintf(path,sizeof(path),STATE "/selected-%s.json",str(row,"id"));
    json_auto_t *saved=read_json(path);
    if (!saved) return false;
    json_auto_t *wanted=selection(row,builtin);
    return wanted && json_equal(saved,wanted);
}

int set_override(json_t *row, json_t *builtin, bool enabled)
{
    char path[PATHBUF];
    snprintf(path,sizeof(path),STATE "/selected-%s.json",str(row,"id"));
    if (!enabled) return unlink(path) && errno!=ENOENT ? errno : 0;
    json_auto_t *wanted=selection(row,builtin);
    return wanted ? atomic_json(path,wanted,true) : EIO;
}

bool newer(const char *v, const char *old)
{
    char *out = NULL;
    int rc = run(&out, APK,"version","-t",v,old);
    bool result = !rc && out && *out == '>';
    free(out);
    return result;
}

static void append(json_t *items, json_t *row, const char *source,
                   const char *path, const char *reason)
{
    size_t i;
    json_t *other;
    bool managed = !strcmp(source,"rom") || !strcmp(str(row,"kind"),"component");
    if (!managed && strncmp(source,"manual",6)) {
        json_t *builtin = lookup(items,str(row,"id"),"rom");
        managed = builtin && (!*str(row,"uuid") || !strcasecmp(str(row,"uuid"),str(builtin,"uuid")));
    }
    if (managed) json_object_set_new(row,"sd",json_false());
    put(row,"scope",managed ? "system":"app");
    put(row,"path",path);
    put(row,"source",source);
    json_object_set_new(row,"running",json_boolean(in_use(path)));
    const char *uuid = str(row,"uuid");
    const char *id = str(row,"id");
    bool manual = !strncmp(source,"manual",6);
    EACH(items,i,other) {
        if (*reason || !yes(other,"selected")) continue;
        bool same = *uuid && !strcasecmp(uuid,str(other,"uuid"));
        bool same_id = !strcmp(id,str(other,"id"));
        if (!same && !same_id) continue;
        const char *prev = str(other,"source");
        if (same && strcmp(prev,"rom") && strcmp(prev,"debug") && strcmp(source,"debug") &&
            (!!strstr(prev,"sd") != !!strstr(source,"sd"))) {
            json_auto_t *choices = read_json(STATE "/preferred.json");
            bool want_sd = !strcmp(str(choices,uuid),"sd");
            if (want_sd == !!strstr(source,"sd")) {
                json_object_set_new(other,"selected",json_false());
                put(other,"state","alternate");
            } else reason="alternate";
        } else if (!same_id || (*uuid && !same) || manual ||
            (!strcmp(source,"sd") && !strcmp(str(other,"source"),"rom"))) {
            reason = "conflict";
        } else if (!strcmp(source,"debug") ||
                   (!strcmp(source,"nand") && !strcmp(str(other,"source"),"rom") &&
                    (selected_override(row,other) || newer(str(row,"version"),str(other,"version"))))) {
            json_object_set_new(other,"selected",json_false());
            put(other,"state","superseded");
        } else reason = "superseded";
    }
    json_object_set_new(row,"selected",json_boolean(!*reason));
    put(row,"state",*reason ? reason : "active");
    json_array_append(items,row);
}

static bool changed(const char *audit, const char *sub, const char *id)
{
    char prefix[128];
    snprintf(prefix,sizeof(prefix),"%s/%s/",sub,id);
    while (audit && *audit) {
        if (!strncmp(audit,prefix,strlen(prefix))) return true;
        audit += strcspn(audit,"\n");
        if (*audit) audit++;
    }
    return false;
}

static int packages(json_t *items, const char *root, bool sd, json_t *rom, const char *pending)
{
    json_auto_t *db=installed(root,rom);
    if (!db) return pending ? EIO : 0;
    if (!json_array_size(db)) return 0;
    char *audit=NULL;
    int failed=run(&audit,APK,"--root",root,"--no-network","--repositories-file","/dev/null","audit","--full","-q");
    size_t i;
    json_t *record;
    EACH(db,i,record) {
        const char *id=str(record,"id"), *reason=str(record,"state");
        const char *sub=!strcmp(str(record,"kind"),"app") ? "app" : "components";
        char path[PATHBUF], marker[PATHBUF];
        snprintf(path,sizeof(path),"%s/%s/%s",root,sub,id);
        snprintf(marker,sizeof(marker),"%s/.pending-%s",root,id);
        if (failed || ((!pending || strcmp(pending,marker)) && access(marker,F_OK)==0) ||
            changed(audit,sub,id) || access(path,F_OK)) reason="repair";
        else if (sd && !yes(record,"sd")) reason="incompatible";
        append(items,record,sd?"sd":"nand",path,reason);
    }
    free(audit);
    return 0;
}

static void manual(json_t *items, const char *base, const char *source)
{
    DIR *d = opendir(base);
    if (!d) return;
    struct dirent *ent;
    while ((ent = readdir(d))) {
        if (ent->d_name[0] == '.') continue;
        char path[512], exe[128];
        snprintf(path,sizeof(path),"%s/%s",base,ent->d_name);
        json_auto_t *row=json_pack("{s:s,s:s}","id",ent->d_name,"kind","app");
        if (app_metadata(row,path)) continue;
        if (!strcmp(source,"manual-sd") && !yes(row,"sd")) continue;
        if (snprintf(exe,sizeof(exe),"%s/%s",path,str(row,"entry"))>=(int)sizeof(exe)) continue;
        put(row,"version",str(row,"app_ver"));
        json_auto_t *spec=json_pack("{s:[s],s:[s],s:[i]}","platforms",device_platform(),
                                    "arch",EPASS_ARCH,"abi",ABI);
        json_t *declared=json_object_get(row,"compatibility");
        if (declared && (!json_is_object(declared) || json_object_update(spec,declared))) continue;
        json_object_set(row,"compatibility",spec);
        const char *reason=access(exe,X_OK) ? "not-executable":"";
        if (json_object_size(spec)!=3 || !compatible(spec)) reason="incompatible";
        append(items,row,source,path,reason);
    }
    closedir(d);
}

#define CANDIDATE RUN "/.next-live"
#define CATALOG_LINK "live/catalog.json"

/* Existing installations may have an ordinary catalog beside live. Preserve
 * its inode while moving readers to the stable alias before the first swap. */
static int prepare_alias(void)
{
    struct stat snapshot,old;
    if (!lstat(CATALOG,&old)) {
        if (S_ISLNK(old.st_mode)) {
            char target[sizeof(CATALOG_LINK)];
            ssize_t len=readlink(CATALOG,target,sizeof(target));
            return len==(ssize_t)sizeof(CATALOG_LINK)-1 && !memcmp(target,CATALOG_LINK,len) ? 0 : EINVAL;
        }
        if (!S_ISREG(old.st_mode)) return EINVAL;
        if (link(CATALOG,SNAPSHOT) &&
            (errno!=EEXIST || lstat(SNAPSHOT,&snapshot) ||
             old.st_dev!=snapshot.st_dev || old.st_ino!=snapshot.st_ino)) return EEXIST;
    } else if (errno!=ENOENT) return errno;

    const char *tmp=RUN "/.next-catalog-link";
    unlink(tmp);
    if (symlink(CATALOG_LINK,tmp)) return errno;
    if (!rename(tmp,CATALOG)) return 0;
    int err=errno;
    unlink(tmp);
    return err;
}

/* A killed publisher can leave either the uncommitted candidate or the
 * retired generation here. Never walk component links or remove directories. */
static int check_generation(const char *path, bool discard)
{
    int fd=open(path,O_DIRECTORY|O_NOFOLLOW|O_RDONLY|O_CLOEXEC);
    if (fd<0) return errno==ENOENT ? 0 : errno;
    DIR *d=fdopendir(fd);
    if (!d) { int err=errno; close(fd); return err; }
    int err=0;
    struct dirent *entry;
    while (!err) {
        errno=0;
        entry=readdir(d);
        if (!entry) { err=errno; break; }
        const char *name=entry->d_name;
        if (!strcmp(name,".") || !strcmp(name,"..")) continue;
        struct stat st;
        if (fstatat(fd,name,&st,AT_SYMLINK_NOFOLLOW)) { err=errno; break; }
        bool snapshot=!strcmp(name,"catalog.json") ||
                      (discard && !strncmp(name,"catalog.json.",13) && strlen(name)==19);
        if (!(S_ISLNK(st.st_mode) && valid_id(name)) && !(S_ISREG(st.st_mode) && snapshot))
            err=EEXIST;
        else if (discard && unlinkat(fd,name,0)) err=errno;
    }
    closedir(d);
    if (!err && discard && rmdir(path)) err=errno;
    return err;
}

static int publish_snapshot(json_t *cat, json_t *items, json_int_t sd)
{
    int err=check_generation(LIVE,false);
    if (!err) err=check_generation(CANDIDATE,true);
    if (err) return err;
    if (mkdir(CANDIDATE,0755)) return errno;
    size_t i;
    json_t *row;
    EACH(items,i,row) {
        const char *id=str(row,"id");
        if (!yes(row,"selected") ||
            (strcmp(str(row,"kind"),"component") && strcmp(id,"quick_start"))) continue;
        if (!valid_id(id)) return EINVAL;
        char target[PATHBUF];
        if (snprintf(target,sizeof(target),CANDIDATE "/%s",id)>=(int)sizeof(target))
            return ENAMETOOLONG;
        if (symlink(str(row,"path"),target)) return errno;
    }
    catalog_icons(items);
    err=atomic_json(CANDIDATE "/catalog.json",cat,false);
    if (err) return err;
    err=prepare_alias();
    if (err) return err;
    if (sd!=mount_id()) return ESTALE;
    /* The manager lock covers all writers. Readers still use live/<id> and
     * catalog.json, both selected by this single kernel operation. */
    if (syscall(SYS_renameat2,AT_FDCWD,CANDIDATE,AT_FDCWD,LIVE,RENAME_EXCHANGE))
        return errno;
    prune_icons(items);
    /* A cleanup failure must not turn a committed change into a failed one. */
    (void)check_generation(CANDIDATE,true);
    return 0;
}

int refresh(void)
{
    return refresh_candidate(NULL);
}

/* Only the worker holding RUN/lock may preview its own pending copy.
 * All other scans, including restart recovery, still see the marker. */
int refresh_candidate(const char *pending)
{
    int err = mkdirs(LIVE);
    if (err) return err;
    json_auto_t *rom = read_json(BUILTINS);
    json_auto_t *items = json_array();
    json_t *row;
    size_t i;
    if (!valid_rom(rom)) return EBADMSG;
    EACH(json_object_get(rom,"items"),i,row) {
        char path[PATHBUF];
        snprintf(path,sizeof(path),BASE "/%s/%s",!strcmp(str(row,"kind"),"app")?"apps":"components",
                 str(row,"id"));
        append(items,row,"rom",path,compatible(json_object_get(row,"compatibility")) ? "" : "incompatible");
    }
    json_int_t sd = mount_id();
    err=packages(items,NAND,false,json_object_get(rom,"items"),pending);
    if (!err && sd) err=packages(items,SD,true,json_object_get(rom,"items"),pending);
    if (err) return err;
    manual(items,"/app","manual-nand");
    if (sd) manual(items,"/sd/app","manual-sd");
    manual(items,DEBUG "/app","debug");
    const char *debug[] = {"drm_app","usb","files","display","fonts"};
    for (unsigned n=0; n<sizeof(debug)/sizeof(debug[0]); ++n) {
        char path[256];
        snprintf(path,sizeof(path),DEBUG "/components/%s",debug[n]);
        if (access(path,F_OK)) continue;
        json_auto_t *copy = json_deep_copy(lookup(items,debug[n],"rom"));
        if (!copy) continue;
        put(copy,"version","debug");
        append(items,copy,"debug",path,"");
    }
    if (sd != mount_id()) return ESTALE;
    json_auto_t *cat = json_pack("{s:i,s:i,s:I,s:o,s:O}", "schema",3,"abi",ABI,"sdMount",sd,
                                "firmware",firmware(),"items",items);
    if (!cat) return ENOMEM;
    char boot[38];
    if (sd && boot_id(boot)) put(cat,"sdBoot",boot);
    return publish_snapshot(cat,items,sd);
}
