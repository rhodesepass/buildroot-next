srgncity 出厂 QC
------------
构建入口为 make epass-factory-qc，成品在 images/epass-srgncity-qc.zip。
加载输出树的 host/environment-setup 后，epntool qc 直接使用这个 ZIP，
参数与包内的 python3 qc.py 相同，默认报告目录为调用目录下的 qc-reports/。
Filesystem images 中的 BR2_TARGET_EPASS_FACTORY_QC 默认关闭，启用时 world
也生成此 ZIP。独立 QC 内核、ESP-IDF 构建树和临时产物在输出目录的 factory-qc/。
EPASS_QC_REFERENCE_DIR 选择已完成发布的镜像，仅影响已安装分区的只读哈希比对。
factory-qc/ 使用 srgnboot 的带 SRAM 诊断回执的 DDR 入口、独立 initramfs 内核、
内含 BOE 面板参数的 srgncity 设备树。
默认通过本机 DRM 屏幕和 evdev 输入完成交互；480×480、60 帧 HEVC 片段由
Cedrus 解码后逐帧写入 NV12 扫描缓冲，自动计数和操作员目视判定分别记录。
耳机页滑过整条滑条后，每秒交替播放左低音、右高音，并显示当前声道。
工位通过 FEL 下发并在同一 USB 端口使用 CDC ACM 测试。构建、测试范围和
结果口径见 factory-qc/README.md。
右侧滑条坐标 X=0～1023 映射到 720×1280 屏的 Y=0～640。C3 的 RAM 程序扫描
附近 BLE 广播，并配合 D1s 测量两者的相对频偏。两项同屏显示，正值表示 C3 更快。
报告的 xtal_ppm 状态 MEASURED 表示已取得读数，频偏数值仅供比对。
板端确认退出或主机请求退出后进入保留报告的
结束态；C3、CH32 的停测回执由临时程序返回，整个流程不复位至板载系统。

日期和时间
----------
Linux 补丁 0045 通过现有 BMC SPI 控制点提供 time_status 与设时命令。S01app
启动 epnbmc time-sync，首次收到有效时间及校时版本改变时更新 CLOCK_REALTIME，
通过 /run/epass-time 向两套界面发布状态与 UTC 偏移。完全掉电后 C3 丢失计时，
保存在 NVS 的自动校时开关在重新上电后仍有效。
主机可运行 epntool sync-time 通过 BLE 校时，--usb 切换到 USB。--force 仅对本次
校时跳过自动校时开关，可附带 ISO 8601 日期时间。

srgnboot 仿 BIOS 启动画面
------------------------
R0.5 BOE 屏默认显示黑底点阵文字，左上角显示设备型号、芯片型号、DDR2、SPI1 NAND 型号
和 SID。右上角在 RHODES megatrends 下分行显示 srgnboot v0.1 和 R.I.Eng.Dept 1097。
正常启动交接前，左侧显示设备树、OpenSBI、内核三个 FIT 容器向上取整的 KiB 数，
以及即将跳转的 OpenSBI 入口地址。触控板在 I²C 和 SWIO 均未
回应时在板子信息下方显示两行仿 BIOS 提示，然后继续启动。已上传且校验有效的
C8 图照常显示在屏幕中央。

底部 80 行显示四段黄色进度条。srgnboot 从 Loading FIT 走到 FIT loaded，
OpenSBI 冷启动完成设备树修正时点亮 Runtime ready，Linux 在 core_initcall
点亮 Kernel online。内核成功装入 PID 1 的 /preinit 后，点亮 userspace 下的
Init loaded 并清除页脚地址。若原生显示提前回收了启动缓冲，PID 1 更新自动跳过。
设备树传递页脚范围和各阶段的隐藏色索引，未交接屏幕时跳过。
部署整套显示需同时更新 BMC 应用内嵌的 srgnboot、opensbi 和 boot 分区。

按键启动时，srgnboot 打开开机图背光后通过 SPI0 通知 BMC，松键即可继续启动。
BMC 在松键消抖完成时仍未收到通知就取消本次开机。srgnboot 报告开机图不可用时，
按满 1 秒可松键。持续按满 5 秒仍进入救援。更新 BMC 应用即可部署。

有线及无线副屏系统包（2026-12-02）
-----------------------------
epass-remote-disp 安装 /usr/bin/epass-remote-disp 和
/usr/share/epass-remote-disp/drivers.iso。插入 USB 后由主程序的
USB 模式选单启动 --usb。应用列表的「无线副屏」启动 --wifi。
手机管理器通过 BLE 请求启动 --wifi-managed。请一起升级 BMC、epnfiles
和副屏接收器。文件服务先让接收器预留当前管理热点，成功后才退出主界面。
交接只在 6 秒内有效且只能使用一次。热点切换、关闭或等待超时时，
返回主界面重新发起。USB 副屏和独立 --wifi 入口不需要这个交接。
Windows EXE 由 host-upx 压缩，原厂驱动作为独立 RCDATA 资源内置。
设备端直接向 CD-ROM LUN 提供 ISO，无需在 D1s 上展开到 tmpfs 或数据卷。
ISO 根目录包含 epass-cast.exe、epass-cast 和 README.md。

无线副屏走 BMC 的 SPI 文件通道。若上一笔 DATA 的回复丢失，BMC 会沿用
原序号重发。内核仅在同一条流内核对最近一笔 DATA。序号、长度和内容均
相同时，驱动重发应答并保留当前读取位置。同号不同内容或长度返回 EPROTO。
验证时让接收端先读完该段，再触发同号重发，确认接收字节数与源流一致。
此修复随 Linux 内核部署，无需同时更新 BMC 或副屏应用。

R0.5 可替换 C8 开机图
---------------------------------
发布构建把板级 logo/boot-logo-480.rgb565.gz 转成独立的 boot-logo.c8.gz。
epntool flash 默认经 USB 把它写入 ESP 的 boot_logo 分区，写后回读，
并在 APP 恢复时核对 eGON 长度和 checksum。SC8S 首级还会核对
/proc/device-tree/chosen/srgn,boot-logo 中本次实际取图的长度和 CRC32。
--only logo 单独更新此图，--no-logo 保留已有图。更新 BMC 应用须显式选择 --bmc。

新版 ESP 在 0x30000 保留一份 64 KiB 启动图，0x2f000 单独存放校验记录。
擦身记录位于 0x12000..0x2efff，两个 1920 KiB 应用槽按子类型选取。
ota_0 在 0x220000，ota_1 在 0x40000。旧表沿用 0x320000..0x39ffff 的双图布局。
上位机通过鉴权 Wi-Fi API 写入一个
gzip 成员，最大 65,536 字节。解压内容依次为 256 项小端不透明 ARGB8888
调色板和 480×480（230,400 字节）C8 索引。srgnboot 按 1:1 在 720×1280 面板中央绘制。
原 BOE 图已裁去纯黑外沿，品牌图仍占面板中央 360×358。更新时回读校验，最后提交记录。
SC8S 首级只把程序和 BootInfo 放进 BootROM 读取的 eGON，正常开机时由
srgnboot 主动经 SPI0 从 BMC 取图到 DDR。自定义图容量固定为 64 KiB。
兼容 SC8L 的工具保留旧路径，按首级和压缩图的组合长度及校验和验证启动头。
两种首级都使用同一份图片记录，切换固件时无需重写有效的压缩图。

首级和 NAND 的设备树 FIT 都不携带原开机图。Logo 为空或解压校验失败时，
首级直接绘制默认启动界面。新版写图中断后也可能显示该界面。栈从 0x3e000
起预留 8 KiB。打包时检查实际 ELF 的 BSS、压缩数据尾部、1 KiB 对齐后的镜像
长度和 BROM 最后一次 2 KiB 页读的边界。

CLUT 在 0x43a00c00，C8 像素从 0x43a01000 开始，行距为 720 字节。
DE2 UI1 的格式为 0x1b，硬件 CLUT 在 0x05103400。首级在图层生效后打开
写窗口、写满 256 项、关闭窗口，等待一帧后开背光。DT 将 0x43a00000
起的 0xe2000 字节保留并做 IOMMU 恒等映射。该索引画面由 ePass 私有
framebuffer 节点描述。sun8i-mixer 从保留区读入实际调色板，硬件继续
扫描原图，直到第一笔带可见图层的原生提交。Linux 补丁 0048 检查原生
寄存器写入已替换旧缓冲地址或关闭旧图层，等待后续两次 TCON0 帧完成中断，
撤销并刷新启动 IOMMU 恒等映射，再将 226 页（904 KiB）还给页分配器。
成功时内核记录 "Reclaimed 904 KiB from the boot framebuffer"。没有完成
原生切换，或 IOMMU 撤映射与刷新失败时，保留这些页。

srgncity 正常启动和维护
---------------------------
Buildroot 准备 srgnboot 源码后，uopbridge 使用其中的 boot-common 构建 USB 桥。
新版 srgnboot 的 BRIDGE_IMAGE 指向 output/images/uopbridge/bridge-srgncity.bin。
SC8S 的 output/images/srgnboot.bin 内嵌压缩桥，BMC 只携带这一份 D1s 首级，
按 BootInfo 选择正常、关机充电或齿轮救援。原生 FEL 可独立进入。
旧版 SC8L 构建仍提供 d1s-recovery-spl.bin。正常上电时 D1s BootROM
从 SPI0 读取 eGON，srgnboot 检查 BMC 更新状态，使用 eGON 中的 bootinfo，
按 srgncity 的固定配置点亮 BOE 面板。首级从 BMC 按需读取 CH32 固件，核验后更新触控。
再从 boot 分区加载 fdt-srgncity，将 BMC NVS 中的型号写入设备树根节点 model，
将 opensbi.itb 中的固件和解压后的内核分别加载到
0x40000000、0x40200000。Linux 最终设备树在 0x42000000，启动帧缓冲位于
0x43a00000。独立 OpenSBI 占 0x40000 起的 1 MiB。分区起始地址见下文 Flash layout。

USB 主机用 FEL 启动 srgnboot，DDR 初始化后写入信箱并进入 DFU。
无线维护由 BMC 内嵌的同一份首级直接处理，首次切换协议先单独升级 BMC 并重启。
USB 日常更新默认写 opensbi、boot、rootfs；无线默认写 boot、rootfs。
两者均可显式更新 BMC 应用，含触控固件。USB 的 --only 选择 DFU 分区。
ESP 新机工厂清单安装 bootloader、分区表、OTA 元数据和含 srgnboot 的应用。
仅写 NAND 时，DFU 结束后由 srgnboot 直接通知 C3 冷启动。组合刷写时，主机在首次 FEL
阶段将桥预装到 DDR，DFU 结束后由 srgnboot 进入已校验的桥的 M 模式入口。
外设烧录完成后，主机会在等待 APP 枚举期间每隔 4 秒重发结束维护帧，覆盖
BMC 的默认启动延迟。两次发帧后仍停在串口桥时，主机复位 BMC 一次，再等
4 秒继续发帧，直至 APP 枚举或超时。

R0.5 BMC 文件传输（2026-11-30）
--------------------------------
0041 和 0042 配合新版 BMC 与 epass-tools。epnfiles 独占打开权限为 0600 的
/dev/epass-bmc-files，一次系统调用传递一笔完整文件请求或回复。短帧按实际
字节数传输。高速后端的逻辑帧上限为 12288 字节，每片最多有 4032 字节数据。
控制与小帧使用 24 MHz，大帧使用 32 MHz。Linux 逐片提交，片选恢复间隔为
80 µs。系统启动和 Linux 上线后的文件操作均由 D1s 提供 SPI0 时钟。

root 在设备上用 epnbmc control file-bench 启动测试，完成后从
/sys/class/power_supply/epass-bmc/ 读取 file_bench_status、
file_bench_write_samples、file_bench_read_samples 及 file_burst_errors。
状态查询本身会占用控制 SPI，正式测量只在计时区间结束后查询。
BMC 与 Linux 需要配套构建。发布时使用 epass-bmc-firmware 包锁定的源码。

R0.5 首帧启动路径（2026-12-06）
--------------------------------
正常开机由 srgnboot 留下正在扫描的 C8 图层。BOE 面板、D-PHY、TCON、
混合器和 sun4i-drm 随内核注册。首个可见图层为 YUV 视频时，驱动将 VI0
路由到下层 pipe 0，保留 UI1 overlay 0 原有开机图、文字及色表，路由到
上层 pipe 1。每个 TRI_FINISH 降低一次 UI 全局 alpha，18 次刷新后关闭
启动层，再等两帧回收 904 KiB。淡出期间 VI 可以继续换帧；首帧保持时
动画也由面板刷新推进。原生 UI 优先接管时立即使用应用提供的图层。
S01app 检测到卡时直接挂载 SD，同时检查应用目录；首次向导及主程序
仍在 SD 挂载尝试结束、检查完 DSI connector 后启动。播放中按应用的退出码
请求重新挂载时仍执行完整卸载与挂载。preinit 临时挂载 sysfs，核对 data 分区并检查用户卷是否需要扩容。
启动脚本与显示驱动应分别打入配套的 rootfs 和 boot 镜像。
正常启动时 srgnboot 对 MBUS 端口 4 的配置寄存器 0x03102250 读改写，
将视频引擎的 QoS 字段 [3:2] 设为 3。该设置随包含 srgnboot 的 BMC 固件更新。
可写 data 卷在 preinit 中以 bulk_read 挂载。ClosureEP 720×1280/60 的
冷启动中，解码线程会连续读取同一文件的压缩采样，UBIFS 可合并相邻页的读取。
只读系统卷沿用原挂载选项。
S10mdev 保留 netlink 热插拔和设备节点权限初始化。已装内核模块只需要
USB 总线冷插识别时，它从 USB sysfs 读取 alias；遇到其他总线或缺少模块
索引时，仍遍历完整 sysfs 处理冷插。
preinit 将 procfs 随 devtmpfs 移入新根。BusyBox init 按 fstab 挂好 /run、
/tmp、/sys 等文件系统后启动 S01app。守护进程运行时，init 继续准备全局
设备链接、交换空间、主机名和 rcS 服务。仅这次 rcS 调用跳过已经启动的
S01app，手工调用 rcS 仍按名称顺序执行所有启动脚本。
C906 板级配置按实测选择高效标量非对齐访问，省去每次启动定时比较。
正常启动时首级与 BMC 通过 SPI0 协商 500000 baud；维护、FEL 和协商
回退沿用 115200。getty 继承内核已设置的速率。
该内核的模块目录为 /lib/modules/7.3.9-epass1。

Building
--------
  make epass_next_defconfig
  make

Console
-------
Kernel log goes to both the panel (console=tty0) and the serial port
(console=ttyS3), with ttyS3 as /dev/console so the getty stays on serial.
tty0 needs CONFIG_VT plus fbdev emulation -- with VT off nothing ever drives
a modeset and the panel stays dark even though every driver probed fine.

Flash layout
------------
Supported SPI NAND parts have 128, 256 or 512 MiB, 2 KiB pages and 128 KiB
erase blocks. The system partitions use the same offsets on every part.

  0x0000000  boot0    256K  reserved legacy SPL copy (BROM now reads BMC)
  0x0040000  opensbi    1M  opensbi.itb
  0x0140000  boot      10M  dtbs.itb in a 1M slot, then kernel.itb
  0x0B40000  rootfs    28M  ubi0, one 24M read-only volume
  0x2740000  data    to end  ubi1, rootfs_data (88.75, 216.75 or 472.75 MiB)

The Linux board DTS describes the 128 MiB baseline. After validating the FIT,
srgnboot adjusts the data partition and SPI1 frequency limit in the handoff DTB.
The HYF2GQ4U (C9 52) uses a maximum of 75 MHz and 128 OOB bytes per page.
Only this part requests one-cycle sampling at 75 MHz via the flash node's
allwinner,spi-one-cycle-at-75mhz flag. The FEL erase helper shares the
srgnboot NAND driver. Keep the kernel and BMC boot stage paired.
Keep the fixed offsets in sync with srgnboot/flash.c and post-image.sh.

The bus runs quad: SPI1 uses PD10 CS, PD11 CLK, PD12 IO0, PD13 IO1,
PD15 IO2 and PD14 IO3. Its pinctrl group drives all six pads at 20mA, and the flash node carries spi-rx-bus-width and
spi-tx-bus-width. Both halves are needed. Without the widths spinand never
gets SPI_RX_QUAD in spi->mode, spi_mem_supports_op rejects every x4 entry in
the chip's variant table, and it settles on the 1S-1S-1S read without saying
so.

The boot partition holds two FITs rather than one, in the arrangement the
F1C generation used and the flasher already knows how to produce: the device
tree bundle at the front in a slot of its own, the kernel right after it.

rootfs and data are separate MTD partitions rather than two volumes of one
UBI device, and that separation is the whole point: flashing rewrites rootfs
and leaves data untouched, so an upgrade keeps the user's data. flash.sh
does exactly that; flash-all.sh erases data as well, after which preinit
rebuilds it empty.

The system volume is a fixed 24MiB rather than autoresize, so a firmware
that outgrows its partition fails the build instead of being discovered on a
device. post-image.sh checks every payload against its partition for the
same reason -- it caught a bad dtb offset the first time it ran.

srgnboot inflates the gzip kernel from the second FIT into DDR.

rootfs layering
---------------
The root is an overlay assembled by /preinit (init=/preinit), ported from
the F1C board minus its SD path:

  lower    the read-only UBIFS the kernel mounted from ubi0
  upper    /overlay/system/current/upper on ubi1:rootfs_data
  work     /overlay/system/current/work

The full image packager creates /overlay, /newroot, /rom, /assets and
/dispimg in the private fakeroot tree before computing rootfs-id. A clean
checkout needs no empty source directories. A file or symlink in place of
a required mount point stops the build. If an old image lacks these
directories, rebuild and update boot and rootfs together. Keep the data
volume intact.

On a change of rootfs-id, epass-layout retires the old writable layer.
User data lives in /overlay/persist and installed software in /overlay/packages.
An unavailable data volume stops boot without formatting the partition.
When the data partition grows, preinit grows the existing dynamic volume
before mounting the writable layer. If the old UBIFS size limit prevents
direct growth, epass-grow-data copies it into a temporary growable UBIFS.
This needs free blocks at least equal to the existing volume and a BMC
that accepts the extended boot timeout. Only a verified copy replaces
rootfs_data by atomic UBI rename. Other volumes are left alone.
See docs/ota-and-packages.md in the eprv workspace.

The kernel does not carry an initramfs. It did during bring-up, when the
NAND was not fitted and UBI was unreachable, but an embedded initramfs *is*
the root filesystem as far as the kernel is concerned: root= is never
consulted, so preinit never runs and the overlay is never assembled. It cost
1.5M of the boot partition on top of that.

Userspace startup
-----------------
Everything under overlay/ is copied over the target as the rootfs overlay, so
it lands after the packages and wins any conflict -- that is how /etc/mdev.conf
replaces the one busybox installs. Sysvinit-style scripts, run by busybox init
through rcS in name order:

  S00zram     16M of compressed swap
  S00sdsetup  first-boot growth of an SD-booted rootfs, and the share partition
  S01app      the app supervisor: starts the 720p epass-drm-app,
              mounts the card, restarts the app forever and acts
              on the exit code it asked to be restarted with
  S02sdwatch  the pulled-card daemon, for when the root filesystem is the card
  S99usbaio   usb_aio_handler, held back until the app is up so the gadget
              enumeration does not race it for display and storage. The
              supervisor logs child exit status and restarts it after two
              seconds. The stop action shuts down both processes.

S01app prepares /root/.epass (0700) before starting applications. This
directory holds the UI settings, last file-browser directory, operator order,
asset and app scan logs, terminal preferences, player volume, USB mode and
FIDO credentials. Existing ePass state moves there on startup. If both
paths exist, the new path takes precedence and both copies are preserved.

USB mode detection uses FunctionFS events. After host enumeration the
daemon restores the last mode from /root/.epass/epass_usb_mode and asks whether to
switch. Settings can also open the mode menu while the cable is disconnected.
On physical unplug, the R0.5 MUSB UDC can stay configured until the next
enumeration. Patch 0035 exposes the UDC frame counter as a fallback for
detecting lost bus activity. Host enumeration still uses FunctionFS.

The optional BLE adapter requires matching BMC, kernel, usb_aio_handler
and drm_app builds. Select it explicitly on each USB connection. It leases
the radio from the local BLE host, temporarily stopping phone management
and StreetPass. The USB service forwards HCI commands, events and ACL data.
Linux on the PC uses btusb. No classic Bluetooth or audio is provided.

Patch 0067 adds /dev/epass-bmc-hci to the existing SPI driver. Open O_RDWR
for exclusive access, read or write one H4 packet per call, retry EAGAIN,
and close to release. The BMC also expires idle sessions after five seconds.
Read often even when idle. With the USB gadget still in management mode,
cross-compile tests/hci_probe.c for a direct controller test. It takes over
BLE, checks native and compatibility responses, then exercises lease expiry.

They come from the F1C board and three of them are inert here for now. The two
SD ones exit on the first line, because root= is ubi and both test for it, and
sdwatch's binary has not been ported either; they are in place for the SD boot
path that is planned rather than because anything runs them today. Card
*hotplug* does work -- mmc0 is enabled, so a card shows up as mmcblk0p1, mdev
calls /usr/sbin/sd-hotplug and /sd is mounted through /usr/sbin/sdmount, the
single entry point that both the hotplug hook and S01app go through under an
flock. The mount is `mount -t vfat -o utf8=1`: long names are UTF-16 on disk
and this option converts them with the kernel's built-in UTF-8 path.
iocharset stays at the default iso8859-1. `-t vfat` keeps those options from
being offered to msdos, which rejects them.

usb_aio_handler embeds umtp-responder and loads /etc/umtprd/umtprd_sd.conf
or /etc/umtprd/umtprd_nosd.conf directly at the start of each MTP session.
The session pins the selected SD mount. After changing cards, reconnect
and start a new session to select the new mount. The two files differ only in
whether the card's directories are exported. Both cut the transfer buffers
from the stock 64K/64K/1M to 16K/16K/64K, which is what 64MB of DRAM affords.

The storage entries those configs export -- /app, /assets, /dispimg -- are
directories in the overlay for the same reason: they belong to the read-only
lower, and a host writing into them over MTP copies them up into the data
partition like any other write.

What did not come over: S00dramqos, which programs the F1C's DRAM controller
port arbiter and means nothing on this SoC; S15battery_hwcd, whose binary is
not packaged in this tree yet.

Output
------
  output/images/srgnboot.bin  normal boot, USB DFU and wireless OTA
  output/images/opensbi.itb   OpenSBI fw_dynamic
  output/images/boot.itb      dtbs.itb padded to 1M, then kernel.itb
  output/images/rootfs.ubi    ubi0

See https://github.com/rhodesepass/next-doc/blob/main/flashing.md for the USB and wireless update procedures.

Memory configuration
--------------------
The board uses FLATMEM for its single 64 MiB DDR2 bank. The kernel uses the SBI timer and requires the CLINT node for OpenSBI.

IOMMU and CMA
-------------
The R0.5 kernel enables the D1 IOMMU for DE mixer0, Cedrus and G2D. The
kernel default and board boot arguments reserve zero CMA. This lets DRM
and V4L2 consume contiguous IOVAs backed by ordinary pages.
Quick Start checks the display mixer's IOMMU group type. It warns when
CmaTotal is zero and the mixer has no translated DMA domain.

补丁 0038 处理换片时 DE 和 Cedrus 缓冲共享同一 1 MiB 页目录的情况。
局部解除映射只清对应的 PTE，二级页表留到 domain 销毁时释放。扩展失效范围
跨过 32 位 IOVA 上界时，驱动改为刷新全部 TLB 和页表遍历缓存，避免结束地址回绕。
Firmware scanout uses physical addresses. srgnboot describes
the splash framebuffer to Linux as an identity-mapped IOMMU region,
allowing the display to stay active when mixer0 enables translation.

Display
-------
When a firmware splash is unavailable, Linux initializes the R0.5 display.
Patch 0032 starts TCON and commits the first planes before enabling DSI.
The ST7703 setup commands still run before high-speed video. The backlight
turns on two frame periods after video starts to hide the startup transient.

The player uses one NV12 video plane and one C8 foreground plane. The menu
owns both the foreground pixels and the palette until playback takes them
back. On R0.5 at 720x1280 the C8 buffer is 921600 bytes. The D1s speed
profile uses a 128-row ARGB working buffer (368640 bytes at 720x1280 or
184320 bytes at 360x640). The main-menu C8 row cache is capped at 256 KiB.

应用页可见 5 项，干员页可见 4 项。行高采用 360 档基准的 60 像素，36 像素图标上下各留 12 像素。

主页及七个功能页在同一导航入口处理切换。确认前景已隐藏后才改写 C8，整帧完成后
再滑入淡显。UI 与干员 overlay 交接也使用这个显示边界，底层视频继续播放。

mixer0 -> tcon_top -> tcon_lcd0 -> DSI, 720x1280. Patch 0008 splits the UI
channel into its four hardware overlays, so the CRTC exposes five planes:
primary on the VI channel plus four UI overlays. Overlay z-order is fixed by
the hardware (immutable zpos) and the UI planes cannot scale -- the channel
has a single scaler, which the split forces off.

Indexed colour (patch 0010)
---------------------------
UI planes also take DRM_FORMAT_C8: 8-bit indices into a 256-entry ARGB8888
palette, a quarter the buffer and the scanout bandwidth of ARGB8888, with
per-index alpha. The palette belongs to the channel, not to a plane -- all
four UI overlays index the same table -- so it is uploaded as 1024 bytes of
little-endian ARGB8888 to

  /sys/devices/platform/soc/5100000.mixer/palette

Upload order does not matter: the RAM refuses writes while the layer is
down, so the driver keeps a shadow and replays it once a layer appears.
Reads return that shadow, since the RAM itself always reads back zero.

None of these registers are documented -- see the patch for what was
established on hardware, and note in particular that the vendor driver's
two-dbuff upload dance is not required.

Video decode
------------
cedrus drives the VE; /dev/video0 with MPEG-2, H.264 and HEVC slice input.
`cedrus-probe` on the target dumps the queues and the layouts it settles on.

Take the *untiled* NV12 capture format, not SUNXI_TILED_NV12/NV12_32L32.
The tiled one is the VE's native output and what the F1C build uses, but
DRM_FORMAT_MOD_ALLWINNER_TILED only exists in the old sun4i backend path --
the DE2 mixer advertises LINEAR alone, so AddFB2 on a tiled buffer fails and
the frame cannot be scanned out. Untiled costs nothing: it is a hardware
output mode (VE_PRIMARY_OUT_FMT), not a driver-side detile, and D1's variant
carries CEDRUS_CAPABILITY_UNTILED.

Untiled NV12 is bytesperline = ALIGN(width, 16), height = ALIGN(height, 16),
chroma straight after luma -- so at 720x1280 nothing is padded at all, and
the buffer imports as plain DRM_FORMAT_NV12 onto a VI plane. Verified: the
VE offers it, and the mixer scans NV12 out.

Audio
-----
The D1s defconfig enables BR2_PACKAGE_SRGNVDEC_AAC: MP4 AAC-LC is decoded
with FAAD2 and sent to TinyALSA card 0/device 0. The standalone video_player
uses srgnvdec's playback clock for PTS pacing, pause, seek and looping.
Missing/unsupported audio and PCM errors fall back to silent playback.
The TinyALSA package also installs attributes.h, required by its public
pcm.h but missing from the original Meson install list.

Opening an MP3, WAV or FLAC file launches /app/music_player/music_player.
It plays the containing directory in filename order using TinyALSA, with
album art and synchronized lyrics from track metadata or adjacent files.

The codec is one IP in two halves: the digital DAC/ADC and its FIFOs at
0x02030000, driven by sun4i-codec, and the analog side -- PGA, headphone
amp, mic bias -- at 0x02030300, driven by sun20i-d1-codec-analog. The dts
carries both as separate nodes tied by allwinner,codec-analog-controls,
because they are two drivers.

Neither the nodes nor the D1 support in sun4i-codec are upstream; both come
from the T113 tree (../linux-next) and land here as patch 0013. Two things
about that port are worth knowing:

- The analog half is plain MMIO on this SoC, not the ADDA-PR indirect
  register bus the older parts use. sun8i-codec-analog also carries a
  sun20i-d1-codec-analog match in the T113 tree, left over from an earlier
  attempt; it is dropped here, because two drivers claiming one compatible
  bind by link order and the ADDA-PR one cannot work.
- Only playback is exercised. The capture path came over with the rest and
  the T113 tree's own commit calls it incomplete.

Card slot
---------
mmc0 is enabled with broken-cd -- the detect pin is not wired to the SoC, so
the core polls for a card. Nothing in the boot path uses it; the root
filesystem still comes from UBI on the SPI NAND.

Thermal and cpufreq
-------------------
The SoC dtsi already describes both: an OPP table with 408MHz and 1008MHz,
and a cpu-thermal zone that passively caps the CPU at 85C and shuts down at
100C. cpufreq-dt picks the board up because cpu0 carries operating-points-v2
-- the machine is not in cpufreq-dt-platdev's allowlist, and does not need to
be.

What was missing until now is the sensor. THS is described and enabled in the
dtsi, but CONFIG_SUN8I_THERMAL was off, so the thermal framework was built in
with nothing to measure and the zone above never did anything. It is on now.

Voltage does not scale with the frequency: both OPPs ask for 900mV and
vcc-core is a fixed rail, not a PMIC output. Switching to 408MHz saves what
the lower clock saves and nothing more.

Known gaps
----------
- The GPADC and the LEDC (the WS2812 controller) are left disabled -- neither
  is wired on this board. Battery management belongs to the BMC; no APP PMIC ADC is described.
- RISCV_APLIC and RISCV_IMSIC are compiled in although the D1 has only a
  PLIC: arch/riscv/Kconfig selects both unconditionally, so they cannot be
  switched off without patching it.

Board identity and maintenance
------------------------------
BMC supplies bootinfo in the first page of the srgnboot eGON image. srgnboot
selects the base DTB and panel overlay and appends extracmd to /chosen/bootargs.
Linux exposes the BMC data as /proc/device-tree/chosen/srgn,bootinfo.
The FEL host sends Mostima_ followed by one byte each for boot type and flags.
srgnboot offers opensbi, boot and rootfs via DFU. See the workspace flashing guide.

epnetwork
---------
D1s uses the root-only epass-bmc/network_request attribute from Linux patch
0046 for the Wi-Fi scan, connection status and HTTP request path. The library
locks complete multi-command exchanges. The C3 handles IP and HTTP, with one
plain GET in flight and a 4096-byte response limit. The shell owns provisioning and flight mode.
STA trials disconnect after DHCP. Applications acquire a saved STA or a
temporary AP through epnetwork and release their own session on exit.
Manual wireless display offers both modes. Managed display uses the
phone's existing hotspot. The waiting page shows the AP/STA pairing QR. C3 issues one-time tickets and serves POST /v1/pair,
whose credentials grant status and display access only.
