# 早期 uopbridge 的 minichlink 后端

以下是自定义 USB 协议版的历史记录。当前 Buildroot 镜像的烧录入口见
[WCH OpenOCD 用法](../README.md#ch32v006-烧录与调试)。本目录的
`99-uopbridge.rules` 用于当前桥的 USB 序列号。

CDC 保留 ESP32-C3 串口用途，interface 2 是板载 CH32V006 的调试接口（SWIO PG13、RST PG15）。这是自定义 USB bulk 协议，通过 minichlink 提供烧录、读回及 GDB；并不仿真 WCH-LinkE USB 协议，不能直接用于 WCH-LinkUtility、官方 WCH IDE 或未修改的 OpenOCD。

## 构建

Linux 需要 Git、Make、GCC、libusb-1.0 和 libudev 开发包，例如 Debian/Ubuntu 的 `build-essential libusb-1.0-0-dev libudev-dev`。

```sh
./host/build.sh
./host/test.sh
```

脚本固定使用 [ch32fun](https://github.com/cnlohr/ch32fun) 提交 `618bba58c615ed29dc99e6ea92d869c914b6a8c0`，在忽略的 `host/build/ch32fun` 中应用 `minichlink.patch` 并复制后端。此目录是可丢弃构建目录，每次构建都会恢复上游受版本控制的文件。可从本地仓库复制，原仓库不会被修改：

```sh
CH32FUN_SOURCE=/path/to/ch32fun ./host/build.sh
```

构建产物为 `host/build/ch32fun/minichlink/minichlink`。主机工具和桥接固件需配套使用。

## 使用

显式指定 `-C uopbridge`；自动扫描不会探测本设备。下面从项目根目录运行。正常连接会初始化 SWIO，随后 minichlink 建立调试会话并暂停目标，不会主动拉低物理 RST；不能把 `-i` 视作不影响目标运行的只读操作。

```sh
host/build/ch32fun/minichlink/minichlink -C uopbridge -i
host/build/ch32fun/minichlink/minichlink -C uopbridge -w firmware.bin flash
host/build/ch32fun/minichlink/minichlink -C uopbridge -r readback.bin flash "$(stat -c %s firmware.bin)"
cmp firmware.bin readback.bin
host/build/ch32fun/minichlink/minichlink -C uopbridge -b
```

GDB 服务使用 minichlink 自带实现，默认端口 2345。断点/单步能力受上游对 CH32V006 的支持限制，速度也受每个 DMI 访问一次 USB 往返影响：

```sh
host/build/ch32fun/minichlink/minichlink -C uopbridge -G
# 另一终端：
gdb-multiarch firmware.elf
# GDB 内：
# target remote localhost:2345
# break main
# continue
```

物理 RST 脉冲使用厂商命令，`-X` 必须放最前面以跳过上游的目标初始化，便于目标调试失联时单独复位：

```sh
host/build/ch32fun/minichlink/minichlink -X reset -C uopbridge
```

没有目标电源控制，不支持 `-3/-5/-t/-f` 和电源循环解砖 `-u`，也不支持 connect-under-reset。RST 若被目标配置为 GPIO，复位脉冲可能无效。正常退出发送 disconnect 释放 GPIO；USB 异常后本会话禁用，不能再发送 disconnect；强制杀进程等异常退出也不能保证发送，因此应重新插拔 bridge USB。

Linux 如需非 root 使用，可手动安装规则后重新插拔（`uaccess` 适用于本机活动桌面会话）：

```sh
sudo install -m 644 host/99-uopbridge.rules /etc/udev/rules.d/99-uopbridge.rules
sudo udevadm control --reload-rules
```

后端仅 claim interface 2，不切换 USB configuration、不解绑 CDC 驱动。Windows 尚未编译验证；若移植，WinUSB 应仅绑定调试 interface 2，不能覆盖整个 composite 设备的驱动。当前 VID/PID `1209:d1c3` 为项目使用值，不代表已取得公共分配。

## 传输及错误

VID/PID `1209:d1c3`，OUT `0x03`、IN `0x83`，每次请求及回复恰好 8 字节：请求 `[55, op, seq, reg, value LE32]`，响应 `[aa, op, seq, status, value LE32]`（55/aa 为十六进制）。op 0 查询协议版本 `0x00010001`，1 DMI 读，2 DMI 写，3 connect，4 reset（value 必须为 0），5 disconnect。DMI 寄存器必须小于 128。

status 1 无效请求、2 SWIO 超时、3 未连接；均返回负错误码。SWIO 写本身没有目标 ACK，写成功仅表示波形已发送，不能证明目标在线。USB 超时、短包、魔数/op/序号不匹配后锁死当前会话，以免旧响应被误用于下一次操作；请重新插拔设备后重试。`not accessible` 先检查 USB 枚举和权限，`cannot claim` 检查调试接口是否被其他进程占用，`SWIO timeout` 检查目标供电、引脚及 SWIO 时序。

模拟测试覆盖接口选择、数据端序、协议版本、连接/释放、RST 命令、无电源控制、寄存器校验、SWIO 错误、USB 超时/短包/错序及故障后禁止重用。不能代替硬件时序测试。
