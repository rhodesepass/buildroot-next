#define _GNU_SOURCE
#include "packages.h"
#include <dirent.h>
#include <ctype.h>
#include <sys/file.h>
#include <sys/statvfs.h>
#include <sys/wait.h>
#include <time.h>

static int only_directory(const char *base, char *name, size_t capacity)
{
    DIR *dir=opendir(base);
    if (!dir) return errno;
    struct dirent *e;
    int rc=EBADMSG;
    while ((e=readdir(dir))) {
        if (!strcmp(e->d_name,".") || !strcmp(e->d_name,"..")) continue;
        struct stat st;
        if (!rc || strlen(e->d_name)>=capacity ||
            fstatat(dirfd(dir),e->d_name,&st,AT_SYMLINK_NOFOLLOW) || !S_ISDIR(st.st_mode)) {
            rc=EBADMSG;
            break;
        }
        strcpy(name,e->d_name);
        rc=0;
    }
    closedir(dir);
    return rc;
}

/* VFAT synthesizes execute bits and folds case. Check the archive before
 * extraction so an alias or a non-executable entry cannot pass via stat(). */
static bool safe_path(json_t *seen, const char *path)
{
    char key[256];
    size_t len=strlen(path);
    if (!len || len>=sizeof(key) || strpbrk(path,"\\:*?\"<>|")) return false;
    const char *component=path;
    for (size_t i=0;i<=len;i++) {
        key[i]=tolower((unsigned char)path[i]);
        if (!path[i] || path[i]=='/') {
            if (path+i==component || path[i-1]=='.' || path[i-1]==' ') return false;
            component=path+i+1;
        }
    }
    if (json_object_get(seen,key)) return false;
    return !json_object_set_new(seen,key,json_true());
}

static int sd_header(json_t *header, const char *root, uint64_t *required)
{
    struct statvfs fs;
    if (statvfs(root,&fs)) return errno;
    uint64_t block=fs.f_frsize;
    if (!block || block>UINT32_MAX) return EIO;
    json_auto_t *seen=json_object();
    json_t *paths=json_object_get(header,"paths"), *dir, *file;
    size_t i,j;
    char prefix[64]={0};
    uint64_t needed=0;
    if (!json_array_size(paths)) return EBADMSG;
    EACH(paths,i,dir) {
        const char *name=str(dir,"name");
        json_t *files=json_object_get(dir,"files");
        if (!*name || !strcmp(name,"app")) {
            if (json_array_size(files)) return EBADMSG;
            continue;
        }
        if (strncmp(name,"app/",4)) return ENOTSUP;
        if (!*prefix) {
            if (!valid_id(name+4)) return EBADMSG;
            strcpy(prefix,name);
        }
        size_t length=strlen(prefix);
        if (strncmp(name,prefix,length) || (name[length] && name[length]!='/') ||
            !safe_path(seen,name)) return EBADMSG;
        needed+=block;
        EACH(files,j,file) {
            const char *base=str(file,"name");
            char path[256];
            json_t *size=json_object_get(file,"size");
            json_int_t n=json_integer_value(size);
            if (!*base || strchr(base,'/') || json_object_get(file,"target") ||
                (size && !json_is_integer(size)) || n<0 || n>UINT32_MAX ||
                snprintf(path,sizeof(path),"%s/%s",name,base)>=(int)sizeof(path) ||
                strlen(path)-length>193 || !safe_path(seen,path)) return EBADMSG;
            needed+=((uint64_t)n+block-1)/block*block;
        }
    }
    if (!*prefix || !needed) return EBADMSG;
    *required=needed;
    return free_space(root,needed,true);
}

static bool sd_executable(json_t *header, const char *id, const char *entry)
{
    json_t *dir,*file;
    size_t i,j;
    char path[64];
    snprintf(path,sizeof(path),"app/%s",id);
    EACH(json_object_get(header,"paths"),i,dir) {
        if (strcmp(path,str(dir,"name"))) continue;
        EACH(json_object_get(dir,"files"),j,file) {
            if (!strcmp(entry,str(file,"name")))
                return (json_integer_value(json_object_get(json_object_get(file,"acl"),"mode"))&0111)!=0;
        }
    }
    return false;
}

static int package_header(const char *file, json_t **header)
{
    char *raw=NULL;
    if (run(&raw,APK,"--no-network","--allow-untrusted","adbdump","--format","json",file)) return EBADMSG;
    *header=raw ? json_loads(raw,JSON_REJECT_DUPLICATES,NULL) : NULL;
    free(raw);
    json_t *info=json_object_get(*header,"info");
    if (!json_is_object(info) || json_object_get(info,"replaces") || json_object_get(info,"provides") ||
        json_object_get(info,"install-if") || json_object_get(*header,"scripts")) return EBADMSG;
    return 0;
}

static int stage_record(const char *stage, json_t *header, bool sd, json_t *rom, json_t **record)
{
    char path[PATHBUF], sub[16], id[41];
    if (only_directory(stage,sub,sizeof(sub)) ||
        (strcmp(sub,"app") && strcmp(sub,"components"))) return EBADMSG;
    snprintf(path,sizeof(path),"%s/%s",stage,sub);
    if (only_directory(path,id,sizeof(id)) || !valid_id(id)) return EBADMSG;
    snprintf(path,sizeof(path),"%s/%s/%s",stage,sub,id);
    if (!valid_tree(path)) return EBADMSG;
    json_t *info=json_object_get(header,"info");
    *record=json_object();
    int rc=package_record(*record,stage,sub,id,info,rom);
    if (rc) return rc;
    if (!strcmp(sub,"app")) {
        struct stat st;
        snprintf(path,sizeof(path),"%s/app/%s/%s",stage,id,str(*record,"entry"));
        if (lstat(path,&st) || !S_ISREG(st.st_mode) || access(path,X_OK) ||
            (sd && !sd_executable(header,id,str(*record,"entry")))) return EBADMSG;
    }
    return 0;
}

static int apk_action(const char *root, const char *file, json_t *record, bool simulate, bool reinstall)
{
    const char *args[] = {APK,"--root",root,"--no-network","--no-cache","--sync","--allow-untrusted",
                          "--repositories-file","/dev/null","--arch",EPASS_ARCH,
                          file?"add":"del","--no-scripts",
                          file?"--initdb":str(record,"package"), file?(reinstall?"--reinstall":"--upgrade"):NULL,
                          BASE "/platform.eppk",file,simulate?"--simulate":NULL,NULL};
    return execute(NULL,args);
}

static const char *supervisor(const char *id)
{
    if (!strcmp(id,"usb")) return "/etc/init.d/S99usbaio";
    if (!strcmp(id,"files")) return "/etc/init.d/S98epnfiles";
    if (!strcmp(id,"drm_app") || !strcmp(id,"fonts")) return "/etc/init.d/S01app";
    return NULL;
}

static bool service_restored(const char *service, const char *id)
{
    if (!strcmp(id,"files")) return !run(NULL,service,"verify");

    /* USB records its child PID. The main UI (also restarted for fonts)
     * runs in the supervisor's process group. Both start asynchronously. */
    bool usb=!strcmp(id,"usb");
    const char *entry=usb ? LIVE "/usb/usb_aio_handler" : LIVE "/drm_app/app_720";
    struct stat expected,actual;
    if (stat(entry,&expected)) return false;
    for (int i=0;i<60;i++) {
        int owner=0, pid=0;
        FILE *f=fopen(usb ? "/var/run/usb_aio.pid" : "/var/run/epass_app.pid","r");
        if (f) {
            if (fscanf(f,"%d",&owner)!=1) owner=0;
            fclose(f);
        }
        if (usb) pid=owner;
        else if (owner>1) {
            char *out=NULL;
            int app;
            if (!run(&out,"/bin/pidof","app_720") && out && sscanf(out,"%d",&app)==1 &&
                app>1 && getpgid(app)==owner) pid=app;
            free(out);
        }
        char exe[64];
        snprintf(exe,sizeof(exe),"/proc/%d/exe",pid);
        if (pid>1 && !stat(exe,&actual) && actual.st_dev==expected.st_dev &&
            actual.st_ino==expected.st_ino) return true;
        usleep(100000);
    }
    return false;
}

static void service_recovery_status(json_t *result, bool remove)
{
    const char *service=str(result,"restart");
    if (!*service || !yes(result,"recoveryRequired")) return;
    bool attempted=json_is_false(json_object_get(result,"activated"));
    if (attempted && !json_object_get(result,"rollbackStage") &&
        !service_restored(service,str(result,"id"))) put(result,"rollbackStage","verify");
    if (json_object_get(result,"rollbackStage")) {
        json_object_set_new(result,"rollbackFailed",json_true());
        if (yes(result,"markerFailed"))
            put(result,"message",remove ?
                "包已移除，回退失败，待处理标记未能保留。请人工检查目录和服务，勿重复移除" :
                "包已写入但启用未完成，回退失败，待处理标记未能保留。候选版本可能仍在运行，请人工检查目录和服务后使用修复");
        else if (!yes(result,"applied"))
            put(result,"message","包变更未完成，服务回退失败，已保留待处理标记。请人工检查目录和服务");
        else if (remove)
            put(result,"message","包已移除，服务回退失败，已保留待处理标记。请人工检查目录和服务，勿重复移除");
        else
            put(result,"message","包已写入但启用未完成，回退失败，候选版本可能仍在运行。已保留待处理标记，请人工检查目录和服务后使用修复");
    } else if (attempted && !remove) {
        put(result,"message","包已写入但启用未完成，已回退并核验运行中的服务。已保留待处理标记，请检查目录和服务，必要时使用修复");
    }
}

static int change(json_t *req, json_t *result)
{
    const char *storage=str(req,"storage"), *action=str(req,"action");
    bool sd=!strcmp(storage,"sd"), remove=!strcmp(action,"remove"), preview=!strcmp(action,"plan");
    json_int_t mount=json_integer_value(json_object_get(req,"mount"));
    if (sd && (!mount || mount!=mount_id())) return ESTALE;
    const char *root=sd ? SD : NAND;
    int rc = mkdirs(root);
    if (rc) return rc;
    char file[PATHBUF], tmp[WORKDIR+32], dir[PATHBUF], marker[PATHBUF], work[WORKDIR];
    uint64_t required=0;
    if (!remove && (rc=job_workspace(req,work))) return rc;
    snprintf(file,sizeof(file),"%s/image.eppk",remove ? "" : work);
    json_auto_t *record=NULL;
    json_auto_t *rom=read_json(BUILTINS);
    json_t *builtins=json_object_get(rom,"items");
    if (!valid_rom(rom)) return EBADMSG;
    json_auto_t *db=installed(root,builtins);
    if (!db) return EIO;
    if (!remove) {
        const char *local=str(req,"local");
        if (*local) {
            struct stat source;
            if (lstat(local,&source) || !S_ISREG(source.st_mode)) return EINVAL;
            if (json_object_get(req,"localMount") &&
                mount_id()!=json_integer_value(json_object_get(req,"localMount"))) return ESTALE;
            if ((rc=free_space(work,source.st_size,sd))) return rc;
            if (run(NULL,"/bin/cp",local,file)) return EIO;
        }
        struct stat st;
        if (lstat(file,&st) || !S_ISREG(st.st_mode) || !st.st_size) return EINVAL;
        json_t *size=json_object_get(req,"bytes");
        if (size && st.st_size!=json_integer_value(size)) return EBADMSG;
        json_auto_t *header=NULL;
        if ((rc=package_header(file,&header))) return rc;
        if (sd) rc=sd_header(header,root,&required);
        else rc=free_space(root,st.st_size,false);
        if (rc) return rc;
        snprintf(tmp,sizeof(tmp),"%s/extract-XXXXXX",work);
        if (!mkdtemp(tmp)) return errno;
        rc=run(NULL,APK,"--no-network","--allow-untrusted","extract","--destination",tmp,file);
        if (!rc) rc=stage_record(tmp,header,sd,builtins,&record);
        if (run(NULL,"/bin/rm","-r",tmp) && !rc) rc=EIO;
        if (rc) return rc;
    } else {
        record=json_incref(lookup(db,str(req,"id"),NULL));
        if (!record) return ENOENT;
    }
    const char *id=str(record,"id");
    bool app=!strcmp(str(record,"kind"),"app");
    json_t *builtin=lookup(builtins,id,NULL);
    const char *scope=str(req,"scope");
    if (*scope && strcmp(scope,builtin?"system":"app")) return ENOTSUP;
    if (!remove && sd && (!app || !yes(record,"sd") || builtin)) return ENOTSUP;
    json_t *prior=lookup(db,id,NULL);
    if (!remove) {
        size_t n;
        json_t *r;
        EACH(builtins,n,r) {
            if (r == builtin) continue;
            if (!strcmp(str(r,"package"),str(record,"package")) ||
                (app && !strcasecmp(str(r,"uuid"),str(record,"uuid")))) return EEXIST;
        }
        EACH(db,n,r) {
            if (r==prior) continue;
            if (!strcmp(str(r,"package"),str(record,"package")) ||
                (app && !strcasecmp(str(r,"uuid"),str(record,"uuid")))) return EEXIST;
        }
        if (prior && *str(prior,"uuid") && strcmp(str(prior,"uuid"),str(record,"uuid"))) return EEXIST;
    }
    snprintf(dir,sizeof(dir),"%s/%s/%s",root,app?"app":"components",id);
    snprintf(marker,sizeof(marker),"%s/.pending-%s",root,id);
    put(result,"id",id);
    put(result,"name",str(record,"name"));
    put(result,"version",str(record,"version"));
    if (app) put(result,"app_ver",str(record,"app_ver"));
    put(result,"description",str(record,"description"));
    put(result,"storage",storage);
    put(result,"scope",builtin?"system":"app");
    if (*str(req,"targetVersion") && strcmp(str(req,"targetVersion"),str(record,"version"))) return ESTALE;
    if (*str(req,"targetPackage") && strcmp(str(req,"targetPackage"),str(record,"package"))) return ESTALE;
    const char *target=str(record,"version");
    const char *current=str(prior,"version");
    bool pinned=builtin && prior && selected_override(prior,builtin);
    if (builtin && (!prior || (!pinned && !newer(current,str(builtin,"version")))))
        current=str(builtin,"version");
    bool below_rom=!remove && builtin && newer(str(builtin,"version"),target);
    bool downgrade=!remove && *current && newer(current,target);
    put(result,"currentVersion",current);
    put(result,"package",str(record,"package"));
    json_object_set_new(result,"downgrade",json_boolean(downgrade));
    if (*str(req,"fromVersion") && strcmp(str(req,"fromVersion"),current)) return ESTALE;
    if (!preview && downgrade && !yes(req,"allowDowngrade")) return EALREADY;
    const char *service=app || !builtin ? NULL : supervisor(id);
    if (service) put(result,"restart",service);
    if (sd && mount_id()!=mount) return ESTALE;
    bool reinstall=prior && !strcmp(action,"repair") &&
                   !strcmp(str(prior,"version"),str(record,"version"));
    if (!remove) {
        char database[PATHBUF], scratch[WORKDIR+32];
        snprintf(scratch,sizeof(scratch),"%s/simulate-XXXXXX",work);
        snprintf(database,sizeof(database),"%s/lib/apk/db/installed",root);
        if (access(database,F_OK) && errno==ENOENT) {
            /* --simulate opens a read-only database, even with --initdb. */
            if (!mkdtemp(scratch)) return errno;
            rc=run(NULL,APK,"--root",scratch,"--arch",EPASS_ARCH,"--no-network","--no-cache",
                   "add","--initdb","--no-scripts");
            if (!rc) rc=apk_action(scratch,file,record,true,reinstall);
            if (run(NULL,"/bin/rm","-r",scratch) && !rc) rc=EIO;
        } else rc=apk_action(root,file,record,true,reinstall);
        if (rc) return rc;
    }
    if (preview) return 0;
    if (sd && !remove && (rc=free_space(root,required,true))) return rc;
    if (!service && in_use(dir)) return EBUSY;
    if (service) {
        sleep(1);
        if (!strcmp(service,"/etc/init.d/S01app") &&
            run(NULL,"/bin/pidof","app_720")) return EBUSY;
        if (run(NULL,service,"stop")) {
            run(NULL,service,"start");
            return EBUSY;
        }
        for (int i=0;i<20 && in_use(dir);++i) usleep(100000);
    }
    if (in_use(dir)) rc=EBUSY;
    if (!rc) rc=atomic_json(marker,req,true);
    bool marked=!rc, applied=false;
    if (!rc && prior) rc=refresh();
    if (!rc && sd && mount_id()!=mount) rc=ESTALE;
    if (!rc) {
        rc=apk_action(root,remove?NULL:file,record,false,reinstall);
        applied=!rc;
        json_object_set_new(result,"applied",json_boolean(applied));
    }
    if (!rc && sd && mount_id()!=mount) rc=ESTALE;
    if (!rc && builtin) rc=set_override(record,builtin,below_rom);
    if (!rc) rc=refresh_candidate(marker);
    bool published=!rc;
    if (!rc) {
        json_auto_t *cat=read_json(SNAPSHOT);
        json_t *items=json_object_get(cat,"items");
        json_t *item=lookup(items,id,storage);
        if (!json_is_array(items) || (remove ? item!=NULL :
            !item || strcmp(str(item,"version"),target) ||
            !strcmp(str(item,"state"),"repair") || !strcmp(str(item,"state"),"incompatible")))
            rc=EBADMSG;
    }
    if (!rc && sd && mount_id()!=mount) rc=ESTALE;
    if (!rc) {
        json_object_set_new(result,"verified",json_true());
        /* A missing key means activation was never reached. */
        json_object_set_new(result,"activated",json_false());
    }
    bool starting=!rc && service;
    if (starting && run(NULL,service,"start")) rc=EIO;
    if (!rc && unlink(marker)) rc=errno;
    if (!rc) {
        sync();
        json_object_set_new(result,"activated",json_true());
    } else {
        /* Even a failed start may have spawned a child. Stop it while live
         * still names the candidate, and preserve the original error. */
        const char *failed=NULL;
        if (starting && (run(NULL,service,"stop") || in_use(dir))) failed="stop";
        if (marked) {
            /* Revert live selection to the safe copy. Keep the journal
             * until the user has a verified replacement or removal. */
            json_object_set_new(result,"recoveryRequired",json_true());
            if (starting && access(marker,F_OK) && atomic_json(marker,req,true)) {
                json_object_set_new(result,"markerFailed",json_true());
                if (!failed) failed="marker";
            } else if (refresh()) {
                json_object_set_new(result,"refreshFailed",json_true());
                /* Before publication the previous live generation is safe. */
                if (published && !failed) failed="refresh";
            } else if (starting && !failed) {
                json_auto_t *cat=read_json(SNAPSHOT);
                json_t *items=json_object_get(cat,"items");
                if (!yes(lookup(items,id,"rom"),"selected") &&
                    !yes(lookup(items,id,"debug"),"selected")) failed="verify";
            }
        }
        if (service && !failed && run(NULL,service,"start")) failed="start";
        if (service && marked && failed) put(result,"rollbackStage",failed);
        if (applied) {
            put(result,"message",remove ? "包已移除，收尾未完成。请检查目录和服务，勿重复移除" :
                "包已写入，校验或启用未完成。请检查目录和服务，必要时使用修复");
        }
    }
    if (!service && run(NULL,"/usr/bin/epassctl","app","reload_list") && !rc) {
        json_object_set_new(result,"reloadPending",json_true());
        put(result,"message","包变更已完成，主界面未刷新，请重新打开应用列表");
    }
    return rc;
}

static int worker(json_t *req, const char *status)
{
    int lock=open(RUN "/lock",O_RDWR|O_CLOEXEC|O_CREAT,0600);
    int sdlock=-1, err=lock<0 || flock(lock,LOCK_EX) ? EBUSY : 0;
    json_auto_t *result=json_object();
    if (!err && (!strcmp(str(req,"storage"),"sd") || json_object_get(req,"localMount"))) {
        sdlock=open(SD_LOCK,O_RDWR|O_CLOEXEC|O_CREAT,0600);
        if (sdlock<0 || flock(sdlock,LOCK_EX)) err=EBUSY;
    }
    if (err) json_object_set_new(result,"dispatchFailed",json_true());
    else {
        err=change(req,result);
        if (clean_stage(req) && err!=ESTALE) json_object_set_new(result,"cleanupPending",json_true());
    }
    if (sdlock>=0) close(sdlock);
    /* S01app waits for sdmount. Release its lock before checking the child,
     * but keep the package lock until the receipt is durable. */
    if (err) service_recovery_status(result,!strcmp(str(req,"action"),"remove"));
    json_object_set(result,"request",req);
    put(result,"job",str(req,"job"));
    json_object_set_new(result,"pending",json_false());
    json_object_set_new(result,"error",json_integer(err));
    if (err && !*str(result,"message")) {
        /* The local UI displays the receipt directly, without a client-side
         * errno translation. Keep any more specific recovery instructions. */
        if (err==ENOSPC && !strcmp(str(req,"storage"),"sd"))
            put(result,"message","SD 卡空间不足，请清理后重试");
        else put(result,"message",err==EALREADY ? "downgrade confirmation required" : strerror(err));
    }
    int rc=atomic_json(status,result,true);
    if (lock>=0) close(lock);
    return rc;
}

/* An exclusive directory lock survives fork and is released on every exit,
 * including a worker killed before its terminal status could be written. */
static int submit(json_t *req, json_t *resp, const char *state, int lease, bool active)
{
    const char *job=str(req,"job");
    bool poll=!strcmp(str(req,"action"),"poll");
    struct stat st;
    if (!lstat(state,&st)) {
        json_auto_t *old=read_json(state);
        bool valid=json_is_object(old) && !strcmp(str(old,"job"),job) &&
                   json_is_boolean(json_object_get(old,"pending"));
        if (!valid || (yes(old,"pending") && !active)) {
            if (active) return EAGAIN;
            if (valid) json_object_update(resp,old);
            put(resp,"job",job);
            json_object_set_new(resp,"pending",json_false());
            json_object_set_new(resp,"error",json_integer(valid ? EINTR : EBADMSG));
            put(resp,"message","interrupted or damaged job; inspect the catalog and use a new job");
            /* Poll must still report a terminal state if storage is full. */
            atomic_json(state,resp,true);
            return 0;
        }
        if (!poll && !json_equal(json_object_get(old,"request"),req)) return EEXIST;
        if (poll || active || !yes(old,"dispatchFailed")) {
            json_object_update(resp,old);
            return 0;
        }
    } else if (errno!=ENOENT || poll) return errno;
    if (active) return EAGAIN;
    json_object_set(resp,"request",req);
    json_object_set_new(resp,"pending",json_true());
    put(resp,"job",job);
    int rc=atomic_json(state,resp,true);
    pid_t pid=rc ? -1 : fork();
    if (pid<0) {
        if (!rc) rc=errno;
        json_object_set_new(resp,"pending",json_false());
        json_object_set_new(resp,"dispatchFailed",json_true());
        json_object_set_new(resp,"error",json_integer(rc));
        put(resp,"message",strerror(rc));
        atomic_json(state,resp,true);
        return rc;
    }
    if (pid) return 0;
    setsid();
    int log=open(RUN "/jobs.log",O_WRONLY|O_APPEND|O_CREAT,0600);
    int null=open("/dev/null",O_RDWR);
    if (log<0) log=null;
    dup2(null,0); dup2(log,1); dup2(log,2);
    for (int i=3;i<256;i++) if (i!=lease) close(i);
    _exit(worker(req,state));
}

static int job_status(json_t *req, json_t *resp, const char *dir, const char *state)
{
    int lease=open(dir,O_DIRECTORY|O_NOFOLLOW|O_RDONLY|O_CLOEXEC);
    if (lease<0) return errno;
    bool active=flock(lease,LOCK_EX|LOCK_NB)!=0;
    int rc=active && errno!=EWOULDBLOCK ? errno : submit(req,resp,state,lease,active);
    close(lease);
    return rc;
}

int manage(json_t *req, json_t *resp)
{
    const char *action=str(req,"action"), *job=str(req,"job"), *storage=str(req,"storage");
    if (!strcmp(action,"catalog")) {
        put(resp,"path",CATALOG);
        return access(CATALOG,R_OK) ? ENOENT : 0;
    }
    if (!strcmp(action,"prefer")) {
        const char *uuid=str(req,"uuid");
        if (strlen(uuid)!=36 || strspn(uuid,"0123456789abcdefABCDEF-")!=36 ||
            (strcmp(storage,"nand") && strcmp(storage,"sd"))) return EINVAL;
        int fd=open(RUN "/lock",O_RDWR|O_CREAT|O_CLOEXEC,0600);
        if (fd<0 || flock(fd,LOCK_EX|LOCK_NB)) { if (fd>=0) close(fd); return EBUSY; }
        json_auto_t *choices=read_json(STATE "/preferred.json");
        if (!choices) choices=json_object();
        put(choices,uuid,storage);
        int err=mkdirs(STATE);
        if (!err) err=atomic_json(STATE "/preferred.json",choices,true);
        if (!err) err=refresh();
        close(fd);
        if (!err) run(NULL,"/usr/bin/epassctl","app","reload_list");
        return err;
    }
    if (!job_id(job)) return EINVAL;
    char dir[256], state[320], file[320];
    snprintf(dir,sizeof(dir),QUEUE "/%s",job);
    snprintf(state,sizeof(state),"%s/status.json",dir);
    snprintf(file,sizeof(file),"%s/request.json",dir);
    if (!strcmp(action,"poll")) return job_status(req,resp,dir,state);
    if (strcmp(storage,"sd") && strcmp(storage,"nand")) return EINVAL;
    if (!strcmp(action,"prepare")) return prepare_job(req,resp);
    if (strcmp(action,"discard") && strcmp(action,"install") && strcmp(action,"plan") &&
        strcmp(action,"repair") && strcmp(action,"remove")) return EINVAL;
    json_auto_t *prep=read_json(file);
    if (!prep || strcmp(job,str(prep,"job")) || strcmp(storage,str(prep,"storage"))) return EINVAL;
    if (strcmp(str(prep,"scope"),str(req,"scope"))) return EINVAL;
    if (!strcmp(action,"discard")) return discard_job(prep);
    json_object_set(req,"mount",json_object_get(prep,"mount"));
    if (json_object_get(prep,"bytes")) json_object_set(req,"bytes",json_object_get(prep,"bytes"));
    else json_object_del(req,"bytes");
    if (!strcmp(storage,"sd")) {
        char boot[38];
        if (!boot_id(boot) || strcmp(boot,str(prep,"boot"))) return ESTALE;
        put(req,"boot",boot);
    }
    return job_status(req,resp,dir,state);
}
