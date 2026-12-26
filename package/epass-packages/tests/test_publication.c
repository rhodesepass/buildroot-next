/* Test the real generation swap on a disposable filesystem. No mounting, APK
 * installation or service operations. Link with -ffunction-sections --gc-sections. */
#define _GNU_SOURCE
#include <assert.h>
#include <sys/syscall.h>
#include <sys/wait.h>
#include "../src/packages.h"
#undef RUN
#define RUN "run"

enum fault { OK, LINK, JSON, STALE, EXCHANGE, BEFORE, AFTER };
static enum fault fault;
static int test_rename(const char *from,const char *to)
{
    if (fault==JSON && !strcmp(to,RUN "/.next-live/catalog.json")) {
        errno=EIO;
        return -1;
    }
    return rename(from,to);
}
static int test_symlink(const char *from,const char *to)
{
    if (fault==LINK && !strcmp(to,RUN "/.next-live/usb")) {
        errno=EIO;
        return -1;
    }
    return symlink(from,to);
}
static int test_exchange(long call,int a,const char *from,int b,const char *to,int flags)
{
    assert(call==SYS_renameat2 && !strcmp(to,LIVE));
    if (fault==BEFORE) _exit(61);
    if (fault==EXCHANGE) { errno=EIO; return -1; }
    int rc=syscall(call,a,from,b,to,flags);
    if (fault==AFTER) { assert(!rc); _exit(62); }
    return rc;
}
static json_int_t test_mount(void) { return fault==STALE ? 102 : 101; }

#define rename test_rename
#include "../src/common.c"
#include "../src/metadata.c"
#include "../src/icons.c"
#define mount_id test_mount
#define symlink test_symlink
#define syscall test_exchange
#include "../src/catalog.c"
#undef syscall
#undef symlink
#undef mount_id
#undef rename

static const char *ids[]={"drm_app","usb","quick_start"};
static json_t *catalog(const char *path)
{
    json_t *items=json_array();
    for (size_t i=0;i<3;i++) {
        json_t *row=json_pack("{s:s,s:s,s:s,s:b}","id",ids[i],"path",path,
                              "kind",i==2?"app":"component","selected",1);
        if (i==2) put(row,"icon","icon.png");
        assert(row && !json_array_append_new(items,row));
    }
    return json_pack("{s:o}","items",items);
}

static void check(const char *expected)
{
    json_auto_t *cat=json_load_file(CATALOG,JSON_REJECT_DUPLICATES,NULL);
    json_t *items=json_object_get(cat,"items");
    assert(json_array_size(items)==3);
    char path[PATHBUF],actual[PATHBUF];
    for (size_t i=0;i<3;i++) {
        json_t *row=json_array_get(items,i);
        assert(!strcmp(str(row,"path"),expected));
        snprintf(path,sizeof(path),LIVE "/%s",ids[i]);
        ssize_t n=readlink(path,actual,sizeof(actual));
        assert(n>0 && (size_t)n==strlen(expected) && !memcmp(actual,expected,n));
        assert(!access(path,F_OK));
    }
    const char *digest=str(json_array_get(items,2),"iconVersion");
    snprintf(path,sizeof(path),ICON_DIR "/%s",digest);
    assert(strlen(digest)==64 && !access(path,F_OK));
}

static void publish(const char *version,enum fault mode)
{
    json_auto_t *cat=catalog(version);
    fault=mode;
    int err=publish_snapshot(cat,json_object_get(cat,"items"),101);
    assert(err==(mode==OK ? 0 : mode==STALE ? ESTALE : EIO));
}

int main(int argc,char **argv)
{
    char info[]="bmc_slot=ota_0\nbmc_layout=2\nbmc_slot_size=1966080\n";
    FILE *stream=fmemopen(info,sizeof(info)-1,"r");
    json_auto_t *fw=json_object();
    assert(stream);
    import_bootinfo(fw,stream);
    fclose(stream);
    assert(!strcmp(str(fw,"bmc_slot"),"ota_0"));
    assert(json_integer_value(json_object_get(fw,"bmc_layout"))==2);
    assert(json_integer_value(json_object_get(fw,"bmc_slot_size"))==1966080);
    char legacy[]="bmc_slot=ota_1\nbmc_slot_size=0x180000\n";
    stream=fmemopen(legacy,sizeof(legacy)-1,"r");
    assert(stream);
    json_object_clear(fw);
    import_bootinfo(fw,stream);
    fclose(stream);
    assert(json_object_size(fw)==1 && !strcmp(str(fw,"bmc_slot"),"ota_1"));
    assert(argc==3 && !mkdir(RUN,0700) && !mkdir(LIVE,0700));
    json_auto_t *meta=json_object();
    put(meta,"package","epass-test");
    assert(!app_metadata(meta,argv[1]) && !strcmp(str(meta,"uuid"),argv[2]));
    puts("extracted payload UUID matches the feed");
    /* Migrate an existing ordinary catalog without changing its contents. */
    char *previous=realpath("old",NULL), *next=realpath("new",NULL);
    assert(previous && next);
    json_auto_t *old=catalog(previous);
    json_t *items=json_object_get(old,"items");
    catalog_icons(items);
    assert(!atomic_json(CATALOG,old,false));
    char path[PATHBUF],old_icon[PATHBUF];
    snprintf(old_icon,sizeof(old_icon),ICON_DIR "/%s",str(json_array_get(items,2),"iconVersion"));
    for (size_t i=0;i<3;i++) {
        snprintf(path,sizeof(path),LIVE "/%s",ids[i]);
        assert(!symlink(previous,path));
    }
    check(previous);
    for (enum fault mode=LINK;mode<=EXCHANGE;mode++) {
        publish(next,mode);
        check(previous);
        printf("publication fault %d preserved all links, catalog and old icon\n", mode);
    }
    for (enum fault mode=BEFORE;mode<=AFTER;mode++) {
        pid_t child=fork();
        assert(child>=0);
        if (!child) { publish(next,mode); _exit(1); }
        int status;
        assert(waitpid(child,&status,0)==child && WIFEXITED(status));
        assert(WEXITSTATUS(status)==(mode==BEFORE ? 61 : 62));
        check(mode==BEFORE ? previous : next);
    }
    publish(next,OK);
    check(next);
    assert(access(old_icon,F_OK) && errno==ENOENT);
    assert(access(CANDIDATE,F_OK) && errno==ENOENT);
    json_auto_t *live=read_json(SNAPSHOT);
    assert(live && json_object_get(live,"items"));
    free(previous);
    free(next);
    puts("interrupt before and after exchange, retry and pruning passed");
}
