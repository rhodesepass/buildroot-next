# ESP32-C3 BMC 固件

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
支持 Linux x86_64 构建主机。固件包依赖正常 U-Boot，以同次构建的
`sunxi-spl.bin` 生成 ESP 的两份正常 SPL 分区镜像。

BMC 固件包依赖 Buildroot 内置的 `uopbridge` 包，并嵌入其生成的
`output/images/uopbridge/d1s-recovery-spl.bin`。源码位于 `package/uopbridge/src`，
FEL 用的 `bridge-n0.5.bin` 也安装在同一个输出目录。
修改桥接或救援源码后，先执行 `make uopbridge-rebuild`，再执行
`make epass-bmc-firmware-rebuild`。

## 源码与维护

源码通过 Buildroot 的 Git 下载机制获取，不再保留 `src/` 副本，也不读取
工作区 `epass_bmc/` 的未提交改动。

- 仓库：`ssh://git@github.com/rhodesepass/bmc_fw.git`。
- 下载包配方的 `EPASS_BMC_FIRMWARE_VERSION` 指定的 Git 提交。

首次下载需要主机具备访问该仓库的 SSH 权限；认证由主机 SSH 配置处理，
不将私钥或令牌写进包。缓存保存于 `dl/epass-bmc-firmware/`，普通 clean
不会删除下载缓存，可用 `make epass-bmc-firmware-source` 预下载。
源配置保留不动，CMake 在 build 子目录使用 sdkconfig 工作副本。
固件版本由 `br-` 和提交号前 12 位组成，清单的 `source_revision` 保存完整提交号。

更新固件时先推送 BMC 仓库，再更新包配方的版本并执行
`make epass-bmc-firmware`。原工作区工程仍可单独使用 ESP-IDF 开发。
无线客户端源码维护于
`flasher/bmc_ota.py`，升级协议时需同步客户端和固件，并运行双方测试。

本地工程未提供整体开源许可；本包按 Proprietary 处理，禁止 legal-info
自动重新分发。ESP-IDF 和工具链保留上游许可，不把上游许可扩展到本地代码。

## 产物和烧录

- `epass_bmc.bin`：ESP 应用，唯一的 ESP OTA 输入，wire target 7。
- `bootloader.bin`、`partition-table.bin`、`ota_data_initial.bin`：初始安装产物。
- `d1s_spl.bin`：同次构建的正常 SPL 双槽分区镜像。
- `flash_args.json`：完整初始布局与地址，明确标记 initial_install_only。
- `manifest.json`：各文件长度/哈希、Git 仓库与下载引用、SDK 锁哈希和配置哈希。

主发布清单 `release-manifest.json` 核验 ESP 产物，并把 bmc 标为显式可选目标。
完整初始布局会写分区表和 OTA 元数据，不可当普通应用更新包使用。
现有 USB `flasher/flash.py --esp` 仍只更新已安装设备的活动应用槽，
默认读取本包 `esp/epass_bmc.bin`，可显式另选 bootloader。

首次启用 APP 关机深睡时，必须部署同次构建的 bootloader 和应用。
仅应用 OTA 会保留旧 bootloader，固件此时报告 `sleep=bootloader_required`。
不要用完整初始布局覆盖现有设备；USB 更新可通过 `--esp-bootloader` 显式选择
配套 bootloader，并保留现有分区表、OTA 元数据与 SPL。

```sh
# 仅升级 ESP，BLE
python3 flasher/ota.py --address AA:BB:CC:DD:EE:FF --no-system --esp
# 同一 Wi-Fi 会话升级系统、WCH 和 ESP
python3 flasher/ota.py --transport wifi --url http://192.168.4.1 --wch --esp
```

ESP 自身 OTA 需要设备已安装支持 bmc target 7 的版本；首次启用仍需 USB。
组合升级先暂存 ESP 备用槽，再更新系统/WCH，全部成功才提交并重启 ESP。
这不是三芯片原子更新：D1s/WCH 是原地写入，需要保持跨版本兼容。
ESP 重启后重新 BLE 配网获取新 token，再查询运行分区和版本验证启动结果。
