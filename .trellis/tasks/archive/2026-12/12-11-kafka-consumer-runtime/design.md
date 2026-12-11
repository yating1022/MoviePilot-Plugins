# 技术设计：Kafka 消费者运行时

## 1. 模块

新增 `plugins.v3/gdrivetree/kafka_consumer.py`，无 MoviePilot 宿主依赖：

| 组件 | 职责 |
| --- | --- |
| `KafkaSettings` | 归一化后的配置 |
| `normalize_settings(raw)` | 默认值、broker 列表、clamp |
| `build_consumer(settings)` | 双后端探测并返回统一适配器 |
| `parse_notification(value)` | 字节 → dict，校验必需字段 |
| `NotificationFilter` | provider/state/channel 过滤 + 幂等 |
| `ConsumerRuntime` | 线程、poll、合并触发、提交、状态 |

## 2. 双后端适配

```python
class ConsumerAdapter(Protocol):
    def poll(self, timeout: float) -> Optional[Message]: ...
    def commit(self) -> None: ...
    def close(self) -> None: ...
```

- `_ConfluentAdapter`：`Consumer(conf)`，`subscribe([topic])`，
  `max.poll.interval.ms=600000`；`commit(asynchronous=False)`。
- `_KafkaPythonAdapter`：`KafkaConsumer(topic, bootstrap_servers=..., group_id=..., enable_auto_commit=False, max_poll_interval_ms=600000)`；`commit()`。
- 所有配置只在构造期使用；密码只在内存，不写 state/日志。

## 3. 配置归一化

- brokers：按逗号拆分、去空、去重；空则 `enabled=False` 并记录错误。
- security：`PLAINTEXT` 默认；SASL 时要求 mechanism/username/password。
- clamp：`debounce_ms` 100–5000；`poll_timeout_ms` 100–5000；`max_changes_pages` 1–200；`max_changes` 100–100000。
- `kafka_extra_channel_ids` 拆分、去重、最多 20 个。

## 4. 线程模型

```text
consumer thread:
  while not stop:
    msg = poll(poll_timeout)
    if invalid/not ours: commit if needed; continue
    if state == sync: remember offset; continue
    pending = True; last_msg_at = now
    while pending and now-last_msg_at < debounce:
        more = poll(debounce)
        merge
    ok = on_change_notification(notification)
    if ok: commit(); clear pending
    else: backoff; retry same notification (no poll advance)
  close()
```

- 只允许一个 consumer 线程；`init_plugin` 启动，`stop_service` 设置 Event + `close()` + join。
- 同步执行 `on_change_notification`；通过较高的 `max.poll.interval.ms` 避免大同步触发 rebalance。
- offset 只在成功回调后提交；失败时循环重试同一通知。

## 5. 消息过滤

```python
provider == "google-drive"
state in {"sync"}            → 不触发
state any other              → 触发
channel_id ∈ accepted_ids    → 接受
channel_token 非空且匹配      → 接受（辅助）
```

`accepted_ids` 来自：

- `webhook_state.channel_id`
- `webhook_state.previous_channel_id`
- `kafka_extra_channel_ids`

`channel_token` 为空的消息按 `channel_id` 路由；样例即此情况。

## 6. 幂等

- 键：`f"{channel_id}:{message_number}"`。
- 内存 `OrderedDict` + TTL（默认 1 小时）+ 容量上限（10000）。
- 重启后重复消息交给游标/upsert 兜底。

## 7. 状态与 API

插件数据 `kafka_status`：

```json
{"connected": false, "backend": "", "last_message_at": "", "last_trigger_at": "",
 "processed": 0, "skipped": 0, "last_error": ""}
```

- `/kafka/status` 返回三键 envelope；不返回密码。
- 连接失败只记录状态，不影响插件其他功能。

## 8. 测试

- fake adapter：合法/非法 JSON、sync、重复、非本渠道、合并触发、失败重试、停止。
- 双后端探测：mock `sys.modules`，验证 confluent 优先、kafka-python 回退、都缺失报错。
- 配置归一化与脱敏。
