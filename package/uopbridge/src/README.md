# D1s USB Composite：ESP32-C3 CDC + CH32V006 SWIO

独立 RV64 裸机固件，从 D1s SRAM `0x20000` 执行，通过 USB OTG 枚举复合设备：CDC ACM 双向桥接 UART3，独立 vendor bulk 接口桥接板载 CH32V006 单线调试口。无需 DDR、SPL、OpenSBI、Linux，不写 D1s 的 NAND。

接线：

- PG8：UART3 TX，接 ESP RX。
- PG9：UART3 RX，接 ESP TX。
- PE12：经反相级控制 ESP EN，输出高时拉低 EN。
- PE13：经反相级控制 ESP BOOT strapping（ESP32-C3 GPIO9），输出高时拉低 BOOT。
- PG13：CH32V006 SWIO。
- PG6：CH32V006 RST，输出低电平 / 输入高阻。
- D1s、ESP、CH32 共地，逻辑电平需匹配。

PE12/PE13 均为 GPIO 输出，经板上反相级连接 ESP：D1s 输出高电平时 ESP 引脚为低，D1s 输出低电平时 ESP 引脚为高。默认两路输出低，释放 ESP 复位和 BOOT。ESP32-C3 下载模式还要求 GPIO8 为高，参考 [Espressif 启动模式说明](https://docs.espressif.com/projects/esptool/en/latest/esp32c3/advanced-topics/boot-mode-selection.html)。

PG13/PG6 假定直接连接、有效电平不反相。SWIO 发送阶段推挽驱动，读取时切换输入高阻，需要目标侧上拉提供及时上升沿；本实现关闭 D1 内部弱上拉，不使用强拉高毛刺。固件启动、USB 复位及调试断开时释放这两根线，不主动复位 CH32。RST 不驱动高电平，无目标电源控制。

## 编译和启动

R0.5 通过 PE12 控制 ESP EN、PE13 控制 ESP BOOT，CH32 复位接 PG6。
在 D1s 进入 FEL 后执行 `BRIDGE_BOARD=n0.5 bash boot.sh`。

```sh
cd buildroot-next/package/uopbridge/src
make
# 先让 D1s 复位进入 FEL，然后执行：
bash boot.sh
```

默认使用 Buildroot 已构建的工具链；其他工具链可指定：

```sh
make CROSS_COMPILE=/path/to/riscv64-unknown-elf-
bash boot.sh CROSS_COMPILE=/path/to/riscv64-unknown-elf-
```

`make recovery` 编译 R0.5 的有屏救援镜像 `build-recovery/d1s-recovery-spl.bin`。
它包含 DDR2 初始化、BOE 屏点亮、1bpp 齿轮和 DDR 版 uopbridge。Buildroot 根目录运行
`make uopbridge` 会将 FEL 串口桥和救援镜像安装到 `output/images/uopbridge/`。
BMC 固件包依赖它。直接构建时指定 `RECOVERY_OUT=<目录>` 可以选择救援产物位置。

手动加载等效命令：

```sh
xfel version
xfel write 0x20000 bridge-n0.5.bin
xfel exec 0x20000
```

必须使用刚复位进入 FEL 的设备，避免先前 SRAM payload 的指令缓存影响入口。固件接管 USB 后不返回 FEL；主机上的 FEL 设备会消失，Linux 随后应出现 `/dev/ttyACM*`。再次加载需要让 D1s 重新进入 FEL。`xfel exec` 可能因为设备被接管而报告 USB 传输失败，是否成功以 CDC 枚举及实际通信为准。

## 使用

默认 115200、8N1；关闭串口工具的 RTS/CTS 硬件流控。请按实际枚举结果替换设备名：

```sh
python -m serial.tools.miniterm /dev/ttyACM0 115200
python -m esptool --chip esp32c3 --port /dev/ttyACM0 --baud 115200 chip-id
```

CDC DTR 对应 BOOT，RTS 对应 EN，模拟常见 Espressif 双三极管自动下载电路：仅 DTR 置位时拉低 BOOT；仅 RTS 置位时拉低 EN；两者同时置位或同时清零时均释放。EN 释放延迟 10 ms，允许主机分两次 ioctl 更新 DTR/RTS，先稳定 BOOT 再释放复位。默认上电均释放，不主动复位 ESP。

UART 时钟固定 HOSC 24 MHz，支持分频误差不超过 3% 的波特率，例如 9600、19200、38400、57600、115200、250000、500000、750000、1500000。230400、460800、921600、1000000 无法由该时钟可靠分频，会拒绝相应 SET_LINE_CODING。实际可达吞吐量需上板测试，先用 115200 验证。支持 5–8 数据位、无/奇/偶/mark/space 校验、1/2 停止位（5 数据位可选 1.5 停止位）。切换参数应在双向空闲时进行。

USB 使用 full-speed、64 字节 bulk 包。主机至 UART 路径通过 USB NAK 背压；UART 至主机有 4095 字节有效环形缓冲。没有 ESP RTS/CTS 接线，所以主机长期不读取时无法保证 UART 不丢字节。`bridge_stats` 中记录 UART 错误、接收缓冲溢出及收发字节数，可通过调试器读取，不向桥接串口插入日志。

## CH32V006 烧录与调试

桥实现 WCH OpenOCD v2.8 和 MounRiver Studio 2 烧录 CH32V006 所需的 WCH-LinkE RV 协议。
接口 0 使用 EP01/81 传命令和 DMI，EP02/82 传烧录数据和应答。CDC 接口 1/2
使用 EP03/83 传串口数据、EP84 发通知，三对 bulk 端点独立背压。
`1a86:8010` 是 WCH OpenOCD 固定匹配的开发用 USB 标识，桥保留 ePass 产品字符串和
`D1S-C3-0001` 序列号。主机按序列号和物理 USB 位置选择桥。

```sh
cd buildroot-next
make host-wch-riscv-toolchain uopbridge
python3 flasher/flash.py --no-system --wch
```

OpenOCD 的 `program` 流程先擦除 CH32 的 62 KiB 主 Flash。桥在识别芯片并检查保护
状态后操作主 Flash，通过现有 SWIO 写入和逐页回验。主机按 1 KiB 分组上传，桥每组
确认一次。WCH loader 数据只参与协议握手，实际写入由桥自身的 SWIO 后端完成。
脚本只在整份镜像逐字节回读一致后复位，并检查调试模块报告目标已运行。

MRS 的烧录库通过同一 USB 接口选择单线 SDI、获取芯片信息，再用自己的命令
擦除、写入和校验。项目可选 CH32V006F8U 和 WCH-LinkE。桥使用板上的单线
物理连接，不提供双线 SDI 模式。

SWIO 使用 24 MHz 时间基准。发送 1、0 的附加低电平延时分别为 1、16 个 tick，
读取释放后等待 2 个 tick 采样，帧间等待 8 µs。实际脉宽还包含 GPIO 访问开销。
输入低电平等待超过 50 µs 即报告超时。

每次主循环最多执行一个调试命令。SWIO 位传输期间暂不服务 UART，异常慢释放可能延长阻塞；物理复位等待期间会继续接收 UART 到环形缓冲。高速持续 UART 与调试并发的无丢包能力尚未验证，先用 115200 验证，并检查 `bridge_stats.uart_overrun/rx_dropped`。SWIO 写没有目标 ACK，成功只表示波形已发出，目标在线由后续 DMI 读取确认。

## 验证边界

链接器检查 32 KiB SRAM 容量并保留至少 4 KiB 栈。

硬件寄存器依据工作区内 Linux 7.1.6 的 D1 pinctrl/CCU 驱动及 U-Boot 2026.07 的 sunxi MUSB/PHY 实现核对。

执行 `make test` 可运行四组 mock 测试，覆盖引脚复用、串口参数、复位时序、USB
描述符与独立背压、WCH 烧录命令和失败处理，以及 SWIO 位序、换向和超时。

SWIO 协议参考和许可见 [THIRD_PARTY.md](THIRD_PARTY.md)。
