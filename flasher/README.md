# ePass 烧录工具

此目录是 Buildroot 仓库中的源码，`make clean/distclean` 不会删除。
无线协议实现 `bmc_ota.py`、ESP 查询工具 `esp_ota.py`、USB ESP 辅助实现
`flash_esp.py` 和主机测试都在此目录，
不依赖外部 `epass_bmc/tools`。post-image 从这里打包副本到 `output/images/flasher/`；
output 副本可以被 clean 删除，重新打包可恢复。根目录 `flash.py` 仅兼容旧 USB 入口。

以下命令在 Buildroot 根目录执行。默认读取 `output/images`，可用 `--images PATH`
指定其他产物目录；从打包副本运行时默认读取其父 images 目录。

## USB：首次或完整系统烧录

```sh
python3 flasher/flash.py
python3 flasher/flash.py --only boot rootfs
python3 flasher/flash.py --dfu-speed fs --only boot rootfs
python3 flasher/flash.py --no-system --esp \
  --esp-port /dev/ttyACM0 --esp-image ../epass_bmc/build/epass_bmc.bin
```

`--dfu-speed hs` 是默认值，允许高速协商。USB 连接不稳定时，`--dfu-speed fs`
将 srgnboot DFU 限制在 12 Mbps。发布包的 `flash.sh` 接受同一参数。

FEL 运行 `srgnboot.bin` 初始化 DDR，主机写入 Mostima 信箱后调用同一首级的 DFU 入口，默认写入 opensbi/boot/rootfs。
srgncity 的维护界面按当前镜像显示目标名、起始地址、最后处理的字节地址和进度。
USB 和无线脚本会在连接前检查 boot.itb 的两段 FIT、srgncity 平台、CRC 和 Linux 内核。
独立 OpenSBI 请选择 opensbi 目标，不能将任一单段 FIT 当作 boot。
USB 由刷写脚本通过 FEL 信箱传入所选文件大小，OTA 从 BEGIN 帧读取长度。
进度条随接收字节数推进，另列已写字节数。没有长度时显示 `--%`。
切换目标时进度归零，100% 表示当前目标收尾完成。
`--only` 限定分区；`--wipe` 清除用户 data，
`--scrub` 强制全片擦除并重扫坏块，均需显式选择。

使用 `--esp` 选择 BMC（包含 srgnboot、CH32），`--no-system` 跳过 NAND。ESP 需要 `--esp-port`，默认应用为 Buildroot
产物 `images/esp/epass_bmc.bin`，可通过 `--esp-image PATH` 覆盖；
可加 `--esp-bootloader PATH` 同时更新 bootloader。
进入下载模式前，应用必须包含 epass_bmc 项目描述，引导程序必须包含 ESP32-C3 引导描述。
即使不更新 Logo，两种镜像也不能互换。

仅更新 ESP 应用时，可指定 `--esp-baud 500000` 加快写入和完整回读校验。
连接时仍使用 115200，加载 esptool stub 后再切换。通信不稳定时去掉该参数
或显式指定 `--esp-baud 115200`。当前 uopbridge 的 UART 时钟无法准确分频到
460800 或 921600。此选项不影响 NAND 的 DFU 速率。

```sh
./output/host/lib/epntool/venv/bin/python flasher/flash.py \
  --no-system --esp --esp-port /dev/ttyACM0 --esp-baud 500000
```

ESP 已有分区表时，工具更新活动应用槽，保留分区表、OTA 选槽数据和 storage。
主机按 ESP 实读表及 OTA 子类型选择目标。旧表的两槽从 `0x20000` 和 `0x1a0000`
开始，各 `0x180000` 字节。新表按地址先放 ota_1（`0x40000`），再放 ota_0
（`0x220000`），各 `0x1e0000` 字节。首次安装新表时从 ota_0 启动。
发现未知布局、分区重叠或镜像超出设备槽容量时停止。常规工具拒绝过渡固件，
新表只接收偏移 288 处含 `EPN-LAY2` 的 BMC。旧表可以接收能装入原槽的新版 BMC。

`SC8L` 和 `SC8S` 是首级里的开机图协议标识，独立于分区表版本。前者将图片拼入 eGON，
后者用 SPI0 按需读取，压缩图可用 65,536 字节。USB 更新先检查活动应用内的首级，
`SC8S` 还需检查其内嵌的救援桥。写图后用长度和 CRC32 核对实际启动图。

直接从 FEL 启动时无法在写入 NAND 前确认 ESP 分区。大于 `0x180000` 字节的
BMC 请用 `--no-system` 单独更新。已开机的设备可用 epntool 从 APP USB 或 BLE
核对槽容量后组合更新。出厂重置会清除设备数据并按发布表重新初始化。

完整刷写 opensbi、boot、rootfs 并同时更新 ESP 时，先核对镜像、分区表和 OTA 选槽数据，
再清除上次 OTA 遗留的 `app_ota/pending`。该操作只把置位的 U8 键标为已删除，
不擦除 NVS 扇区，并回读整个 NVS 核对差异。仅刷 BMC、Logo 或部分 NAND 时保留此标志。
分区表扇区全为 FF 时，首刷必须同时提供 ESP 应用、bootloader 及同目录的
`partition-table.bin` 和 `ota_data_initial.bin`，初始选槽必须指向 `ota_0`。
文件齐全时工具会在请求下载前预检，完成镜像回读后才写入分区表。
缺少初始文件时，普通更新仅适用于已有布局的设备。空片会在写入前停止。

每次进入 FEL 时，工具都会重新确认 D1/F133 芯片与原 USB 端口。单个 FEL 阶段中 USB 设备重新枚举时会停止写入。请保持原 USB 线连接，排除多台设备同时进入 FEL 的情况，核对目标后再继续。

普通 USB 桥进入 ESP 下载模式后，如果在首次写入前连接或切换波特率失败，工具只会向同一端口、同一次枚举的原桥请求恢复启动。请检查设备重新上线及运行版本。若已经开始写入或回读失败，保持供电并用原桥修复。

空片及出厂全擦可加 `--initial-model "ArkEPassNext R0.6"`。工具从发布分区表获取 NVS 范围，使用 ESP-IDF 的 `esp_idf_nvs_partition_gen` 生成 `bootinfo/model` 并回读。已有设备沿用原 NVS。如需对已有设备单独设置型号，使用 `epntool model set "ArkEPassNext R0.6"`，或在升级命令中加 `epntool flash` 的 `--model` 参数。

上层 `epntool flash` 默认同时写入 ESP 的发布 Logo。直接调用此脚本时可用
`--boot-logo output/images/boot-logo.c8.gz --esp-port /dev/ttyACM0`
选择这项操作。只写 Logo 可同时指定 `--no-system`。
旧表保留 `0x320000` 至 `0x39ffff` 的双区更新，兼容原 `d1s_spl` 与未登记空洞。
新表的 `0x2f000` 为独立记录扇区。先使旧记录失效，在 `0x30000` 写入至多 64 KiB
图像并完整回读，最后写记录和有效标记。中断后可不带自定义图启动。

系统需要 xfel/dfu-util。外设桥接镜像默认取 `images/uopbridge/bridge-srgncity.bin`，
由 Buildroot 的 `uopbridge` 包生成。使用 `--bridge-bin` 指定其他桥接镜像。
同一台主机只可连接一个处于桥接模式的 ePass。ESP 需要当前 Python 安装
`esptool>=5,<6`。桥接枚举和串口归属检查依赖 Linux sysfs。

系统分区共用一次 DFU 枚举。主机在原 USB 端口检查 VID/PID 和枚举代次，不再为每个分区扫描全部 USB 设备。
使用配套的桥时，首次 FEL 将桥预装到 DDR，DFU 后直接切换到 uopbridge。
单刷 NAND 时先请求正常启动。连续两次请求后仍停在桥上，工具才通过原 USB 端口
连接 ESP，检查并清除 `ota_pending` 后复位。此时需要 esptool 和串口读写权限。
单刷 NAND 时若缺少配套桥，srgnboot 直接请求 BMC 启动，无法清除挂起标志。
维护引导在切换前发送 EPASS-DFU-NEXT，通知 BMC 在外设写完重启后直接启动系统。
不带 维护入口的自选桥仍通过第二次 FEL 加载。只刷外设时可从 FEL 或已运行的桥接开始。
刷写完成后，主机向同一端口的桥发送 USB vendor 控制请求。桥通过 UART3
通知处于 FEL 状态的 BMC 启动 srgnboot。主机每隔 4 秒重发，给刚复位的
BMC 留出启动时间。发过两次仍停在桥接时，主机请求桥释放 ESP BOOT 并脉冲
EN 一次，再等 4 秒继续发帧，直到同一端口枚举出任一 ePass 正常 USB 模式或超时。

## OTA：BLE 或 Wi-Fi

```sh
# BLE，默认只更新 boot/rootfs
python3 flasher/ota.py --address AA:BB:CC:DD:EE:FF
# Wi-Fi，经 BLE 配网，密码交互输入
python3 flasher/ota.py --transport wifi --address AA:BB:CC:DD:EE:FF --wifi-sta MY_SSID
# 复用已建立的 Wi-Fi 会话，令牌交互输入
python3 flasher/ota.py --transport wifi --url http://192.168.4.1 --only rootfs
# 显式更新 NAND 上的 OpenSBI
python3 flasher/ota.py --address AA:BB:CC:DD:EE:FF --only opensbi
# 仅升级 ESP
python3 flasher/ota.py --address AA:BB:CC:DD:EE:FF --no-system --esp
# 同一 Wi-Fi 事务更新系统和 ESP
python3 flasher/ota.py --transport wifi --url http://192.168.4.1 --esp
```

`--transport ble|wifi` 默认 BLE。Wi-Fi 的 `--wifi-sta`、`--wifi-ap`、`--url`
三者互斥；STA/AP 需要 BLE 地址，AP 按提示切换电脑热点。BLE/配网需要当前
Python 安装 bleak；纯 HTTP 复用会话只需标准库。

升级系统前，先确认设备上的 BMC 已含支持直接刷写的 srgnboot。首次切换协议需要单独升级 BMC 并重启。
正常运行的设备可在 Buildroot 根目录执行 `epntool ota-wifi --via usb --ap`，
按提示连上热点后更新 boot 和 rootfs。使用支持突发传输的 BMC 固件时，两端会在第二阶段自动启用高速 SPI。设备的成功 DATA 响应头
`X-Epass-OTA-Transport: burst` 可用于核对实际采用的通道。升级完成、
Linux 启动并进入 APP USB 模式后，可用 `epntool verify --only boot rootfs`
独立核对 NAND 中的镜像。
首次部署可先执行 `epntool ota-wifi --via usb --ap --bmc --no-boot --no-rootfs`
单独更新并重启 BMC。等设备重新进入 APP USB 模式，再执行
`epntool ota-wifi --via usb --ap`，新 BMC 会与 srgnboot 自动协商高速通道。
若将 BMC 和系统镜像合并为一次升级，运行中的旧 BMC 会完成本次系统传输，
新 BMC 在事务提交并重启后生效。
默认目标是 boot/rootfs；opensbi 需要显式选择。`--only` 不接受 SPL、
overlay 或 data；不支持 wipe/scrub、修改设备身份。


`--esp/--no-esp` 独立控制 ESP 应用更新，默认关闭。默认应用路径同 USB；
需要设备已安装支持 bmc target 7 的固件，首次启用仍需 USB。
BLE 从 `device-info`、HTTP 从 `/v1/bmc/firmware` 读取布局及槽容量。
旧固件缺少这两个字段时采用旧槽上限。布局未知、字段不一致或正处于迁移中时停止传输。
正常开机后单独通过 Wi-Fi 更新 ESP 时，
主机查询运行槽和待启动槽，向 `/v1/bmc/firmware` 发送镜像。Linux 主机一次
发送 1 KiB，等待 TCP 确认，限制擦写期间的在途数据。仅在设备返回
`staged` 且确认写入另一槽后提交。中途断开时先查询状态，禁止自动重发。
齿轮救援已有未完成事务时使用 BLE 分帧更新。

仅系统更新时，工具先查询暂存状态，清除并复查上轮未提交的 BMC。
无法确认状态时停止，不会提交。已经选定新 BMC 启动槽时请先核对版本并重启。

混合更新先用 stage 3 写入 ESP 备用槽。设备回执包含 `combine=1` 时，使用
`ota-combine` 绑定本轮 BMC 会话号、镜像 SHA256 和所选 NAND 分区。
旧固件沿用原有组合命令，新固件会拒绝旧工具隐式合并暂存的操作。
请先更新客户端，再进行组合升级。
再经 stage 2 更新所选系统；全部 END 校验成功后才执行 ota-finish
提交，最后 ota-reboot。任一步失败都停止，不自动提交剩余目标。
D1s NAND 原地更新。跨芯片中断后需重新核对各自状态。

ESP 重启后原 Wi-Fi/token 失效，重新通过 BLE 配网后，可使用
`BMC_TOKEN=... python3 flasher/esp_ota.py --url http://设备地址` 查询运行分区、
启动分区和版本。建议交互读取 BMC_TOKEN，避免写入 shell 历史。收到上传、
提交 ACK 不等于新固件已启动；重启回复丢失时工具报结果待确认，不盲目重发。

更新提交后默认启动系统；包含 ESP 时默认重启 ESP。`--no-boot` 只提交不重启。
`--att-payload` 默认 20。BLE OTA 使用带应答写入，协商 MTU 为 247 时，
扣除 3 字节 ATT 头和 20 字节加密开销后可设 224。`--timeout` 默认 120 秒。
两个入口均支持 `--dry-run`，校验本地文件并显示计划，不连接设备。

## rootfs 和用户软件

`rootfs` 目标写只读 UBI 镜像。换版时 preinit 隔离 `/overlay/system/current` 中的旧修改，保留 `/overlay/persist` 与 `/overlay/packages`。用 `epntool package list` 了解各应用的来源与实际选用版本。独立应用和组件由 Linux 上的 apk-tools 3 安装，固件维护环境不操作用户目录。

分帧更新可通过已配对的 `epntool ota-status` 独立核对设备状态。请保存最后一份 END 回执。若提交回复丢失，先确认原设备的会话和目标，再使用 `epntool ota-finish` 确认提交。已提交但未重启的 BMC 更新可通过 `epntool ota-reboot` 恢复。命令参数见 [epntool 的分帧 OTA 说明](../package/epntool/README.md#分帧-ota-提交确认和延迟重启)。直传 ESP 备用槽使用独立 Wi-Fi 固件接口。

## 验证

```sh
python3 -m unittest discover -s flasher/tests
```

images 内提供 `flash.sh`、
`ota.sh`；`flash-all.sh` 仍开启破坏性的 USB 全片 scrub。
