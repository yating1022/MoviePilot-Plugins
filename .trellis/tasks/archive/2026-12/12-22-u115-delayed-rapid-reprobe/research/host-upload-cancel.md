# 宿主 115 适配器上传取消能力调研

## 来源

- MoviePilot v3 分支：`app/modules/filemanager/storages/u115.py`
  https://raw.githubusercontent.com/jxxghp/MoviePilot/v3/app/modules/filemanager/storages/u115.py
- MoviePilot v3 分支：`app/runtime/stop.py`
  https://raw.githubusercontent.com/jxxghp/MoviePilot/v3/app/runtime/stop.py

## 结论

### 1. `U115Pan.upload()` 签名与流程

- 签名：`upload(self, target_dir: FileItem, local_path: Path, new_name: Optional[str] = None) -> Optional[FileItem]`
- 内部流程：计算/复用哈希 → `/open/upload/init` → 秒传命中走 `__resolve_rapid_upload`；
  否则获取上传 token、创建 OSS 分片会话、调用 `__upload_missing_parts`、完成后合并。
- 进度通过 `transfer_process(local_path.as_posix())` 回调上报。

### 2. 原生取消机制

- `u115.py` 导入：`from app.runtime.stop import runtime_stop_state`
- `__upload_missing_parts` 在每个分片上传/跳过之前检查：
  `runtime_stop_state.consume_transfer_stop(local_path.as_posix())`
- 命中取消时记录日志，`__upload_missing_parts` 返回 `False`，`upload()` 立即返回 `None`。
- `ProcessStopState` 方法：
  - `stop_transfer(path: str) -> None`：在锁保护下把 path 加入 `_transfer_paths` 集合；
  - `consume_transfer_stop(path: str) -> bool`：一次性消费；系统停止时直接返回 True，否则查集合命中即移除并返回 True。
- 取消是协作式的，在当前分片完成后的下一个分片边界生效；当前分片不会被打断。
- 取消后不会发起 OSS multipart 合并，不会在 115 生成可见文件；也不会调用 `abort_multipart_upload`，
  未完成分片与续传记录保留（7 天 TTL / 256 条上限），后续同身份上传可能复用。
- 取消后不会调用 `progress_callback(100)`，也不会主动关闭进度；插件现有 finally 中已调用
  `__forget_host_progress` / `__release_host_progress` 清理残留快照。

### 3. 对插件的约束

- 取消调用：`from app.runtime.stop import runtime_stop_state; runtime_stop_state.stop_transfer(local_path.as_posix())`
- 取消后必须等待普通上传线程退出再完成收尾（记录、删除本地文件、进度清理）。
- 若普通上传在消费 stop 标记前已结束，需主动调用一次 `consume_transfer_stop(path)`
  清理未消费标记，避免后续同路径上传被误取消。
- 宿主版本差异：`app.runtime.stop` 不可用时应有降级路径，不能导致插件主流程异常。
