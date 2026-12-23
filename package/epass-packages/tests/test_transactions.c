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
#define MARKER NAND "/.pending-usb"
#define sync() ((void)0)
#define execute unused_execute
#include "../src/common.c"
#undef execute
#define sleep(n) ((void)(n))
#include "../src/staging.c"
static int clear_marker(const char *path);
#define unlink clear_marker
#include "../src/install.c"
#undef unlink

enum fault { OK, REFRESH, MISSING, START, REINSTALL, REMOVE, WRONG_REMOVE, CLEAR, PRECHECK };
static enum fault mode;
static int adds, deletes, starts, stops, fallback;
static bool db=true;

static int clear_marker(const char *path)
{
    assert(!strcmp(path,MARKER));
    if (mode==CLEAR) { errno=EIO; return -1; }
    return unlink(path);
}

static json_t *record(void)
{
    return json_pack("{s:s,s:s,s:s,s:s,s:s}", "id","usb","kind","component",
                     "package","epass-usb","version","2-r1","source","nand");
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
    assert(!access(MARKER,F_OK));
    if (adds || deletes) fallback++;
    return 0;
}

int refresh_candidate(const char *pending)
{
    assert(!strcmp(pending,MARKER) && !access(MARKER,F_OK));
    if (mode==REFRESH) return EIO;
    json_auto_t *list=json_pack("{s:o}", "items",
        (db && mode!=MISSING) || mode==WRONG_REMOVE ? json_pack("[o]",record()) : json_array());
    return atomic_json(SNAPSHOT,list,false);
}

int execute(char **out,const char *const a[])
{
    if (!strcmp(a[0],APK)) {
        if (!strcmp(a[3],"extract")) {
            char dir[512];
            snprintf(dir,sizeof(dir),"%s/components/usb",a[5]);
            assert(!mkdirs(dir));
            strcat(dir,"/tool");
            return close(open(dir,O_CREAT|O_WRONLY,0700));
        }
        if (out) { *out=strdup("{\"info\":{}}"); return 0; }
        if (!strcmp(a[11],"del")) {
            assert(!access(MARKER,F_OK));
            deletes++; db=false; return 0;
        }
        assert(!strcmp(a[11],"add") && !strcmp(a[14],"--reinstall"));
        if (a[17]) return mode==PRECHECK ? EIO : 0;
        assert(!access(MARKER,F_OK));
        adds++;
        return mode==REINSTALL ? EIO : 0;
    }
    if (!strcmp(a[0],"/bin/rm")) return 0;
    assert(!strcmp(a[0],"/etc/init.d/S99usbaio"));
    if (!strcmp(a[1],"start")) {
        assert(!access(MARKER,F_OK));
        starts++;
        return mode==START && starts==1 ? EIO : 0;
    }
    stops++;
    return 0;
}

int main(int argc,char **argv)
{
    assert(argc==2);
    mode=atoi(argv[1]);
    bool remove=mode==REMOVE || mode==WRONG_REMOVE;
    assert(!mkdirs(LIVE) && !mkdirs(NAND "/lib/apk/db") && !mkdirs(QUEUE "/x"));
    json_auto_t *rom=json_pack("{s:[o]}","items",record());
    assert(!atomic_json(NAND "/lib/apk/db/installed",rom,false));
    assert(!atomic_json(BUILTINS,rom,false));
    assert(!atomic_json(QUEUE "/x/image.eppk",rom,false));
    json_auto_t *req=json_pack("{s:s,s:s,s:s,s:s}", "storage","nand","job","x",
                               "action",remove?"remove":"repair","id","usb");
    assert(!worker(req,"result.json"));
    json_auto_t *s=read_json("result.json");
    int err=json_integer_value(json_object_get(s,"error"));
    bool success=mode==OK || mode==REMOVE;
    json_t *active=json_object_get(s,"activated");
    assert(json_is_false(json_object_get(s,"pending")) && (err==0)==success);
    if (mode==PRECHECK) {
        assert(!active && !json_object_get(s,"applied") && !json_object_get(s,"verified"));
        assert(!adds && !deletes && !stops && !starts && !fallback && access(MARKER,F_OK));
        puts("precheck failed before activation");
        return 0;
    }
    bool activating=mode==START || mode==CLEAR;
    assert(!access(MARKER,F_OK)==!success);
    assert(yes(s,"applied")== (mode!=REINSTALL));
    assert(success ? json_is_true(active) : activating ? json_is_false(active) : !active);
    assert(yes(s,"recoveryRequired")==!success);
    assert(yes(s,"verified")== (success || activating));
    assert(fallback==!success && stops==1 && starts==1+activating);
    assert(deletes==remove && adds==!remove && db==!remove);
    if (!success && mode!=REINSTALL) assert(strstr(str(s,"message"),"已"));
    printf("mode=%d err=%d db=%d applied=%d verified=%d active=%s fallback=%d\n",
           mode,err,db,yes(s,"applied"),yes(s,"verified"),active?(success?"true":"false"):"absent",fallback);
    if (activating) {
        assert(err==EIO);
        mode=OK;
        assert(!mkdirs(QUEUE "/y") && !atomic_json(QUEUE "/y/image.eppk",rom,false));
        put(req,"job","y");
        assert(!worker(req,"repair.json"));
        json_auto_t *fixed=read_json("repair.json");
        assert(json_integer_value(json_object_get(fixed,"error"))==0 && access(MARKER,F_OK));
        assert(json_is_true(json_object_get(fixed,"activated")) && !yes(fixed,"recoveryRequired"));
        assert(adds==2 && stops==2 && starts==3);
        puts("same-version repair activated and cleared marker");
    }
}
