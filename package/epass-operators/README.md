# ePass Next 干员管理

启动脚本调用 `epass-operators init`，扫描 NAND 的 `/assets` 与已挂载的 `/sd/assets`。运行期主索引为 `/run/epass-operators/catalog.json`。顶层的 `items` 数组按存储、目录名排序，每条包含 `storage`、`dirName`、`path`、`uuid`、`name`、`description`、`screen`、`icon`、`iconVersion`，以及完整的 `config` 对象。条目里的 `version` 源自素材配置。DRM 监听目录上针对 `catalog.json` 的 `IN_MOVED_TO`，在播放安全点换入新索引，并在对应素材目录打开媒体。

安装、替换和删除只更新被修改的条目；挂载脚本执行 `sdchange` 重扫 SD 部分。手工编辑后执行 `epass-operators rescan nand`、`rescan sd` 或 `rescan all`。再次运行 `init` 会保留现有索引。

| 操作 | USB EPAS | Wi-Fi EFS1 | 请求 |
| --- | --- | --- | --- |
| 手机目录 | 31 | 12 | 路径 `/` |
| 缩略图 | 32 | 13 | `/assets/<目录>`、`/sd/assets/<目录>` 或 `/dispimg/<文件名>` |
| 整包管理 | 33 | 15 | UTF-8 JSON |

目录与缩略图的成功回复是不可变文件的绝对路径；用已有分块文件读接口获取内容。目录投影省略 `config`，保存为 `/run/epass-operators/catalog-<JSON的SHA256>.json`，不重新扫描素材。干员图标缩略图按已索引的 PNG/JPEG 路径按需生成，JPEG 最长边 96 像素、保留比例、透明处合白，文件名为 `thumb-v1-<原图SHA256>.jpg`，客户端核对目录的 `iconVersion`，原图变化时重新取目录。扩列图缩略图针对 `/dispimg/` 下的普通文件流式解码 PNG、JPEG 或 24/32 位未压缩 BMP，生成最长边 240 像素的 `dispimg-v1-<原图SHA256>.jpg`；GIF 等不支持缩略图的格式返回 `ENOTSUP`，客户端显示格式占位标。

USB 33 的请求与回复都直接携带 JSON。EFS 15 的路径固定为 `/`，offset 为零，count 为 JSON 字节长度，data 携带请求；回复的 count 为 JSON 字节数。USB 返回对应消息类型或 EPAS 错误；EFS 在状态字段返回 Linux errno。本地命令 `epass-operators manage '<JSON>'` 使用相同接口。

### 安装与批传

1. `{"action":"begin","batch":"<32位小写十六进制>"}` 独占本批写入。开始时固定当前 SD 挂载实例和素材目录。若当时无卡、不能识别挂载实例，或中途触发 `sdchange`，原批次不能在新卡上继续准备素材。同一批号重复 `begin` 不会重新选卡。收到 `ESTALE` 后请结束本批，重新核对目标卡与已发送的素材，再以新批号发送剩余项。仅使用 NAND 的批次不受换卡限制。上传期间每 4 秒发 `keep` 续租，结束时发 `end`；两者都带 batch。若连接中断，常驻的 `epass-operators watch` 在 20 秒租约到期后收尾。
2. `{"action":"prepare","batch":"…","storage":"nand","uuid":"…"}` 返回 `stage` 和 `manifest` 两个路径。板端按 UUID 寻找替换目标，保留原目录名。新包使用 UUID 作为目录名。SD 未挂载会返回错误。
3. 用现有 USB/EFS 分块文件操作将完整文件树写入 stage，按需创建子目录。将 `{"files":[{"path":"epconfig.json","size":123,"sha256":"…"}]}` 写入 manifest，列出所有普通文件，路径相对 stage。SHA-256 使用 64 位小写十六进制。
4. `{"action":"commit","batch":"…","job":"<32位小写十六进制>"}` 返回同一 job。用 `{"action":"poll","job":"…"}` 查询，直到返回 `{"pending":false,"error":0,"result":{}}`。板端核对整个文件集、长度、哈希、配置 UUID 和目标挂载，再发布目录。验证失败会保留原包。下一包从 prepare 开始。
5. 批末 `end` 丢弃尚未提交的暂存，合并已发布条目，以同目录 rename 原子替换一次主索引。硬断链后的租约收尾执行同一流程。开始、续租与目录快照不会产生主索引替换事件。

### 覆盖中断后的恢复

若正式目录缺失，启动恢复会将暂存目录内的 `.original` 改回原名。若正式路径已存在，系统会核对 `.target` 中的 UUID、上传清单、全部文件的长度和摘要及循环视频。只有核对通过后才删除旧备份。遇到空目录、缺件、链接或缺少 UUID 的旧暂存记录，系统将保留两份现场并报告异常。请先导出正式目录和 `.epass-operators-<批次号>`，确认原包可用后移开异常正式目录，再重新启动以恢复原包。

### 读取、删除和重扫

- `{"action":"export","storage":"nand","dirName":"…","job":"…"}` 用相同的 poll 机制返回 `result.manifest`。读出 `pack-<清单SHA256>.json` 后，按相对路径和 size 分块取完整文件树，并核对每个文件的 SHA-256。下载期间如有人替换包，可重新导出清单重试。
- `{"action":"delete","storage":"sd","dirName":"…","uuid":"…"}` 删除已索引的指定目录并发布变更。提供可选的 UUID 时，板端在写锁内核对目录当前对应的干员，UUID 不符返回 `ESTALE`。
- `{"action":"rescan","storage":"all"}` 也支持 `nand` 和 `sd`。手工重扫应等当前批次结束。

commit/export 的 job 用于耗时校验。初次请求回执丢失可用同一 job、相同内容再次提交，板端返回原有作业。新的作业使用新的 job。省略 job 会同步执行，适合本地 CLI。

运行 `python3 package/epass-operators/tests/test_catalog.py -v` 可验证实际 EFS/EPAS 分派、索引替换、整包读写和硬断链。需要 C 编译器、Jansson、libpng、libjpeg 和 Pillow，以及同层的 usb_aio_handler 源码。
