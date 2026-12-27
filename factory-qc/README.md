# ePass Next srgncity 出厂 QC

工位使用 Linux、Python 3 和可访问 USB 的 `xfel`。将 BOE 720×1280 的 srgncity 接到工位，进入原生 FEL，插入已知良好的 microSD，接上电池和左右声道耳机。无线项使用 BLE，附近可放一台持续发送可发现广播的已知良好设备。每次连接一块待测板。RAM QC 通过平台 srgncity、架构 riscv64 和设备 SID 识别待测板，首刷前无需设置 BMC 型号。

解压工位包，在包内运行以下命令。ePass 自动打开中文自检界面，操作员在板上看视频、滑动或按键、检查色条和耳机，并在结果页查看各项状态。电脑负责 FEL 下发和接收报告，每次按 D1s SID 和时间在 `qc-reports/` 生成独立 JSON。

```sh
python3 qc.py
```

在 Buildroot 开发机上也可以直接使用当前输出树已构建的 ZIP。在已配置的构建目录运行：

```sh
make epass-factory-qc
. output/host/environment-setup
epntool qc
```

使用独立输出树时，从对应的 `host/environment-setup` 加载环境。`epntool qc` 转发全部参数，例如 `epntool qc --auto`、`epntool qc --exit`。报告默认写入执行命令时所在目录的 `qc-reports/`。

上电后先播放 480×480、24 帧／秒、60 帧的 H.265 动态测试图。srgnvdec 使用 Cedrus 硬解，逐帧将 NV12 输出复制到正在扫描的同格式 DRM 帧缓冲中央。屏上分别显示成功解码和写入帧数，报告还记录耗时与相邻帧亮度采样发生变化的次数。

触控条在屏幕右侧，从屏顶延伸至屏幕中线。输入事件的 X=0 对应 Y=0，满量程对应 Y=640；Linux 上报的有效值为 0～1023。测试选择按上、中、下排列：轻点上段选异常，中段跳过，下段通过；滑动可预选，再短按电源键确认。视频页滑过整条可重播，输入页显示实时位置。进入耳机页后自动开始听测，左低音、右高音每秒交替播放，屏幕同步显示「左」或「右」。选择结果或离开耳机页时停止播放。

### 退出与报告

测试中按住滑条上段约两秒再松手，或在结果页轻点下段“退出”，进入确认页。再按住下段两秒松手确认，轻点上段或中段取消。结果页也支持连续短按两次电源键进入确认页，再连按两次确认。

电脑可以执行 `python3 qc.py --exit --report-dir qc-reports`。选择与启动时相同的报告目录可关联本轮记录。提前结束记为未完成。退出会停止检测和播放，要求已识别的临时 C3、CH32 程序停止探测和触控采样，向工位返回停测回执（记录在报告的 `park` 字段）后写入 D1s RTC FEL 标志并直接重启回到原生 FEL。停测回执的 `OK` 和 `PASS` 均表示成功。`park_status` 记录可用的停测进程退出码，`park_details` 在面板退出超时、停测超时或停测进程异常时补充原因。停测回执和自检项目的判定分别记录。

- `--auto` 只运行自动项，人工项计为 SKIP。
- 默认先加载临时 BLE 扫描程序，由板上 C3 在传统广播信道被动扫描 10 秒，记录去重后的地址数和最强 RSSI。没有收到广播时标记未通过。工位无需蓝牙适配器。频偏测量复用这份 RAM 程序，随后加载 SPI、ADC 与充电器用的 C3 RAM 程序。`--no-ble-radio` 只跳过 BLE 扫描，仍会测量频偏。
- BLE 诊断先发送本轮随机数 PING，再请求扫描。PONG 证明 RAM 程序已进入主循环，BUSY 表示控制器接受扫描，DONE 返回扫描窗内的 HCI、LE Meta、广播报告和异常包计数。ROM 在下载中复位时，工位记录加载阶段、段地址和块号。排查时请将 UART 中断与已完成的零地址扫描分别判断。
- `--terminal` 从电脑终端完成原有工位交互。视频播放和目视确认在默认板端界面中完成。
- `--inputs` 单独复测滑条和电源键。两项同时监听 10 分钟，顺序不限。每项通过后立即写入单独的输入报告。板已在本版 RAM QC 时，使用 `--resume --inputs`。
- `--verify-installed` 供带有显式发布基准的工位包使用，按长度、跳过坏块回读 opensbi、boot、rootfs 并核对 SHA-256。空板测硬件无需此参数。校验前先比较运行中 RAM 的 `/installed` 和电脑当前工位包 `installed.sha256` 的摘要，再核对三项实际长度与摘要。使用 `--resume --verify-installed` 时，旧版 RAM 自检无法提供基准或内容不一致会停止本次检查。请使用正确的工位包从 FEL 重新启动。界面汇总及退出报告不会把与当前包不符的旧安装回执计为通过。`--inputs` 需单独执行。
- `--resume` 在同一块板仍运行 QC 时重新开启一次测试。此模式没有重新执行 FEL 内存抽检，报告保留 SKIP。
- `--report-dir 目录` 指定记录位置。全项 QC 的退出码 0 表示判定项全部通过且取得频偏读数，1 表示失败，2 表示未测完。中断测试也保留已测项目。断电重启即可退出 RAM 环境。

### 对照 BLE 与时钟频偏

视频首页和结果页并列显示 BLE 扫描与“C3 相对 D1s 频偏”。正值表示 C3 快，负值表示 C3 慢。例如 `+13.06 ppm` 表示 D1s 走 1 秒时 C3 约多走 13.06 微秒。即使 BLE 窗口内收到 0 个地址，只要两个计时器的采样成功，屏上仍显示有符号读数。

工位比较 C3 的 SYSTIMER 与 D1s 标称 24 MHz 的 `rdtime`。每轮通过 UART 发送间隔约 1.75 秒的两个标记，取四轮结果的中位数。两个计时器的相对速率是该项目的测量对象，绝对晶振误差和射频载波频偏需要外部参考。

JSON 中 `results.ble` 保留扫描判定，`results.xtal_ppm` 独立记录测量状态。`MEASURED` 对应板端“已测”，详情中的 `relative_ppm` 为中位数，`bounds` 为根据标记计时边界估算的范围，`spread_ppm` 为四轮结果的最大值减最小值。当前工位未设置频偏合格限值，读数只供比对。测量失败记为 `FAIL`，缺少回执可记为 `SKIP`，这两种情况均无有效频偏读数。

### 原生 FEL 的临时固件

工位用 D1s 片内 SRAM 程序控制 C3 的 EN、BOOT 和 UART3，从 ESP32-C3 下载 ROM 将测试程序载入 IRAM/DRAM。C3 用随机数确认这次 UART 会话，读取 BQ25601 的型号和实时状态、采集电池 ADC；Linux 启动后通过 SPI0 单独发出 12 字节随机挑战。充电器不重配，避开读清故障寄存器。电压使用芯片出厂校准值，报告不推算电池百分比。

srgnboot 从 FEL 初始化 DDR，并用 SWIO 将诊断程序加载到 CH32V006 的 8 KiB SRAM。先识别芯片、逐字回读、从 RAM 恢复执行，再通过 I²C 0x2a 核对临时程序的 QCR 标志。Linux 使用这份程序产生的真实输入快照。D1s 的 OpenSBI、内核、设备树、initramfs、片源及字体都由工位提供。QC 设备树将 boot0、opensbi、boot、rootfs 和 data 五个 NAND 分区都标为只读，SD 直接读块，不挂载文件系统。报告存于电脑。

测试会复位和接管处理器，覆盖 RAM，改变屏幕、GPIO 和运行时状态。三个芯片完全掉电后临时程序消失；有电池时需同时断开电池和 USB 才是完全掉电。QC 不刷写 D1s NAND、C3 Flash/NVS/eFuse 或 CH32 Flash/选项字节。量产夹具若要求从通电起就禁止执行原有软件，还需在上电前控制启动绑带与复位；单凭电脑发现 FEL 无法推断上电前后已有固件做过什么。

打包会从 srgnboot 源码单独编译 `ddr.bin`。该版本使用 srgncity 的 DDR2 训练参数，通过 SRAM 中的 eGON 保留区返回识别容量。DDR PLL、PHY 或控制器状态等待超过 250 ms 时，报告含寄存器地址和最后读值。工位只在收到有效回执并确认 64 MiB 后写入测试数据。

默认临时 BMC 检查覆盖 UART、SPI、充电芯片、电压及 BLE。跳项会保留在报告中。电池检查反映瞬时遥测，全量充放电容量、射频灵敏度和 NAND 寿命需要独立测量。

## 制作工位包

在已配置 `epass_next_defconfig` 的 Buildroot 根目录执行：

```sh
make epass-factory-qc
```

可分发成品为 `output/images/epass-srgncity-qc.zip`，使用 `O=...` 时为该输出目录下的 `images/epass-srgncity-qc.zip`。构建依赖由 Buildroot 准备，包内使用固定 HEVC 测试片源。将同一 ZIP 复制到工位即可重复测试，使用时不需要 Buildroot、交叉编译器或 ESP-IDF。

菜单 `Filesystem images → ePass Next srgncity RAM factory QC bundle` 对应 `BR2_TARGET_EPASS_FACTORY_QC`，默认关闭；勾选后常规构建也会生成工位包。要嵌入磁盘内容校验基准，在命令中加 `EPASS_QC_REFERENCE_DIR=/绝对路径/发布镜像目录`，提供同一发布的三个镜像。硬件 QC 的构建和运行均允许省略此基准。
