import shlex
import os
from pathlib import Path
import subprocess
import tempfile
import sys

# Point at a Linux tree after application of the board patch series.
root = Path(sys.argv[1]) / 'drivers'
i=(root/'iommu/sunxi-iommu.c').read_text();dma=(root/'iommu/dma-iommu.c').read_text();sp=(root/'spi/spi-sun6i.c').read_text()
def fn(s,name):
 a=s.index(name);return s[a:s.index('\n}',a)+2]+'\n'
h=(root/'iommu/sunxi-iommu.h').read_text()
code=r"""
#include <assert.h>
#include <errno.h>
#include <string.h>
#include <stdio.h>
#include <stdint.h>
#include <stdbool.h>
typedef uint32_t u32; typedef uint64_t u64;typedef unsigned long phys_addr_t,dma_addr_t; typedef int gfp_t;
#define min(x,y) ((x)<(y)?(x):(y))
#define BIT(n) (1ul<<(n))
#define ALIGN(a,b) (((a)+(b)-1)&~((b)-1ul))
#define U32_MAX UINT32_MAX
#define mutex_lock(x)
#define mutex_unlock(x)
#define spin_lock_irqsave(x,y)
#define spin_unlock_irqrestore(x,y)
#define dma_sync_single_for_cpu(...)
#define dma_sync_single_for_device(...)
#define container_of(p,t,m) ((t*)(p))
#define WARN_ON(x) (!!(x))
#define READ_ONCE(x) (x)
"""+h[h.index('#define NUM_ENTRIES_PDE'):h.index('/* IO virtual address helpers */')]+r"""
struct sunxi_iommu_quirks {bool has_prefetch_fix,tlb_ivld_range,ptw_ivld_range;} q={1,1,1};
struct sunxi_iommu_dev {struct sunxi_iommu_quirks *quirks;int prefetch_fixed;} chip={&q},*global_iommu_dev=&chip;
struct iova_domain {int t;};struct iommu_dma_cookie {struct iova_domain iovad;int fq_domain;} ck;
struct iommu_domain {struct iommu_dma_cookie *iova_cookie;};
struct iommu_iotlb_gather {unsigned long start,end;int queued;};
struct device {int n;};
u32 pd[4096],pt[256];
struct sunxi_iommu_domain {struct iommu_domain domain;u32 *pgtable;} region={{&ck},pd};
unsigned long retired_premap_base,retired_premap_size;
int tlb_init_flag=1,mode,tlb,ptw,full,errs;size_t returned;
#define iopde_offset(p,a) ((p)+IOPDE_INDEX(a))
#define iopte_offset(p,a) (pt+IOPTE_INDEX(a))
#define sunxi_alloc_iopte(p,x) (*(p)=1)
#define sunxi_mk_pte(x,p) ((x)|SUNXI_PTE_PAGE_VALID)
#define sunxi_tlb_invalid_addr(...) (-1)
#define sunxi_ptw_cache_invalid_addr(...) (-1)
#include <stdlib.h>
int inval(int *n,int type){++*n;if(type==mode){++errs;return -ETIMEDOUT;}return 0;}
#define sunxi_tlb_invalid_range(...) inval(&tlb,1)
#define sunxi_ptw_cache_invalid_range(...) inval(&ptw,2)
#define sunxi_tlb_flush(...) inval(&full,3)
#define iommu_iotlb_gather_add_range(g,a,n) ((g)->start=(a),(g)->end=(a)+(n)-1)
#define iova_offset(v,a) ((a)&4095)
#define iova_align(v,n) SPAGE_ALIGN(n)
#define iommu_get_dma_domain(a) (&region.domain)
#define iommu_iotlb_gather_init(g) memset(g,0,sizeof(*g))
#define iommu_unmap_fast(d,a,n,g) sunxi_iommu_unmap(d,a,4096,(n)>>12,g)
#define iommu_iotlb_sync(...) ((void)0)
#define iommu_dma_free_iova(d,a,n,g) (returned=(n))
"""+fn(i,'static int sunxi_zap_tlb(')+fn(i,'static size_t sunxi_clear_pages(')+fn(i,'static int sunxi_iommu_map(')+fn(i,'static size_t sunxi_iommu_unmap(')+fn(dma,'static void __iommu_dma_unmap(')+r"""
struct cfg {int has_clk_ctl;} cfg;
struct sun6i_spi {struct cfg*cfg;unsigned int cached_speed_hz,cached_effective_hz;};
static unsigned current,sets,reg0,failed;
#define clk_get_rate(x) current
int setrate(unsigned hz){sets++;if(failed){failed=0;return -EIO;}current=hz;return 0;}
#define clk_set_rate(x,h) setrate(h)
#define DIV_ROUND_UP(a,b) (((a)+(b)-1)/(b))
#define SUN6I_CLK_CTL_CDR2_MASK 255
#define SUN6I_CLK_CTL_CDR1_MASK 15
#define SUN6I_CLK_CTL_CDR2(x) (x)
#define SUN6I_CLK_CTL_DRS 0
#define SUN6I_CLK_CTL_CDR1(x) (x)
#define order_base_2(x) 0
#define sun6i_spi_read(x,y) reg0
#define sun6i_spi_write(x,y,v) (reg0=v)
#define SUN6I_TFR_CTL_SDM 1
#define SUN6I_TFR_CTL_SDC1 4
#define of_property_read_bool(...) 0
struct spi_device { struct sun6i_spi *controller; };
#define spi_controller_get_devdata(x) (x)
#define SUN6I_TFR_CTL_SDC 2
"""+fn(sp,'static int sun6i_spi_setup_clock(')+r"""
int main(void) {
    for (int fault = 0; fault <= 3; fault++) {
        unsigned long start = fault == 3 ? 0xfffff000ul : 0x200000;
        mode = fault;
        size_t mapped = 8192;
        int rc = sunxi_iommu_map(&region.domain, start, 0x300000, 4096, 1, 3, 0, &mapped);
        if (fault) {
            assert(rc == -ETIMEDOUT && !mapped && !pt[IOPTE_INDEX(start)]);
            mode = 0;
            assert(!sunxi_iommu_map(&region.domain, start, 0x300000, 4096, 1, 3, 0, &mapped));
        } else assert(!rc);
        assert(mapped == 4096 && pt[IOPTE_INDEX(start)]);
        mode = fault;
        returned = 0;
        __iommu_dma_unmap(NULL, start, 4096);
        assert(!pt[IOPTE_INDEX(start)] && returned == (fault ? 0 : 4096));
        printf("IOMMU fault=%d map_rc=%d freed=%zu\n", fault, rc, returned);
    }
    struct sun6i_spi port = {&cfg};
    struct spi_device spi = {&port};
    current = 24000000;
    failed = 1;
    assert(sun6i_spi_setup_clock(&spi, 100000000) == -EIO && !port.cached_speed_hz);
    assert(sun6i_spi_setup_clock(&spi, 100000000) == 100000000 && sets == 2);
    assert(sun6i_spi_setup_clock(&spi, 100000000) == 100000000 && sets == 2);
    failed = 1;
    assert(sun6i_spi_setup_clock(&spi, 50000000) == -EIO);
    assert(sun6i_spi_setup_clock(&spi, 100000000) == 100000000 && sets == 4);
    puts("SPI failed rate, retry, cache hit and previous rate recovery passed");
    return 0;
}
"""

with tempfile.TemporaryDirectory() as directory:
    d = Path(directory)
    (d / 'kernel.c').write_text(code)
    output = Path(os.environ.get('TEST_BIN', d / 'kernel')).resolve()
    subprocess.run([*shlex.split(os.getenv('CC', 'cc')), '-O1', d / 'kernel.c', '-o', output], check=True)
    if 'TEST_BIN' not in os.environ:
        subprocess.run([output], timeout=10, check=True)
