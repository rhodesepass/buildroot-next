/* Run each test in a fresh working directory on the host or on D1s. */
#define main epnfiles_main
#include "epnfiles.c"
#undef main
#include <assert.h>

static size_t list(const char *path, uint64_t *cursor, uint32_t limit, uint8_t *reply, int error)
{
    uint8_t packet[HEADER + 64] = {0};
    size_t n = strlen(path);
    assert(n <= sizeof(packet) - HEADER);
    put32(packet, MAGIC);
    packet[4] = 1;
    packet[6] = FS_LIST;
    put32(packet + 8, 1);
    put64(packet + 16, *cursor);
    put32(packet + 24, limit);
    put32(packet + 28, n);
    memcpy(packet + HEADER, path, n);
    size_t length = execute(packet, HEADER + n, reply);
    assert(get32(reply + 12) == (uint32_t)error);
    assert(length == HEADER + get32(reply + 24));
    uint64_t next = get64(reply + 16);
    if (error || length == HEADER) {
        assert(length == HEADER && next == *cursor);
    } else {
        assert(next >> 62 == 1 && next > *cursor);
        if (*cursor) assert((*cursor >> 32) == (next >> 32));
        *cursor = next;
    }
    return length - HEADER;
}

static void collect(const uint8_t *reply, size_t bytes, bool *seen)
{
    for (size_t i = 0; i < bytes; i += 10) {
        char name[9] = {0};
        unsigned id;
        const uint8_t *entry = reply + HEADER + i;
        assert(i + 10 <= bytes && entry[0] == 8 && !entry[1]);
        memcpy(name, entry + 2, 8);
        assert(sscanf(name, "item%4u", &id) == 1 && id < 351 && !seen[id]);
        seen[id] = true;
    }
}

int main(void)
{
    char name[64];
    uint8_t reply[1948];
    uint64_t cursor = 0;
    bool seen[351] = {false};
    assert(!mkdir("listing", 0700) && !mkdir("different", 0700));
    assert(!list("listing", &cursor, 1916, reply, 0));
    for (int i = 0; i < 351; i++) {
        snprintf(name, sizeof(name), "listing/item%04d", i);
        assert(!mkdir(name, 0700));
    }
    list("listing", &cursor, 9, reply, EMSGSIZE);
    assert(list("listing", &cursor, 1916, reply, 0) == 1910 && (uint32_t)cursor == 191);
    uint64_t first = cursor;
    snprintf(name, sizeof(name), "listing/%.8s", reply + HEADER + 2);
    collect(reply, 1910, seen);
    assert(list("listing", &cursor, 1916, reply, 0) == 1600 && (uint32_t)cursor == 351);
    collect(reply, 1600, seen);
    assert(!list("listing", &cursor, 1916, reply, 0));
    puts("PASS 351 unique entries in two pages, short buffer and EOF");

    uint64_t invalid = first + 1000;
    list("listing", &invalid, 1916, reply, ESTALE);
    list("different", &first, 1916, reply, ESTALE);
    assert(!rename(name, "listing/replaced"));
    list("listing", &first, 1916, reply, ESTALE);
    assert(!rmdir("listing/replaced"));
    list("listing", &first, 1916, reply, ESTALE);
    cursor = 191;
    list("listing", &cursor, 1916, reply, ESTALE);
    puts("PASS stale cursor after rename, deletion, wrong directory and bad offset");

    memset(seen, 0, sizeof(seen));
    cursor = 0;
    assert(list("listing", &cursor, 1916, reply, 0) == 1910);
    collect(reply, 1910, seen);
    assert(list("listing", &cursor, 1916, reply, 0) == 1590 && (uint32_t)cursor == 350);
    collect(reply, 1590, seen);
    assert(!list("listing", &cursor, 1916, reply, 0));
    for (int i = 0; i < 351; i++) {
        char path[64];
        snprintf(path, sizeof(path), "listing/item%04d", i);
        assert(seen[i] == (strcmp(name, path) != 0));
        if (seen[i]) assert(!rmdir(path));
    }
    assert(!rmdir("listing") && !rmdir("different"));
    puts("PASS refreshed 350 remaining entries exactly once");
    return 0;
}
