# epntool

独立主机命令，统一 ePass 烧录、OTA、BLE 调试和 USB 文件/命令接口。
源码随 Buildroot 保存，安装到 `output/host/bin/epntool`，不写入设备 rootfs。
当前 host 包支持 Linux x86_64（glibc >= 2.34）、Buildroot CPython 3.14，Python 依赖逐项固定
版本与 SHA-256，下载由 Buildroot 管理；安装阶段离线执行，不依赖 ESP-IDF SDK。

## 安装和环境

`epass_next_defconfig` 默认启用 `BR2_PACKAGE_HOST_EPNTOOL`。已有配置执行
`make menuconfig`，在 Host utilities 中启用 host epntool，再执行：

```sh
make host-epntool
source output/host/environment-setup
epntool doctor
```

标准 `output/host/environment-setup` 的 PATH 已包含 `output/host/bin`，无需额外脚本。
也可以直接运行 `output/host/bin/epntool`。只修改工具源码时运行
`make host-epntool-reinstall`。

Python 环境包含 bleak、esptool 5.x 和 PyUSB；包依赖提供 dfu-util 与
usbaiohost。主机仍需安装 BlueZ、tmux 和 xfel。Buildroot 的 `uopbridge` 包生成桥接镜像，
`host-wch-riscv-toolchain` 提供 WCH OpenOCD。

- 桥接镜像默认取 `output/images/uopbridge/bridge-n0.5.bin`，也支持 `--bridge-bin`。
- OpenOCD 默认使用 Buildroot 安装的 WCH 版本，也支持 `--openocd`。烧录只匹配 uopbridge 的 USB 序列号和端口。
- 刷机和桥接使用 R0.5，命令行板型为 `n0.5`。
- USB 权限和 BlueZ D-Bus 权限由主机管理，不自动 sudo 或变更权限。

所有需要 BLE 的命令，未传 `--mac` 时扫描并显示编号列表，单设备也需要选择；
非交互环境必须提供 `--mac`。不保存默认 MAC，不自动连接扫描到的第一台。

## USB 全量烧录

烧录类命令必须在已配置的 Buildroot 根目录运行，只读取当前
`output/images`，不接受任意外部镜像目录。`--dry-run` 校验镜像并打印范围，
不扫描、不连接、不复位设备。

```sh
epntool flash --dry-run
epntool flash
epntool flash --mac AA:BB:CC:DD:EE:FF
epntool flash --wipe
epntool flash --scrub
epntool flash --manual-fel
epntool flash --via usb
epntool flash --no-bmc-bl
```

默认更新 APP 的 SPL/U-Boot/boot/rootfs、BMC 应用及 bootloader、touch，保留 APP 用户数据。
`--wipe` 清除 APP data；`--scrub` 对 APP NAND 全片强制重擦并重扫坏块，隐含
wipe，不擦除 BMC 的 NVS/storage。`--no-bmc-bl` 保留 BMC bootloader，照常更新 BMC 应用。
空白 ESP 的分区表或 BMC SPL 需用首次安装流程写入。

先校验全部镜像，再探测原生 FEL 和齿轮救援桥。已有 FEL 时直接刷写，齿轮桥由
USB 控制请求切至 FEL，两种入口全程不使用 BLE。两种状态都未发现时，默认用 BLE
请求进入 FEL，`--via usb` 改为由运行中的 APP 请求 BMC。`rescue` 是 `flash`
的别名，使用同一套参数和默认值。

APP 写完后，齿轮救援会回到 FEL。若从已有原生 FEL 开始且 DFU 后启动了正常 APP，
工具通过同一端口的 APP USB 再请求 FEL。由 BLE 或 APP USB 请求进入刷机的流程，
继续使用原控制通道处理再次进入 FEL。主机随后注入 uopbridge，写入并回读触控和 BMC。
桥接 CDC 串口可用 `--port` 指定。齿轮救援后还会等正常 APP USB 重新枚举，
回读四个 NAND 镜像并检查 BMC READY。如果 APP 停在 USB 模式选择界面，
选择 ePass 模式即可继续校验。齿轮桥切换依赖支持 USB 切 FEL 的 BMC 固件。

`--manual-fel` 在两个 FEL 阶段等待手动操作，全程不需要 BLE。不通过普通
串口 RTS/DTR 控制 APP；BMC 烧录复用 uopbridge 专用 ESP 复位/下载线路。
APP 镜像错误导致 BLE FEL 控制不可用时，停止并报告错误，不继续刷外设。

## OTA

```sh
epntool ota-ble --dry-run
epntool ota-ble
epntool ota-ble --no-bmc --no-touch
epntool ota-wifi --ap
epntool ota-wifi --ssid MY_WIFI
epntool ota-wifi --ssid MY_WIFI --psk PASSWORD
epntool ota-wifi --url http://192.168.4.1
epntool ota-wifi --via usb --ssid MY_WIFI
```

默认更新协议支持的全部目标：U-Boot、boot、rootfs、BMC 应用、touch。
用 `--no-uboot`、`--no-boot`、`--no-rootfs`、`--no-bmc`、`--no-touch`
逐项排除；`--no-reboot` 表示提交后不重启，与跳过 boot 分区不同。
OTA 不更新 SPL、BMC bootloader、data，也不支持 wipe/scrub。
rootfs 的旧 overlay 仍保留，可能遮住新系统同名文件。

Wi-Fi 必须选择 `--ap`、`--ssid` 或 `--url`。前两种默认通过 BLE 配网，也支持
`--via usb` 经运行中的 APP→BMC SPI 配网；AP 模式
会显示热点信息，并等待电脑连接后继续。SSID 密码省略时隐藏输入；
`--psk` 可能进入 shell 历史，工具不打印它。`--url` 复用设备已建立的会话，
无需 BLE，令牌从 `BMC_TOKEN` 或隐藏输入读取；它不会自行建立 Wi-Fi 会话。

沿用已实现的上传/END 校验/提交协议，任一失败即停止，不自动重试提交。
各芯片不是原子事务。成功 ACK、USB 回读均不代表更新后屏幕/触摸功能验收。

## USB 配网、FEL 和只读校验

```sh
epntool wifi --ap
epntool wifi --ssid MY_WIFI
epntool wifi --status --show-token
epntool wifi --stop
epntool fel --via usb
epntool uop --via usb
epntool verify --dry-run
epntool verify --only boot rootfs
```

独立 `wifi` 默认 USB，也可 `--via ble`。密码省略时隐藏输入，会话 token
仅在 `--show-token` 时显示。`ota-wifi --via usb` 获取 URL/token 后走 HTTP，
全程无需 BLE；AP 模式仍需电脑连接设备热点。USB 多设备需要 `--serial`，
不能唯一识别时停止，不随意打开第一台。

APP 本机执行 `/usr/bin/epnbmc fel`：同步数据，设置
`/sys/class/power_supply/epass-bmc/reboot_fel`，通过正常 reboot 停止服务和卸载
文件系统。内核在 restart prepare 阶段发带 boot epoch 的 SPI FEL 请求，
BMC 在 ACK 已被读取后延迟一秒复位 APP 并提供 FEL SPL；未读取 ACK 则取消。
主机最后检查 D1s FEL 枚举，不把 USB 命令返回当成 FEL 成功。
需要新版 Linux 补丁 0025、BMC 固件和 epnbmc。APP 已损坏或无法正常重启时，
使用 BLE 或 `--manual-fel`。

已有 Linux 构建目录不会自动重应用新增补丁，需重新应用板级补丁并构建内核。
BMC 是独立源码仓库；只重装 host-epntool 或重建 epass-tools 不会更新设备固件，
也不会把本地未发布的 BMC 修改自动接入 Buildroot 的 Git 源码包。

`verify` 默认只读比较 boot0/SPL、U-Boot、boot、rootfs 与当前 `output/images`。
设备端 nanddump 使用 skipbad 模式，流式计算 SHA-256，并检查精确读取长度及
子进程退出状态；任一错误立即失败。不写 NAND，不把 OTA 的 RAM verify
当作 NAND 回读。仅比较镜像覆盖内容，不校验分区尾部、data、BMC、touch
或运行功能；使用 `--only` 限定分区。

## 操作互斥

同一 BLE 地址的 monitor/info/控制操作共用进程锁，不同 BLE 地址可并行。
USB、FEL、OTA 和 verify 在设备身份或 USB 模式可能变化时，保守使用全局
传输锁，与其他 epntool 设备操作互斥。冲突立即报占用，异常退出释放内核锁；
保留锁文件，避免删除重建引发竞争。只保护同一主机、同一用户的 epntool，
直接使用 usbaiohost、xfel、其他软件或另一台电脑不受该锁管理。

## 调试

```sh
epntool scan
epntool info
epntool monitor --log-dir ./logs
epntool usb devinfo
epntool usb put local.bin /tmp/local.bin
epntool usb exec uname -a
epntool uop --rev n0.5
epntool fel
epntool boot
epntool reset
```

monitor 使用一个 BLE 连接、独立 tmux server，上方 APP 原始读写终端，下方
BMC 只读日志。APP 的 Ctrl-C/Ctrl-D 原样发给设备；`Ctrl-a d` 退出并清理
此次会话，`Ctrl-a` 再按方向键切换窗格。日志按 APP/BMC 分文件保存。
断线或显示队列积压会停止，不静默丢弃数据。monitor 当前需要 POSIX 终端。

usb 后所有参数原样传给 usbaiohost，保留其帮助、选项和退出码。
`exec` 不要加 `--`：参数进 `sh -c`，busybox sh 会把 `--` 当非法选项。
info 输出 BLE 地址、BMC 系统/电源/充电/功耗/广播状态 JSON；Linux 内核、
APP 版本和存储信息使用 `epntool usb devinfo`。doctor 检查 Python 模块、
主机命令和蓝牙适配器枚举，不把枚举当成连接或功能验收。

## 开发包同步

```sh
epntool sync-apps --dry-run
epntool sync-apps
epntool sync-apps --only epass_applications
epntool sync-apps --only quick_start
epntool sync-apps --skip-rebuild --only epass_drm_app
```

按当前 `local.mk` 里的用户态 OVERRIDE 包硬编码顺序重建并经 USB 上传：
`srgnvdec`、`epass_drm_app`、`epass_applications`、`usb_aio_handler`。
BMC/touch 固件不在此列。必须在 Buildroot 根目录执行；`make <pkg>-rebuild`
会清掉 `environment-setup` 留下的交叉编译环境变量，避免 `CXX` 等把编译带偏。
`--only` 可写包名或 `/app` 下应用名；`--skip-rebuild` 只上传已有
`output/target` 产物。上传不重启正在跑的进程。

## 没有 BLE

可用 USB BLE 适配器提供主机蓝牙；USB 烧录/uop 也可先手动进入 FEL，再用
`--manual-fel`。USB 文件、exec、devinfo 不需要 BLE。
已有有效 Wi-Fi OTA 会话时可用 `ota-wifi --url`；运行新版 APP 时也可通过
`wifi --via usb` 或 `ota-wifi --via usb` 新建会话、`fel --via usb` 进入 FEL。
手机中转与设备自主 Wi-Fi 配置目前没有实现。

## 验证

```sh
python3 -m unittest discover -s package/epntool -p 'test_*.py'
python3 -m unittest discover -s flasher/tests
```
