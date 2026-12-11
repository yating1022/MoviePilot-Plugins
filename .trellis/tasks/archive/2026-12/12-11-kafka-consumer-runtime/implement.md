# 执行计划：Kafka 消费者运行时

- [x] 1. `kafka_consumer.py`：配置归一化、双后端适配、消息解析。
- [x] 2. `NotificationFilter`：provider/state/channel 过滤与幂等。
- [x] 3. `ConsumerRuntime`：线程、合并触发、成功提交/失败重试、停止。
- [x] 4. `__init__.py`：配置表单、启动/停止、`/kafka/status`、页面摘要。
- [x] 5. 单测：fake adapter、双后端探测、过滤/幂等/合并/失败/停止。
- [x] 6. 回归：`python -m pytest tests/v3/gdrivetree -q`。

检查点：

- 未启用不建连接；
- sync 不触发；重复不触发；
- 突发消息只触发一次；
- 失败不提交、可重试；
- 停止线程不阻塞；
- 密码不落盘、不入日志。
