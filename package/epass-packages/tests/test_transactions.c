/* cc -Wall -Wextra -Werror test_transactions.c -ljansson -o test_transactions
 * Run each case in an empty temporary directory. */
#define _GNU_SOURCE
#include <assert.h>
#include "../src/packages.h"
#undef RUN
#undef STATE
#undef NAND
#undef BUILTINS
#define RUN "run"
#define STATE "state"
#define NAND "nand"
#define BUILTINS "rom.json"
#undef SD_LOCK
#define SD_LOCK RUN "/sdmount.lock"
#define JOB "12345678123456781234567812345678"
#define STATUS QUEUE "/" JOB "/status.json"
#define sync() ((void)0)
#define execute unused_execute
#include "../src/common.c"
#undef execute
#define sleep(n) ((void)(n))
#include "../src/staging.c"
static int clear_marker(const char *path);
static FILE *service_pidfile(const char *path,const char *mode);
#define unlink clear_marker
#define fopen service_pidfile
#include "../src/install.c"
#undef fopen
#undef unlink

enum fault { OK, REFRESH, MISSING, START, REINSTALL, REMOVE, WRONG_REMOVE, CLEAR, PRECHECK,
             STOP_FAILED, START_FAILED, VERIFY_FAILED, REFRESH_FAILED, REMOVE_CLEAR, INSTALL,
             EARLY_REFRESH, WRONG_SELECTION, LOST_MARKER, USB_CLEAR, UI_CLEAR, MARKER_FAILED };
static enum fault mode;
static const char *const failure_stage[MARKER_FAILED+1]={
    [STOP_FAILED]="stop", [START_FAILED]="start", [VERIFY_FAILED]="verify",
    [REFRESH_FAILED]="refresh", [WRONG_SELECTION]="verify", [MARKER_FAILED]="marker"
};
static int adds, deletes, starts, stops, checks, fallback;
static bool db=true, changed;
static enum { NONE, ROM, CANDIDATE } live=ROM, running=ROM;
static const char *component, *package_name;
static char marker_path[128];

static bool fail_clear(void)
{
    return failure_stage[mode] || mode==CLEAR || mode==REMOVE_CLEAR ||
           mode==LOST_MARKER || mode==USB_CLEAR || mode==UI_CLEAR;
}

static FILE *service_pidfile(const char *path,const char *flags)
{
    assert(!strcmp(path,mode==USB_CLEAR ? "/var/run/usb_aio.pid" : "/var/run/epass_app.pid"));
    assert(!strcmp(flags,"r") && fallback && live==ROM && running==ROM);
    if (mode==UI_CLEAR) {
        int fd=open(SD_LOCK,O_RDWR);
        assert(fd>=0 && !flock(fd,LOCK_EX|LOCK_NB));
        close(fd);
    }
    checks++;
    return fopen("child.pid",flags);
}

static int clear_marker(const char *path)
{
    assert(!strcmp(path,marker_path));
    assert(running==live && running==(db ? CANDIDATE : ROM));
    if (mode==LOST_MARKER || mode==MARKER_FAILED) {
        assert(!unlink(path));
        if (mode==MARKER_FAILED) assert(!rename(NAND,"unavailable"));
    }
    if (fail_clear()) { errno=EIO; return -1; }
    return unlink(path);
}

static json_t *record(void)
{
    return json_pack("{s:s,s:s,s:s,s:s,s:s}", "id",component,"kind","component",
                     "package",package_name,"version","2-r1","source","nand");
}

json_t *installed(const char *root, json_t *rom)
{
    (void)root; (void)rom;
    return db ? json_pack("[o]",record()) : json_array();
}
bool valid_rom(json_t *rom) { return rom!=NULL; }
bool newer(const char *v, const char *old) { (void)v; (void)old; return false; }
bool selected_override(json_t *row,json_t *builtin) { (void)row; (void)builtin; return false; }
int set_override(json_t *row,json_t *builtin,bool enabled)
{ (void)row; (void)builtin; (void)enabled; return 0; }
int package_record(json_t *r,const char *a,const char *b,const char *c,json_t *d,json_t *f)
{
    (void)a; (void)b; (void)c; (void)d; (void)f;
    json_auto_t *row=record();
    return json_object_update(r,row);
}

int refresh(void)
{
    assert(!access(marker_path,F_OK));
    if (mode==EARLY_REFRESH) return EIO;
    if (changed) {
        fallback++;
        assert(running==(mode==STOP_FAILED ? CANDIDATE : NONE));
        if (mode==REFRESH_FAILED) return ENOSPC;
        if (mode==WRONG_SELECTION) return 0;
    }
    live=ROM;
    json_auto_t *list=json_pack("{s:[{s:s,s:s,s:b}]}","items","id",component,"source","rom","selected",1);
    return atomic_json(SNAPSHOT,list,false);
}

int refresh_candidate(const char *pending)
{
    assert(!strcmp(pending,marker_path) && !access(marker_path,F_OK));
    if (mode==REFRESH) return EIO;
    live=db ? CANDIDATE : ROM;
    json_auto_t *list=json_pack("{s:o}", "items",
        (db && mode!=MISSING) || mode==WRONG_REMOVE ? json_pack("[o]",record()) : json_array());
    return atomic_json(SNAPSHOT,list,false);
}

int execute(char **out,const char *const a[])
{
    if (!strcmp(a[0],APK)) {
        if (!strcmp(a[3],"extract")) {
            char dir[512];
            snprintf(dir,sizeof(dir),"%s/components/%s",a[5],component);
            assert(!mkdirs(dir));
            strcat(dir,"/tool");
            return close(open(dir,O_CREAT|O_WRONLY,0700));
        }
        if (out) { *out=strdup("{\"info\":{}}"); return 0; }
        if (!strcmp(a[11],"del")) {
            assert(!access(marker_path,F_OK));
            deletes++; changed=true; db=false; return 0;
        }
        assert(!strcmp(a[11],"add") && !strcmp(a[14],db ? "--reinstall" : "--upgrade"));
        if (a[17]) return mode==PRECHECK ? EIO : 0;
        assert(!access(marker_path,F_OK));
        adds++; changed=true; db=true;
        return mode==REINSTALL ? EIO : 0;
    }
    if (!strcmp(a[0],"/bin/rm")) return 0;
    if (!strcmp(a[0],"/bin/pidof")) {
        assert(!strcmp(a[1],"app_720"));
        if (out) assert(asprintf(out,"%d\n",getpid())>0);
        return 0;
    }
    assert(!strcmp(a[0],!strcmp(component,"usb") ? "/etc/init.d/S99usbaio" :
                        !strcmp(component,"drm_app") ? "/etc/init.d/S01app" : "/etc/init.d/S98epnfiles"));
    if (!strcmp(a[1],"start")) {
        assert(!access(marker_path,F_OK));
        starts++;
        if (mode==START_FAILED && fallback) return EBUSY;
        /* Like the init script, a repeated start cannot replace a live PID.
         * Also model a failed start that already spawned the candidate. */
        if (running==NONE) running=mode==VERIFY_FAILED && fallback ? CANDIDATE : live;
        return mode==START && starts==1 ? EIO : 0;
    }
    if (!strcmp(a[1],"verify")) {
        assert(fallback && live==ROM && !access(marker_path,F_OK));
        checks++;
        return running==live ? 0 : ESTALE;
    }
    assert(!strcmp(a[1],"stop"));
    stops++;
    if (changed) {
        assert(!fallback && running==live);
        assert(!access(marker_path,F_OK)==(mode!=LOST_MARKER && mode!=MARKER_FAILED));
        if (mode==STOP_FAILED) return EBUSY;
    }
    running=NONE;
    return 0;
}

static void check_poll(json_t *expected)
{
    json_auto_t *poll=json_pack("{s:s,s:s}","action","poll","job",JOB);
    json_auto_t *result=json_object();
    assert(!manage(poll,result) && json_equal(result,expected));
}

int main(int argc,char **argv)
{
    assert(argc==2);
    mode=atoi(argv[1]);
    assert(mode<=MARKER_FAILED);
    component=mode==USB_CLEAR ? "usb" : mode==UI_CLEAR ? "drm_app" : "files";
    package_name=mode==USB_CLEAR ? "epass-usb" : mode==UI_CLEAR ? "epass-drm-app" : "epass-files";
    snprintf(marker_path,sizeof(marker_path),NAND "/.pending-%s",component);
    bool remove=mode==REMOVE || mode==WRONG_REMOVE || mode==REMOVE_CLEAR;
    db=mode!=INSTALL && mode!=CLEAR;
    assert(!mkdirs(LIVE) && !mkdirs(NAND "/lib/apk/db") && !mkdirs(QUEUE "/" JOB));
    json_auto_t *rom=json_pack("{s:[o]}","items",record());
    assert(!atomic_json(NAND "/lib/apk/db/installed",rom,false));
    assert(!atomic_json(BUILTINS,rom,false));
    assert(!atomic_json(QUEUE "/" JOB "/image.eppk",rom,false));
    json_auto_t *req=json_pack("{s:s,s:s,s:s,s:s}", "storage","nand","job",JOB,
                               "action",remove?"remove":db?"repair":"install","id",component);
    if (mode==UI_CLEAR || mode==USB_CLEAR) {
        if (mode==UI_CLEAR) {
            if (getpgrp()==1) assert(!setpgid(0,0));
            json_object_set_new(req,"localMount",json_integer(1));
        }
        assert(!mkdirs(mode==UI_CLEAR ? LIVE "/drm_app" : LIVE "/usb"));
        assert(!symlink("/proc/self/exe",mode==UI_CLEAR ? LIVE "/drm_app/app_720" : LIVE "/usb/usb_aio_handler"));
        FILE *f=fopen("child.pid","w");
        assert(f && fprintf(f,"%d\n",mode==UI_CLEAR ? getpgrp() : getpid())>0 && !fclose(f));
    }
    assert(!worker(req,STATUS));
    json_auto_t *s=read_json(STATUS);
    check_poll(s);
    int err=json_integer_value(json_object_get(s,"error"));
    bool success=mode==OK || mode==REMOVE || mode==INSTALL;
    json_t *active=json_object_get(s,"activated");
    assert(json_is_false(json_object_get(s,"pending")) && (err==0)==success);
    if (mode==PRECHECK) {
        assert(!active && !json_object_get(s,"applied") && !json_object_get(s,"verified"));
        assert(!adds && !deletes && !stops && !starts && !checks && !fallback && access(marker_path,F_OK));
        puts("precheck failed before activation");
        return 0;
    }
    if (mode==EARLY_REFRESH) {
        assert(err==EIO && !active && !adds && !deletes && !json_object_get(s,"applied"));
        assert(yes(s,"refreshFailed") && yes(s,"recoveryRequired") && !access(marker_path,F_OK));
        assert(stops==1 && starts==1 && !checks && running==ROM);
        return 0;
    }
    if (mode==MARKER_FAILED) {
        assert(err==EIO && json_is_false(active) && yes(s,"applied") && yes(s,"verified"));
        assert(yes(s,"recoveryRequired") && yes(s,"markerFailed") && yes(s,"rollbackFailed"));
        assert(!strcmp(str(s,"rollbackStage"),"marker") && strstr(str(s,"message"),"未能保留"));
        assert(stops==2 && starts==1 && !fallback && !checks && running==NONE);
        return 0;
    }
    bool rollback_failed=failure_stage[mode]!=NULL;
    bool activating=mode==START || fail_clear();
    bool blocked=mode==STOP_FAILED || mode==REFRESH_FAILED || mode==WRONG_SELECTION;
    assert(!access(marker_path,F_OK)==!success);
    if (!success) {
        json_auto_t *marker=read_json(marker_path);
        assert(json_equal(marker,req));
    }
    assert(yes(s,"applied")== (mode!=REINSTALL));
    assert(success ? json_is_true(active) : activating ? json_is_false(active) : !active);
    assert(yes(s,"recoveryRequired")==!success);
    assert(yes(s,"verified")== (success || activating));
    assert(fallback==!success && stops==1+activating);
    assert(starts==1+(activating && !blocked));
    assert(checks==(activating && (!rollback_failed || mode==VERIFY_FAILED)));
    assert(deletes==remove && adds==!remove && db==!remove);
    assert(yes(s,"refreshFailed")== (mode==REFRESH_FAILED));
    assert(yes(s,"rollbackFailed")==rollback_failed);
    assert(live==((success && !remove) || mode==REFRESH_FAILED || mode==WRONG_SELECTION ? CANDIDATE : ROM));
    assert(running==(mode==STOP_FAILED || mode==VERIFY_FAILED ? CANDIDATE :
                     mode==START_FAILED || blocked ? NONE : live));
    if (rollback_failed) {
        assert(!strcmp(str(s,"rollbackStage"),failure_stage[mode]));
        assert(strstr(str(s,"message"),"回退失败") && strstr(str(s,"message"),"候选版本可能仍在运行"));
    } else if (activating && !remove) {
        assert(strstr(str(s,"message"),"已回退并核验") && !json_object_get(s,"rollbackStage"));
    }
    if (activating && !remove) {
        assert(strstr(str(s,"message"),"包已写入") && strstr(str(s,"message"),"保留待处理标记"));
        assert(strstr(str(s,"message"),"检查目录和服务") && strstr(str(s,"message"),"修复"));
    }
    if (remove && !success) assert(strstr(str(s,"message"),"勿重复移除"));
    if (!success && mode!=REINSTALL) assert(strstr(str(s,"message"),"已"));
    printf("mode=%d err=%d db=%d applied=%d verified=%d active=%s fallback=%d\n",
           mode,err,db,yes(s,"applied"),yes(s,"verified"),active?(success?"true":"false"):"absent",fallback);
    if (activating) assert(err==EIO);
    if (activating && !remove) {
        int before=starts, verified=checks;
        changed=false;
        mode=OK;
        assert(!mkdirs(QUEUE "/y") && !atomic_json(QUEUE "/y/image.eppk",rom,false));
        put(req,"job","y");
        put(req,"action","repair");
        assert(!worker(req,"repair.json"));
        json_auto_t *fixed=read_json("repair.json");
        assert(json_integer_value(json_object_get(fixed,"error"))==0 && access(marker_path,F_OK));
        assert(json_is_true(json_object_get(fixed,"activated")) && !yes(fixed,"recoveryRequired"));
        assert(adds==2 && stops==3 && starts==before+1 && checks==verified);
        assert(live==CANDIDATE && running==CANDIDATE);
        check_poll(s);
        puts("same-version repair activated and cleared marker");
    }
}
