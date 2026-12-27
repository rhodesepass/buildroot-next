# 应用包作业恢复

准备并上传后，提交、查询和重试使用 32 位小写十六进制作业号。提交失败或响应丢失时，先运行 `epntool package poll <作业号>` 核对结果。

- `pending=true` 表示工作进程仍持有作业锁。相同内容重复提交不会并发执行。
- `pending=false` 且 `dispatchFailed=true` 表示派发或获取安装锁失败，包尚未变更。保留已上传文件，可用相同作业号和相同请求重新提交。
- 若进程异常退出或状态文件损坏，查询会报告中断或记录损坏。先核对应用目录，再以新作业号重新准备并上传，避免把已经执行过的变更再做一次。

## 核对安装结果

同版本修复使用随固件提供的 `apk add --reinstall` 直接重装本地包，避免先卸载导致原记录消失。固件要同时更新板端 apk 和作业管理器。

作业详情保存在 `/overlay/persist/packages/jobs/<作业号>/status.json`。`applied=true` 表示安装或移除命令已成功，`verified=true` 表示新目录通过核验。核验通过后进入启用阶段，服务启动或清除标记失败时明确返回 `activated=false`。完成启用和收尾后才返回 `activated=true`。未进入启用阶段或读到旧版失败回执时可缺少该字段，请同时检查错误码、恢复标记和实际服务。普通应用收到 `reloadPending` 时，请重新打开应用列表。

如果包已写入但校验、启用或收尾失败，`recoveryRequired=true` 表示仍需检查。系统保留安装根内的 `.pending-<应用标识>` 标记，重新扫描时会停用未完成的副本，内置组件可回到只读版。此操作不会还原已写入的包文件。先核对目录和服务，需要时用修复功能重新安装。若包已经移除，请勿重复移除。

服务启动命令成功只表示脚本接受了启动请求。尝试启动后若启用失败，作业会先停止该服务，再按待处理标记刷新目录，确认选中只读版或已有的调试版后重新启动，并核对运行进程的实际执行文件。即使服务已恢复，原作业仍返回原错误和 `activated=false`。无线文件服务需要配套更新 [S98epnfiles](../../board/rhodesisland/epass-next/system-recovery.md)。

收到 `rollbackFailed=true` 时，先人工检查目录和服务，候选版本可能仍在运行。`rollbackStage` 指出首次失败的步骤，取值为 `stop`、`marker`、`refresh`、`start` 或 `verify`。`refreshFailed=true` 表示目录刷新失败，不能假定入口已切回。`markerFailed=true` 表示待处理标记丢失且补写失败，重新扫描可能再次选中未完成的副本。

USB 服务、主界面和字体更新回退时，最多轮询约六秒确认服务进程。若启动较慢，请复查实际执行文件。字体更新核验的是重新启动的主界面进程。

## 选择 SD 卡安装

手机、USB 和本机的 SD 卡安装都使用 `/sd/.epass/packages/.jobs/<作业号>/`。上传的 `image.eppk`、从本机复制的源包、解包检查目录和首次模拟安装的数据库都在卡上。系统盘只保存小型作业记录，仍需留出写入记录的空间。系统组件仍装在系统盘。

- 先更新设备系统、管理器和 epntool。新版客户端收到旧系统返回的系统盘暂存路径时会停止 SD 上传。旧手机管理器也可能拒绝新路径。移除已有应用无需上传。
- 卡上要能同时存放暂存包和展开文件，还要为文件系统和安装数据库留出空间。首次复制或上传以及展开前按阶段检查，SD 预留 5 MiB。更新时旧版本仍占空间。本机从 `/sd/packages/` 安装时会另存一份暂存包，源文件保留。空间不足收到 `ENOSPC`（28）时先清理卡上空间，重新准备任务。
- `prepare` 接受包长 `bytes`、本次开机标识 `boot` 和唯一挂载号 `mount`。新客户端校验暂存路径与目标盘。重新挂载或重启后请刷新目录再选卡，旧作业不能转到另一张卡。
- 提交前中断可用相同的 `job`、`storage` 和 `scope` 发送 `discard`。已提交则使用 `poll`。派发失败仅在原上传仍有效时可重试。若提示 `cleanupPending`，请重新插入原卡，在下一次准备 SD 任务时检查回收结果。
- 开机和准备任务时会整理记录。未提交及派发失败的任务在重启或满 24 小时后的整理时回收，活动任务受锁保护。整理后保留最近 64 条已结束记录，最多同时保留 64 个未结束或可重试任务。卡上只自动清理带安装器标记的任务目录，拔卡期间遗留的目录可在原卡下次准备任务时回收。

## 检查应用目录发布

清单的 `firmware` 对象从启动信息读取 `bmc_layout` 和 `bmc_slot_size`，
以 JSON 整数传递布局编号及槽容量（字节）。启动信息中没有这些字段时不自行推断。
这两个值描述运行设备，固件 ZIP 中的 `esp_firmware.bmc_bytes` 描述待更新镜像的长度。

在 Buildroot 源码根目录执行以下主机回归。需要 Python 3、Pillow、fakeroot、
支持 `mkpkg` 的 apk 及 Jansson、JPEG、PNG 开发库。测试默认从
`../packages/srgnboot` 读取 `sha256.c` 和 `sha256.h`，文件不全时尝试
`../srgnboot`。也可设置 `SRGNBOOT_DIR` 指向完整源码目录。

```sh
t=package/epass-packages/tests
o=package/epass-operators/src
s=$(python3 "$t/installer_sources.py")
tmp=$(mktemp -d)
cc -Wall -Wextra -Werror -Os -ffunction-sections -I"$s" -I"$o" \
  "$t/test_publication.c" "$s/sha256.c" "$o/thumbnail.c" \
  -Wl,--gc-sections -ljansson -ljpeg -lpng -o "$tmp/publication"
PUBLICATION_BIN="$tmp/publication" python3 "$t/test_publication.py"
cc -Wall -Wextra -Werror -Os "$t/test_transactions.c" -ljansson -o "$tmp/transactions"
for i in $(seq 0 20); do
  d=$(mktemp -d "$tmp/txn-$i-XXXXXX") || exit 1
  (cd "$d" && "$tmp/transactions" "$i") || exit 1
done
```

板端检查时，用目标交叉编译器生成上述 `publication`，并将
`"$t/test_transactions.c"` 链接 `-ljansson` 生成 `"$tmp/transactions"`。
在主机执行 `TEST_DIR="$tmp" python3 "$t/test_publication.py"`，把该目录中的文件
复制到设备新建的 `/tmp/epass-publication-XXXXXXXX` 临时目录，进入目录并运行
`sh run-publication.sh`。每轮使用新的空目录。测试只在临时目录中解包、交换目录和
检查事务，不安装到实际应用目录。

无线文件服务兼容性检查使用实际文件请求处理逻辑。在源码根目录执行以下命令，
确认原清单和发布后的清单都返回普通文件类型与实际长度，其他符号链接保持原样。

```sh
tmp=$(mktemp -d)
cc -Wall -Wextra -Werror -Os -Iboard/rhodesisland/epass-next/src \
  package/epass-packages/tests/test_catalog_file.c -o "$tmp/catalog_file"
(cd "$tmp" && ./catalog_file)
```
