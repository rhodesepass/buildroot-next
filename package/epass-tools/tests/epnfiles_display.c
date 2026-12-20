/* Exercise the EFS handler and its child processes without invoking the UI. */
#define execv test_execv
#define main epnfiles_entry
#include "epnfiles.c"
#undef main
#undef execv
#include <assert.h>

static int trace_fd;
static char reject;

int test_execv(const char *program, char *const args[])
{
    char action = '?';
    if (!strcmp(program, "/usr/bin/epass-remote-disp") &&
        !strcmp(args[0], "epass-remote-disp") && args[1] && args[2] && !args[3] &&
        !strcmp(args[2], "a00123bc")) {
        if (!strcmp(args[1], "--prepare-wifi")) action = 'P';
        if (!strcmp(args[1], "--cancel-wifi")) action = 'C';
    } else if (!strcmp(program, EPASSCTL_PATH) && !strcmp(args[0], "epassctl") &&
               args[1] && !strcmp(args[1], "app") && args[2] && !strcmp(args[2], "exit") &&
               args[3] && !strcmp(args[3], "6") && !args[4]) {
        action = 'E';
    }
    if (write(trace_fd, &action, 1) != 1) _exit(126);
    _exit(action == '?' || action == reject);
}

static void check(const char *name, unsigned offset, bool stdio, char fail, int error, const char *calls)
{
    uint8_t in[128] = {0}, out[FRAME];
    size_t n = strlen(name);
    put32(in, MAGIC);
    in[4] = 1;
    in[6] = FS_WIFI_DISPLAY;
    put32(in + 8, 1);
    put64(in + 16, offset);
    put32(in + 28, n);
    memcpy(in + HEADER, name, n);
    stdio_mode = stdio;
    reject = fail;
    int fds[2];
    assert(!pipe(fds));
    trace_fd = fds[1];
    assert(execute(in, HEADER + n, out) == HEADER);
    assert(get32(out + 12) == (uint32_t)error);
    close(trace_fd);
    char observed[8] = {0};
    assert(read(fds[0], observed, sizeof(observed)) == (ssize_t)strlen(calls));
    assert(!strcmp(observed, calls));
    close(fds[0]);
}

int main(void)
{
    const char *name = "/managed/a00123bc";
    check("/", 0, false, 0, EINVAL, "");
    check("/managed/00000000", 0, false, 0, EINVAL, "");
    check("/managed/a00123bC", 0, false, 0, EINVAL, "");
    check("/managed/a00123bc/", 0, false, 0, EINVAL, "");
    check(name, 1, false, 0, EINVAL, "");
    check(name, 0, true, 0, EINVAL, "");
    check(name, 0, false, 'P', EIO, "P");
    check(name, 0, false, 'E', EIO, "PEC");
    check(name, 0, false, 0, 0, "PE");
    puts("PASS managed path, transport, receiver refusal, menu rollback and handoff");
    return 0;
}
