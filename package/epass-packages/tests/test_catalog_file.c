/* cc -Iboard/rhodesisland/epass-next/src test_catalog_file.c -o catalog_file
 * Run once in an empty temporary directory. */
#define EPASS_TEST_VOLUME "."
#define EPASS_CATALOG_PATH "run/catalog.json"
#define main epnfiles_entry
#include "epnfiles.c"
#undef main
#include <assert.h>

static size_t request(unsigned op, const char *name, uint8_t *out)
{
    uint8_t in[128] = {0};
    put32(in, MAGIC);
    in[4] = 1;
    in[6] = op;
    put32(in + 8, 1);
    put32(in + 24, op == FS_STAT ? 0 : 96);
    put32(in + 28, strlen(name));
    memcpy(in + HEADER, name, strlen(name));
    size_t size = execute(in, HEADER + strlen(name), out);
    assert(!get32(out + 12));
    return size - HEADER;
}

static void check(const char *text)
{
    uint8_t reply[128];
    assert(request(FS_STAT, EPASS_CATALOG_PATH, reply) == 20);
    assert(S_ISREG(get32(reply + HEADER + 16)));
    assert(get64(reply + HEADER) == strlen(text));
    assert(request(FS_READ, EPASS_CATALOG_PATH, reply) == strlen(text));
    assert(!memcmp(reply + HEADER, text, strlen(text)));
}

int main(void)
{
    assert(!mkdir("run", 0700) && !mkdir("run/live", 0700));
    const char data[] = "{\"schema\":3,\"items\":[]}";
    int fd = open(EPASS_CATALOG_PATH, O_CREAT | O_EXCL | O_WRONLY, 0600);
    assert(fd >= 0 && write(fd, data, sizeof(data)-1) == sizeof(data)-1 && !close(fd));
    check(data);
    assert(!rename(EPASS_CATALOG_PATH, "run/live/catalog.json"));
    assert(!symlink("live/catalog.json", EPASS_CATALOG_PATH));
    check(data);
    uint8_t reply[128];
    assert(!symlink("live/catalog.json", "run/other"));
    assert(request(FS_STAT, "run/other", reply) == 20 && S_ISLNK(get32(reply + HEADER + 16)));
    assert(!unlink(EPASS_CATALOG_PATH) && !symlink("other", EPASS_CATALOG_PATH));
    assert(request(FS_STAT, EPASS_CATALOG_PATH, reply) == 20 && S_ISLNK(get32(reply + HEADER + 16)));
    puts("PASS ordinary catalog, published alias, stat/read size, unrelated links");
}
