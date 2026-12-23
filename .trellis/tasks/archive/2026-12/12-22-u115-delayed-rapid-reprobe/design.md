# 技术设计：普通上传期间定时补做秒传探测并取消普通上传

## 1. 边界与影响范围

- 仅修改 `plugins.v3/u115autoupload/__init__.py` 的上传流程、通知文案、方法标识解析和 README。
- 新增/扩展测试：`tests/v3/u115autoupload/`。
- 更新 `package.v3.json` 中 `U115AutoUpload.version` / `history` 与插件类 `plugin_version`。
- 不改数据库表结构、不新增配置项、不改详情页 API 与页面布局。

## 2. 常量与宿主契约

```python
NORMAL_UPLOAD_RAPID_REPROBE_INTERVAL = 600.0  # 普通上传开始后补探测间隔（秒）
RAPID_RESCUE_METHOD_PREFIX = "rapid_rescue"
```

宿主取消能力（调研见 `research/host-upload-cancel.md`）：

- `app.runtime.stop.runtime_stop_state.stop_transfer(path: str)`：请求取消该路径的传输。
- `app.runtime.stop.runtime_stop_state.consume_transfer_stop(path: str) -> bool`：一次性消费取消标记。
- `U115Pan.upload()` 在 `__upload_missing_parts` 每个分片前检查并消费该标记；命中后返回 `None`，
  不合并分片、保留续传记录。

插件侧封装两个模块级 helper：

- `_request_transfer_stop(local_path) -> bool`：导入 `app.runtime.stop` 并调用 `stop_transfer`；
  接口缺失或调用异常返回 `False`，记录 debug/warn，不抛出。
- `_clear_transfer_stop(local_path) -> None`：调用 `consume_transfer_stop` 清理可能未消费的标记；
  接口缺失/异常忽略。

## 3. 上传结果契约

新增模块级 `NamedTuple`（保留字段语义，便于通知和记录区分）：

```python
class RapidUploadResult(NamedTuple):
    item: Optional[FileItem]
    method: str            # rapid / normal / failed / rapid_rescue
    rapid_attempt: int     # 初始探测命中次数；rescue 时为 0
    rescue_attempt: int = 0      # 第几次补探测命中（1 起）
    normal_elapsed: float = 0.0  # 普通上传开始到结束/取消的耗时（秒）
```

`rapid_upload_with_retry()` 签名扩展（保持位置参数兼容）：

```python
def rapid_upload_with_retry(
    api, target_dir, local_path, new_name=None, *,
    retry_times=3, retry_interval=5.0,
    hash_cache=None, progress_state=None, folder_resolver=None,
    reprobe_interval: float = NORMAL_UPLOAD_RAPID_REPROBE_INTERVAL,
    stop_event: Optional[threading.Event] = None,
    stop_requester: Callable[[Path], bool] = _request_transfer_stop,
) -> RapidUploadResult:
```

参数 `reprobe_interval`、`stop_event`、`stop_requester` 为测试注入点；生产调用使用默认值。

## 4. 普通上传并发模型

初始探测全部未命中后：

1. 解析目标目录（沿用 `folder_resolver` 逻辑），设置 `progress_state["phase"] = "uploading"`、
   `normal_started = time.monotonic()`，开始计时。
2. 调用 `api.upload()` 的线程：
   - 将 `api.upload(target_dir, local_path, new_name)` 放到 daemon 工作线程
     `U115AutoUpload-normal-upload` 执行；
   - 结果通过闭包容器 `outcome = {"item": None, "error": None}` 与 `done = threading.Event()` 回传；
   - 该线程内部捕获异常存入 `outcome["error"]`，finally 置位 `done`。
3. 当前上传处理线程（仍持有 `_upload_lock`）进入等待循环：
   - 记录 `next_probe = normal_started + reprobe_interval`，标准 `done.wait(timeout)` 等待；
   - 若 `done` 在到达 `next_probe` 前被置位 → 普通上传已结束，跳出循环；
   - 若 `reprobe_interval <= 0` 或 `retry_times <= 0` → 不补探测，直接等 `done`（保持旧行为）；
   - 若 `stop_event` 已置位（插件停止/重载）→ 不再安排补探测，只等 `done`；
   - 到达 `next_probe` 且 `done` 未置位：`probe_attempt += 1`，执行一次
     `probe_rapid_upload_once(...)`，复用 `file_sha1` / `file_preid`，带 `diagnostics` 与 `folder_resolver`。
   - 未命中：记录 `reason/code/status` 日志，`next_probe += reprobe_interval` 继续循环。
   - 探测抛异常：`logger.exception`，按未命中处理，继续循环，不得中断普通上传。
4. 补探测命中处理：
   - 记录 `probe_attempt` 与命中详情，调用 `stop_requester(local_path)` 请求取消普通上传；
   - 若 `stop_requester` 返回 `False`（宿主缺少取消能力）：
     - 记录 warn：无法取消普通上传，等待普通上传自然结束；
     - 等 `done` 后仍以已命中的秒传结果作为最终结果（方法标记 `rapid_rescue`，
       `stop_requested=False`，通知中注明当前宿主不支持取消、已等待普通上传结束并以秒传结果为准）；
   - 若 `stop_requester` 返回 `True`：等待 `done`（轮询日志可选：每 60s 提示仍在等待
     普通上传响应取消）；`done` 完成后调用 `_clear_transfer_stop(local_path)` 清理未消费标记；
   - 无论普通上传线程是被取消（`item is None`）还是竞态下已完成（`item` 非空/异常），
     均以秒传结果 `probe_item` 作为最终结果：
     `RapidUploadResult(probe_item, "rapid_rescue", 0, probe_attempt, normal_elapsed)`；
     若竞态下普通上传已完成或抛错，记录对应日志。
5. 普通上传正常结束（无补探测命中）：
   - 若有异常 → 原样抛出，让上层 `__process_path` 走失败分支；
   - 若返回 `item` → `RapidUploadResult(item, "normal", 0, 0, normal_elapsed)`；
   - 若返回 `None` → `RapidUploadResult(None, "failed", 0, 0, normal_elapsed)`。

并发说明：补探测线程与 `api.upload()` 工作线程共用同一个 `api` 实例，但分别调用
`_request_api` 与 OSS 分片上传；宿主 `QpsRateLimiter` 与请求工具按线程安全方式使用。

## 5. 记录与通知

- `__process_path` 保存记录时：
  - `method == "rapid"` → `stored_method = f"rapid:{rapid_attempt}"`（不变）；
  - `method == "rapid_rescue"` → `stored_method = f"rapid_rescue:{minutes}:{rescue_attempt}"`，
    其中 `minutes = max(1, int(round(normal_elapsed / 60.0)))`；
  - 其余（`normal` / `failed`）不变。
- `__method_text()` 新增识别 `rapid_rescue:<minutes>:<n>` →
  `f"秒传（普通上传第{minutes}分钟补探测命中）"`。
- `__notify_success()` 增加可选参数 `rescue_attempt`、`normal_elapsed`：
  - 初始秒传命中：保持 `秒传（第 N 次探测命中）`；
  - `rapid_rescue`：
    - `方式：秒传（普通上传第 {minutes} 分钟补探测命中）`
    - 追加 `说明：普通上传进行到第 {minutes} 分钟时第 {rescue_attempt} 次补探测命中，
      已取消普通上传任务，并以秒传结果完成上传`；
    - 若宿主不支持取消，`说明` 改为“补探测命中，但当前宿主不支持取消普通上传，已等待普通上传结束并以秒传结果为准”；
  - 普通上传完成：保持原文案。
- 失败通知路径不变。

## 6. 兼容性与回退

- 宿主缺少 `app.runtime.stop` 或方法：`_request_transfer_stop` 返回 False，插件仍可运行；
  补探测命中后不抛异常，按第 4 节降级。
- 取消后宿主 OSS multipart 任务未 abort，属于宿主既有行为（续传记录 7 天 TTL），
  不会在 115 产生可见文件；插件不调用宿主私有方法清理，避免耦合内部实现。
- 不修改数据库字段，旧记录 `method` 渲染保持兼容。
- 回滚：回退插件文件与 `package.v3.json`、README 即可，无数据迁移。

## 7. 测试设计

新增 `tests/v3/u115autoupload/test_delayed_rapid_reprobe.py`，沿用现有测试的宿主桩模式，
并补充 `app.runtime.stop` 桩（记录 `stop_transfer`/`consume_transfer_stop` 调用）。
测试中 `reprobe_interval` 使用 `0.05~0.2s` 加速，`probe_rapid_upload_once` 与 `api.upload` 用桩控制：

1. 普通上传在间隔前完成 → 不调用补探测，结果为 normal。
2. 第 1 次补探测未命中、第 2 次命中 → 请求取消一次，普通上传消费取消后返回 None，
   结果为 `rapid_rescue`、`rescue_attempt=2`、记录 method 含 `rapid_rescue`。
3. `retry_times=0` → 不补探测，直接普通上传。
4. 补探测命中但普通上传已完成 → 仍以秒传为准，取消标记被清理（consume 被调用）。
5. 补探测抛异常 → 继续上传并进入下一次补探测。
6. 取消接口不可用（stop_requester 返回 False）→ 等待普通上传结束并按其结果返回。
7. `__method_text` 与通知文案包含取消原因和最终方式（可纯函数/方法调用验证）。
