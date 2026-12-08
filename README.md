# ePass Next（Allwinner D1s）

## 内核体积与加固

kallsyms 留在内核里。initrd 和解压器、perf、RISC-V IOMMU、多余的 cpufreq
governor、未接设备树的 i2c-gpio / gpio regulator / power-reset / mailbox，
以及没有调用方的 RSA、AES、GCM 等算法已从 `linux.config` 去掉。zram 与
UBIFS 仍使用 LZO。重启走 OpenSBI 的 SBI reset。

内核不再插入栈 canary，也不再在函数入口把栈变量清零。用户态关闭
`-fstack-protector-strong`、PIE 和 full RELRO。musl 不启用 FORTIFY。
`BR2_TARGET_ROOTFS_CPIO` 已关，否则 Buildroot 会在配置内核时重新打开 initrd。
已经编进 `output/target` 的程序需要重编后这些标志才会消失。

## IOMMU 与 CMA

当前板级配置让 DE、Cedrus 与 G2D 通过 IOMMU 访问 DMA 缓冲，CMA 预留设为 0。
U-Boot 将启动画面的帧缓冲交给 Linux，并为它保留 IOMMU 恒等映射。
没有启动画面时，由 Linux 初始化显示。
快速上手的设备自检显示 CMA 和显示引擎的 IOMMU 状态。CMA 为 0 且显示引擎
未使用 IOMMU 地址转换时会告警。
## 播放器前景与菜单

D1s 速度档使用 128 行绘制缓冲、最多 256 KiB 的主菜单 C8 行缓存和 XTheadVector 加速。
主页、七个功能页以及 UI 与干员前景的交接均使用整层滑动和淡入淡出。
显示线程确认隐藏提交已生效后才开始重绘，共用一张 C8 扫描缓冲即可完成切换。

## R0.5 触控启动恢复

当前构建、FEL 桥和刷机入口使用 `n0.5`。APP 的 `boot.itb` 携带 FR4 侧键固件。
正常开机时，U-Boot proper 读取 CH32 的 I²C 固件版本。
同版或更新版直接启动 Linux；旧版或无有效应答时显示更新提示，通过 PG13 SWIO
刷写并逐页回读，复位后再从 I²C 确认版本。失败时屏幕显示原因，5 秒后继续启动。
首次采用此功能需要更新 `u-boot.itb` 和 `boot.itb`。

## 系统维护和充电电量

`epass_applications` 使用 `-DEPASS_PLATFORM=d1s` 构建 eprv 版系统维护。
该版本提供只读启动信息、FIDO 令牌管理、SD 数据卡格式化、恢复出厂设置和重启，
移除了接口与扩展 Overlay、启动配置写入和 SD 启动维护入口。
`epass_drm_app` 充电时在右上角并排显示闪电和当前分档电池图标。

## USB 模式

主机通过 FunctionFS 枚举后，设备启用上次选择的 USB 模式，并显示切换选单。
已启用模式时，返回或等待 30 秒就会收起提示。设备设置中的「USB 模式」可随时打开选单，
拔线时也可先选好下次使用的模式。模式选择保存在 `/root/.epass/epass_usb_mode`。
当前 USB 模式和正在播放的干员分别用三角角标中的勾和播放符号标记。

D1s 拔线时 MUSB 可能持续报告 `configured`，直到重插时才向 FunctionFS 报告事件。
补丁 0035 为守护进程提供 USB 帧计数。帧计数停滞达到断线阈值后，设备回到等待枚举状态，
并在 FunctionFS 确认下一次主机枚举时恢复记忆模式、弹出选单。

## R0.5 板级接入

R0.5 使用 D1s、SPI1 NAND、SPI0 BMC、侧键 FPC 和三条数据通道的 MIPI DSI。

```sh
make
python3 flasher/flash.py --rev n0.5 --screen boe_035
```

R0.5 的 ESP32-C3 首次烧录通过 `BRIDGE_BOARD=n0.5 bash ../uopbridge/boot.sh`
加载 SRAM 串口桥。空白 ESP 使用 `output/images/esp/flash_args.json` 中的首次安装布局。

## 运行期无线文件通道

Linux 补丁 0027 增加 BMC SPI 文件请求/回复接口，`epass-tools` 安装 `epnfiles`，
`S98epnfiles` 随系统启动服务。配合本地新版 BMC 的 `/v1/files`，支持按路径读写、
stat、列目录、mkdir、删除、重命名和 truncate，暂未增加图形入口或路径策略。

## epntool 主机工具

`epass_next_defconfig` 启用 `host-epntool`；已有配置需在 Host utilities 中启用。
执行 `make host-epntool` 后 `source output/host/environment-setup` 即可使用 `epntool`。
R0.5 用 `epntool flash` 统一处理刷机。主机先探测 FEL 和齿轮救援桥，
没有这两种 USB 状态时才通过 BLE 请求进入 FEL。`epntool rescue` 是同一命令的别名。
全量刷写默认包含 BMC bootloader，指定 `--no-bmc-bl` 可跳过。
`flash` 默认更新 APP/BMC/touch；`ota-ble`、`ota-wifi` 默认更新协议支持的
全部目标，可用 `--no-xxx` 排除。烧录命令要求当前目录为 Buildroot 根目录，
使用 `output/images`，先执行 `--dry-run`；`monitor` 提供 APP/BMC 分屏，
`usb` 原样转发 usbaiohost，`uop` 进入 FEL 并注入桥接。
`sync-apps` 重建并 USB 上传当前 local.mk 用户态 OVERRIDE 包（srgnvdec、
epass_drm_app、epass_applications、usb_aio_handler），不涉及 BMC/touch。
BLE 默认扫描后交互选择，也支持 `--mac`。完整用法、主机依赖及无 BLE
路径见 [epntool 说明](package/epntool/README.md)。

`wifi --via usb`、`ota-wifi --via usb` 和 `fel --via usb` 支持 APP→BMC SPI
控制，无需主机 BLE；需新版 BMC、Linux 补丁 0025 和设备端 `epnbmc`。
`verify` 只读比较 APP NAND 与镜像的 SHA-256，排除 BMC/touch/data。
设备操作加入进程互斥，USB/FEL/OTA 模式切换保守使用全局传输锁。

## 当前构建与仓库关系

本仓库维护 D1s Linux/U-Boot 补丁、设备树、根文件系统、固件包和刷写工具。
BMC 与触控固件分别维护于 `rhodesepass/bmc_fw`、`rhodesepass/tp_fw`；三个
仓库独立提交，通过 Buildroot Git 包关联，不使用 submodule 或本地目录隐式依赖。
两个固件包均从远端 Git 获取，版本由各自包配方中的提交号锁定。

BMC 的有屏救援由 Buildroot 内置的 `uopbridge` 包构建，再嵌入 ESP 应用。
FEL 串口桥和有屏救援镜像都安装到 `output/images/uopbridge/`。
见 [BMC 固件包说明](package/epass-bmc-firmware/README.md)。

`host-wch-riscv-toolchain` 从触控固件所用的 WCH 工具链归档安装 GCC 和 WCH
OpenOCD。OpenOCD 和配套配置在 `output/host/opt/wch-riscv-toolchain/openocd/bin/`，
可通过 `uopbridge` 烧录触控固件并完整回读。烧录仅选择 ePass 桥的 USB
序列号与位置。同一桥也支持 MounRiver Studio 2 的 CH32V006 烧录。 [uopbridge 烧录说明](package/uopbridge/src/README.md)

```sh
make epass_next_defconfig
make -j8
```

可用独立输出目录验证未覆盖源码的构建：

```sh
make O=/absolute/path/to/epass-next-build epass_next_defconfig
make O=/absolute/path/to/epass-next-build BR2_PACKAGE_OVERRIDE_FILE= -j8
```

产物位于 `output/images/`；USB 使用 `flasher/flash.py`，无线升级使用
`flasher/ota.py`，先加 `--dry-run` 核对更新范围。默认不更新 WCH/ESP，需分别
指定 `--wch`、`--esp`；完整说明见 [FLASHING.md](FLASHING.md)。

先测试并推送组件源码，再更新 Buildroot 包配方中的提交号并构建。版本变更时，
Buildroot 会使用新提交对应的下载归档。发布清单记录固件的 Git 提交号，产物通过长度、
SHA256、工具链及协议检查核验。首次启用 BMC 深睡须一并升级配套 bootloader，
应用 OTA 无法更新 bootloader。用户应用需支持显式 READY，才能启用正常控电。

## 核心 / 系统

| IP | 手册 | U-Boot | Linux | 用户态 |
| -------------- | ------------------------------------------ | ------------------------ | ---------------------------- | ------------------- |
| C906 | RV64GC，32KB I/D | S-mode + OpenSBI generic | `THEAD_C906`，xtheadvector | `-mtune=thead-c906` |
| BROM | SD / eMMC / SPI NOR / SPI NAND 启动，USB 强制升级 | eGON SPL，FEL 回 BROM | — | xfel |
| DRAMC | 封装内 64MB DDR2，最高 533 MHz | DDR2 几何 + 训练 | `memory@40000000` | — |
| CCU | 8 PLL，门控/复位 | sun20i-d1 | mainline `sun20i-d1-ccu` | — |
| PLIC | ≤256 源，32 级优先级 | — | `thead,c900-plic` | — |
| CLINT | M-mode 定时器 / IPI | dts 补节点给 OpenSBI | Linux 不碰 | — |
| DMAC | 16 通道 | — | `sun6i-dma` | — |
| THS | CPU 热传感器 ±3°C | — | `sun8i-thermal` + cpufreq 降温 | — |
| 片内 LDOA/B | 1.8V IO / DRAM | 不操作 | — | — |
| RTC | 日时分秒、定时唤醒、掉电保持寄存器 | — | `rtc-sun6i` | — |
| Timer0/1 + AVS | 32-bit 递减；AVS 音视频同步 | — | 节点强制 `disabled` | — |
| HSTimer0/1 | 56-bit，跟 AHB 同步 | 无 | 未启用 | — |
| WDT | 系统复位 | — | `sunxi-wdt` | 无喂狗守护 |
| IOMMU | VE / CSI / DE / G2D / DI 地址转换，可独立 bypass | — | 补丁 0001/0009 有驱动，**不编译** | — |
| SID / eFuse | 2 Kbit | — | `nvmem-sunxi-sid` | — |

## 显示 / 视频

| IP | 手册 | U-Boot | Linux | 用户态 |
| --------- | ---------------------------------------------------------- | ------------------------ | ------------------------------------------- | ----------------------------- |
| DE | 最大 2048²，主显两通道各 4 overlay，辅显一通道 | `srgn_splash` 直接操 mixer0 | `sun4i-drm`：4 UI overlay + C8 + `drm_panic` | libdrm / LVGL |
| TCON LCD | RGB 1080p60 / LVDS 双链路 / i8080 / BT656 | TCON LCD0 走 DSI | `sun4i-tcon` | — |
| MIPI DSI | DSI v1.01，4 lane，RGB888/666/565 | DSI host + D-PHY + DCS | `sun6i-mipi-dsi` + `phy-sun6i-mipi-dphy` | — |
| TCON TV | TV 时序 | 无 | 未启用 | — |
| TVE | 1 路 CVBS OUT，NTSC/PAL | 无 | 未启用 | — |
| DI | YUV420/422 去隔行，最大 2048×1280 | 无 | 未编 | — |
| G2D 旋转 | 翻转 / 0 / 90 / 180 / 270 | 无 | `sun8i-rotate` @ G2D+0x28000 | `/dev/video*` m2m，`rot-probe` |
| G2D mixer | BitBlit / StretchBlit / Porter-Duff | 板级 0031 补丁 | sun8i-rotate 共用 TOP、IRQ 和时钟 | V4L2 私有同步提交 |
| VE 解码 | H.265/H.264/H.263/MPEG-4/2/1/Xvid/Spark/VC-1/MJPEG，1080p60 | 无 | cedrus，跳过 VE SRAM，非 tiled NV12 | srgnvdec / cedrus-probe |
| VE 编码 | JPEG/MJPEG 1080p60 | 无 | cedrus 不管编码 | 无 |
| CSI | 8-bit RAW/YUV，BT656/BT601 | 无 | 未编 `sun6i-csi` | — |
| TVD | 2 路 CVBS IN，1 路解码 | 无 | 无 | — |

## 存储

| IP | 手册 | U-Boot | Linux | 用户态 |
| -------------- | -------------------------------------- | -------------- | --------------------- | --- |
| SMHC0/1/2 | SD 3.0 / SDIO 3.0 / eMMC 5.0，三套控制器同一驱动 | `sunxi-mmc` | `sunxi-mmc` | — |
| SPI0/1（SPI 模式） | 标准/双线/四线，Mode0–3 | `spi-sunxi`，四线 | `spi-sun6i`，单 burst 读 | — |
| SPI1 DBI | Type-C 3/4 线，RGB 屏 | 无 | 未做 | — |

## USB / 网络

| IP | 手册 | U-Boot | Linux | 用户态 |
| --------- | ----------------------------------- | ----------------- | -------------------------- | ------------------ |
| USB0 DRD | HS/FS/LS，EHCI/OHCI 主机或 11 端点 gadget | musb gadget + DFU | musb sunxi + 厂修 eFuse trim | configfs ACM / FFS |
| USB1 HOST | 独立 EHCI + OHCI | 未用 | 主线有 EHCI/OHCI，本树没编 | 无 |
| EMAC | 10/100/1000，RGMII/RMII，MDIO | 无 | 未编 `sun8i-emac` | 无协议栈 |

## 音频

| IP | 手册 | U-Boot | Linux | 用户态 |
| --------------- | -------------------------------- | ------ | ---------------------------------------- | -------- |
| Audio Codec DAC | 双 DAC 16/20 bit，8–192 kHz，立体声 HP | 无 | `sun4i-codec` + `sun20i-d1-codec-analog` | tinyalsa |
| Audio Codec ADC | 五路 ADC，MIC / LINEIN / FMIN | 无 | 捕获路径随补丁带过来，标 incomplete | 未用 |
| I2S1 / I2S2 | I2S/PCM/TDM，最多 16 ch @ 48 kHz | 无 | 未启用 | — |
| DMIC | 最多 8 路 PDM，8–48 kHz | 无 | 未启用 | — |
| OWA | S/PDIF TX+RX，IEC-60958/61937 | 无 | 未启用 | — |

## 接口

| IP | 手册 | U-Boot | Linux | 用户态 |
| ------- | --------------------------------------- | --------- | ---------------------- | ---------- |
| UART0–5 | 6 路 16550；UART1/2/3 可 4 线 | ns16550 | `8250_dw`，`NR_UARTS=6` | getty |
| TWI0–3 | 4 路 I2C，100/400 kbit/s，主从 | sunxi TWI | `i2c-mv64xxx` | — |
| PWM0–7 | 8 路，互补对、死区、捕获 | 无 | 自写 `pwm-sun20i` | — |
| PIO | PB–PG，中断、复用 | pinctrl | `sun20i-d1-pinctrl` | — |
| GPADC | 1 通道 12-bit SAR，最高 1 MHz | 无 | 节点保持 disabled | — |
| TPADC | 4 线电阻屏 + 最多 4 路 Aux ADC | 无 | 未启用 | — |
| LEDC | 智能灯带，最多 1024 颗 | 无 | 未启用 | — |
| CIR RX | NEC 红外接收 | 无 | 未启用 | — |
| CIR TX | 任意波形 + 载波 | 无 | 未启用 | — |
| CE | AES/DES/TDES、SHA/MD5/HMAC、RSA、PRNG/TRNG | 无 | `CRYPTO_HW` 关掉 | 软件 AES/SHA |

## 移植摘要

### U-Boot（2026.07 + 8 补丁）

主线没有 D1 RISC-V sunxi。本树补了平台胶水、`dram_sun20i_d1.c` 的 DDR2 几何、musb 寄存器、时钟，以及 SPI NAND 四线。

SPL 必须在 uclass 之前用 TWI 把 DRAM 供电拉到 1.8V。FEL 返回路径要恢复 callee-saved 和 `mie/mtvec/mstatus`，并在 `_start` 起 UART——xfel 写 SRAM 当数据，不刷 icache。

`srgn_splash` 在 NAND 启动时显示 logo，并通过设备树告诉 Linux 为旧 framebuffer 建立 IOMMU 直映。补丁 0033/0034 让原生 DRM 保留显示链路，直到应用提交首帧才替换扫描图层。splash 缓冲区在本次启动期间保留约 1.8 MiB。

如果 splash 未启动，补丁 0032 让 Linux 先提交首帧图层，再启动 DSI，等两个帧周期后打开背光。64MB 下 stack / `bootm` / DFU 缓冲都按容量收过。

### Linux（7.1.6 + 21 补丁）

板级配置采用完整内核 config。64MB 连续内存用 FLATMEM 替代 SPARSEMEM（少约 17MB 页表账面）。DE、Cedrus 和 G2D 使用 IOMMU，CMA 预留为 0。

自带或补上的驱动：sun20i PWM、tcon_top 探时注册时钟并选 mixer 路由、UI 四 overlay、C8 索引色、drm_panic、simpledrm 放掉 firmware fb、cedrus 跳过 D1 没有的 VE SRAM、非 tiled NV12、G2D 旋转、D1 codec 模拟、USB PHY eFuse trim、musb 提前到包 flush、SPI 单 burst、C906 `-mtune`、uaccess `A` 约束。

Timer 节点必须关掉，tick 走 SBI。CLINT 节点必须在（给 OpenSBI，不是给 Linux）。

### rootfs（musl）

musl 补了 xtheadvector（RVV 0.7.1）字符串例程：拷贝用 e8/m4，搜索按 4 KiB 页做普通向量加载，并包含 strncmp。用户态用到的芯片能力：DRM/KMS、V4L2 m2m（cedrus / rotate）、ALSA（tinyalsa）、USB gadget configfs。

Buildroot 2026.05 上的 D1s 板级。T113-s3 板换芯，引脚兼容但不是 drop-in：封装内 DRAM 从 DDR3/1.35V 换成 DDR2/1.8V。

## 使用

```
make epass_next_defconfig
make
```

- 板级现状：[board/rhodesisland/epass-next/readme.txt](board/rhodesisland/epass-next/readme.txt)
