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

`epntool qc` 运行当前输出树的 `images/epass-srgncity-qc.zip`，例如 `epntool qc --help` 或 `epntool qc --auto`。首次使用请在该构建树执行 `make epass-factory-qc`。报告默认保存在调用目录下的 `qc-reports/`。

Python 环境包含 bleak、esptool 5.x 和 PyUSB；包依赖提供 dfu-util 与
usbaiohost。主机仍需安装 BlueZ、tmux 和 xfel。Buildroot 的 `uopbridge` 包生成桥接镜像，
`host-wch-riscv-toolchain` 提供 WCH OpenOCD。

- 桥接镜像默认取 `output/images/uopbridge/bridge-srgncity.bin`，也支持 `--bridge-bin`。
- 主机刷机工具核对 uopbridge 的 USB 序列号和端口。
- 刷机、桥接和出厂 QC 使用平台 `srgncity`。USB 的 `model` 只用于显示，平台与架构通过 `platform` 和 `arch` 核对。
- USB 权限和 BlueZ D-Bus 权限由主机管理，不自动 sudo 或变更权限。

所有需要 BLE 的命令，未传 `--mac` 时扫描并显示编号列表，单设备也需要选择；
非交互环境必须提供 `--mac`。不保存默认 MAC，不自动连接扫描到的第一台。
连接时使用首次扫描得到的设备对象，GATT 服务解析完成后才释放扫描会话，避免 Linux 切回经典蓝牙发现时延迟 BLE 建链。

## BLE 配对与设备命名

所有 BLE 命令均通过 GATT `0x0a` 应用层配对与 AES-128-GCM 会话加密通信（不依赖系统 BLE SMP 绑定），详细协议见 `epass_bmc/docs/ble-pairing.md`。首次通过 BLE 访问设备前，先运行 `epntool pair`：

```sh
epntool pair                            # 扫描并配对（按设备状态自动走 6 位比对码或齿轮救援按键确认）
epntool pair --mac AA:BB:CC:DD:EE:FF    # 指定 BLE 地址配对
epntool pair --qr "<二维码URL或ticket>"  # 使用板上「设置 → 蓝牙与设备」二维码免确认配对
epntool pair --name "莫斯提马的通行证"   # 设置当前已配对设备的 UTF-8 自定义名称（最长 32 字节）
epntool pair --list                     # 查看本机已保存的绑定列表
epntool pair --forget <id|all>          # 删除本机保存的绑定记录
```

本机绑定凭据保存在 `$XDG_CONFIG_HOME/epass/ble-bonds.json`（默认 `~/.config/epass/ble-bonds.json`，权限 `0600`）。完成配对后，`info`、`monitor`、`ota-ble`、`ota-wifi`、`flash`、`wifi --via ble`、`sync-time`、`boot`、`reset`、`fel` 等 BLE 命令会自动查本地凭证完成前向保密 `RESUME` 与全通道 AEAD 加解密；设备未配对或被板端清除绑定时，会提示重新运行 `epntool pair`。

## 输入镜像

USB 刷写会在主机临时目录保存本轮所选镜像的独立副本，完成或报错后清理。
请预留足够的临时空间。无线升级将同一批字节保存在内存中。
清单校验、生成传输摘要和刷写均使用已固定的内容。进入 FEL、配网或等待连接期间
重新构建镜像不会改变本轮传输，使用新版镜像需要重新执行命令。

## USB 全量烧录

`flash --via usb` 会在请求进入 FEL 前锁定 APP 的物理端口。指定
`--serial` 时请从 APP 模式开始，先断开其他 FEL 或救援桥设备，
不要同时使用 `--manual-fel`。切换后只接受原端口上唯一的 D1s FEL。

烧录类命令必须在已配置的 Buildroot 根目录运行，只读取当前
`output/images`，不接受任意外部镜像目录。`--dry-run` 校验镜像并打印范围，
不扫描、不连接、不复位设备。

```sh
epntool flash --dry-run
epntool flash
epntool flash --mac AA:BB:CC:DD:EE:FF
epntool flash --wipe
epntool flash --scrub
epntool flash --factory --dry-run
epntool flash --factory
epntool flash --manual-fel
epntool flash --via usb
epntool flash --via usb --dfu-speed fs --bmc
epntool flash --only logo --via usb
epntool flash --via usb --only bmc --no-bmc-bl --dry-run
epntool flash --via usb --only bmc --no-bmc-bl
epntool flash --no-logo
epntool flash --only boot rootfs
epntool flash --bmc
epntool flash --bmc --no-bmc-bl
```

USB DFU 默认允许高速协商（`--dfu-speed hs`）。若无法枚举 DFU 或下载中途报
`LIBUSB_ERROR_IO`，可加 `--dfu-speed fs` 限制为全速（12 Mbps）。该参数只影响
srgnboot 的 DFU 阶段，与擦除选项独立。可用 `--dry-run` 检查所选模式。

默认更新 D1s NAND 的 opensbi、boot、rootfs，并经同一根 USB 将发布的
`output/images/boot-logo.c8.gz` 写入 ESP 的 `boot_logo` 分区。此资产由板级
BOE 开机图无损转换而来。全量刷机会替换设备上的自定义图，`--no-logo` 可保留
它。局部刷写仅在 `--only` 包含 `logo` 时更新开机图。`--only logo` 跳过
D1s NAND，写后回读 Logo，再检查正常启动实际采用的 eGON 头。
主机通过 FEL 注入 `srgnboot.bin` 运行 DFU。加 `--bmc` 更新带 srgnboot 的 BMC 应用和
BMC bootloader。触控由 srgnboot 按需从 BMC 获取并更新。
`--wipe` 清除 APP data；`--scrub` 对 APP NAND 全片强制重擦并重扫坏块，隐含
wipe，不擦除 BMC 的 NVS/storage。`--no-bmc-bl` 保留 BMC bootloader，照常更新 BMC 应用。
首刷需要 bootloader。检测到分区表扇区全为 FF 时，工具用发布包的分区表和
初始 OTA 数据安装 BMC 到 ota_0，并逐项回读。新表中 ota_0 位于 `0x220000`，
ota_1 位于 `0x40000`。已有分区表的设备按实读布局和活动槽写入，普通更新保留分区表。

BMC 大于 `0x180000` 字节时，组合刷写在进入维护前核对设备报告的布局和槽容量。
已处于 FEL 或 USB 桥时无法提前核对，请先执行 `epntool flash --only bmc`，
按实际分区表检查容量，再单独刷写系统。若旧表容量不足，停止更新，
不要用出厂全擦代替普通升级。显式出厂重置按发布包的初始布局重新安装。

在已装好系统的设备上，只通过 USB 更新 BMC 应用时，使用
`epntool flash --via usb --only bmc --no-bmc-bl`。先追加 `--dry-run` 核对目标。
该操作写入并回读当前活动的 ESP 应用槽，保留 bootloader、分区表、OTA 槽选择、
D1s NAND 和开机 Logo。请保留可用的旧镜像，保持 USB 供电至重启完成。
`--only bmc` 和 `--bmc` 一样默认包含 BMC bootloader，不能与 `--no-bmc` 同用。
`--only` 可以同时选择多个目标，例如 `--only boot bmc`。
仅加 `--bmc` 会在原有默认目标上增加 BMC。

### 烧录时设置型号

在构建目录执行下列命令。型号为 1 至 48 个可打印 ASCII 字符，首尾不能有空格。平台固定为 `srgncity`，型号可按产品批次设置。

```sh
epntool flash --via usb --bmc --model "ArkEPassNext R0.6" --dry-run
epntool flash --via usb --bmc --model "ArkEPassNext R0.6"
epntool model set "ArkEPassNext R0.6"
```

空白 ESP 和显式 `--factory` 初始化时，工具用 ESP-IDF 的 NVS 生成器写入 `bootinfo/model`，逐字节回读后再提交分区表。首刷进入 Quick Start 后无需切到 APP 模式。未提供型号时，空白设备或全擦后的设备显示 `ArkEPassNext`。

普通更新省略 `--model` 即保留原型号及其他 BMC 配置。已有设备升级并指定型号时，先启动新固件，再在原端口进入 APP USB 管理模式。工具通过 BMC 单键写入型号，使用 `epnbmc fel` 和 USB 桥重启 BMC，再次连接 APP USB 核对型号。已是指定型号则跳过写入和这次重启。仅改名可用 `epntool model set`，支持 `--serial`、`--usb-port`、`--bridge-bin` 和 `--dry-run`。改名不修改用户设置的蓝牙别名。

### 擦回空片待刷

`erase-nand.bin` 由 srgnboot 包构建，与正常启动及维护共用 SPI1 NAND 驱动。HYF2GQ4U（C9 52）在 75 MHz 四线回读时延迟一周期采样。更新首级后请执行 `make srgnboot-rebuild` 刷新擦除程序。

**不可撤销。** `epntool erase` 清除系统、用户数据、触控固件、BMC、型号、开机图和设备端蓝牙绑定，不重装固件。保留 NAND 坏块标记、芯片出厂信息和 SD 卡内容。坏块不保证可擦除，此命令不用于安全销毁数据。

旧构建树先运行 `make srgnboot-rebuild uopbridge-rebuild host-epntool-reinstall`。只接一台 srgncity，可从原生 FEL、配套 USB 救援桥或「管理 APP」开始。在「快速上手」时先退出，在通行证「主菜单 → 设置 → 连接与设备 → USB 模式」选择「管理 APP」。执行期间保持供电。

```sh
epntool erase --dry-run
epntool erase
```

可加 `--usb-port PORT` 限定物理端口。`--dry-run` 只检查本地工具和镜像。实际执行时，工具先由板端探测 NAND，支持 128、256、512 MiB，每块 128 KiB。每批 8 块，解锁前重新核对 SID、容量和范围，跳过坏块并逐页校验已擦除的块。旧版 `erase-nand.bin`、未知型号、容量变化或校验失败都会终止流程。

NAND 通过后，工具擦除并回读 CH32 主 Flash，最后清空 ESP NOR 并比对整片空白摘要。全部通过后核对同一 D1s 返回 FEL，接着可用网页端「工具 → 首次刷机」或 `epntool flash --manual-fel --bmc` 安装系统。要一次清空并重装用下文的 `epntool flash --factory`。

### 出厂重置与维护入口

`--factory` 清除整片 D1s NAND、ESP NOR 和 CH32 主 Flash。它重装全部系统镜像、
ESP 分区表、bootloader、初始 OTA 数据、BMC 和发布 Logo，并经 WCH OpenOCD
直接擦写触控固件，回读整个 CH32 主 Flash。设备上的用户数据与 BLE 绑定会清除。
需要配套的新 uopbridge 镜像，可用 `make uopbridge-rebuild host-epntool-reinstall` 更新。

先校验全部镜像，再探测原生 FEL 和 uopbridge。已有 FEL 时直接刷写，已运行的桥由
USB 控制请求切至 FEL。FEL 注入和齿轮救援首级启动的是同一个桥镜像。两种状态都未发现时，默认用 BLE
请求进入 FEL，`--via usb` 改为由运行中的 APP 请求 BMC。`rescue` 是 `flash`
的别名，使用同一套参数和默认值。

配套的 uopbridge 在第一次 FEL 时预装，srgnboot 校验长度、入口标识和 SHA-256 后在 DFU 结束时进入桥接。主机在原物理端口核对桥和 CDC。没有维护入口的旧桥在组合刷写时仍通过 FEL 加载。

USB 仅在完整刷写 opensbi、boot 和 rootfs 后处理上次 OTA 留下的 `ota_pending`。若还选择了 BMC 或开机图，工具在回读校验成功后、复位前检查 BMC 的 `app_ota/pending`。只刷 NAND 时先尝试正常启动，连续两次结束维护后设备仍在配套 USB 桥上才连接 ESP 检查。缺少配套桥时，单刷 NAND 沿用直接启动流程，无法自动清理挂起标志。

只有标志置位时才删除该键，随后回读整个 NVS 核对其他内容。仅刷 BMC、开机图或部分 NAND、普通 USB 启动和 `--dry-run` 均不会触发清理。若仍处于救援状态，请完整刷写三个系统分区，或通过无线升级修复 `ota-status` 报告的全部目标。
桥接 CDC 串口可用 `--port` 指定。同一 USB 端口重新枚举出 MTP、APP、FIDO、
Electric Pass 或 Quick Start 任一正常模式后，刷写流程即完成。需要回读 NAND 镜像时，
进入 APP USB 模式后运行 `epntool verify`。从桥切换到 FEL 依赖 BMC 预置 FEL。

`--manual-fel` 在需要进入 FEL 时等待手动操作。刷写器不通过普通
串口 RTS/DTR 控制 APP；BMC 烧录复用 uopbridge 专用 ESP 复位/下载线路。
APP 镜像错误导致 BLE FEL 控制不可用时，停止并报告错误，不继续刷外设。

每次进入 FEL 时，工具都会重新确认 D1/F133 芯片与原 USB 端口。单个 FEL 阶段中 USB 设备重新枚举时会停止写入。请保持原 USB 线连接，排除多台设备同时进入 FEL 的情况，核对目标后再继续。

普通 USB 桥进入 ESP 下载模式后，如果在首次写入前连接或切换波特率失败，工具只会向同一端口、同一次枚举的原桥请求恢复启动。请检查设备重新上线及运行版本。若已经开始写入或回读失败，保持供电并用原桥修复。

## OTA

```sh
epntool ota-ble --dry-run
epntool ota-ble
epntool ota-ble --opensbi --bmc
epntool ota-wifi --ap
epntool ota-wifi --ssid MY_WIFI
epntool ota-wifi --ssid MY_WIFI --psk PASSWORD
epntool ota-wifi --url http://192.168.4.1
epntool ota-wifi --via usb --ssid MY_WIFI
```

默认更新 boot、rootfs。用 `--opensbi`、`--bmc` 增选目标，
用 `--no-boot`、`--no-rootfs` 跳过对应分区。`--no-reboot` 控制提交后的重启。
D1s 无线系统更新由 BMC 内嵌的 srgnboot 直接处理。首次切换协议须先单独升级 BMC 并重启。
首次切换 srgnboot 时同时选择 `--opensbi --bmc`，让新首级与 NAND 的
独立 OpenSBI 镜像配套安装。
rootfs 内容变化后旧 upper 被隔离，用户数据和已装包独立保留。

正常启动后可用 `epntool ota-wifi --via usb --ap --bmc --no-boot --no-rootfs`
只更新 BMC。主机直传 ESP 备用槽，校验成功后才提交。D1s 保持运行至重启。
齿轮救援已存在未完成的分帧传输时，用 `epntool ota-ble --bmc --no-boot --no-rootfs` 恢复。

### 分帧 OTA 提交确认和延迟重启

操作前记录已配对设备的 ID 和本轮命令打印的最后一份 END 回执。会话号用十进制。`bmc` 表示只更新 BMC，`system` 表示只更新 NAND，`combined` 表示组合更新。组合更新使用最后一份 NAND 镜像的会话号和长度。将下例中的变量替换为本轮记录。

```sh
epntool ota-status --mac "$BLE" --device-id "$ID"
```

- 若 `ota-finish` 超时，提交结果未知。先核对设备 ID、会话、目标和持久化字节数。仅当同一轮 END 已完成且仍待提交时，执行 `epntool ota-finish --mac "$BLE" --device-id "$ID" --target "$TARGET" --session "$SESSION" --size "$BYTES"`。如果设备已经提交，工具只查询，不再提交。
- 若使用 `--no-reboot` 或已确认 BMC 提交，执行 `epntool ota-reboot --mac "$BLE" --device-id "$ID" --target "$TARGET" --session "$SESSION" --size "$BYTES"`。纯系统更新提交后使用 `epntool boot --mac "$BLE"`。
- 若重启回复丢失，设备可能已启动。重新连接并核对运行版本和槽位，避免重复发送重启或重新上传。状态不全、会话不同、需要修复其他分区时，工具停止操作。

仅通过 Wi-Fi 直传 ESP 备用槽时，没有分帧 END 回执。请通过原 Wi-Fi 固件接口检查暂存和运行槽，按该接口的独立流程处理。

BLE OTA 的 `--att-payload` 默认 20。已确认协商 MTU 为 247 时可用
`epntool ota-ble --att-payload 224`。工具按带应答写入的协商 MTU 扣除
ATT 和加密开销，超过可用长度会在进入 OTA 前报错。

Wi-Fi 必须选择 `--ap`、`--ssid` 或 `--url`。前两种默认通过 BLE 配网，也支持
`--via usb` 经运行中的 APP→BMC SPI 配网；AP 模式
会显示热点信息，并等待电脑连接后继续。SSID 密码省略时隐藏输入；
`--psk` 可能进入 shell 历史，工具不打印它。`--url` 复用设备已建立的会话，
无需 BLE，令牌从 `BMC_TOKEN` 或隐藏输入读取；它不会自行建立 Wi-Fi 会话。

无线升级 BMC 前通过 BLE `device-info` 或 Wi-Fi `GET /v1/bmc/firmware`
核对 `bmc_layout` 和 `bmc_slot_size`。旧设备同时缺少这两个字段时，槽容量按
`0x180000` 处理。新布局每槽 `0x1e0000` 字节，只能安装带 `EPN-LAY2` 标志的
正式 BMC。常规工具不安装过渡固件。回执含非零 `guard_error` 时不继续提交或重启。

沿用已实现的上传/END 校验/提交协议，任一失败即停止，不自动重试提交。
各芯片不是原子事务。成功 ACK、USB 回读均不代表更新后屏幕/触摸功能验收。

## 开机 Logo

`epntool logo encode` 可离线将 PNG、JPEG 转换为启动资产。大图等比缩入 480×480，
小图保持原尺寸，居中合成到黑底画布。编码器尝试不同色数和采样分辨率，实际 gzip
压缩后选取预算内像素误差最小的候选，并报告字节数、实际用色和采样分辨率。
细节过多时可以退化成纯色，预算低于纯色文件大小时会报错。
编码文件是单个 gzip 成员，展开后前 1024 字节为 256 项小端 ARGB8888
调色板，随后是顺序排列的 230400 个 C8 像素。压缩文件上限为 65536 字节。

```sh
epntool logo encode logo.png logo.c8.gz
epntool logo encode --max-bytes 12000 photo.jpg logo.c8.gz
epntool logo encode --colors 32 logo.png logo.c8.gz
epntool logo encode --rgb565 board/rhodesisland/epass-next/logo/boot-logo-480.rgb565.gz original.c8.gz
```

先用 `epntool wifi --ap` 或 `epntool wifi --ssid MY_WIFI` 建立 BMC Wi-Fi 会话，
再让电脑接入该网络。保留 APP USB 连接时，工具自动读取会话 URL 和令牌。
还可以用 `--url http://设备地址` 连接已有会话，并从环境变量 `BMC_TOKEN`
或隐藏输入读取令牌。

```sh
epntool logo status
epntool logo set logo.c8.gz
epntool logo set --colors 32 another.png
epntool logo reset
epntool logo status --url http://192.168.4.1
```

直接设置 PNG、JPEG 时，工具先读取设备当前的 `capacity` 并以它为编码预算。
已有 C8 gzip 或通过 `--rgb565` 无损转换的资产按原数据核对容量。
成功设置后返回 `source=custom` 对应的 JSON，包含压缩长度、CRC32、
eGON 的总长度、校验和及可用容量。SC8S 首级通过 SPI0 读取开机图，eGON
只包含首级和 BootInfo。设备启动后可从 `/proc/device-tree/chosen/srgn,boot-logo`
读出本次所用压缩图的长度与 CRC32，均为大端 32 位整数，两项为零表示未使用自定义图片。
SC8L 首级保留拼接图像后的 eGON 校验逻辑。下次正常启动时，新图显示在屏幕中央，
首级在上方显示仿 BIOS 文字。`logo reset`
清除自定义图，首级直接绘制默认启动界面，此时 `logo status` 中的 `source` 为 `default`。若需要原品牌
Logo，可用上面的 `--rgb565` 命令转换后，再执行 `epntool logo set original.c8.gz`。
`--colors` 设置普通图片的调色板色数上限。

## USB 配网、FEL、启动和只读校验

```sh
epntool wifi --ap
epntool wifi --ssid MY_WIFI
epntool wifi --status --show-token
epntool wifi --stop
epntool fel
epntool fel --via uop
epntool fel --via app
epntool fel --via ble --mac AA:BB:CC:DD:EE:FF
epntool uop --via usb
epntool boot --via usb
epntool verify --dry-run
epntool verify --only boot rootfs
```

独立 `wifi` 默认 USB，也可 `--via ble`。密码省略时隐藏输入，会话 token
仅在 `--show-token` 时显示。`ota-wifi --via usb` 获取 URL/token 后走 HTTP，
全程无需 BLE；AP 模式仍需电脑连接设备热点。USB 多设备需要 `--serial`，
不能唯一识别时停止，不随意打开第一台。

`fel` 默认按 uopbridge、APP USB、BLE 的顺序尝试。`--via {uop,app,ble}` 只使用指定通道。
已经处于 D1s FEL 时直接确认枚举。由 USB 发起切换时，在原物理端口等待 FEL。BLE 通道以 BMC 的回复为准。
`--serial` 用于匹配 APP，`--mac` 用于选择 BLE 设备，`--timeout` 控制每次等待。

`epntool boot --via usb` 从唯一的原生 FEL 或 uopbridge 救援桥恢复正常启动，全程无需 BLE。
已在救援桥时，主机直接发送 USB 结束维护请求，可在任意目录运行。原生 FEL 下先用 `xfel`
确认 D1/F133，再把桥镜像加载到 SRAM。镜像默认取当前目录下的
`output/images/uopbridge/bridge-srgncity.bin`，也可用 `--bridge-bin PATH` 指定。
该命令启动设备上已有的系统，在原物理端口确认 ePass 正常 USB 模式后返回。
直接运行 `epntool boot` 默认使用 BLE。

APP 本机执行 `/usr/bin/epnbmc fel`：同步数据，设置
`/sys/class/power_supply/epass-bmc/reboot_fel`，通过正常 reboot 停止服务和卸载
文件系统。内核在 restart prepare 阶段发带 boot epoch 的 SPI FEL 请求，
BMC 在 ACK 已被读取后延迟一秒复位 APP 并提供 FEL SPL；未读取 ACK 则取消。
派生、重定向或执行重启程序失败时，`epnbmc` 会撤销请求。重启程序正常返回后，
如果 30 秒内系统仍在运行，看护进程也会撤销请求。兼容入口 `mstm-fel` 同样执行
`epnbmc fel`，不再单独写 RTC。两个入口共用互斥锁，已有请求时请等待该次操作结束。
主机最后检查原端口的 D1s FEL 枚举。
需要新版 Linux 补丁 0025、BMC 固件和 epnbmc。APP 已损坏或无法正常重启时，
使用 BLE 或 `--manual-fel`。

已有 Linux 构建目录不会自动重应用新增补丁，需重新应用板级补丁并构建内核。
BMC 是独立源码仓库；只重装 host-epntool 或重建 epass-tools 不会更新设备固件，
也不会把本地未发布的 BMC 修改自动接入 Buildroot 的 Git 源码包。

`verify` 默认只读比较 opensbi、boot、rootfs 与当前 `output/images`。
设备端 nanddump 使用 skipbad 模式，流式计算 SHA-256，并检查精确读取长度及
子进程退出状态；任一错误立即失败。不写 NAND，不把 OTA 的 RAM verify
当作 NAND 回读。仅比较镜像覆盖内容，不校验分区尾部、data、BMC、touch
或运行功能；使用 `--only` 限定分区。

## 日期和时间

```bash
epntool sync-time
epntool sync-time --force
epntool sync-time --force '2026-12-03T09:30:00+08:00'
epntool sync-time --usb --usb-port 1-2.1 --force
epntool sync-time --mac AA:BB:CC:DD:EE:FF --force
```

默认通过 BLE 提交电脑当前时间，指定 `--usb` 改用 USB。设备按自动校时开关决定是否采用。
`--force` 直接设置本次时间，保留自动校时开关的原值。日期时间可用 ISO 8601 格式，
省略时区使用电脑本地时区，省略日期时间使用电脑当前时间。
同时连接多个 USB 设备时，用 `lsusb -t` 确认物理端口并指定 `--usb-port`，或用
`--serial` 选择有序列号的设备。USB 校时会检查 D1s 型号和架构。

## 组件与应用

执行 `epntool package list --json` 查看 ROM、NAND、SD 和调试覆盖。独立 SDK 首次解压后运行 `"$SDK/relocate-sdk.sh"`，再载入 `. "$SDK/environment-setup"`。在任意工程目录可执行下列命令，`APP_DIR` 是含 appconfig.json 和可执行入口的成品目录，`FEED` 是应用目录外的独立输出目录。打包会替换该目录的 packages.json。

制包时，工具只在临时副本中将应用 UUID 统一为带连字符的小写格式，包内的 `appconfig.json` 与清单使用相同的值，源目录保持原样。
向同一仓库目录并发执行 `epntool package repository` 时，工具会等前一次发布完成后再合并清单。若同一版本的兼容范围重叠且内容不同，请提高应用版本或修订号后重新制包。仓库所在文件系统需支持目录 `flock`，手工覆盖清单不受此锁保护。

```sh
epntool package pack "$APP_DIR" --feed "$FEED"
epntool package plan "$APP_ID" --feed "$FEED" --scope app
epntool package install "$APP_ID" --feed "$FEED" --scope app
epntool package install "$FILE" --scope app
```

最后一条适用于直接安装单个 .eppk。安装盘默认是 NAND，符合 FAT32 规则的非内置应用可选 `--storage sd`。下面的固件打包、仓库导出和默认包目录示例在已配置的 Buildroot 根目录执行。`output/images/packages` 只含系统包，`output/images/apps` 提供独立应用。

```sh
epntool package bundle --output "$RELEASE_ZIP"
epntool package repository --output "$REPO" --release 2026.12.13.1
epntool package repository --output "$REPO" --feed "$HISTORICAL_ZIP" --release 2026.12.12.1
epntool package check --feed "$RELEASE_ZIP"
epntool package plan drm_app --feed output/images/packages --scope system
epntool package list --scope system
epntool package list --scope app
epntool package check
epntool package info video_player
epntool package pack output/target/app/video_player --revision 3 --feed "$FEED"
epntool package plan video_player --feed "$FEED"
epntool package upgrade video_player --feed "$FEED"
epntool package remove video_player
epntool package poll "$JOB" --serial "$APP_SERIAL"
epntool package retired
```

`bundle` 只导出固件制品、`release-manifest.json` 和内置版本清单 `packages/packages.json`。主机用 `package check --feed "$RELEASE_ZIP"` 读取清单比对版本。预检、安装、升级和修复使用独立 .eppk 或软件包目录。

整机打包和仓库导入均要求非空的 `boot.itb` 和 `rootfs.ubi`。两个默认更新目标必须与组件清单引用同一份根文件系统标识。Buildroot 在生成 UBIFS、封装 UBI 和组装启动镜像时依次写入 `output/images/epass-image-identity.json`，此文件只用于生成发布清单。若记录缺失、镜像被替换或标识不符，请按标准流程重新生成根文件系统和启动镜像，再执行 `bundle`。请勿手工补写标识或混用不同构建目录的产物。

缺少上述标识的历史 ZIP 仍可供 `package check` 比对组件版本，重新收录到仓库前须从对应版本重新构建。单独选择目标的刷写命令不受整机打包规则影响。

`repository` 将固件 ZIP、系统组件和用户应用分别放入静态仓库，由同一个 `manifest.json` 索引并保留版本历史。`--scope app` 或 `--scope system` 可分别导入软件包目录。`--feed` 指定历史系统 ZIP 时只导入固件，拒绝夹带 .eppk 的 ZIP。`package plan` 会标记降级，确认后使用 `package install "$FILE" --allow-downgrade`。

v3 全量清单按渠道汇总，兼容条件在每个版本的 `compatibility` 中。同一版本可以有适用范围互斥的构建，已发布的制品不可改写。制包时从应用的 `appconfig.json` 读取可选的 `compatibility.platforms`、`compatibility.arch`、`compatibility.abi`。默认使用 `srgncity`、`riscv64` 和 ABI 1。例如 `"abi":[1,3]` 只允许 1 和 3。主机会核对制品的平台标签与依赖，查询更新时按平台、架构和 ABI 筛选。出厂型号只影响显示。

应用包名从目录 ID 生成，简介和应用版本取自 `appconfig.json`。用 `--revision` 指定打包修订号。列表优先显示 `app_ver`，`package info` 和 `package list --json` 也提供用于升级比较的完整包版本 `version`。

普通应用无需提供 `usb_mode`。需要在 USB 模式中注册的应用，在版本 2 的 `appconfig.json` 中增加以下成员。打包时检查声明，安装后主界面按当前选用的应用清单加载，移除应用时自动移除入口。主界面和 USB 服务都需要支持插件交接。

```json
{
  "usb_mode": {
    "id": "sample", "name": "示例", "description": "使用 USB 示例功能。",
    "exclusive": true, "requires_host": true, "remember": false,
    "hide_from_apps": true, "requires_bmc_hci": false
  }
}
```

应用类型为 `fg` 或 `bg`，入口需要支持 `--usb`。后两个字段可省略，默认均为 `false`。ID 使用 `[a-z][a-z0-9_-]{0,30}`，保留 `greeter`、`epass`、`mtp`、`fido`、`charge`、`none`。名称和说明分别最多 39、383 个 UTF-8 字节。开发版可用 `epntool package install usb_ble --scope app --feed output/images/apps` 安装蓝牙适配器，或用 `usb_display` 安装 USB 副屏。卸载用 `epntool package remove usb_ble --scope app` 或 `epntool package remove usb_display --scope app`。

系统和应用均可免签制包。主机核对包和镜像的 SHA-256，设备用 apk-tools 3 校验文件内容。服务重启可能中断连接，重连后按任务号查询状态。

## 操作互斥

同一 BLE 地址的 monitor/info/控制操作共用进程锁，不同 BLE 地址可并行。
USB、FEL、OTA 和 verify 在设备身份或 USB 模式可能变化时，保守使用全局
传输锁，与其他 epntool 设备操作互斥。冲突立即报占用，异常退出释放内核锁；
保留锁文件，避免删除重建引发竞争。只保护同一主机、同一用户的 epntool，
直接使用 usbaiohost、xfel、其他软件或另一台电脑不受该锁管理。

## 调试

`sync-apps` 的内置软件覆盖写到 `/usr/local/epass-debug`，新 rootfs 自动隔离。用 `epntool package clear-debug` 撤销后重新启动相关程序。

```sh
epntool scan
epntool info
epntool monitor --log-dir ./logs
epntool usb devinfo
epntool usb sid
epntool usb put local.bin /tmp/local.bin
epntool usb exec uname -a
epntool uop
epntool fel
epntool boot
epntool reset
```

monitor 使用一个 BLE 连接、独立 tmux server，上方 APP 原始读写终端，下方
BMC 只读日志。APP 的 Ctrl-C/Ctrl-D 原样发给设备；`Ctrl-a d` 退出并清理
此次会话，`Ctrl-a` 再按方向键切换窗格。日志按 APP/BMC 分文件保存。
断线或显示队列积压会停止，不静默丢弃数据。monitor 当前需要 POSIX 终端。

两窗格就绪后，monitor 先订阅 APP 串口和 BMC 日志，分别暂存订阅初期的通知。
某一路连续 300 毫秒没有新数据时，工具向该路请求历史，从回放开始显示和写入
日志，避免把早到的开头显示两遍。若暂存已达 4096 字节，或两路订阅就绪后
2 秒内该路仍在持续输出，工具直接显示已接收的数据并继续实时接收，不再回放
该路更早的历史。回放请求失败时本次监视停止。已被设备缓冲区覆盖的内容无法恢复。

`epntool sid` 和 `epntool usb sid` 在 Linux USB 管理模式下输出四行。`epass_sid` 为 D1s SID（32 个十六进制字符），`c3_id` 为 C3 BLE MAC（12 个十六进制字符），`touch_chipid` 为 CH32V006 Chip ID（8 个十六进制字符），`touch_uid` 为触控芯片的出厂唯一编号（24 个十六进制字符）。触控标识缺失时对应两行输出 `unavailable`。多设备时可用 `epntool sid --serial SERIAL` 选择设备。

其他 `usb` 命令原样交给 usbaiohost，保留其帮助、选项和退出码。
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

未指定 `--serial` 时，`sync-apps` 在首个操作前要求唯一且带有序列号的 APP 设备，建目录、上传和刷新均沿用此序列号。多台设备请显式指定 `--serial`。`--dry-run` 不接触 USB。软件包提交后的轮询也绑定提交设备，断线期间只等待原设备。独立执行 `package poll` 时，建议指定提交作业时的序列号。设备未提供序列号时不能安全重连，请检查 USB 固件及 SID。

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
