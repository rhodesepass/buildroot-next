# ESP32-C3 BMC 固件

BMC 提供 BLE 文件浏览、受限写入、热点挑战校验和手机端设备操作。显示救援桥使用 `EPASS_DISPLAY_RESCUE` 构建。BLE GATT 0008/0009 的请求和回包分片见 BMC 仓库的 `docs/wifi-files.md`。

`BR2_PACKAGE_EPASS_BMC_FIRMWARE=y` 将 BMC 纳入普通 Buildroot 构建，
ePass 默认配置已启用。包只安装到 `output/images/esp/`，不进入 Linux rootfs。

```sh
make epass-bmc-firmware
make epass-bmc-firmware-dirclean
make epass-bmc-firmware
```

`host-esp-idf` 自动下载固定 ESP-IDF 6.0.2、配套 RISC-V 工具链和锁定的
Python 依赖，全部进入 Buildroot 下载缓存。运行环境位于
`output/host/opt/esp-idf/`，不使用用户的 IDF_PATH、venv 或 ~/.espressif。
支持 Linux x86_64 构建主机。BMC 应用从独立的 `srgnboot` 包嵌入正常启动
首级 `output/images/srgnboot.bin`，另将同目录 `ch32-touch.bin` 作为 SPI0 维护数据。发布时会校验其内容与本次构建一致。
修改首级后，在 Buildroot 根目录依次运行 `make srgnboot-rebuild` 和
`make epass-bmc-firmware`。若触控固件也有改动，先运行
`make ch32-touch-firmware-rebuild`，再按上述顺序更新首级和 BMC，让首级中的触控摘要与新固件一致。

[uopbridge 配方](../uopbridge/uopbridge.mk) 只需先准备 srgnboot 源码，使用其
`boot-common` 构建 `output/images/uopbridge/bridge-srgncity.bin`。新版 srgnboot
通过 `BRIDGE_IMAGE` 将同一份桥压缩到 `SC8S` 首级。BMC 只嵌入一份 D1s 首级。
打包和生成发布清单时检查 `RVB1` 描述、桥入口、解压后的实际内容以及
`recovery_bridge_sha256`。主机从 FEL 直接使用独立桥。旧版 `SC8L` 配方保留
`d1s-recovery-spl.bin` 和 `recovery_spl_sha256` 校验，两种清单字段互斥。

修改桥接或救援源码后，先执行 `make uopbridge-rebuild`，再执行
`make epass-bmc-firmware`，让首级与 BMC 依次更新。改动 `boot-common` 时先
用 `make srgnboot-rsync` 同步本地 override，再按相同顺序更新。
升级构建配方后若已有旧输出，先重新构建桥、首级、BMC，再生成发布清单。

## 源码与维护

普通构建直接下载配方锁定的 Git 提交。BMC 和 `epass-remote-disp` 的锁定版本共同支持无线副屏流会话、BLE 启动与键鼠回传。开发时可设置 `EPASS_BMC_FIRMWARE_OVERRIDE_SRCDIR` 使用本地源码。执行 `make BR2_PACKAGE_OVERRIDE_FILE= epass-bmc-firmware` 可跳过 `local.mk` 构建锁定版本。

BMC 使用固定平台 `srgncity`，从 NVS 的 `bootinfo/model` 读取显示型号。空值或无效名称使用 `ArkEPassNext`。首级按平台加载含固定面板的设备树。首次切换到这一版启动链时，应同时刷写带新首级的 BMC 和带 `fdt-srgncity` 的 `boot.itb`。

BLE 命令
`material-capacity` 在开 Wi-Fi 前通过 SPI 向 Linux 的 `epnfiles`
查询实时容量，Linux 需支持 EFS1 操作 14。手机从 BLE、USB 或管理
Wi-Fi 会话发送 `time` 时遵守设备自动校时开关，显式发送 `date`
可强制校时。`time-status` 可读取开关及当前时钟。

BMC 自身 OTA 进行中或镜像已提交后，手机可通过 BLE 发送 `wifi-stop`。
该命令释放热点和当前 Wi-Fi 连接；镜像提交和重启仍分别由 `ota-finish`、`ota-reboot` 控制。

BMC 在 `device-info.capabilities` 声明 `wifi_ap_owned`。手机通过 BLE 发送 `wifi-ap-owned` 启动或认领当前设备热点，同一 AP 反复认领会沿用已有 SSID、密码与管理令牌。冷启动手机热点会使用基于设备标识的稳定 SSID、保存在 NVS 的独立随机 WPA2 密码，并生成新的管理令牌。`wifi-stop-owned` 立即释放当前连接认领的热点。意外断开 BLE 后，BMC 在约 20 秒后回收原热点。此间如果另一条 BLE 连接重新认领，或者板端另行开启网络，新会话继续运行。

- 仓库：`ssh://git@github.com/rhodesepass/bmc_fw.git`。
- 下载包配方的 `EPASS_BMC_FIRMWARE_VERSION` 指定的 Git 提交。

首次下载需要主机具备访问该仓库的 SSH 权限；认证由主机 SSH 配置处理，
不将私钥或令牌写进包。缓存保存于 `dl/epass-bmc-firmware/`，普通 clean
不会删除下载缓存，可用 `make epass-bmc-firmware-source` 预下载。
源配置保留不动，CMake 在 build 子目录使用 sdkconfig 工作副本。
固定配方构建的固件版本由 `br-` 和提交号前 12 位组成，清单的 `source_revision` 保存完整提交号。

本地覆盖时，固件版本为 `local-<HEAD 前 12 位>-<源码摘要前 12 位>`。
`source_url` 固定记录 `local-override`，不写入本地路径或远端凭据。
`source_revision` 保存本地完整提交号，`source_dirty` 记录 Git 工作树是否有改动，
`source_tree_sha256` 标识实际文件内容，包含 `sdkconfig` 和未提交源码。
无 Git 元数据的目录使用 `local-tree-<源码摘要前 12 位>`，提交号与改动状态均为空。
摘要排除版本控制目录、顶层 build 和 build-*、缓存、虚拟环境和 Buildroot 状态文件。
请用普通文件提供覆盖源码，校验时会拒绝符号链接。

构建前后和安装时会比较覆盖目录与 Buildroot 同步副本。若出现 `differs from the synced source tree`，
通常表示同步后留下旧文件或较新的目标文件。先执行 `make epass-bmc-firmware-dirclean`，
再重新构建该包。若构建期间或安装后改了源码，请先重新构建，再生成发布清单。
Buildroot 会将覆盖目录传给发布脚本。单独调用 `release-manifest.py` 生成覆盖版清单时，
需设置相同的 `EPASS_BMC_FIRMWARE_OVERRIDE_SRCDIR` 环境变量。

安装时核验 ESP 应用描述中的项目名、版本和 ELF 的 SHA-256。发布时重新校验版本来源、
应用描述及清单中的 `app_elf_sha256`。老清单缺少该字段时需要重新构建并安装 BMC 包。

更新固件时先推送 BMC 仓库，再更新包配方的版本并执行
`make epass-bmc-firmware`。原工作区工程仍可单独使用 ESP-IDF 开发。
无线客户端源码维护于
`flasher/bmc_ota.py`，升级协议时需同步客户端和固件，并运行双方测试。

本地工程未提供整体开源许可；本包按 Proprietary 处理，禁止 legal-info
自动重新分发。ESP-IDF 和工具链保留上游许可，不把上游许可扩展到本地代码。

## 独立构建手机过渡固件

在 Buildroot 源码根目录用以下命令为旧表设备生成专用清单和过渡应用。
指定独立构建目录，不复用正式应用的 CMake 缓存。每个获准的旧表版本传一个
`--legacy`，参数可为已核验的发布 ZIP 或 `images` 目录。允许单刷到旧槽的
新版正式镜像也要显式列入。生成器会核对引导程序、分区表、镜像版本与 1536 KiB 上限。

```sh
python3 package/epass-bmc-firmware/build.py migration \
    --source "${BMC_SRC:?}" --buildroot-output "${OUT:?}" --work "$OUT/build/bmc-layout-migration" \
    --staging "${REPO:?}" --legacy "${OLD_RELEASE:?}" --jobs 8
```

先上传 `$REPO/migrations/bmc-migrate-v2-*.bin`，再发布同目录的 `v2.json`。
手机端「设备 → 系统更新」按同机、外电和未同步擦身记录等状态检查。
过渡固件不放进普通整包。常规构建显式关闭 `EPASS_LAYOUT_MIGRATOR`。

## 产物和烧录

- `epass_bmc.bin`：ESP 应用，唯一的 ESP OTA 输入，wire target 7。
- `bootloader.bin`、`partition-table.bin`、`ota_data_initial.bin`：初始安装产物。
- `flash_args.json`：完整初始布局与地址，明确标记 initial_install_only。
- `manifest.json` 记录各文件长度和哈希、内嵌首级的 `srgnboot_sha256`、Git 来源、SDK 锁哈希和配置哈希。

主发布清单 `release-manifest.json` 核验 ESP 产物，并把 bmc 标为显式可选目标。
新布局将 OTA 0 放在 `0x220000`，OTA 1 放在 `0x40000`，每槽 `0x1e0000` 字节。
构建时按子类型检查初始写入地址，要求 `ota_data_initial.bin` 选中 OTA 0。
新版 `esp/manifest.json` 和整包的 `esp_firmware` 记录整数 `bmc_layout=2`、
`bmc_bytes`。校验依据为分区表、应用实际字节数与偏移 288 的 `EPN-LAY2` 标志。
旧版清单保持原格式。`EPN-MIG2` 过渡固件不进入常规发布包。
完整初始布局会写分区表和 OTA 元数据，不可当普通应用更新包使用。
现有 USB `flasher/flash.py --esp` 仍只更新已安装设备的活动应用槽，
默认读取本包 `esp/epass_bmc.bin`，可显式另选 bootloader。

首次启用 APP 关机深睡时，必须部署同次构建的 bootloader 和应用。
仅应用 OTA 会保留旧 bootloader，固件此时报告 `sleep=bootloader_required`。
不要用完整初始布局覆盖现有设备；USB 更新可通过 `--esp-bootloader` 显式选择
配套 bootloader，并保留现有分区表与 OTA 元数据。

```sh
# 仅升级 ESP，BLE
python3 flasher/ota.py --address AA:BB:CC:DD:EE:FF --no-system --esp
# 同一 Wi-Fi 会话升级系统和 ESP
python3 flasher/ota.py --transport wifi --url http://192.168.4.1 --esp
```

ESP 自身 OTA 需要设备已安装支持 bmc target 7 的版本；首次启用仍需 USB。
组合升级先暂存 ESP 备用槽，再更新选定的 NAND 分区，全部成功才提交并重启 ESP。
触控固件随 ESP 应用下发，由 srgnboot 在下次启动时检查并按需更新。NAND 分区原地写入，ESP 提交失败不会撤销已写入的分区。
ESP 重启后重新 BLE 配网获取新 token，再查询运行分区和版本验证启动结果。
