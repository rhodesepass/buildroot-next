# ePass Next 启动和维护

再次执行 `/etc/init.d/S01app start` 会单独检查素材监听、校时和主监护。
服务入口晚到时，S98epnfiles 和 S99usbaio 等待软件包入口可执行。
需要重启文件服务时执行 `/etc/init.d/S98epnfiles restart`。脚本使用独立的服务锁。
执行 `/etc/init.d/S98epnfiles verify` 可核对 `/var/run/epnfiles.pid` 中的进程是否
持有单实例锁，且 `/proc/<PID>/exe` 与 `/run/epass-packages/live/files/epnfiles`
指向同一文件。脚本最多等待约两秒，尚在等待入口的进程不能通过核验。
若 PID 身份不符、锁被其他进程持有或停服超时，先查明占用者，不要删除
`/var/run/epnfiles.lock` 强行启动第二个实例。

更新文件服务时若清除待处理标记失败，包管理器会先停候选进程，再刷新目录、
重新启动并核验服务。保留 `.pending-files` 的作业仍需检查目录和服务，必要时使用修复。
若提示回退失败，请按[作业回执](../../../package/epass-packages/README.md#核对安装结果)排查后再重启。

ROM 回退缺少入口或运行目录被真实目录占用时不写初始化标记。
修复原目录冲突后重新启动主监护即可重试，脚本不会删除占用目录里的文件。

重启主界面会一起终止它启动的前台应用和副屏接收器。四秒后进程仍在时，
停止和重启会报错，先处理占用进程，再执行 `/etc/init.d/S01app restart`。

## 应用目录刷新

`/rom/usr/bin/epass-packages refresh` 会一起切换组件入口、快速入门入口和应用清单。
原清单路径 `/run/epass-packages/catalog.json` 仍可读取，指向 `live/catalog.json`。
请同步更新管理器、启动脚本、无线文件服务和板端 USB 服务。两种文件服务都需
返回清单的实际长度，电脑会自动分段下载超过 8 MiB 的清单。切换失败时保留上次发布的入口、
清单和图标。首次启动还没有清单时，启动脚本会尝试只读组件。

如果刷新期间换过 SD 卡，请确认挂载状态并重新刷新。成功发布后才回收过期图标。
刷新操作不会还原安装器已写入的文件，也不会自动替换运行中的进程。
