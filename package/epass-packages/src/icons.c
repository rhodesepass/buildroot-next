#define _GNU_SOURCE
#include "packages.h"
#include "sha256.h"
#include "thumbnail.h"
#include <arpa/inet.h>
#include <dirent.h>

#define ICON_DIR RUN "/icons"
#define MAX_SOURCE (512 * 1024)
#define MAX_THUMB (64 * 1024)

static int open_icon(const char *base, const char *icon)
{
    if (!*icon || icon[0]=='/' || strlen(icon)>=PATHBUF) return -1;
    char relative[PATHBUF];
    strcpy(relative,icon);
    int fd=open(base,O_RDONLY|O_DIRECTORY|O_NOFOLLOW|O_CLOEXEC);
    char *rest=relative;
    while (fd>=0 && rest) {
        char *part=strsep(&rest,"/");
        int next=-1;
        if (*part && strcmp(part,".") && strcmp(part,".."))
            next=openat(fd,part,O_RDONLY|O_NOFOLLOW|O_CLOEXEC|O_NONBLOCK|(rest?O_DIRECTORY:0));
        close(fd);
        fd=next;
    }
    return fd;
}

/* Preserve transparency on small app icons. Larger images share the operator decoder. */
static bool small_png(const unsigned char *data, size_t size)
{
    if (size<24 || size>16384 || memcmp(data,"\x89PNG\r\n\x1a\n",8)) return false;
    uint32_t dims[2];
    memcpy(dims,data+16,sizeof(dims));
    return ntohl(dims[0])<=128 && ntohl(dims[1])<=128;
}

static void publish_icon(json_t *row)
{
    int fd=open_icon(str(row,"path"),str(row,"icon"));
    if (fd<0) return;
    struct stat st;
    unsigned char *data=NULL;
    char *thumb=NULL;
    size_t length=0;
    if (fstat(fd,&st) || !S_ISREG(st.st_mode) || st.st_size<=0 || st.st_size>MAX_SOURCE) goto out;
    length=st.st_size;
    data=malloc(length);
    if (!data || read(fd,data,length)!=(ssize_t)length) goto out;
    if (!small_png(data,length)) {
        size_t size=0;
        FILE *stream=open_memstream(&thumb,&size);
        if (!stream) goto out;
        int rc=operator_thumbnail(data,length,stream);
        if (fclose(stream) || rc || !size || size>MAX_THUMB) goto out;
        length=size;
    }
    const void *bytes=thumb ? (void *)thumb : (void *)data;
    unsigned char digest[32];
    char hex[65],path[160];
    sha256(bytes,length,digest);
    for (int j=0;j<32;j++) sprintf(hex+2*j,"%02x",digest[j]);
    snprintf(path,sizeof(path),ICON_DIR "/%s",hex);
    if (access(path,F_OK)) {
        char tmp[]=ICON_DIR "/.thumb-XXXXXX";
        int dest=mkstemp(tmp);
        if (dest<0) goto out;
        bool ok=write(dest,bytes,length)==(ssize_t)length;
        if (close(dest) || !ok || rename(tmp,path)) { unlink(tmp); goto out; }
    }
    put(row,"iconVersion",hex);
out:
    close(fd);
    free(data);
    free(thumb);
}

void catalog_icons(json_t *items)
{
    if (mkdirs(ICON_DIR)) return;
    size_t i;
    json_t *row;
    EACH(items,i,row) {
        if (!*str(row,"icon") || !strcmp(str(row,"state"),"repair")) continue;
        publish_icon(row);
    }
}

/* A failed scan must never invalidate the currently published catalog. */
void prune_icons(json_t *items)
{
    json_auto_t *used=json_object();
    if (!used) return;
    size_t i;
    json_t *row;
    EACH(items,i,row) {
        const char *digest=str(row,"iconVersion");
        if (*digest && json_object_set_new(used,digest,json_true())) return;
    }
    DIR *dir=opendir(ICON_DIR);
    if (!dir) return;
    struct dirent *entry;
    while ((entry=readdir(dir))) {
        if (strlen(entry->d_name)==64 && !json_object_get(used,entry->d_name))
            unlinkat(dirfd(dir),entry->d_name,0);
    }
    closedir(dir);
}
