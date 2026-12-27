"""Compile patched driver functions against fault injectors. All I/O is local."""
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile

board = Path(__file__).resolve().parents[1]
driver = (Path(sys.argv[1]) / 'drivers/power/supply/epass_bmc.c').read_text()
tool = (board / 'src/epnbmc.c').read_text()


def function(source, name):
    start = source.index(name)
    return source[start:source.index('\n}', start)+2] + '\n'


source = r"""
#define _GNU_SOURCE
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <unistd.h>
#include <errno.h>
#include <fcntl.h>
#include <time.h>
#include <signal.h>
#include <inttypes.h>
#include <string.h>
#include <sys/file.h>
#include <sys/wait.h>

typedef uint32_t u32;
static unsigned long jiffies;
#define HZ 250
#define READ_ONCE(x) (x)
#define BIT(n) (1ul << (n))
#define BMC_CONTROL 4
#define BMC_BATTERY_VALID BIT(1)
#define BMC_CHARGING BIT(2)
#define BMC_FULL BIT(3)
#define BMC_EXTERNAL_POWER BIT(4)
#define time_before(x,y) ((long)((x)-(y)) < 0)
#define time_after_eq(x,y) (!time_before(x,y))
#define mutex_lock(x)
#define mutex_unlock(x)
#define power_supply_get_drvdata(x) (x)
#define power_supply epass_bmc
enum power_supply_property {
    POWER_SUPPLY_PROP_SCOPE, POWER_SUPPLY_SCOPE_SYSTEM,
    POWER_SUPPLY_PROP_STATUS, POWER_SUPPLY_STATUS_FULL, POWER_SUPPLY_STATUS_CHARGING,
    POWER_SUPPLY_STATUS_NOT_CHARGING, POWER_SUPPLY_STATUS_DISCHARGING,
    POWER_SUPPLY_PROP_CAPACITY, POWER_SUPPLY_PROP_TIME_TO_FULL_NOW,
    POWER_SUPPLY_PROP_TIME_TO_EMPTY_NOW, POWER_SUPPLY_PROP_VOLTAGE_NOW,
};
union power_supply_propval { int intval; };
struct epass_bmc {
    unsigned long updated, sample_expires, fel_deadline;
    bool valid, stream_open, stream_close_pending;
    unsigned stream_epoch, flags, capacity, millivolts, ttf_encoded, tte_encoded;
    unsigned char rx[96];
};
static int calls;
static int bmc_exchange(struct epass_bmc *bmc, int op, const char *cmd) {
    assert(!bmc->stream_open && op == BMC_CONTROL && !strcmp(cmd, "stream-close"));
    return ++calls == 1 ? -EIO : 0;
}
static u32 get_unaligned_le32(unsigned char *p) { u32 n; memcpy(&n,p,4); return n; }
""" + function(driver, 'static bool bmc_fresh(') + function(driver, 'static int bmc_get_property(') + \
    function(driver, 'static bool fel_pending(') + function(driver, 'static void bmc_retry_stream_close(') + r"""
static void receive(struct epass_bmc *bmc, u32 ttl) {
    unsigned long started = 100;
    u32 remaining;
    memcpy(bmc->rx+60,&ttl,4);
""" + driver[driver.index('		remaining = get_unaligned_le32(bmc->rx + 60)'):driver.index('		if (op == BMC_CONTROL) {')] + r"""
}

static void check_driver(void) {
    struct epass_bmc b = {.flags=BMC_BATTERY_VALID,.tte_encoded=6282};
    union power_supply_propval v;
    jiffies = 105;
    receive(&b, 1);
    assert(bmc_get_property(&b, POWER_SUPPLY_PROP_TIME_TO_EMPTY_NOW, &v) == -ENODATA);
    receive(&b, 1000);
    assert(!bmc_get_property(&b, POWER_SUPPLY_PROP_TIME_TO_EMPTY_NOW, &v) && v.intval == 6281);
    jiffies = 350;
    assert(bmc_get_property(&b, POWER_SUPPLY_PROP_TIME_TO_EMPTY_NOW, &v) == -ENODATA);
    receive(&b, 0);
    assert(!bmc_get_property(&b, POWER_SUPPLY_PROP_TIME_TO_EMPTY_NOW, &v));
    receive(&b, 6001);
    assert(bmc_get_property(&b, POWER_SUPPLY_PROP_TIME_TO_EMPTY_NOW, &v) == -ENODATA);
    b.fel_deadline = jiffies + 1;
    assert(fel_pending(&b));
    jiffies++;
    assert(!fel_pending(&b));
    b.stream_open = b.stream_close_pending = true;
    b.stream_epoch = 1;
    bmc_retry_stream_close(&b);
    assert(!calls);
    b.stream_open = false;
    bmc_retry_stream_close(&b);
    assert(calls == 1 && b.stream_close_pending);
    bmc_retry_stream_close(&b);
    bmc_retry_stream_close(&b);
    assert(calls == 2 && !b.stream_epoch && !b.stream_close_pending);
    puts("sample expiration, FEL deadline and stream-close retry passed");
}

#define BMC_SYSFS "./"
#define EPASS_TIME_STATE "state"
static int phase, attempts;
static const char *samples[] = {"0 1 0 0 0","1 1 480 1 1735689600","0 1 0 0 0",NULL,
    "bad","1 1 345 2 1735689600","1 1 345 2 1735689600"};
static void feed(void) {
    if(!samples[phase]) { assert(!unlink("time_status")); return; }
    FILE *f=fopen("time_status","w");
    assert(f && fputs(samples[phase],f)>=0 && !fclose(f));
}
static int settime_stub(void) {
    attempts++;
    return phase == 5 ? -1 : 0;
}
static void tick(void) {
    int automatic,offset,valid;
    FILE *f = fopen("state","r");
    assert(f && fscanf(f,"%d %d %d",&valid,&automatic,&offset)==3 && !fclose(f));
    assert(valid == (phase==1 || phase==6) && offset==(phase<6 ? 480 : 345));
    if(++phase==7) {
        assert(attempts==3);
        puts("clock invalid, missing, malformed, rejected and recovered samples passed");
        exit(0);
    }
    feed();
}
#define clock_settime(...) settime_stub()
#define sleep(n) tick()
""" + function(tool,'static int publish_clock(') + function(tool,'static int sync_clock(') + r"""
#undef sleep
#define puts(text) ((void)0)
#define sync()
#define sleep(n) ((void)0)
#define execl(...) _exit(simulated)
#define setsid() 1
static int simulated;
static int set_attribute(const char *key, const char *value) {
    assert(!strcmp(key,"reboot_fel"));
    FILE *f = fopen("intent","w");
    assert(f && fputs(value,f)>=0 && !fclose(f));
    return 0;
}
#define open(path, ...) (strcmp(path, "/run/epass-fel.lock") && simulated == 2 ? -1 : 3)
#define flock(fd, operation) 0
#define dup2(a,b) (b)
""" + function(tool,'static int child_ok(pid_t child)\n{') + function(tool,'static int reboot_fel(') + r"""
#undef puts
int main(void) {
    check_driver();
    for(simulated=0;simulated<3;simulated++){
        assert(!reboot_fel());
        assert(wait(NULL)>0);
        FILE *f=fopen("intent","r");
        assert(f && fgetc(f)=='0' && !fclose(f));
    }
    puts("FEL open, exec and no-reboot cancellation passed");
    feed();
    return sync_clock();
}
"""

with tempfile.TemporaryDirectory() as directory:
    tmp = Path(directory)
    (tmp / 'power.c').write_text(source)
    output = Path(os.environ.get('TEST_BIN', tmp / 'power')).resolve()
    subprocess.run([*shlex.split(os.getenv('CC', 'cc')), '-O1', tmp / 'power.c', '-o', output], check=True)
    if 'TEST_BIN' not in os.environ:
        subprocess.run([output], cwd=tmp, timeout=10, check=True)
