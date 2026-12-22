# Scenario: 请求取消宿主导出的传输任务（插件协作式取消）

## 1. Scope / Trigger

适用于插件在宿主存储适配器（如 `U115Pan.upload()`）执行期间需要取消该传输任务的场景。

证据基线：MoviePilot `v3` 分支 `app/modules/filemanager/storages/u115.py`、`app/runtime/stop.py`。

## 2. 宿主契约

```python
from app.runtime.stop import runtime_stop_state

runtime_stop_state.stop_transfer(path: str)   # 请求取消，path 为传输键（如 local_path.as_posix()）
runtime_stop_state.consume_transfer_stop(path: str) -> bool  # 一次性消费
```

- 适配器在每个分片边界检查 `consume_transfer_stop(local_path.as_posix())`；
  命中后取消并返回 `None`，不完成远端文件合并，保留续传记录。
- 取消只在下一个分片边界生效；若传输已经结束，标记不会被消费。
- 调用方在等待上传线程退出后应再调用一次 `consume_transfer_stop(path)` 清理残留标记，
  避免影响同一路径的后续传输。

## 3. 插件侧约定

1. 用可注入的 `stop_requester` 封装取消调用，接口缺失/异常返回 `False`，不要抛到上传主流程。
2. 取消前先确认补探测确实命中；取消后必须等待上传线程结束再做收尾（写记录、清理进度、删除本地文件）。
3. 宿主不支持取消时降级为等待普通上传结束，并仍按业务约定决定最终结果，通知中说明未能取消。
4. 单元测试通过替换 `stop_requester` 与 `app.runtime.stop` 桩，不依赖真实宿主。

## 4. Wrong vs Correct

### Wrong

```python
# 只发取消信号就立刻返回并删除本地文件，上传线程可能仍在读文件
runtime_stop_state.stop_transfer(path)
return rapid_item
```

```python
# 不清理残留标记：上传若已先结束，下一条同路径传输会被立刻取消
runtime_stop_state.stop_transfer(path)
done.wait()
```

### Correct

```python
requested = stop_requester(local_path)
if not requested:
    done.wait()  # 降级：等待普通上传结束
else:
    while not done.wait(timeout=5):
        ...  # 可按间隔输出等待日志
    _clear_transfer_stop(local_path)  # 消费可能未消费的取消标记
```
